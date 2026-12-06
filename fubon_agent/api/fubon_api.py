import collections
import json
import re
import threading
import time
import traceback

# fubon_neo is published on PyPI as ``fubon-neo`` (since 2026-11-12); import
# paths below were verified against fubon-neo 2.5.0 (Python 3.8-3.13, abi3).
from fubon_neo.sdk import FubonSDK, FutOptOrder
from fubon_neo.constant import (
    BSAction,
    FutOptMarketType,
    FutOptOrderType,
    FutOptPriceType,
    TimeInForce,
)

from fubon_agent.api.base import (
    OrderAgentBase,
    MayDayRetryUntilExpireError,
    NeedRetryError,
    NotEnoughMoneyError,
    logger,
    feedback_execution_result,
    format_inline,
    AgentCommand,
)

ORDER_BATCH_QTY = 20
ORDER_TYPE_BUY = "B"
ORDER_TYPE_SELL = "S"

# Order verification / chase-limit pricing (CloseAndBuy / CloseAndSell / MayDay)
ORDER_CHECK_MAX_RETRY = 6  # was 3; longer wait for fill before bumping price
ORDER_CHECK_SLEEP_CAP_SEC = 15
CLOSE_OPEN_MAX_OUTER_RETRY = 5  # was 2 (3 attempts total)
MAYDAY_MAX_OUTER_RETRY = 3  # retry > 2 in live 2026-08-21 (4 attempts total)
# MAYDAY resilience when the position query is unavailable (timeout / 503 /
# maintenance) -- mirrors etensword-agent PR #8 / #10 (Shioaji incident
# 2026-11-23 22:00: no close order was sent because the position query failed).
POSITION_QUERY_TIMEOUT_MS = 8000  # override: fubon_api.position_query_timeout_ms
POSITION_QUERY_UNAVAILABLE_MAX_RETRY = 1  # MAYDAY: give up the query after 1 retry
POSITION_CACHE_MAX_AGE_SEC = 24 * 3600  # cached positions older than this are ignored
MAYDAY_UNAVAILABLE_MAX_RETRY = 30  # hard cap even when expire_at is far away
MAYDAY_UNAVAILABLE_RETRY_SLEEP_SEC = 5  # first backoff step
MAYDAY_UNAVAILABLE_RETRY_SLEEP_CAP_SEC = 30  # backoff: 5, 10, 15, ... capped at 30s
MAYDAY_FALLBACK_MARKET_AFTER = 2  # fallback attempts >= this go market (price=0)
FALLBACK_MAX_REJECTED_ORDERS = 2  # stop placing fallback closes after this many rejects
VALID_POSITION_DIRECTIONS = ("Buy", "Sell")
PRICE_RETRY_STEP = 50  # was 25; larger step when chasing market
PRICE_RETRY_LIMIT_OFFSET = 200  # was 90 from initial strategy price
PRICE_CHASE_BUFFER = 30  # place at least market ± this many points
# Fubon user_def: A-Za-z0-9 only, max 10 chars (on_event 400 auto-truncates).
USER_DEF_MAX_LEN = 10

# Backward-compatible aliases (older tests/docs may still reference these)
PRICE_CHASE_STEP = PRICE_RETRY_STEP
PRICE_CHASE_CAP = PRICE_RETRY_LIMIT_OFFSET

# Login: avoid death spiral on Fubon connection limit (max 10 per app)
LOGIN_MAX_RETRY = 2
LOGIN_CONN_LIMIT_SLEEP_SEC = 60

# Long-lived Cloud Run singleton: proactively re-login before session rot.
# (Heuristic port of etensword-agent SESSION_MAX_AGE_SEC; Fubon does not
# document a fixed JWT TTL the same way Shioaji does.)
SESSION_MAX_AGE_SEC = 23 * 3600
# Within one API call, only reconnect once on session-dead errors.
SESSION_RECONNECT_ONCE = 1

# Fubon order-status codes confirmed via docs (error-codes.txt): only these two
# are known meanings; everything else is treated as "still open/pending".
ORDER_STATUS_CANCELLED = "30"
ORDER_STATUS_FILLED = "50"
ORDER_STATUS_FAILED = "90"

# Event codes from docs/trading/guide/error-codes.txt + advance/reconnect.txt.
# 300 disconnect, 301 pong timeout, 302 user logout disconnect, 304 API key revoked.
DISCONNECT_EVENT_CODES = ("300", "301", "302", "304", 300, 301, 302, 304)

# Strategy product root -> Fubon accounting symbol (HybridPosition.symbol).
# Order symbols (e.g. TXFD4) come from futopt.convert_symbol(acct_sym, expiry).
ACCOUNTING_SYMBOL_BY_ROOT = {
    "TXF": "FITX",
    "MXF": "FIMTX",
    "TMF": "FITM",  # confirmed live: HybridPosition.symbol=FITM -> TMFH6
}

# Equity-index futures family: TXF (large), MXF (small), TMF (micro).
# When CHECK_OPEN_INTEREST receives a product in this family, filter matches
# all three series — not a single contract code. (Port of etensword-agent.)
INDEX_FUTURES_SERIES_PREFIXES: tuple[str, ...] = ("TXF", "MXF", "TMF")
# Longest-first so FIMTX is matched before FITX when using startswith.
INDEX_FUTURES_ACCOUNTING_SYMBOLS: tuple[str, ...] = ("FIMTX", "FITX", "FITM")


def is_index_futures_family(product: str) -> bool:
    """True if product is TXF/MXF/TMF root or a specific contract in those series."""
    if not product:
        return False
    return str(product).upper().startswith(INDEX_FUTURES_SERIES_PREFIXES)


def is_index_futures_code(code: str) -> bool:
    """True for order roots (TXF/MXF/TMF*) or Fubon accounting (FITX/FIMTX/FITM*)."""
    if not code:
        return False
    c = str(code).upper()
    if c.startswith(INDEX_FUTURES_SERIES_PREFIXES):
        return True
    for acct in INDEX_FUTURES_ACCOUNTING_SYMBOLS:
        if c == acct or c.startswith(acct):
            return True
    return False


# SDK < 2.5.0: Fubon returned is_success=False + these messages for empty query
# sets (positions / order results) instead of is_success=True with data=[].
# SDK >= 2.5.0: futures query_single_position / query_hybrid_position-style
# position queries, close-position records and futopt batch order list return
# is_success=True with data=[] when nothing matches. Both shapes must be treated
# as an empty list, not a hard SDK failure (live 2026-07-31 MAYDAY MXFH6/TXFH6).
# Keep the legacy markers so a rollback to an older SDK still behaves the same.
EMPTY_SDK_RESULT_MESSAGES = (
    "查無任何資料",
    "查無資料",
    "無資料",
)

# Fubon requires the new-generation API SDK >= 2.5.0 before 2026/12/31.
MIN_FUBON_NEO_VERSION = (2, 5, 0)

_singleton_agent = None


class TooManyConnectionsError(RuntimeError):
    """Raised when Fubon login is rejected for connection quota."""

    pass


def _parse_version_tuple(text) -> tuple:
    parts = []
    for chunk in str(text or "").split("."):
        m = re.match(r"\d+", chunk)
        if not m:
            break
        parts.append(int(m.group()))
    return tuple(parts)


def check_fubon_neo_version():
    """Log (never raise) the installed fubon-neo version vs the 2.5.0 minimum.

    Returns ``(installed_version_or_None, ok)``. Non-fatal on purpose: an
    unknown/old version must not stop a MAYDAY flatten from running.
    """
    from importlib import metadata

    try:
        installed = metadata.version("fubon-neo")
    except metadata.PackageNotFoundError as e:  # e.g. wheel installed under old name
        logger.warning(f"fubon-neo version unknown ({e}); need >= 2.5.0")
        return None, False
    ok = _parse_version_tuple(installed) >= MIN_FUBON_NEO_VERSION
    if ok:
        logger.info(f"fubon-neo {installed} (>= 2.5.0 OK)")
    else:
        logger.warning(
            f"fubon-neo {installed} is older than 2.5.0; Fubon requires >= 2.5.0 "
            "before 2026/12/31 -- rebuild the image with fubon-neo>=2.5.0"
        )
    return installed, ok


def _is_connection_limit_error(ex: BaseException) -> bool:
    """Detect Fubon login/connection quota errors (docs/trade-rate-limit.txt)."""
    text = str(ex)
    return (
        "超過本應用程式連線限制" in text
        or "業務系統流量控管" in text
        or "Too Many Connections" in text
    )


def _is_session_dead_error(ex: BaseException) -> bool:
    """
    Detect errors that mean the singleton Fubon session is unusable and needs
    reconnect (logout + login), not mere API retries.

    Ported from etensword-agent's Shioaji session-dead detector; markers are
    Fubon/WS oriented (docs: reconnect event 300/301/304 + common disconnect text).
    Connection-quota errors are excluded so we never reconnect-spin into the
    10-connection limit.
    """
    if _is_connection_limit_error(ex):
        return False
    text = str(ex)
    low = text.lower()
    markers = (
        "token is expired",
        "not ready",
        "not connected",
        "connection closed",
        "connection reset",
        "websocket is closed",
        "websocket closed",
        "not login",
        "not logged in",
        "未登入",
        "請先登入",
        "連線已中斷",
        "斷線",
        "強制登出",
        "unauthorized",
        "status_code': 401",
        'status_code": 401',
        "status_code: 401",
    )
    for marker in markers:
        if marker in text or marker in low:
            return True
    return False


BROKER_UNAVAILABLE_MARKERS = (
    "503",
    "service unavailable",
    "systemmaintenance",
    "system maintenance",
    "maintenance",
    "系統維護",
    "維護中",
    "服務暫停",
    "暫停服務",
    "timed out",
    "timeout",
)


class PositionQueryTimeoutError(TimeoutError):
    """A position / order query did not return within the configured timeout."""


def _is_broker_unavailable_error(ex: BaseException) -> bool:
    """Broker/API temporarily unavailable (timeout, 503, maintenance).

    Exact Fubon wording for maintenance is not documented in the repo, so this
    is a best-effort text match; our own query timeout is always matched.
    """
    if isinstance(ex, TimeoutError):
        return True
    low = str(ex).lower()
    return any(marker in low for marker in BROKER_UNAVAILABLE_MARKERS)


def _run_with_timeout(fn, timeout_sec, what="query"):
    """Run fn() in a daemon thread; raise PositionQueryTimeoutError on timeout.

    A hung SDK call keeps running in its thread (it cannot be killed) but no
    longer blocks MAYDAY, which falls back to payload/cache based closing.
    """
    if not timeout_sec or timeout_sec <= 0:
        return fn()
    box = {}

    def _target():
        try:
            box["value"] = fn()
        except Exception as e:  # noqa: BLE001 - re-raised in caller thread
            box["error"] = e

    thread = threading.Thread(target=_target, name=f"fubon-{what}", daemon=True)
    thread.start()
    thread.join(timeout_sec)
    if thread.is_alive():
        raise PositionQueryTimeoutError(
            f"Fubon {what} timed out after {timeout_sec:g}s"
        )
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _direction_str(direction) -> str:
    """BSAction -> "Buy" / "Sell" (anything that is not Sell counts as long)."""
    return "Sell" if direction == BSAction.Sell else "Buy"


def get_or_create_agent() -> "OrderAgent":
    """Return the process-wide Fubon OrderAgent singleton (login if needed).

    This is the only agent entry point — this repo is Fubon-only (no factory /
    order_agent_type plug-in).
    """
    global _singleton_agent
    if _singleton_agent is None:
        _singleton_agent = OrderAgent()
    _singleton_agent.ensure_logged_in()
    return _singleton_agent


# Alias used by callers that historically expected get_order_agent().
get_order_agent = get_or_create_agent


def strbool(val) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).lower() in ["true", "yes", "y", "1"]


def _iter_batches(qty, batch_size=ORDER_BATCH_QTY):
    remaining = qty
    while remaining > 0:
        batch = min(remaining, batch_size)
        yield batch
        remaining -= batch


def _sanitize_user_def(raw) -> str:
    """Fubon user_def allows only [A-Za-z0-9], max 10 chars.

    Live 2026-08-21: trace_id ``TXF 1.3.2m-...`` → on_event 401 無效字元,
    then after strip still over 10 → on_event 400 auto-truncate.
    """
    cleaned = re.sub(r"[^A-Za-z0-9]", "", str(raw or ""))
    if not cleaned:
        return "FubonAgent"
    return cleaned[:USER_DEF_MAX_LEN]


class RateLimiter:
    """Simple sliding-window limiter shared across accounting/query calls.

    Fubon caps accounting queries at 5 req/s (docs/trade-rate-limit.txt) -- this
    is a real behavioral difference from Shioaji (unlimited in the reference repo),
    so every accounting-style call must go through this instead of firing freely.
    """

    def __init__(self, max_calls, period=1.0):
        self.max_calls = max_calls
        self.period = period
        self._calls = collections.deque()
        self._lock = threading.Lock()

    def acquire(self):
        with self._lock:
            now = time.monotonic()
            while self._calls and now - self._calls[0] > self.period:
                self._calls.popleft()
            if len(self._calls) >= self.max_calls:
                sleep_time = self.period - (now - self._calls[0])
                if sleep_time > 0:
                    time.sleep(sleep_time)
                now = time.monotonic()
                while self._calls and now - self._calls[0] > self.period:
                    self._calls.popleft()
            self._calls.append(time.monotonic())


# Runtime login methods. API Key is the production default (SDK >= v2.2.7);
# password+cert is retained only for first-time 連線測試 / account activation.
LOGIN_METHOD_APIKEY = "apikey"
LOGIN_METHOD_PASSWORD = "password"


def _resolve_api_key(fubon_cfg: dict) -> str:
    """Load API key from inline config, api_key_path, or empty string."""
    raw = fubon_cfg.get("api_key")
    if raw:
        return str(raw).strip()
    key_path = fubon_cfg.get("api_key_path")
    if key_path:
        import os
        from pathlib import Path

        path = Path(str(key_path)).expanduser()
        if not path.is_absolute():
            # relative to process cwd (Cloud Run / local); callers may use abs path
            path = Path(os.getcwd()) / path
        if path.is_file():
            return "".join(path.read_text(encoding="utf-8").split())
    return ""


class OrderAgent(OrderAgentBase):
    def __init__(self):
        super().__init__()

        fubon_cfg = self.config["fubon_api"]
        self.person_id = fubon_cfg["person_id"]
        self.password = fubon_cfg.get("password") or ""
        self.cert_path = fubon_cfg["cert_path"]
        self.cert_password = fubon_cfg["cert_password"]
        self.api_key = _resolve_api_key(fubon_cfg)
        self.login_method = str(
            fubon_cfg.get("login_method") or LOGIN_METHOD_APIKEY
        ).strip().lower()
        if self.login_method not in (LOGIN_METHOD_APIKEY, LOGIN_METHOD_PASSWORD):
            raise ValueError(
                f"fubon_api.login_method must be '{LOGIN_METHOD_APIKEY}' or "
                f"'{LOGIN_METHOD_PASSWORD}', got {self.login_method!r}"
            )
        self.is_dry_run = strbool(fubon_cfg.get("is_dry_run", False))
        self.position_query_timeout_ms = POSITION_QUERY_TIMEOUT_MS
        raw_timeout = fubon_cfg.get("position_query_timeout_ms")
        if raw_timeout not in (None, ""):
            try:
                parsed_timeout = int(raw_timeout)
                if parsed_timeout > 0:
                    self.position_query_timeout_ms = parsed_timeout
                else:
                    raise ValueError("must be > 0")
            except (TypeError, ValueError):
                logger.warning(
                    f"Invalid fubon_api.position_query_timeout_ms={raw_timeout!r}; "
                    f"using default {POSITION_QUERY_TIMEOUT_MS}"
                )
        logger.info(f"Set position_query_timeout_ms = {self.position_query_timeout_ms}")
        logger.info("Set is_dry_run = %s" % self.is_dry_run)
        logger.info(
            f"Login method = {self.login_method} "
            f"(api_key={'set' if self.api_key else 'missing'})"
        )

        self.agent_account_mapping = dict(self.config.get("agent_account_mapping") or {})

        self.sdk = None
        self.accounts = []
        self.current_account = None
        self._connected = False
        self._login_at = 0.0  # time.time() of last successful login
        self._reconnect_lock = threading.Lock()
        # Set while logout/login is in flight so late on_event(302) from our own
        # logout cannot mark a freshly-logged-in session dead (live 2026-08-05).
        self._session_transition = False
        self._logout_at = 0.0
        self._rate_limiter = RateLimiter(max_calls=5, period=1.0)
        self.trace_id = ""
        # (account_id, product) -> {"updated_at": ts, "rows": {"Buy": n, "Sell": n}}
        # Built from successful position queries; used by the MAYDAY fallback.
        self._position_cache = {}

    # -- session lifecycle -------------------------------------------------

    def is_session_alive(self) -> bool:
        """
        Best-effort liveness check.

        Mirrors etensword-agent: flag alone is insufficient after WS death or
        long idle; also treat sessions older than SESSION_MAX_AGE_SEC as stale
        so Cloud Run min-instances=1 singletons re-auth proactively.
        """
        if not self._connected or not self.sdk:
            return False
        if self._login_at and (time.time() - self._login_at) >= SESSION_MAX_AGE_SEC:
            logger.info(
                f"[{self.trace_id}] Session age "
                f"{time.time() - self._login_at:.0f}s >= {SESSION_MAX_AGE_SEC}s; "
                f"treat as stale"
            )
            return False
        if not self.accounts:
            return False
        return True

    def ensure_logged_in(self):
        """Login if needed; reconnect when session is dead or past max age."""
        if self._connected and self.is_session_alive():
            return
        if self._connected or self.sdk is not None:
            logger.warning(
                f"[{self.trace_id}] Session not alive (expired/stale/disconnected); "
                f"reconnecting"
            )
            self.reconnect()
            return
        self._do_login()

    def _safe_reset_sdk(self):
        """Logout and clear SDK so the next login starts from a clean client."""
        # Intentional logout fires on_event code 302 ("manual disconnect")
        # asynchronously; ignore those while transitioning sessions.
        self._session_transition = True
        self._logout_at = time.time()
        try:
            if self.sdk:
                self.sdk.logout()
        except Exception as e:
            logger.warning(f"[{self.trace_id}] _safe_reset_sdk logout ignored: {e}")
        self.sdk = None
        self.accounts = []
        self.current_account = None
        self._connected = False
        self._login_at = 0.0

    def _sdk_authenticate(self, sdk):
        """Authenticate via API Key (default) or password+cert (activation only)."""
        if self.login_method == LOGIN_METHOD_PASSWORD:
            logger.info(
                f"[{self.trace_id}] Authenticating with password+cert "
                f"(login_method=password)"
            )
            return sdk.login(
                self.person_id, self.password, self.cert_path, self.cert_password
            )

        # Default / production path: apikey_login (SDK >= v2.2.7)
        if not self.api_key:
            raise RuntimeError(
                "login_method=apikey requires fubon_api.api_key (or api_key_path). "
                "Password login is only for first-time 連線測試; set login_method=password "
                "explicitly if you still need it."
            )
        if not hasattr(sdk, "apikey_login"):
            raise RuntimeError(
                "Installed fubon_neo does not expose apikey_login (need SDK >= v2.2.7; Fubon requires >= 2.5.0)"
            )
        logger.info(
            f"[{self.trace_id}] Authenticating with API Key "
            f"(login_method=apikey, person_id={self.person_id[:3]}***)"
        )
        return sdk.apikey_login(
            self.person_id, self.api_key, self.cert_path, self.cert_password
        )

    def _do_login(self, no_retry=False):
        retry = 0
        logger.info(
            f"[{self.trace_id}] Start login (method={self.login_method}) ..."
        )
        check_fubon_neo_version()
        while True:
            try:
                self.sdk = FubonSDK()
                result = self._sdk_authenticate(self.sdk)
                # Honor is_success when present (loginPassword / apikey docs).
                is_success = getattr(result, "is_success", None)
                if is_success is False:
                    raise RuntimeError(
                        f"Login rejected: is_success=False, "
                        f"message={getattr(result, 'message', None)!r}"
                    )
                self.accounts = list(getattr(result, "data", None) or [])
                if not self.accounts:
                    raise RuntimeError(
                        f"Login returned no accounts, message="
                        f"{getattr(result, 'message', None)!r}"
                    )
                self._register_callbacks()
                self._connected = True
                self._login_at = time.time()
                logger.info(
                    f"[{self.trace_id}] Login succeed! method={self.login_method}, "
                    f"accounts={len(self.accounts)}"
                )
                return
            except Exception as ex:
                too_many = _is_connection_limit_error(ex)
                if too_many:
                    logger.error(
                        f"[{self.trace_id}] Login rejected: connection limit "
                        f"(person_id={self.person_id[:3]}***). "
                        f"Avoid aggressive retry to prevent connection death spiral. "
                        f"ex={ex}"
                    )

                if no_retry or retry >= LOGIN_MAX_RETRY:
                    logger.error(
                        f"[{self.trace_id}] Login failed after retry. {ex}, "
                        f"{traceback.format_exc()}"
                    )
                    self._session_transition = False
                    if too_many:
                        raise TooManyConnectionsError(str(ex)) from ex
                    raise

                # Reset client before retry — do not reuse a failed login session
                try:
                    self._safe_reset_sdk()
                except Exception:
                    pass

                retry += 1
                if too_many:
                    sleep_sec = LOGIN_CONN_LIMIT_SLEEP_SEC * retry
                else:
                    sleep_sec = retry * 30
                logger.warning(
                    f"[{self.trace_id}] Login failed and start retry {retry} "
                    f"after {sleep_sec}s, too_many={too_many}, {ex}"
                )
                time.sleep(sleep_sec)

    def reconnect(self):
        """Logout, rebuild SDK, login again; restore account if agent_id known.

        If another thread is already reconnecting, wait for it to finish
        (rather than skipping and leaving the caller on a dead session).
        """
        acquired = self._reconnect_lock.acquire(blocking=False)
        if not acquired:
            logger.info(
                f"[{self.trace_id}] Reconnect already in progress; waiting for it"
            )
            with self._reconnect_lock:
                return
        try:
            logger.warning(f"[{self.trace_id}] reconnect: resetting Fubon session")
            prev_agent_id = getattr(self, "agent_id", None)
            self._safe_reset_sdk()
            self._do_login()
            if prev_agent_id and prev_agent_id in self.agent_account_mapping:
                try:
                    self._set_account(prev_agent_id)
                except Exception as e:
                    logger.warning(
                        f"[{self.trace_id}] reconnect restored login but "
                        f"_set_account failed (will retry on InitAgent): {e}"
                    )
        finally:
            # Login done; late 302 from the intentional logout is still ignored
            # via _logout_at grace in _should_ignore_disconnect_event.
            self._session_transition = False
            self._reconnect_lock.release()

    def shutdown(self):
        try:
            if self.sdk:
                self.sdk.logout()
                logger.info(f"[{self.trace_id}] Logout and leave")
        except Exception as e:
            logger.warning(f"[{self.trace_id}] Error on shutdown, ignored {e}")
        self.sdk = None
        self.accounts = []
        self.current_account = None
        self._connected = False
        self._login_at = 0.0

    def _register_callbacks(self):
        """Re-bind trade callbacks after every login (Fubon reconnect docs)."""
        self.sdk.set_on_order(self._on_order)
        self.sdk.set_on_order_changed(self._on_order_changed)
        self.sdk.set_on_filled(self._on_filled)
        self.sdk.set_on_event(self._on_event)

    # Callback payload shape: official reconnect sample uses on_event(code, content);
    # some call paths may pass a dict body. Accept both.

    @staticmethod
    def _callback_field(content, *names):
        """Read first non-empty field from a dict or SDK model."""
        if content is None:
            return None
        for name in names:
            if isinstance(content, dict):
                val = content.get(name)
            else:
                val = getattr(content, name, None)
            if val not in (None, ""):
                return val
        return None

    def _configured_account_ids(self) -> set:
        """Futures account numbers this agent is allowed to act on."""
        ids = set()
        if getattr(self, "account_id", None):
            ids.add(str(self.account_id).strip())
        for val in (getattr(self, "agent_account_mapping", None) or {}).values():
            if val is not None and str(val).strip():
                ids.add(str(val).strip())
        return ids

    def _callback_looks_like_stock(self, content) -> bool:
        """Detect stock OrderResult/FilledData (this agent is futures-only)."""
        order_type = str(self._callback_field(content, "order_type") or "")
        # e.g. "Stock", "OrderType.Stock"
        if "Stock" in order_type and "Fut" not in order_type:
            return True
        stock_no = self._callback_field(content, "stock_no")
        if stock_no is not None and str(stock_no).strip().isdigit():
            return True
        market_type = str(self._callback_field(content, "market_type") or "")
        symbol = self._callback_field(content, "symbol", "order_symbol")
        # Common = cash equity market on Fubon stock path
        if market_type in ("Common", "Stock", "MarketType.Common") and not symbol:
            return True
        return False

    def _callback_looks_like_futures(self, content) -> bool:
        order_type = str(self._callback_field(content, "order_type") or "")
        if any(tok in order_type for tok in ("FutOpt", "Future", "Futures", "Option")):
            return True
        market_type = str(self._callback_field(content, "market_type") or "")
        if any(tok in market_type for tok in ("FutOpt", "Future", "Futures", "Option")):
            return True
        symbol = str(
            self._callback_field(content, "symbol", "order_symbol", "stock_no") or ""
        ).upper()
        roots = tuple(ACCOUNTING_SYMBOL_BY_ROOT.keys()) + tuple(
            ACCOUNTING_SYMBOL_BY_ROOT.values()
        )
        return any(symbol.startswith(root) for root in roots)

    def _should_handle_trade_callback(self, content) -> bool:
        """Only handle fills/orders for our futures account + futures market.

        Fubon login is person-level: stock account events (other account numbers
        / order_type=Stock) arrive on the same session and must not trigger
        DEAL_CALLBACK feedback into slash-futures.
        """
        if content is None:
            return False
        if self._callback_looks_like_stock(content) and not self._callback_looks_like_futures(
            content
        ):
            return False
        allowed = self._configured_account_ids()
        acct = str(self._callback_field(content, "account", "account_id") or "").strip()
        if allowed and acct and acct not in allowed:
            return False
        # No account on payload (or agent not InitAgent'd yet): require clear futures.
        if not acct or not allowed:
            return self._callback_looks_like_futures(content)
        return True

    def _on_order(self, err, content):
        # Inline JSON: multi-line OrderResult.__str__ fragments Cloud Logging.
        logger.info(
            "[%s] on_order > err: %s, content: %s",
            self.trace_id,
            format_inline(err),
            format_inline(content),
        )
        if not self._should_handle_trade_callback(content):
            logger.info(
                "[%s] on_order skip (account/market filter)", self.trace_id
            )

    def _on_order_changed(self, err, content):
        logger.info(
            "[%s] on_order_changed > err: %s, content: %s",
            self.trace_id,
            format_inline(err),
            format_inline(content),
        )
        if not self._should_handle_trade_callback(content):
            logger.info(
                "[%s] on_order_changed skip (account/market filter)", self.trace_id
            )

    def _on_filled(self, err, content):
        try:
            logger.info(
                "[%s] on_filled > err: %s, content: %s",
                self.trace_id,
                format_inline(err),
                format_inline(content),
            )
            if not self._should_handle_trade_callback(content):
                logger.info(
                    "[%s] on_filled skip feedback (account/market filter)",
                    self.trace_id,
                )
                return
            feedback_execution_result(
                self.agent_id, AgentCommand.DEAL_CALLBACK, self.trace_id, content
            )
        except Exception as e:
            logger.warning(
                "[%s] on_filled error but ignore: %s", self.trace_id, e
            )

    def _extract_event_code(self, code_or_err, content):
        """Normalize Fubon on_event(code, content) vs dict-shaped payloads."""
        if isinstance(code_or_err, (str, int)) and not isinstance(code_or_err, bool):
            return code_or_err
        if isinstance(content, dict):
            return content.get("code")
        return getattr(content, "code", None)

    def _should_ignore_disconnect_event(self, code, content) -> bool:
        """Ignore disconnects caused by our own logout / mid-reconnect races.

        Live 2026-08-05: reconnect logout → async on_event 302 "manual disconnect"
        arrived *after* Login succeed, marked session dead, forced a second login.
        """
        # Mid-reconnect (logout → login still in progress on order thread).
        if self._session_transition:
            return True
        # Late 302 from intentional logout after the new session is already up.
        if self._logout_at and (time.time() - self._logout_at) < 15.0:
            code_s = str(code)
            content_s = str(content or "").lower()
            if code_s in ("302", "302.0") or "manual disconnect" in content_s:
                return True
        return False

    def _on_event(self, code_or_err, content=None):
        try:
            code = self._extract_event_code(code_or_err, content)
            logger.info(
                "[%s] on_event > code: %s, content: %s, raw0: %s",
                self.trace_id,
                format_inline(code),
                format_inline(content),
                format_inline(code_or_err),
            )
            content_s = str(content or "")
            code_s = str(code)
            # 400/401 here are 委託單資訊 (user_def), not HTTP / session-dead.
            # Do not treat length-truncate (400) as invalid-char reject (401):
            # live 2026-08-21 21:30 logged 400 as "401 user_def rejected".
            is_length_trunc = (
                code_s in ("400", "400.0") or "長度超過" in content_s
            )
            is_invalid_char = (
                code_s in ("401", "401.0") or "無效字元" in content_s
            )
            if is_length_trunc:
                logger.info(
                    f"[{self.trace_id}] on_event user_def truncated "
                    f"(Fubon max {USER_DEF_MAX_LEN} chars). "
                    f"content={format_inline(content)} "
                    f"last_user_def={getattr(self, '_last_user_def', None)!r}"
                )
            elif is_invalid_char:
                logger.warning(
                    f"[{self.trace_id}] on_event 401 user_def rejected "
                    f"(Fubon allows A-Za-z0-9 only). "
                    f"content={format_inline(content)} "
                    f"last_user_def={getattr(self, '_last_user_def', None)!r} "
                    f"trace_id={self.trace_id!r}"
                )
            if code in DISCONNECT_EVENT_CODES:
                if self._should_ignore_disconnect_event(code, content):
                    logger.info(
                        f"[{self.trace_id}] ignore disconnect event {code} during "
                        f"session transition/logout grace "
                        f"(connected={self._connected})"
                    )
                    return
                # Mark dead; actual reconnect runs on ensure_logged_in / API
                # session-dead recovery so we do not race the order lock from
                # the SDK callback thread (etensword-agent pattern).
                logger.warning(
                    f"[{self.trace_id}] disconnect event {code}; "
                    f"mark session dead for next ensure_logged_in/reconnect"
                )
                self._connected = False
        except Exception as e:
            logger.warning(
                "[%s] on_event handler error but ignore: %s", self.trace_id, e
            )

    def _set_account(self, agent_id):
        self.account_id = self.agent_account_mapping[agent_id]
        logger.info(
            f"[{self.trace_id}] Set account {self.account_id} for agent: {self.agent_id}"
        )
        for account in self.accounts:
            account_number = getattr(account, "account", getattr(account, "account_id", None))
            if account_number == self.account_id:
                self.current_account = account
                break
        if not self.current_account:
            raise Exception("No account for account_id: %s" % self.account_id)
        logger.info(
            "[%s] Set default account: %s",
            self.trace_id,
            format_inline(self.current_account),
        )

    def InitAgent(self, agent_id):
        logger.info(f"[{self.trace_id}] InitAgent > agent: {agent_id}")
        self.agent_id = agent_id
        self.ensure_logged_in()
        self._set_account(agent_id)

    def CloseAgent(self):
        logger.info(f"[{self.trace_id}] CloseAgent > no-op (singleton session)")

    # -- symbol / margin helpers --------------------------------------------

    def _unwrap_sdk_list(self, result):
        """Normalize Fubon Result{is_success,data} or bare list/None to a list.

        SDK >= 2.5.0 returns is_success=True with data=[] for "no rows"
        (callers must test ``data``, not ``is_success``). SDK < 2.5.0 returned
        is_success=False + 查無任何資料 for the same case; those legacy messages
        are still returned as [] so behavior is identical on both versions.
        Real failures still raise.
        """
        if result is None:
            return []
        is_success = getattr(result, "is_success", None)
        if is_success is False:
            message = getattr(result, "message", None)
            msg = str(message or "")
            if any(marker in msg for marker in EMPTY_SDK_RESULT_MESSAGES):
                logger.info(
                    f"[{self.trace_id}] SDK empty result treated as []: {message!r}"
                )
                return []
            raise RuntimeError(
                f"SDK call failed: message={message!r}"
            )
        data = getattr(result, "data", result)
        if data is None:
            return []
        if isinstance(data, (list, tuple)):
            return list(data)
        return [data]

    def _product_root(self, product: str) -> str:
        p = str(product or "").upper()
        for root in ACCOUNTING_SYMBOL_BY_ROOT:
            if p.startswith(root):
                return root
        return p

    def _accounting_symbol_for_product(self, product: str) -> str:
        root = self._product_root(product)
        return ACCOUNTING_SYMBOL_BY_ROOT.get(root, root)

    def _convert_symbol(self, product, expiry_date=None, strike_price=None, call_put=None):
        """Map accounting symbol(+expiry) to order symbol, or pass-through.

        Official API: convert_symbol(symbol, expiry_date, strike_price=None, call_put=None)
        e.g. convert_symbol("FITX", "202404") -> "TXFD4"
        Strategy codes like "TXF" alone cannot convert without expiry; return as-is.
        """
        try:
            if expiry_date is not None:
                return self.sdk.futopt.convert_symbol(
                    product, str(expiry_date), strike_price, call_put
                )
            # Already looks like an order contract (e.g. TXFD4) — keep as-is.
            p = str(product)
            if len(p) > 3 and p[:3].upper() in ACCOUNTING_SYMBOL_BY_ROOT:
                # TXF / MXF / TMF roots with month suffix
                if p.upper() not in ACCOUNTING_SYMBOL_BY_ROOT:
                    return p
            return p
        except Exception as e:
            logger.warning(
                f"[{self.trace_id}] convert_symbol failed for {product}, "
                f"expiry={expiry_date}, fallback to raw code: {e}"
            )
            return product

    def _position_order_symbol(self, position):
        """Best-effort order symbol for a HybridPosition/Position row."""
        sym = getattr(position, "symbol", None)
        expiry = getattr(position, "expiry_date", None)
        if sym and expiry not in (None, ""):
            try:
                return self.sdk.futopt.convert_symbol(
                    str(sym),
                    str(expiry),
                    getattr(position, "strike_price", None),
                    getattr(position, "call_put", None),
                )
            except Exception as e:
                logger.warning(
                    f"[{self.trace_id}] position convert_symbol failed "
                    f"sym={sym} expiry={expiry}: {e}"
                )
        return sym

    def _position_qty(self, position) -> int:
        # tradable_* is remaining size. orig_lots is 原始口數 and must not be used
        # for flatten/close qty (live 2026-08-21: leftover orig 2+1 after MAYDAY
        # close re-sold as 新倉). `lot`/`quantity` remain as SDK/test aliases.
        for attr in ("tradable_lot", "tradable_lots", "lot", "quantity"):
            val = getattr(position, attr, None)
            if val in (None, ""):
                continue
            # Skip auto-created unittest.mock children (hasattr is always True).
            if type(val).__name__ in ("MagicMock", "Mock", "AsyncMock"):
                continue
            try:
                return int(val)
            except (TypeError, ValueError):
                continue
        return 0

    def _open_positions(self, positions):
        return [p for p in (positions or []) if self._position_qty(p) > 0]

    def _format_open_position_rows(self, positions) -> str:
        rows = []
        for p in positions or []:
            direction = getattr(p, "buy_sell", getattr(p, "direction", None))
            rows.append(
                {
                    "symbol": getattr(p, "symbol", getattr(p, "stock_no", None)),
                    "side": str(direction),
                    "qty": self._position_qty(p),
                }
            )
        return json.dumps(rows, default=str)

    @staticmethod
    def _as_order_ids(target_order):
        if not target_order:
            return []
        if isinstance(target_order, (list, tuple, set)):
            return [str(x) for x in target_order if x not in (None, "")]
        return [str(target_order)]

    def _flatten_side_for_positions(self, open_positions):
        """Close side for a flatten: S to cover longs, B to cover shorts.

        None if empty or mixed long+short (retry should go market).
        """
        sides = set()
        for position in open_positions or []:
            direction = getattr(
                position, "buy_sell", getattr(position, "direction", None)
            )
            sides.add(
                ORDER_TYPE_BUY if direction == BSAction.Sell else ORDER_TYPE_SELL
            )
        if len(sides) == 1:
            return next(iter(sides))
        return None

    def _lookup_order_statuses(self, order_ids):
        """Map order_id -> status from get_order_results (includes filled)."""
        wanted = {str(i) for i in order_ids if i not in (None, "")}
        if not wanted:
            return {}
        try:
            self._rate_limiter.acquire()
            raw = self.sdk.futopt.get_order_results(self.current_account)
            found = {}
            for o in self._unwrap_sdk_list(raw):
                oid = getattr(o, "order_no", getattr(o, "order_id", None))
                if oid is None or str(oid) not in wanted:
                    continue
                found[str(oid)] = str(
                    getattr(o, "status", getattr(o, "order_status", "")) or ""
                )
            return found
        except Exception as e:
            logger.warning(
                f"[{self.trace_id}] _lookup_order_statuses failed: {e}"
            )
            return {}

    @staticmethod
    def _as_float(val):
        if val is None or val == "":
            return None
        if type(val).__name__ in ("MagicMock", "Mock", "AsyncMock"):
            return None
        try:
            return float(val)
        except (TypeError, ValueError):
            return None

    def _sdk_float(self, obj, *names):
        """Read the first parseable float among snake_case / camelCase aliases."""
        if obj is None:
            return None
        for name in names:
            num = self._as_float(getattr(obj, name, None))
            if num is not None:
                return num
        return None

    def _check_margin_sufficient(
        self, symbol, qty, buy_sell=ORDER_TYPE_BUY, price=0, order_type=None
    ) -> bool:
        """Proactive margin check: estimate_margin vs available_margin.

        Official Fubon EstimateMargin only documents date/currency/estimate_margin
        — there is no is_sufficient flag. Compare required estimate to
        futopt_accounting.query_margin_equity().available_margin.

        Best-effort: any lookup failure, is_success=False, or missing fields is
        treated as "proceed" (return True). Never false-block on a bad pre-check
        (live 2026-08-05: TMFH6 blocked with ~210k available after treating
        query_estimate_margin is_success=False as insufficient).
        """
        try:
            # Match the real order side/price/offset so estimate reflects the place path
            # (old code always used BUY + market price=0, which often failed).
            order = self._create_futures_order(
                buy_sell, price, qty, symbol, order_type=order_type
            )
            self._rate_limiter.acquire()
            estimate_result = self.sdk.futopt.query_estimate_margin(
                self.current_account, order
            )
            if getattr(estimate_result, "is_success", None) is False:
                logger.warning(
                    f"[{self.trace_id}] query_estimate_margin is_success=False "
                    f"symbol={symbol} buy_sell={buy_sell} price={price} qty={qty} "
                    f"message={getattr(estimate_result, 'message', None)!r}; "
                    f"proceeding without pre-check"
                )
                return True

            estimate_data = getattr(estimate_result, "data", estimate_result)
            estimate = self._sdk_float(
                estimate_data, "estimate_margin", "estimateMargin"
            )
            if estimate is None:
                logger.warning(
                    f"[{self.trace_id}] query_estimate_margin missing estimate_margin "
                    f"symbol={symbol} buy_sell={buy_sell} price={price} qty={qty}; "
                    f"proceeding without pre-check"
                )
                return True

            self._rate_limiter.acquire()
            equity_result = self.sdk.futopt_accounting.query_margin_equity(
                self.current_account
            )
            if getattr(equity_result, "is_success", None) is False:
                logger.warning(
                    f"[{self.trace_id}] query_margin_equity is_success=False "
                    f"message={getattr(equity_result, 'message', None)!r}; "
                    f"proceeding without pre-check"
                )
                return True

            equity_data = getattr(equity_result, "data", equity_result)
            available = self._sdk_float(
                equity_data, "available_margin", "availableMargin"
            )
            if available is None:
                logger.warning(
                    f"[{self.trace_id}] query_margin_equity missing available_margin; "
                    f"proceeding without pre-check"
                )
                return True

            sufficient = available >= estimate
            logger.info(
                f"[{self.trace_id}] margin pre-check symbol={symbol} "
                f"buy_sell={buy_sell} price={price} qty={qty} "
                f"estimate_margin={estimate} available_margin={available} "
                f"sufficient={sufficient}"
            )
            return sufficient
        except Exception as e:
            logger.warning(
                f"[{self.trace_id}] margin pre-check failed, "
                f"proceeding without pre-check: {e}"
            )
        return True

    @staticmethod
    def _sdk_attr(obj, *names):
        """First non-mock attribute among names (Fubon Result vs FutOptOrderResult)."""
        if obj is None:
            return None
        for name in names:
            val = getattr(obj, name, None)
            if val is None or val == "":
                continue
            if type(val).__name__ in ("MagicMock", "Mock", "AsyncMock"):
                continue
            return val
        return None

    def _unwrap_order_payload(self, raw):
        """Unwrap Result{is_success, data: FutOptOrderResult} when present.

        Tests often pass a bare MagicMock with status/order_no on the mock itself.
        Live SDK returns the Result wrapper; status 90 lives on data.
        """
        data = self._sdk_attr(raw, "data")
        if data is None:
            return raw
        if self._sdk_attr(data, "status", "order_status", "order_no", "order_id") is None:
            return raw
        return data

    def _classify_order_failure(self, status_code, message) -> Exception:
        """Map post-hoc order failures to retry strategy.

        Fubon has no dedicated sub-code for quota/margin (unlike Shioaji 99Q9).
        Treat generic status 90 (委託失敗) as insufficient quota and reduce qty
        before chasing price.
        """
        status = str(status_code)
        text = "" if message is None else str(message)
        if status == ORDER_STATUS_FAILED:
            return NotEnoughMoneyError(
                f"Order failed (status={status}), treated as insufficient quota: {text}"
            )
        return NeedRetryError(f"Order failed, status={status}, message={text}")

    # -- position / order queries --------------------------------------------

    def _list_positions(self, product="__ALL__", *, index_family=False):
        """Query positions via futopt_accounting (not futopt.*).

        Docs: sdk.futopt_accounting.query_hybrid_position(account)
              sdk.futopt_accounting.query_single_position(account)
        Both return all account positions; we filter by product family client-side.

        When ``index_family=True`` and product is TXF/MXF/TMF, keep positions
        from **all three** series (order roots + FITX/FIMTX/FITM accounting).
        """
        accounting = self.sdk.futopt_accounting
        self._rate_limiter.acquire()
        if product == "__ALL__":
            raw = accounting.query_hybrid_position(self.current_account)
        else:
            # single_position also returns the full book; filter below.
            raw = accounting.query_single_position(self.current_account)
        positions = self._unwrap_sdk_list(raw)
        if product != "__ALL__":
            positions = [
                p
                for p in positions
                if self._position_matches_product(
                    p, product, index_family=index_family
                )
            ]
        return positions

    def _list_working_orders(self, product="__ALL__", *, index_family=False):
        self._rate_limiter.acquire()
        raw = self.sdk.futopt.get_order_results(self.current_account)
        order_results = self._unwrap_sdk_list(raw)
        trades = []
        for o in order_results:
            status = str(getattr(o, "status", getattr(o, "order_status", "")))
            if status in (ORDER_STATUS_CANCELLED, ORDER_STATUS_FILLED):
                continue
            if product != "__ALL__" and not self._order_matches_product(
                o, product, index_family=index_family
            ):
                continue
            trades.append(o)
        return trades

    def _order_matches_product(self, order, product, *, index_family=False) -> bool:
        order_sym = str(
            getattr(order, "symbol", getattr(order, "stock_no", "")) or ""
        ).upper()
        if not order_sym:
            return True
        product_u = str(product).upper()
        if index_family and is_index_futures_family(product_u):
            return is_index_futures_code(order_sym)
        root = self._product_root(product_u)
        if order_sym == product_u or order_sym.startswith(root):
            return True
        acct = self._accounting_symbol_for_product(product_u)
        if order_sym == acct or order_sym.startswith(acct):
            return True
        return False

    def _wrap_list_positions(self, positions, trades) -> str:
        wrap_results = []
        for position in positions:
            expiry = getattr(position, "expiry_date", None)
            wrap_results.append(
                dict(
                    product=getattr(
                        position, "symbol", getattr(position, "stock_no", None)
                    ),
                    expiry_date=expiry,
                    order_symbol=self._position_order_symbol(position),
                    action=getattr(
                        position, "buy_sell", getattr(position, "direction", None)
                    ),
                    qty=self._position_qty(position),
                    average_price=getattr(
                        position, "price", getattr(position, "avg_price", 0)
                    ),
                    unrealized_profit=getattr(
                        position,
                        "profit_or_loss",
                        getattr(
                            position, "pnl", getattr(position, "unrealized_profit", 0)
                        ),
                    ),
                    market_price=getattr(position, "market_price", None),
                    type="position",
                )
            )
        for trade in trades:
            wrap_results.append(
                dict(
                    product=getattr(
                        trade, "symbol", getattr(trade, "stock_no", None)
                    ),
                    action=getattr(trade, "buy_sell", None),
                    qty=int(
                        getattr(trade, "lot", getattr(trade, "quantity", 0)) or 0
                    ),
                    average_price=getattr(trade, "price", 0),
                    unrealized_profit=0,
                    type="trade",
                )
            )
        return json.dumps(wrap_results, default=str)

    def _position_query_timeout_sec(self) -> float:
        return float(
            getattr(self, "position_query_timeout_ms", POSITION_QUERY_TIMEOUT_MS)
        ) / 1000.0

    def _has_open_interest(
        self, product, *, index_family=False, unavailable_max_retry=None
    ):
        """Query positions + working orders (each call bounded by the timeout).

        ``unavailable_max_retry``: when set (MAYDAY), a timeout / 503 /
        maintenance style failure gives up after that many retries instead of
        the default ~30s of retries, so MAYDAY can fall back to a payload/cache
        based close. Other errors keep the default retries.
        """
        if not self.current_account:
            return (
                dict(
                    api="list_positions",
                    success=False,
                    result="Not login yet, account: %s" % self.current_account,
                ),
                None,
                None,
            )
        logger.info(
            f"[{self.trace_id}] _has_open_interest > product={product} "
            f"index_family={index_family}"
        )
        timeout_sec = self._position_query_timeout_sec()
        retry = 0
        session_reconnects = 0
        while True:
            try:
                positions = _run_with_timeout(
                    lambda: self._list_positions(product, index_family=index_family),
                    timeout_sec,
                    "position query",
                )
                trades = _run_with_timeout(
                    lambda: self._list_working_orders(
                        product, index_family=index_family
                    ),
                    timeout_sec,
                    "order query",
                )
                if not index_family:
                    self._update_position_cache(product, positions)
                return (
                    dict(
                        api="list_positions",
                        success=True,
                        result=self._wrap_list_positions(positions, trades),
                    ),
                    trades,
                    positions,
                )
            except Exception as e:
                if (
                    _is_session_dead_error(e)
                    and session_reconnects < SESSION_RECONNECT_ONCE
                ):
                    session_reconnects += 1
                    logger.warning(
                        f"[{self.trace_id}] _has_open_interest session-dead error "
                        f"(reconnect {session_reconnects}/{SESSION_RECONNECT_ONCE}): {e}"
                    )
                    try:
                        self.reconnect()
                        retry = 0
                        continue
                    except Exception as re_ex:
                        logger.error(
                            f"[{self.trace_id}] reconnect failed during "
                            f"_has_open_interest: {re_ex}, {traceback.format_exc()}"
                        )
                if (
                    unavailable_max_retry is not None
                    and _is_broker_unavailable_error(e)
                ):
                    give_up = retry >= unavailable_max_retry
                else:
                    give_up = retry > 3
                if give_up:
                    logger.error(
                        f"[{self.trace_id}] Error after retry _has_open_interest {e}, "
                        f"{traceback.format_exc()}"
                    )
                    return (
                        dict(api="list_positions", success=False, result=str(e)),
                        None,
                        None,
                    )
                retry += 1
                time.sleep(retry * 3)
                logger.info(f"[{self.trace_id}] _has_open_interest start retry {retry}")

    # -- last-known position cache (MAYDAY fallback) -------------------------

    def _position_cache_key(self, product):
        return (str(self.account_id or ""), str(product))

    def _update_position_cache(self, product, positions):
        """Remember the last successfully queried open qty per direction.

        An empty (flat) book clears the entry so a stale cache can never make
        the fallback close a position that is already gone.
        """
        try:
            if product == "__ALL__":
                return
            rows = {}
            for position in self._open_positions(positions):
                direction = _direction_str(
                    getattr(position, "buy_sell", getattr(position, "direction", None))
                )
                rows[direction] = rows.get(direction, 0) + self._position_qty(position)
            key = self._position_cache_key(product)
            if rows:
                self._position_cache[key] = {"updated_at": time.time(), "rows": rows}
            else:
                self._position_cache.pop(key, None)
        except Exception as e:  # noqa: BLE001 - cache is best effort only
            logger.info(f"[{self.trace_id}] _update_position_cache ignored: {e}")

    def _get_cached_position(self, product):
        entry = self._position_cache.get(self._position_cache_key(product))
        if not entry:
            return None
        if time.time() - entry["updated_at"] > POSITION_CACHE_MAX_AGE_SEC:
            return None
        rows = {d: q for d, q in entry["rows"].items() if q > 0}
        return rows or None

    def _get_market_ref_price(self, product):
        """Best-effort market reference for chase-limit pricing (position market_price)."""
        try:
            if not self.current_account:
                return None
            positions = _run_with_timeout(
                lambda: self._list_positions(product),
                self._position_query_timeout_sec(),
                "market price query",
            )
            for position in positions:
                for attr in (
                    "market_price",
                    "last_price",
                    "mark_price",
                    "current_price",
                ):
                    val = getattr(position, attr, None)
                    if val not in (None, "", 0, "0"):
                        try:
                            return float(val)
                        except (TypeError, ValueError):
                            continue
        except Exception as e:
            logger.warning(
                f"[{self.trace_id}] _get_market_ref_price positions failed: {e}"
            )
        return None

    def _chase_limit_price(self, product, price, order_type: str) -> int:
        """
        Ensure limit price is aggressive enough vs market so cover/open orders fill
        in a moving market (fixes lag behind last_price).
        """
        price_i = int(price)
        market = self._get_market_ref_price(product)
        if market is None:
            return price_i
        market_i = int(market)
        if order_type == ORDER_TYPE_BUY:
            chased = max(price_i, market_i + PRICE_CHASE_BUFFER)
        else:
            chased = min(price_i, market_i - PRICE_CHASE_BUFFER)
        if chased != price_i:
            logger.info(
                f"[{self.trace_id}] _chase_limit_price > product={product} "
                f"order_type={order_type} strategy={price_i} market={market_i} "
                f"chased={chased}"
            )
        return chased

    def _next_chase_price(
        self, product, price, order_type: str, initial_price: int
    ) -> int:
        """Bump price on NeedRetryError: step + re-chase market, soft-capped from initial."""
        if order_type == ORDER_TYPE_BUY:
            stepped = int(price) + PRICE_RETRY_STEP
            soft_cap = int(initial_price) + PRICE_RETRY_LIMIT_OFFSET
            market = self._get_market_ref_price(product)
            if market is not None:
                stepped = max(stepped, int(market) + PRICE_CHASE_BUFFER)
            # Prefer filling over soft cap when market already ran past it
            if market is not None and stepped > soft_cap:
                logger.info(
                    f"[{self.trace_id}] _next_chase_price > allowing above soft_cap "
                    f"soft_cap={soft_cap} market={int(market)} price={stepped}"
                )
                return stepped
            return min(stepped, soft_cap)

        stepped = int(price) - PRICE_RETRY_STEP
        soft_floor = int(initial_price) - PRICE_RETRY_LIMIT_OFFSET
        market = self._get_market_ref_price(product)
        if market is not None:
            stepped = min(stepped, int(market) - PRICE_CHASE_BUFFER)
        if market is not None and stepped < soft_floor:
            logger.info(
                f"[{self.trace_id}] _next_chase_price > allowing below soft_floor "
                f"soft_floor={soft_floor} market={int(market)} price={stepped}"
            )
            return stepped
        return max(stepped, soft_floor)

    def _check_order_info(
        self, product, expected_action, target_order="", unavailable_max_retry=None
    ):
        target_ids = self._as_order_ids(target_order)
        logger.info(
            f"[{self.trace_id}] _check_order_info > [{product}] expected: {expected_action}, "
            f"order_id: {target_ids or target_order}"
        )
        retry = 0
        while True:
            if unavailable_max_retry is None:
                response, trades, positions = self._has_open_interest(product)
            else:
                response, trades, positions = self._has_open_interest(
                    product, unavailable_max_retry=unavailable_max_retry
                )
            if not response["success"]:
                # Subclass of NeedRetryError: CloseAnd*/Buy behave as before;
                # MayDay keeps retrying until expire_at and first checks
                # whether its close orders already filled.
                raise MayDayRetryUntilExpireError(
                    f"[{self.trace_id}] Failed to call _has_open_interest, retry!"
                )

            # expected_action, when given, must be a BSAction member (Buy/Sell) to
            # match the SDK-returned position.buy_sell/direction value below.
            is_expected = False
            open_positions = self._open_positions(positions)
            if not expected_action:
                if not open_positions:
                    is_expected = True
                elif target_ids:
                    # Query lag can leave tradable rows after the close fills.
                    # Live 2026-08-21 21:30: status=10 never filled, so this
                    # path does not succeed until every close id is 50.
                    statuses = self._lookup_order_statuses(target_ids)
                    if statuses and all(
                        statuses.get(oid) == ORDER_STATUS_FILLED for oid in target_ids
                    ):
                        logger.info(
                            f"[{self.trace_id}] _check_order_info flatten orders filled "
                            f"ids={target_ids} leftover={self._format_open_position_rows(open_positions)}"
                        )
                        is_expected = True
            else:
                for position in open_positions:
                    direction = getattr(
                        position, "buy_sell", getattr(position, "direction", None)
                    )
                    if direction == expected_action:
                        is_expected = True
                        break
            if is_expected:
                return dict(
                    api="check_order_info", success=True, result=response["result"]
                )

            if target_ids:
                for trade in trades or []:
                    order_id = str(
                        getattr(trade, "order_no", getattr(trade, "order_id", None))
                        or ""
                    )
                    status = str(
                        getattr(trade, "status", getattr(trade, "order_status", ""))
                    )
                    if order_id in target_ids and status == ORDER_STATUS_FAILED:
                        raise self._classify_order_failure(
                            status,
                            self._sdk_attr(trade, "error_message", "message") or "",
                        )

            if retry >= ORDER_CHECK_MAX_RETRY:
                if not expected_action:
                    logger.warning(
                        f"[{self.trace_id}] _check_order_info flatten still open "
                        f"product={product} ids={target_ids} "
                        f"rows={self._format_open_position_rows(open_positions)}"
                    )
                raise NeedRetryError(
                    f"[{self.trace_id}] Check order info is not as expected, "
                    f"retry with better price!"
                )
            retry += 1
            sleep_sec = min(retry * 3, ORDER_CHECK_SLEEP_CAP_SEC)
            logger.info(
                f"[{self.trace_id}] _check_order_info start retry {retry} after {sleep_sec}s"
            )
            time.sleep(sleep_sec)

    def _cancel_ongoing_trades(self, trades):
        for trade in trades:
            try:
                self.sdk.futopt.cancel_order(self.current_account, trade)
            except Exception as e:
                logger.error(f"[{self.trace_id}] _cancel_ongoing_trades > error {e}")

    # -- order construction / placement --------------------------------------

    def _create_futures_order(
        self, buy_sell, price, qty, symbol, order_type=None
    ):
        user_def = _sanitize_user_def(self.trace_id)
        self._last_user_def = user_def
        if user_def != str(self.trace_id or ""):
            logger.info(
                f"[{self.trace_id}] user_def sanitized {self.trace_id!r} -> {user_def!r}"
            )
        return FutOptOrder(
            buy_sell=BSAction.Buy if buy_sell == ORDER_TYPE_BUY else BSAction.Sell,
            symbol=symbol,
            price=str(price) if price else "0",
            lot=qty,
            market_type=FutOptMarketType.Future,
            price_type=FutOptPriceType.Market if not price else FutOptPriceType.Limit,
            time_in_force=TimeInForce.ROD,
            order_type=order_type or FutOptOrderType.Auto,
            user_def=user_def,
        )

    def _wrap_place_order_result(self, trade) -> str:
        return json.dumps(
            dict(
                order_id=getattr(trade, "order_no", getattr(trade, "order_id", None)),
                status=str(getattr(trade, "status", getattr(trade, "order_status", ""))),
            ),
            default=str,
        )

    def _retry_place_order(self, order):
        retry = 0
        session_reconnects = 0
        while True:
            try:
                trade = self.sdk.futopt.place_order(self.current_account, order)
                if not trade:
                    raise Exception("Failed to place order: empty result")
                return trade
            except Exception as e:
                logger.error(f"[{self.trace_id}] _retry_place_order > Error {e}")
                if (
                    _is_session_dead_error(e)
                    and session_reconnects < SESSION_RECONNECT_ONCE
                ):
                    session_reconnects += 1
                    logger.warning(
                        f"[{self.trace_id}] _retry_place_order session-dead error "
                        f"(reconnect {session_reconnects}/{SESSION_RECONNECT_ONCE}): {e}"
                    )
                    try:
                        self.reconnect()
                        retry = 0
                        continue
                    except Exception as re_ex:
                        logger.error(
                            f"[{self.trace_id}] reconnect failed during "
                            f"_retry_place_order: {re_ex}, {traceback.format_exc()}"
                        )
                if retry > 2:
                    raise Exception(f"[{self.trace_id}] Failed after retry _retry_place_order")
                retry += 1
                time.sleep(retry * 3)

    def _place_order(
        self,
        product,
        buy_sell,
        price=0,
        qty=1,
        order_type=None,
        skip_margin_check=False,
    ):
        try:
            symbol = self._convert_symbol(product)
            if (
                price
                and not skip_margin_check
                and not self._check_margin_sufficient(
                    symbol,
                    qty,
                    buy_sell=buy_sell,
                    price=price,
                    order_type=order_type,
                )
            ):
                raise NotEnoughMoneyError(
                    "Estimated margin insufficient for qty=%s" % qty
                )

            if self.is_dry_run:
                logger.info(
                    f"[{self.trace_id}] DRY RUN _place_order > symbol: {symbol}, buy_sell: {buy_sell}, price: {price}, qty: {qty}"
                )
                return dict(api="place_order", success=True, result="dry_run", order_id="dry_run")

            order = self._create_futures_order(
                buy_sell, price, qty, symbol, order_type=order_type
            )
            logger.info(
                f"[{self.trace_id}] _place_order > symbol={symbol} "
                f"buy_sell={buy_sell} price={price} qty={qty} "
                f"order_type={order.order_type} user_def={order.user_def!r}"
            )
            trade = self._unwrap_order_payload(self._retry_place_order(order))
            order_id = getattr(trade, "order_no", getattr(trade, "order_id", None))
            status = str(getattr(trade, "status", getattr(trade, "order_status", "")))
            logger.info(
                f"[{self.trace_id}] _place_order result > order_id={order_id!r} "
                f"status={status!r} symbol={symbol} buy_sell={buy_sell} qty={qty}"
            )
            if status == ORDER_STATUS_FAILED:
                raise self._classify_order_failure(
                    status,
                    self._sdk_attr(trade, "error_message", "message") or "",
                )
            return dict(
                api="place_order",
                success=True,
                result=self._wrap_place_order_result(trade),
                order_id=order_id,
            )
        except NotEnoughMoneyError:
            raise
        except Exception as e:
            logger.error(f"[{self.trace_id}] Error on _place_order > {e}, {traceback.format_exc()}")
            return dict(api="place_order", success=False, result=str(e))

    # -- command implementations (futures only; stock is TODO) --------------

    def ListProfitLoss(self, begin_date: str, end_date: str):
        # TODO: implement via sdk.futopt accounting APIs once field shapes are confirmed.
        return [dict(api="ListProfitLoss", success=False, result="Not implemented yet")]

    def HasOpenInterest(self, product: str):
        """
        CHECK_OPEN_INTEREST entry.

        For TXF/MXF/TMF (any contract in those series), a single
        ``_has_open_interest`` call returns positions/trades across
        **all three** series (order roots + FITX/FIMTX/FITM accounting).
        Other products keep exact/root matching. Trading paths
        (Buy/Close/MayDay) keep ``index_family=False``.
        """
        result = []
        logger.info(f"[{self.trace_id}] HasOpenInterest > product: {product}")
        family = is_index_futures_family(product)
        if family:
            logger.info(
                f"[{self.trace_id}] HasOpenInterest > index-futures family "
                f"(TXF+MXF+TMF) match for product={product}"
            )
        response, _, _ = self._has_open_interest(product, index_family=family)
        result.append(response)
        return result

    # -- MAYDAY ---------------------------------------------------------------

    @staticmethod
    def _new_mayday_state():
        # all_orders: every close order placed during this MAYDAY command
        #   {order_id, qty, direction (of the position closed), cancelled}
        # target: {"Buy": qty, "Sell": qty} of the position(s) being closed
        return {
            "attempt_orders": [],
            "all_orders": [],
            "target": None,
            "target_source": None,
            "fallback_count": 0,
        }

    @staticmethod
    def _remember_mayday_order(state, order_response, qty, direction):
        order_id = order_response.get("order_id")
        if not order_id:
            return
        record = {
            "order_id": str(order_id),
            "qty": int(qty),
            "direction": direction,
            "cancelled": False,
        }
        state["attempt_orders"].append(record)
        state["all_orders"].append(record)

    def _lookup_order_fills(self, order_ids):
        """order_id -> {status, filled, raw} from get_order_results.

        Independent of the accounting (position) endpoint, so it still works
        when the position query is down. Returns None when the query itself
        failed/timed out (unknown); ids absent from the result are omitted.
        """
        wanted = {str(i) for i in order_ids if i not in (None, "")}
        if not wanted:
            return {}
        try:
            def _query():
                self._rate_limiter.acquire()
                return self.sdk.futopt.get_order_results(self.current_account)

            raw = _run_with_timeout(
                _query, self._position_query_timeout_sec(), "order results query"
            )
            found = {}
            for o in self._unwrap_sdk_list(raw):
                oid = self._sdk_attr(o, "order_no", "order_id")
                if oid is None or str(oid) not in wanted:
                    continue
                filled = self._sdk_float(o, "filled_lot", "filled_lots", "filled_qty")
                found[str(oid)] = {
                    "status": str(self._sdk_attr(o, "status", "order_status") or ""),
                    "filled": int(filled) if filled is not None else 0,
                    "raw": o,
                }
            return found
        except Exception as e:  # noqa: BLE001 - SDK raises arbitrary errors
            logger.warning(f"[{self.trace_id}] _lookup_order_fills failed: {e}")
            return None

    @staticmethod
    def _record_filled_qty(record, info):
        if not info:
            return 0
        if info["status"] == ORDER_STATUS_FILLED:
            return record["qty"]
        return min(info["filled"], record["qty"])

    def _mayday_filled_by_direction(self, state, fills):
        filled = {}
        for record in state["all_orders"]:
            qty = self._record_filled_qty(record, fills.get(record["order_id"]))
            filled[record["direction"]] = filled.get(record["direction"], 0) + qty
        return filled

    def _mayday_confirmed_filled_result(self, product, state):
        """Success result when every MAYDAY close order is confirmed filled.

        Used before MayDay restarts after a failure (e.g. the position query
        timed out after the close filled): a filled close must be reported as
        success, and never re-placed (live Shioaji 11/23 MXFL6: filled close
        reported as failed).
        """
        if not state["all_orders"] or not state["target"]:
            return None
        fills = self._lookup_order_fills([o["order_id"] for o in state["all_orders"]])
        if not fills:
            return None
        filled = self._mayday_filled_by_direction(state, fills)
        if any(filled.get(d, 0) < q for d, q in state["target"].items()):
            return None
        return {
            "api": "check_order_info",
            "success": True,
            "result": json.dumps(
                {
                    "confirmed_by": "order_results",
                    "product": product,
                    "target": state["target"],
                    "orders": [
                        {
                            "order_id": o["order_id"],
                            "qty": o["qty"],
                            "filled": self._record_filled_qty(
                                o, fills.get(o["order_id"])
                            ),
                        }
                        for o in state["all_orders"]
                    ],
                },
                default=str,
            ),
        }

    def _resolve_fallback_target(self, product, qty, position_direction):
        """({direction: qty}, source) to close without a position query, or None.

        1. payload position_direction ("Buy" = long, "Sell" = short) + qty
        2. last-known positions cached from a successful query (< 24h old)
        Never guessed: unknown side/qty returns None.
        """
        try:
            qty = int(qty or 0)
        except (TypeError, ValueError):
            qty = 0
        direction = (
            position_direction if position_direction in VALID_POSITION_DIRECTIONS else None
        )
        if direction and qty > 0:
            return {direction: qty}, "payload"
        cached = self._get_cached_position(product)
        if not cached:
            return None
        if direction:
            cached_qty = cached.get(direction, 0)
            if cached_qty > 0:
                return {direction: cached_qty}, "cache"
            return None
        if qty > 0 and len(cached) == 1:
            (only_dir, cached_qty), = cached.items()
            return {only_dir: min(qty, cached_qty)}, "cache"
        return cached, "cache"

    def _cancel_outstanding_mayday_orders(self, state):
        """Cancel this MAYDAY's unfilled orders before placing a replacement.

        Returns the fresh fills map. Refuses (raises) to proceed when an
        outstanding order's state is unknown or cannot be cancelled, so a retry
        can never double-close.
        """
        orders = [o for o in state["all_orders"] if not o["cancelled"]]
        if not orders:
            return {}
        fills = self._lookup_order_fills([o["order_id"] for o in orders])
        if fills is None:
            raise MayDayRetryUntilExpireError(
                f"[{self.trace_id}] cannot read order results; refuse to place "
                f"another close order"
            )
        cancelled_any = False
        for record in orders:
            info = fills.get(record["order_id"])
            if info is None:
                raise MayDayRetryUntilExpireError(
                    f"[{self.trace_id}] unknown outstanding order "
                    f"{record['order_id']}; refuse to place another close order"
                )
            if self._record_filled_qty(record, info) >= record["qty"]:
                continue
            if info["status"] in (ORDER_STATUS_CANCELLED, ORDER_STATUS_FAILED):
                record["cancelled"] = True
                continue
            try:
                result = self.sdk.futopt.cancel_order(self.current_account, info["raw"])
                if getattr(result, "is_success", None) is False:
                    raise RuntimeError(f"cancel rejected: {getattr(result, 'message', None)!r}")
            except Exception as e:
                raise MayDayRetryUntilExpireError(
                    f"[{self.trace_id}] cannot cancel outstanding order "
                    f"{record['order_id']} ({e}); refuse to place another close order"
                ) from e
            record["cancelled"] = True
            cancelled_any = True
            logger.info(
                f"[{self.trace_id}] fallback cancelled outstanding order {record['order_id']}"
            )
        if cancelled_any:
            # A fill may have landed while cancelling: re-read before sizing.
            fills = self._lookup_order_fills([o["order_id"] for o in state["all_orders"]])
            if fills is None:
                raise MayDayRetryUntilExpireError(
                    f"[{self.trace_id}] cannot re-read order results after cancel; "
                    f"refuse to place another close order"
                )
        return fills

    def _mayday_futures_fallback(
        self, product, price, qty, position_direction, state, results
    ):
        """Position query unavailable: send a Close-only order anyway.

        Side/qty come from the payload (position_direction + qty) or the
        <24h position cache. Unknown side/qty fails clearly
        (MayDayRetryUntilExpireError: retried until expire_at, never guessed).
        Orders are FutOptOrderType.Close, never Auto, so a stale/mistaken
        fallback can only reduce a position, not open a new one.
        """
        if state["target"] is None:
            resolved = self._resolve_fallback_target(product, qty, position_direction)
            if resolved is not None:
                state["target"], state["target_source"] = resolved
        target = state["target"]
        if not target:
            raise MayDayRetryUntilExpireError(
                f"[{self.trace_id}] position query failed and position side/qty for "
                f"{product} is unknown (no payload position_direction+qty, no cache "
                f"< {POSITION_CACHE_MAX_AGE_SEC // 3600}h); not guessing, retry"
            )

        fills = self._cancel_outstanding_mayday_orders(state) if state["all_orders"] else {}
        rejected = sum(
            1
            for o in state["all_orders"]
            if (fills.get(o["order_id"]) or {}).get("status") == ORDER_STATUS_FAILED
        )
        if rejected >= FALLBACK_MAX_REJECTED_ORDERS:
            raise MayDayRetryUntilExpireError(
                f"[{self.trace_id}] fallback close orders for {product} rejected "
                f"{rejected} times; waiting for the position query"
            )
        filled = self._mayday_filled_by_direction(state, fills)
        remaining = {d: q - filled.get(d, 0) for d, q in target.items()}
        remaining = {d: q for d, q in remaining.items() if q > 0}
        logger.info(
            f"[{self.trace_id}] _mayday_futures fallback > product={product} "
            f"target={target} source={state['target_source']} filled={filled} "
            f"remaining={remaining}"
        )
        if not remaining:
            confirmed = self._mayday_confirmed_filled_result(product, state)
            results.append(
                confirmed
                or {
                    "api": "check_order_info",
                    "success": True,
                    "result": "fallback: nothing left to close",
                }
            )
            return results

        attempt = state["fallback_count"]
        state["fallback_count"] += 1
        state["attempt_orders"] = []
        placed = []
        for direction, left in remaining.items():
            buy_sell = ORDER_TYPE_BUY if direction == "Sell" else ORDER_TYPE_SELL
            self._last_flatten_side = buy_sell if len(remaining) == 1 else None
            place_price = 0
            if price and attempt < MAYDAY_FALLBACK_MARKET_AFTER:
                # Same chase buffer as the normal path, without any market query
                # (the broker query path is what is down).
                buffer = PRICE_CHASE_BUFFER
                place_price = (
                    int(price) + buffer if buy_sell == ORDER_TYPE_BUY else int(price) - buffer
                )
            while left > 0:
                batch_qty = min(left, ORDER_BATCH_QTY)
                order_response = self._place_order(
                    product=product,
                    buy_sell=buy_sell,
                    qty=batch_qty,
                    price=place_price,
                    order_type=FutOptOrderType.Close,
                    # Margin pre-check uses the same (down) accounting API and a
                    # close does not need extra margin.
                    skip_margin_check=True,
                )
                results.append(order_response)
                self._remember_mayday_order(state, order_response, batch_qty, direction)
                if not order_response["success"]:
                    raise MayDayRetryUntilExpireError(
                        f"[{self.trace_id}] fallback close order for {product} failed: "
                        f"{order_response.get('result')}; retry"
                    )
                if order_response.get("order_id") == "dry_run":
                    return results
                placed.append(state["attempt_orders"][-1])
                left -= batch_qty
        results.append(self._wait_fallback_fill(product, state, placed))
        return results

    def _wait_fallback_fill(self, product, state, orders):
        retry = 0
        ids = [o["order_id"] for o in orders]
        while True:
            fills = self._lookup_order_fills(ids)
            if fills:
                if all(
                    self._record_filled_qty(o, fills.get(o["order_id"])) >= o["qty"]
                    for o in orders
                ):
                    return {
                        "api": "check_order_info",
                        "success": True,
                        "result": json.dumps(
                            {
                                "confirmed_by": "order_results",
                                "fallback": True,
                                "product": product,
                                "orders": [
                                    {"order_id": o["order_id"], "qty": o["qty"]}
                                    for o in orders
                                ],
                            }
                        ),
                    }
                for o in orders:
                    info = fills.get(o["order_id"]) or {}
                    if (
                        info.get("status") == ORDER_STATUS_FAILED
                        and self._record_filled_qty(o, info) < o["qty"]
                    ):
                        raise MayDayRetryUntilExpireError(
                            f"[{self.trace_id}] fallback close order {o['order_id']} "
                            f"rejected; retry"
                        )
            if retry >= ORDER_CHECK_MAX_RETRY:
                raise MayDayRetryUntilExpireError(
                    f"[{self.trace_id}] fallback close order(s) for {product} not "
                    f"confirmed filled yet; retry"
                )
            retry += 1
            sleep_sec = min(retry * 3, ORDER_CHECK_SLEEP_CAP_SEC)
            logger.info(
                f"[{self.trace_id}] _wait_fallback_fill start retry {retry} after {sleep_sec}s"
            )
            time.sleep(sleep_sec)

    def _mayday_futures(
        self,
        product,
        price=None,
        *,
        qty=0,
        position_direction=None,
        state=None,
    ):
        if state is None:
            state = self._new_mayday_state()
        state["attempt_orders"] = []
        results = []
        response, trades, positions = self._has_open_interest(
            product, unavailable_max_retry=POSITION_QUERY_UNAVAILABLE_MAX_RETRY
        )
        results.append(response)
        if not response["success"]:
            return self._mayday_futures_fallback(
                product, price, qty, position_direction, state, results
            )

        if trades:
            self._cancel_ongoing_trades(trades)
            cancelled_ids = {
                str(self._sdk_attr(t, "order_no", "order_id") or "") for t in trades
            }
            for record in state["all_orders"]:
                if record["order_id"] in cancelled_ids:
                    record["cancelled"] = True
            response, trades, positions = self._has_open_interest(
                product, unavailable_max_retry=POSITION_QUERY_UNAVAILABLE_MAX_RETRY
            )
            results.append(response)
            if not response["success"]:
                return self._mayday_futures_fallback(
                    product, price, qty, position_direction, state, results
                )

        # Use _position_matches_product (not raw symbol equality): HybridPosition
        # uses accounting codes (FITM/FITX/FIMTX) while commands carry order roots
        # (TMFH6/TXFH6/...). Strict equality silently skips all closes (live incident
        # 2026-07-31 MAYDAY TMFH6 with FITM positions, success=true, no place_order).
        open_positions = [
            p
            for p in self._open_positions(positions)
            if self._position_matches_product(p, product)
        ]
        if not open_positions:
            logger.info(
                f"[{self.trace_id}] _mayday_futures > already flat, skip place"
            )
            self._last_flatten_side = None
            return results

        if state["target"] is None:
            target = {}
            for position in open_positions:
                direction = _direction_str(
                    getattr(position, "buy_sell", getattr(position, "direction", None))
                )
                target[direction] = target.get(direction, 0) + self._position_qty(position)
            state["target"], state["target_source"] = target, "positions"

        flatten_side = self._flatten_side_for_positions(open_positions)
        self._last_flatten_side = flatten_side
        logger.info(
            f"[{self.trace_id}] _mayday_futures > product={product} "
            f"strategy_price={price} flatten_side={flatten_side} "
            f"rows={self._format_open_position_rows(open_positions)}"
        )

        orders = []
        for position in open_positions:
            raw_direction = getattr(position, "buy_sell", getattr(position, "direction", None))
            direction = _direction_str(raw_direction)
            qty = self._position_qty(position)
            buy_sell = ORDER_TYPE_BUY if raw_direction == BSAction.Sell else ORDER_TYPE_SELL
            place_price = 0
            if price:
                place_price = self._chase_limit_price(product, int(price), buy_sell)
            for batch_qty in _iter_batches(qty):
                order_response = self._place_order(
                    product=product,
                    buy_sell=buy_sell,
                    qty=batch_qty,
                    price=place_price,
                    # Close-only: Auto would open new shorts/longs after flatten
                    # (live 2026-08-21 MAYDAY MXFI6: a0AaL/M closed 3 longs, then
                    # Auto retries a0AaZ/a0Aaa/a0Aao opened 4 shorts).
                    order_type=FutOptOrderType.Close,
                )
                results.append(order_response)
                orders.append(order_response)
                self._remember_mayday_order(state, order_response, batch_qty, direction)
                if not order_response["success"]:
                    return results

        if orders:
            # One empty-book (or all-closes-filled) check after all closes.
            # Per-order checks fail while later batches (e.g. 2+1) are still open
            # and trigger extra MAYDAY retries.
            close_ids = [o.get("order_id") for o in orders if o.get("order_id")]
            results.append(
                self._check_order_info(
                    product,
                    None,
                    close_ids,
                    unavailable_max_retry=POSITION_QUERY_UNAVAILABLE_MAX_RETRY,
                )
            )
        return results

    def MayDay(
        self,
        product,
        price=None,
        qty=0,
        position_direction=None,
        expire_at=None,
    ):
        retry = 0
        unavailable_count = 0
        initial_price = int(price) if price else 0
        price = initial_price if initial_price else None
        state = self._new_mayday_state()
        while True:
            if product.isnumeric():
                return [dict(api="MayDay", success=False, result="Stock MayDay is not implemented yet (TODO)")]
            try:
                return self._mayday_futures(
                    product,
                    price,
                    qty=qty,
                    position_direction=position_direction,
                    state=state,
                )
            except NotEnoughMoneyError as e:
                # MayDay closes existing lots; do not qty-reduce a flatten.
                logger.error(f"[{self.trace_id}] MayDay quota/margin failure {e}")
                return [dict(api="MayDay", success=False, result=str(e))]
            except NeedRetryError as e:
                # Never restart once our close order(s) are confirmed filled.
                confirmed = self._mayday_confirmed_filled_result(product, state)
                if confirmed is not None:
                    logger.info(
                        f"[{self.trace_id}] MayDay > close order(s) already filled; "
                        f"not restarting: {e}"
                    )
                    return [confirmed]
                unavailable = isinstance(e, MayDayRetryUntilExpireError)
                sleep_sec = min(
                    MAYDAY_UNAVAILABLE_RETRY_SLEEP_SEC * (unavailable_count + 1),
                    MAYDAY_UNAVAILABLE_RETRY_SLEEP_CAP_SEC,
                )
                before_expiry = expire_at is not None and (
                    time.time() + sleep_sec < float(expire_at)
                )
                if unavailable and expire_at is not None and not before_expiry:
                    # Never hold the order gate past the command's expire_at.
                    logger.error(f"[{self.trace_id}] MayDay expired while retrying: {e}")
                    return [{"api": "MayDay", "success": False, "result": str(e)}]
                can_extend = (
                    unavailable
                    and before_expiry
                    and retry < MAYDAY_UNAVAILABLE_MAX_RETRY
                )
                if retry >= MAYDAY_MAX_OUTER_RETRY and not can_extend:
                    logger.error(f"[{self.trace_id}] Error after retry MayDay {e}")
                    return [dict(api="MayDay", success=False, result=str(e))]
                retry += 1
                if unavailable:
                    unavailable_count += 1
                    time.sleep(sleep_sec)
                # Live 2026-08-21 21:30: NeedRetryError re-placed the same 45206
                # limit four times; CloseAnd* already chase here.
                if price:
                    side = getattr(self, "_last_flatten_side", None)
                    if side:
                        price = self._next_chase_price(
                            product, price, side, initial_price
                        )
                    else:
                        # Mixed or unknown book: market on retry so ROD cannot sit.
                        logger.info(
                            f"[{self.trace_id}] MayDay retry {retry} using market "
                            f"(no single flatten side)"
                        )
                        price = None
                logger.info(
                    f"[{self.trace_id}] MayDay start retry {retry} with new price {price}"
                )

    def _position_matches_product(
        self, position, product, converted=None, *, index_family=False
    ) -> bool:
        """Match HybridPosition/Position to strategy product (TXF/MXF/TMF/...).

        Accounting uses FITX/FIMTX/FITM + expiry; order book may use TXFD4.

        When ``index_family=True`` and product is in the TXF/MXF/TMF family,
        match any position in all three series (CHECK_OPEN_INTEREST only).
        Trading paths keep the default exact/root match.
        """
        if product == "__ALL__":
            return True
        pos_sym = getattr(position, "symbol", getattr(position, "stock_no", None))
        if pos_sym is None:
            return True
        pos_u = str(pos_sym).upper()
        product_u = str(product).upper()
        if index_family and is_index_futures_family(product_u):
            if is_index_futures_code(pos_u):
                return True
            order_sym = self._position_order_symbol(position)
            if order_sym and is_index_futures_code(str(order_sym)):
                return True
            return False
        root = self._product_root(product_u)
        acct = self._accounting_symbol_for_product(product_u)
        if pos_u == product_u or pos_u == acct or pos_u.startswith(root):
            return True
        if product_u.startswith(pos_u):
            return True
        # Optional: converted order symbol from caller
        if converted and pos_u == str(converted).upper():
            return True
        order_sym = self._position_order_symbol(position)
        if order_sym:
            ou = str(order_sym).upper()
            if ou == product_u or ou.startswith(root):
                return True
        return False

    def _count_exist_buy_qty(self, product, positions) -> int:
        """Sum existing long qty for product (positions only, not working orders)."""
        total = 0
        for position in positions or []:
            if not self._position_matches_product(position, product):
                continue
            direction = getattr(
                position, "buy_sell", getattr(position, "direction", None)
            )
            if direction != BSAction.Buy:
                continue
            total += self._position_qty(position)
        return total

    def _max_qty_noop_result(self, exist_buy_qty, max_qty):
        return dict(
            api="Buy",
            success=True,
            result=f"No-op: exist_buy_qty={exist_buy_qty} >= max_qty={max_qty}",
        )

    def _buy_futures(self, product, price, qty=1, max_qty=0):
        """Open (or flip to) long. When max_qty > 0, final long is capped.

        e.g. exist_buy=3, qty=3, max_qty=5 => place 2 (final long 5).
        Omit max_qty / 0 keeps previous uncapped BUY behavior
        (etensword-agent a5009bd / d45a159).

        Important (d45a159): if already at/over max_qty, return no-op *before*
        canceling working orders or closing shorts — leave the book untouched.
        """
        logger.info(
            f"[{self.trace_id}] _buy_futures > product: {product}, price: {price}, "
            f"qty: {qty}, max_qty: {max_qty}"
        )
        result = []
        response, trades, positions = self._has_open_interest(product)
        result.append(response)
        if not response["success"]:
            return result

        # Count existing long first. If already at/over max_qty, do nothing
        # (no cancel of working orders, no close short, no open).
        exist_buy_qty = self._count_exist_buy_qty(product, positions)
        if max_qty and max_qty > 0 and exist_buy_qty >= max_qty:
            logger.info(
                f"[{self.trace_id}] _buy_futures > no-op: "
                f"exist_buy_qty={exist_buy_qty} >= max_qty={max_qty} "
                f"(leave existing orders/positions untouched)"
            )
            result.append(self._max_qty_noop_result(exist_buy_qty, max_qty))
            return result

        # Only cancel working orders when we still need to act under max_qty.
        if trades:
            self._cancel_ongoing_trades(trades)
            response, trades, positions = self._has_open_interest(product)
            result.append(response)
            # Re-count after cancel/refresh in case positions changed.
            exist_buy_qty = self._count_exist_buy_qty(product, positions)
            if max_qty and max_qty > 0 and exist_buy_qty >= max_qty:
                logger.info(
                    f"[{self.trace_id}] _buy_futures > no-op after refresh: "
                    f"exist_buy_qty={exist_buy_qty} >= max_qty={max_qty}"
                )
                result.append(self._max_qty_noop_result(exist_buy_qty, max_qty))
                return result

        # Close existing shorts first.
        close_orders = []
        for position in positions or []:
            if not self._position_matches_product(position, product):
                continue
            direction = getattr(
                position, "buy_sell", getattr(position, "direction", None)
            )
            if direction != BSAction.Sell:
                continue
            position_qty = self._position_qty(position)
            for batch_qty in _iter_batches(position_qty):
                order_response = self._place_order(
                    product=product,
                    buy_sell=ORDER_TYPE_BUY,
                    price=price,
                    qty=batch_qty,
                )
                result.append(order_response)
                close_orders.append(order_response)
                if not order_response["success"]:
                    return result

        for order_response in close_orders:
            self._check_order_info(product, None, order_response.get("order_id"))

        # Cap open qty so final long does not exceed max_qty when set.
        # Early no-op above already handled room <= 0.
        target_qty = int(qty)
        if max_qty and max_qty > 0:
            room = int(max_qty) - exist_buy_qty
            target_qty = min(target_qty, max(room, 0))
            logger.info(
                f"[{self.trace_id}] _buy_futures > max_qty cap: "
                f"exist_buy_qty={exist_buy_qty}, qty={qty}, max_qty={max_qty}, "
                f"place_qty={target_qty}"
            )

        buy_orders = []
        for batch_qty in _iter_batches(target_qty):
            order_response = self._place_order(
                product=product, buy_sell=ORDER_TYPE_BUY, price=price, qty=batch_qty
            )
            result.append(order_response)
            buy_orders.append(order_response)
            if not order_response["success"]:
                return result

        for order_response in buy_orders:
            result.append(
                self._check_order_info(
                    product, BSAction.Buy, order_response.get("order_id")
                )
            )
        return result

    def Buy(self, product, price, qty=1, max_qty=0):
        retry = 0
        while True:
            logger.info(
                f"[{self.trace_id}] Buy > product: {product}, price: {price}, "
                f"qty: {qty}, max_qty: {max_qty}"
            )
            if product.isnumeric():
                return [
                    dict(
                        api="Buy",
                        success=False,
                        result="Stock Buy is not implemented yet (TODO)",
                    )
                ]
            if qty < 1:
                return [dict(api="Buy", success=False, result=f"Invalid qty: {qty}")]
            try:
                return self._buy_futures(product, price, qty, max_qty=max_qty)
            except NotEnoughMoneyError:
                qty -= 1
                retry += 1
                logger.info(
                    f"[{self.trace_id}] Buy start retry {retry} with new qty:{qty}"
                )
                if qty < 1:
                    return [
                        dict(
                            api="Buy",
                            success=False,
                            result="NotEnoughMoneyError after retry",
                        )
                    ]
            except NeedRetryError:
                return [
                    dict(api="Buy", success=False, result="Order is not completed yet")
                ]

    def _close_and_buy_futures(self, product, price, qty=1):
        response, trades, positions = self._has_open_interest(product)
        result = [response]
        if not response["success"]:
            return result

        if trades:
            self._cancel_ongoing_trades(trades)
            response, trades, positions = self._has_open_interest(product)
            result.append(response)

        # Chase market so limit covers are not left behind last_price
        place_price = self._chase_limit_price(product, price, ORDER_TYPE_BUY)

        exist_buy_qty = 0
        orders = []
        for position in positions:
            if not self._position_matches_product(position, product):
                continue
            direction = getattr(position, "buy_sell", getattr(position, "direction", None))
            position_qty = self._position_qty(position)
            if direction == BSAction.Sell:
                for batch_qty in _iter_batches(position_qty):
                    order_response = self._place_order(
                        product=product,
                        buy_sell=ORDER_TYPE_BUY,
                        price=place_price,
                        qty=batch_qty,
                    )
                    result.append(order_response)
                    orders.append(order_response)
                    if not order_response["success"]:
                        return result
            elif direction == BSAction.Buy:
                exist_buy_qty += position_qty

        if exist_buy_qty == 0 and orders:
            for order_response in orders:
                self._check_order_info(product, None, order_response.get("order_id"))
        else:
            logger.info(
                f"[{self.trace_id}] _close_and_buy_futures > existing buy order > {exist_buy_qty}"
            )

        # then buy (re-chase in case market moved during close wait)
        place_price = self._chase_limit_price(product, price, ORDER_TYPE_BUY)
        buy_orders = []
        if qty > exist_buy_qty:
            for batch_qty in _iter_batches(qty - exist_buy_qty):
                order_response = self._place_order(
                    product=product,
                    buy_sell=ORDER_TYPE_BUY,
                    price=place_price,
                    qty=batch_qty,
                )
                result.append(order_response)
                buy_orders.append(order_response)
                if not order_response["success"]:
                    return result

        if qty > 0 and buy_orders:
            for order_response in buy_orders:
                result.append(
                    self._check_order_info(
                        product, BSAction.Buy, order_response.get("order_id")
                    )
                )
        return result

    def CloseAndBuy(self, product, price, qty=1):
        retry = 0
        initial_price = int(price)
        price = initial_price
        while True:
            if product.isnumeric():
                return [
                    dict(
                        api="CloseAndBuy",
                        success=False,
                        result="Stock CloseAndBuy is not implemented yet (TODO)",
                    )
                ]
            try:
                return self._close_and_buy_futures(product, price, qty)
            except NotEnoughMoneyError as e:
                if qty == 1:
                    return [dict(api="CloseAndBuy", success=False, result=str(e))]
                qty -= 1
                logger.info(
                    f"[{self.trace_id}] CloseAndBuy start retry with new qty:{qty}"
                )
            except NeedRetryError as e:
                if retry >= CLOSE_OPEN_MAX_OUTER_RETRY:
                    return [dict(api="CloseAndBuy", success=False, result=str(e))]
                retry += 1
                price = self._next_chase_price(
                    product, price, ORDER_TYPE_BUY, initial_price
                )
                logger.info(
                    f"[{self.trace_id}] CloseAndBuy start retry {retry} with new price {price}"
                )

    def _close_and_sell_futures(self, product, price, qty=1):
        response, trades, positions = self._has_open_interest(product)
        result = [response]
        if not response["success"]:
            return result

        if trades:
            self._cancel_ongoing_trades(trades)
            response, trades, positions = self._has_open_interest(product)
            result.append(response)

        place_price = self._chase_limit_price(product, price, ORDER_TYPE_SELL)

        exist_sell_qty = 0
        orders = []
        for position in positions:
            if not self._position_matches_product(position, product):
                continue
            direction = getattr(position, "buy_sell", getattr(position, "direction", None))
            position_qty = self._position_qty(position)
            if direction == BSAction.Buy:
                for batch_qty in _iter_batches(position_qty):
                    order_response = self._place_order(
                        product=product,
                        buy_sell=ORDER_TYPE_SELL,
                        price=place_price,
                        qty=batch_qty,
                    )
                    result.append(order_response)
                    orders.append(order_response)
                    if not order_response["success"]:
                        return result
            elif direction == BSAction.Sell:
                exist_sell_qty += position_qty

        if exist_sell_qty == 0 and orders:
            for order_response in orders:
                self._check_order_info(product, None, order_response.get("order_id"))
        else:
            logger.info(
                f"[{self.trace_id}] _close_and_sell_futures > existing sell order > {exist_sell_qty}"
            )

        # then sell (re-chase in case market moved during close wait)
        place_price = self._chase_limit_price(product, price, ORDER_TYPE_SELL)
        sell_orders = []
        if qty > exist_sell_qty:
            for batch_qty in _iter_batches(qty - exist_sell_qty):
                order_response = self._place_order(
                    product=product,
                    buy_sell=ORDER_TYPE_SELL,
                    price=place_price,
                    qty=batch_qty,
                )
                result.append(order_response)
                sell_orders.append(order_response)
                if not order_response["success"]:
                    return result

        if qty > 0 and sell_orders:
            for order_response in sell_orders:
                result.append(
                    self._check_order_info(
                        product, BSAction.Sell, order_response.get("order_id")
                    )
                )
        return result

    def CloseAndSell(self, product, price, qty=1):
        retry = 0
        initial_price = int(price)
        price = initial_price
        while True:
            if product.isnumeric():
                return [
                    dict(
                        api="CloseAndSell",
                        success=False,
                        result="Stock CloseAndSell is not implemented yet (TODO)",
                    )
                ]
            try:
                return self._close_and_sell_futures(product, price, qty)
            except NotEnoughMoneyError as e:
                if qty == 1:
                    return [dict(api="CloseAndSell", success=False, result=str(e))]
                qty -= 1
                logger.info(
                    f"[{self.trace_id}] CloseAndSell start retry with new qty:{qty}"
                )
            except NeedRetryError as e:
                if retry >= CLOSE_OPEN_MAX_OUTER_RETRY:
                    return [dict(api="CloseAndSell", success=False, result=str(e))]
                retry += 1
                price = self._next_chase_price(
                    product, price, ORDER_TYPE_SELL, initial_price
                )
                logger.info(
                    f"[{self.trace_id}] CloseAndSell start retry {retry} with new price {price}"
                )

    def Sell(self, product, price, qty=1):
        return [dict(api="Sell", success=False, result="Sell is not implemented (matches reference repo scope)")]
