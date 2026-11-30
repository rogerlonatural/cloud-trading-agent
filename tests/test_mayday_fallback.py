"""MAYDAY resilience when the Fubon position query is unavailable.

Mirrors etensword-agent PR #8 / #10 tests (test_mayday_fallback.py,
test_mayday_timeout_retry.py) adapted to the Fubon SDK. The SDK is mocked
(tests/conftest.py installs a fake fubon_neo).
"""

import json
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import fubon_agent.api.fubon_api as fubon_api_module
from fubon_agent.agent_commands import AgentCommand
from fubon_agent.api.base import (
    MayDayRetryUntilExpireError,
    NeedRetryError,
    NotEnoughMoneyError,
)
from fubon_agent.api.fubon_api import (
    MAYDAY_MAX_OUTER_RETRY,
    ORDER_TYPE_SELL,
    POSITION_CACHE_MAX_AGE_SEC,
    BSAction,
    FutOptOrderType,
    OrderAgent,
    PositionQueryTimeoutError,
    _is_broker_unavailable_error,
    _run_with_timeout,
)
from tests.test_order_agent_fubon_api_futures import make_agent

OK_RESP = {"api": "list_positions", "success": True, "result": "[]"}


def order_row(order_no, status="10", filled=0, lot=1):
    return SimpleNamespace(
        order_no=order_no, status=status, filled_lot=filled, lot=lot, symbol="TXFL6"
    )


def set_order_results(agent, rows):
    agent.sdk.futopt.get_order_results.return_value = MagicMock(
        is_success=True, data=rows
    )


def make_down_agent():
    """Agent whose position query always fails (503) and whose sleeps are free."""
    agent = make_agent()
    agent.account_id = "0000001"
    agent.is_dry_run = False
    agent._has_open_interest = MagicMock(
        return_value=({"api": "list_positions", "success": False, "result": "503"}, None, None)
    )
    return agent


class TestFallbackClose(unittest.TestCase):
    def test_payload_long_closes_with_close_only_sell(self):
        agent = make_down_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        set_order_results(agent, [order_row("X1", "50", filled=2, lot=2)])

        with patch.object(fubon_api_module.time, "sleep"):
            results = agent._mayday_futures(
                "TXFL6", 36500, qty=2, position_direction="Buy"
            )

        agent.sdk.futopt.place_order.assert_called_once()
        order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order.buy_sell, BSAction.Sell)
        self.assertEqual(order.lot, 2)
        self.assertEqual(order.order_type, FutOptOrderType.Close)
        self.assertNotEqual(order.order_type, FutOptOrderType.Auto)
        self.assertEqual(order.price, str(36500 - fubon_api_module.PRICE_CHASE_BUFFER))
        # accounting-based margin pre-check is skipped (same API that is down)
        agent.sdk.futopt.query_estimate_margin.assert_not_called()
        self.assertTrue(results[-1]["success"])
        self.assertEqual(results[-1]["api"], "check_order_info")

    def test_payload_short_closes_with_close_only_buy(self):
        agent = make_down_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        set_order_results(agent, [order_row("X1", "50", filled=1, lot=1)])

        with patch.object(fubon_api_module.time, "sleep"):
            results = agent._mayday_futures(
                "TXFL6", 36500, qty=1, position_direction="Sell"
            )

        order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order.buy_sell, BSAction.Buy)
        self.assertEqual(order.order_type, FutOptOrderType.Close)
        self.assertEqual(order.price, str(36500 + fubon_api_module.PRICE_CHASE_BUFFER))
        self.assertTrue(results[-1]["success"])

    def test_no_price_falls_back_to_market_close(self):
        agent = make_down_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        set_order_results(agent, [order_row("X1", "50", filled=1)])

        with patch.object(fubon_api_module.time, "sleep"):
            agent._mayday_futures("TXFL6", None, qty=1, position_direction="Buy")

        order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order.price, "0")
        self.assertEqual(order.price_type, fubon_api_module.FutOptPriceType.Market)

    def test_large_fallback_qty_is_batched(self):
        agent = make_down_agent()
        agent.sdk.futopt.place_order.side_effect = [
            MagicMock(order_no="X1", status="10"),
            MagicMock(order_no="X2", status="10"),
        ]
        set_order_results(
            agent,
            [order_row("X1", "50", filled=20, lot=20), order_row("X2", "50", filled=5, lot=5)],
        )

        with patch.object(fubon_api_module.time, "sleep"):
            results = agent._mayday_futures("TXFL6", None, qty=25, position_direction="Buy")

        lots = [c.args[1].lot for c in agent.sdk.futopt.place_order.call_args_list]
        self.assertEqual(lots, [20, 5])
        self.assertTrue(results[-1]["success"])

    def test_unknown_side_and_qty_fails_clearly_without_placing(self):
        agent = make_down_agent()
        with self.assertRaises(MayDayRetryUntilExpireError) as ctx:
            agent._mayday_futures("TXFL6", 36500)
        self.assertIn("unknown", str(ctx.exception))
        agent.sdk.futopt.place_order.assert_not_called()

    def test_direction_without_qty_and_no_cache_does_not_guess(self):
        agent = make_down_agent()
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._mayday_futures("TXFL6", 36500, position_direction="Buy")
        agent.sdk.futopt.place_order.assert_not_called()

    def test_invalid_direction_is_ignored(self):
        agent = make_down_agent()
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._mayday_futures("TXFL6", 36500, qty=1, position_direction="long")
        agent.sdk.futopt.place_order.assert_not_called()

    def test_dry_run_fallback_places_no_real_order(self):
        agent = make_down_agent()
        agent.is_dry_run = True
        results = agent._mayday_futures("TXFL6", 36500, qty=1, position_direction="Buy")
        agent.sdk.futopt.place_order.assert_not_called()
        self.assertEqual(results[-1]["order_id"], "dry_run")

    def test_rejected_placement_is_not_retried_as_money_error_loop(self):
        """status 90 at placement keeps the existing NotEnoughMoney semantics."""
        agent = make_down_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="90")
        with self.assertRaises(NotEnoughMoneyError):
            agent._mayday_futures("TXFL6", 36500, qty=1, position_direction="Buy")


class TestPositionCache(unittest.TestCase):
    def _agent_with_positions(self, positions):
        agent = make_agent()
        agent.account_id = "0000001"
        agent._list_positions = MagicMock(return_value=positions)
        agent._list_working_orders = MagicMock(return_value=[])
        return agent

    def test_successful_query_populates_cache_and_fallback_uses_it(self):
        pos = MagicMock(symbol="FITX", buy_sell=BSAction.Sell, lot=3)
        agent = self._agent_with_positions([pos])
        resp, _, _ = agent._has_open_interest("TXFL6")
        self.assertTrue(resp["success"])
        self.assertEqual(agent._get_cached_position("TXFL6"), {"Sell": 3})

        agent._has_open_interest = MagicMock(
            return_value=({"api": "list_positions", "success": False, "result": "x"}, None, None)
        )
        agent.is_dry_run = False
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        set_order_results(agent, [order_row("X1", "50", filled=3, lot=3)])
        with patch.object(fubon_api_module.time, "sleep"):
            results = agent._mayday_futures("TXFL6", 36500)

        order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order.buy_sell, BSAction.Buy)  # short -> buy to close
        self.assertEqual(order.lot, 3)
        self.assertEqual(order.order_type, FutOptOrderType.Close)
        self.assertTrue(results[-1]["success"])

    def test_payload_qty_caps_single_direction_cache(self):
        agent = make_down_agent()
        agent._position_cache[("0000001", "TXFL6")] = {
            "updated_at": time.time(),
            "rows": {"Buy": 5},
        }
        target, source = agent._resolve_fallback_target("TXFL6", 2, None)
        self.assertEqual((target, source), ({"Buy": 2}, "cache"))

    def test_stale_cache_is_ignored(self):
        agent = make_down_agent()
        agent._position_cache[("0000001", "TXFL6")] = {
            "updated_at": time.time() - POSITION_CACHE_MAX_AGE_SEC - 1,
            "rows": {"Buy": 2},
        }
        self.assertIsNone(agent._get_cached_position("TXFL6"))
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._mayday_futures("TXFL6", 36500)
        agent.sdk.futopt.place_order.assert_not_called()

    def test_flat_book_clears_cache(self):
        pos = MagicMock(symbol="FITX", buy_sell=BSAction.Buy, lot=1)
        agent = self._agent_with_positions([pos])
        agent._has_open_interest("TXFL6")
        self.assertIsNotNone(agent._get_cached_position("TXFL6"))
        agent._list_positions = MagicMock(return_value=[])
        agent._has_open_interest("TXFL6")
        self.assertIsNone(agent._get_cached_position("TXFL6"))

    def test_cache_is_per_account(self):
        pos = MagicMock(symbol="FITX", buy_sell=BSAction.Buy, lot=1)
        agent = self._agent_with_positions([pos])
        agent._has_open_interest("TXFL6")
        agent.account_id = "0000002"
        self.assertIsNone(agent._get_cached_position("TXFL6"))

    def test_index_family_query_does_not_touch_cache(self):
        pos = MagicMock(symbol="FITX", buy_sell=BSAction.Buy, lot=1)
        agent = self._agent_with_positions([pos])
        agent._has_open_interest("TXF", index_family=True)
        self.assertIsNone(agent._get_cached_position("TXF"))


def _fake_base_init(cfg):
    def _init(self, config=None):
        self.config = cfg

    return _init


class TestQueryTimeout(unittest.TestCase):
    def test_run_with_timeout_returns_value_and_reraises(self):
        self.assertEqual(_run_with_timeout(lambda: 7, 1), 7)
        with self.assertRaises(ValueError):
            _run_with_timeout(lambda: (_ for _ in ()).throw(ValueError("x")), 1)

    def test_hung_call_times_out_fast(self):
        gate = threading.Event()
        started = time.monotonic()
        try:
            with self.assertRaises(PositionQueryTimeoutError):
                _run_with_timeout(lambda: gate.wait(5), 0.05, "position query")
        finally:
            gate.set()
        self.assertLess(time.monotonic() - started, 2)

    def test_hung_position_query_fails_into_fallback(self):
        agent = make_agent()
        agent.account_id = "0000001"
        agent.is_dry_run = False
        agent.position_query_timeout_ms = 30
        gate = threading.Event()
        agent._list_positions = MagicMock(side_effect=lambda *a, **k: gate.wait(5))
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        set_order_results(agent, [order_row("X1", "50", filled=1)])
        started = time.monotonic()
        try:
            with patch.object(fubon_api_module.time, "sleep"):
                results = agent._mayday_futures(
                    "TXFL6", 36500, qty=1, position_direction="Buy"
                )
        finally:
            gate.set()
        self.assertLess(time.monotonic() - started, 3)
        self.assertFalse(results[0]["success"])  # position query failed
        self.assertIn("timed out", results[0]["result"])
        agent.sdk.futopt.place_order.assert_called_once()
        self.assertTrue(results[-1]["success"])

    def test_timeout_config_default_override_and_invalid(self):
        self.assertEqual(make_agent().position_query_timeout_ms, 8000)
        for raw, expected in ((3000, 3000), ("2500", 2500), (0, 8000), ("abc", 8000), (-5, 8000)):
            cfg = {
                "order_agent": {"agent_id": "test-agent"},
                "fubon_api": {
                    "person_id": "A1",
                    "cert_path": "/tmp/x.pfx",
                    "cert_password": "x",
                    "api_key": "k",
                    "is_dry_run": True,
                    "position_query_timeout_ms": raw,
                },
                "agent_account_mapping": {"test-agent": "0000001"},
            }
            with patch("fubon_agent.api.fubon_api.OrderAgentBase.__init__", _fake_base_init(cfg)):
                self.assertEqual(
                    OrderAgent().position_query_timeout_ms, expected, msg=repr(raw)
                )

    def test_unavailable_errors_are_classified(self):
        for msg in ("503 Service Unavailable", "SystemMaintenance", "系統維護中", "read timed out"):
            self.assertTrue(_is_broker_unavailable_error(RuntimeError(msg)), msg)
        self.assertTrue(_is_broker_unavailable_error(PositionQueryTimeoutError("t")))
        self.assertFalse(_is_broker_unavailable_error(RuntimeError("invalid account")))

    def test_mayday_query_gives_up_after_one_retry_on_unavailable(self):
        agent = make_agent()
        agent.account_id = "0000001"
        agent._list_positions = MagicMock(side_effect=RuntimeError("503 SystemMaintenance"))
        with patch.object(fubon_api_module.time, "sleep") as sleep:
            resp, _, _ = agent._has_open_interest("TXFL6", unavailable_max_retry=1)
        self.assertFalse(resp["success"])
        self.assertEqual(agent._list_positions.call_count, 2)
        sleep.assert_called_once_with(3)

    def test_default_query_keeps_full_retries(self):
        agent = make_agent()
        agent.account_id = "0000001"
        agent._list_positions = MagicMock(side_effect=RuntimeError("503 SystemMaintenance"))
        with patch.object(fubon_api_module.time, "sleep"):
            resp, _, _ = agent._has_open_interest("TXFL6")
        self.assertFalse(resp["success"])
        self.assertEqual(agent._list_positions.call_count, 5)

    def test_non_unavailable_error_keeps_full_retries_even_for_mayday(self):
        agent = make_agent()
        agent.account_id = "0000001"
        agent._list_positions = MagicMock(side_effect=RuntimeError("weird failure"))
        with patch.object(fubon_api_module.time, "sleep"):
            resp, _, _ = agent._has_open_interest("TXFL6", unavailable_max_retry=1)
        self.assertFalse(resp["success"])
        self.assertEqual(agent._list_positions.call_count, 5)

    def test_market_price_lookup_is_bounded(self):
        agent = make_agent()
        agent.position_query_timeout_ms = 30
        gate = threading.Event()
        agent._list_positions = MagicMock(side_effect=lambda *a, **k: gate.wait(5))
        started = time.monotonic()
        try:
            self.assertIsNone(agent._get_market_ref_price("TXFL6"))
        finally:
            gate.set()
        self.assertLess(time.monotonic() - started, 3)


class TestMayDayRetryUntilExpire(unittest.TestCase):
    def _agent(self, side_effects):
        agent = make_agent()
        agent._get_market_ref_price = MagicMock(return_value=None)
        calls = []

        def fake(product, price=None, **kwargs):
            calls.append(dict(price=price, **kwargs))
            effect = side_effects[min(len(calls) - 1, len(side_effects) - 1)]
            if isinstance(effect, Exception):
                raise effect
            return effect

        agent._mayday_futures = MagicMock(side_effect=fake)
        return agent, calls

    def test_retries_past_legacy_cap_with_capped_backoff_until_success(self):
        err = MayDayRetryUntilExpireError("query down")
        ok = [{"api": "check_order_info", "success": True, "result": "{}"}]
        agent, calls = self._agent([err] * 8 + [ok])
        with patch.object(fubon_api_module.time, "sleep") as sleep:
            result = agent.MayDay("TXFL6", 36500, qty=1, position_direction="Buy",
                                  expire_at=time.time() + 3600)
        self.assertTrue(result[-1]["success"])
        self.assertEqual(len(calls), 9)
        self.assertGreater(len(calls), MAYDAY_MAX_OUTER_RETRY + 1)
        self.assertEqual([c.args[0] for c in sleep.call_args_list], [5, 10, 15, 20, 25, 30, 30, 30])
        self.assertTrue(all(c["qty"] == 1 and c["position_direction"] == "Buy" for c in calls))

    def test_stops_at_expire_at(self):
        err = MayDayRetryUntilExpireError("query down")
        agent, calls = self._agent([err])
        now = [1000.0]

        def fake_sleep(sec):
            now[0] += sec

        with (
            patch.object(fubon_api_module.time, "time", side_effect=lambda: now[0]),
            patch.object(fubon_api_module.time, "sleep", side_effect=fake_sleep),
        ):
            result = agent.MayDay("TXFL6", 36500, expire_at=1000.0 + 60)
        self.assertFalse(result[-1]["success"])
        self.assertEqual(result[-1]["api"], "MayDay")
        # 5 + 10 + 15 + 20 = 50s slept; the next 25s step would pass expire_at
        self.assertEqual(len(calls), 5)
        self.assertLessEqual(now[0], 1060.0)

    def test_expired_even_within_legacy_cap_stops_unavailable_retries(self):
        err = MayDayRetryUntilExpireError("query down")
        agent, calls = self._agent([err])
        with patch.object(fubon_api_module.time, "sleep") as sleep:
            result = agent.MayDay("TXFL6", 36500, expire_at=time.time() + 1)
        self.assertFalse(result[-1]["success"])
        self.assertEqual(len(calls), 1)
        sleep.assert_not_called()

    def test_without_expire_at_keeps_legacy_cap(self):
        err = MayDayRetryUntilExpireError("query down")
        agent, calls = self._agent([err])
        with patch.object(fubon_api_module.time, "sleep"):
            result = agent.MayDay("TXFL6", 36500)
        self.assertFalse(result[-1]["success"])
        self.assertEqual(len(calls), MAYDAY_MAX_OUTER_RETRY + 1)

    def test_plain_need_retry_keeps_legacy_cap_even_with_expire_at(self):
        agent, calls = self._agent([NeedRetryError("not filled")])
        with patch.object(fubon_api_module.time, "sleep") as sleep:
            result = agent.MayDay("TXFL6", 36500, expire_at=time.time() + 3600)
        self.assertFalse(result[-1]["success"])
        self.assertEqual(len(calls), MAYDAY_MAX_OUTER_RETRY + 1)
        sleep.assert_not_called()

    def test_not_enough_money_is_not_retried(self):
        agent, calls = self._agent([NotEnoughMoneyError("margin")])
        with patch.object(fubon_api_module.time, "sleep"):
            result = agent.MayDay("TXFL6", 36500, expire_at=time.time() + 3600)
        self.assertFalse(result[-1]["success"])
        self.assertEqual(len(calls), 1)

    def test_price_chase_still_applies_on_retries(self):
        err = MayDayRetryUntilExpireError("query down")
        ok = [{"api": "check_order_info", "success": True, "result": "{}"}]
        agent, calls = self._agent([err, err, ok])
        agent._last_flatten_side = ORDER_TYPE_SELL
        with patch.object(fubon_api_module.time, "sleep"):
            agent.MayDay("TXFL6", 36500, expire_at=time.time() + 3600)
        self.assertEqual([c["price"] for c in calls], [36500, 36450, 36400])

    def test_state_is_shared_across_retries(self):
        err = MayDayRetryUntilExpireError("query down")
        ok = [{"api": "check_order_info", "success": True, "result": "{}"}]
        agent, calls = self._agent([err, ok])
        with patch.object(fubon_api_module.time, "sleep"):
            agent.MayDay("TXFL6", 36500, expire_at=time.time() + 3600)
        self.assertIs(calls[0]["state"], calls[1]["state"])


class TestNoDoubleClose(unittest.TestCase):
    """The fallback must account for earlier close orders of the same MAYDAY."""

    def _state_with_order(self, agent, order_id="X1", qty=2, direction="Buy"):
        state = agent._new_mayday_state()
        state["target"] = {direction: qty}
        state["target_source"] = "payload"
        state["all_orders"].append(
            {"order_id": order_id, "qty": qty, "direction": direction, "cancelled": False}
        )
        return state

    def test_unfilled_outstanding_order_is_cancelled_then_replaced(self):
        agent = make_down_agent()
        state = self._state_with_order(agent)
        row1 = order_row("X1", "10", filled=0, lot=2)
        agent.sdk.futopt.get_order_results.side_effect = [
            MagicMock(is_success=True, data=[row1]),  # before cancel
            MagicMock(is_success=True, data=[order_row("X1", "30", filled=0, lot=2)]),  # after cancel
            MagicMock(is_success=True, data=[order_row("X1", "30", lot=2), order_row("X2", "50", filled=2, lot=2)]),
        ]
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X2", status="10")
        with patch.object(fubon_api_module.time, "sleep"):
            results = agent._mayday_futures(
                "TXFL6", 36500, qty=2, position_direction="Buy", state=state
            )
        agent.sdk.futopt.cancel_order.assert_called_once_with(agent.current_account, row1)
        self.assertEqual(agent.sdk.futopt.place_order.call_args.args[1].lot, 2)
        self.assertTrue(results[-1]["success"])

    def test_partially_filled_order_only_closes_remainder(self):
        agent = make_down_agent()
        state = self._state_with_order(agent, qty=3)
        agent.sdk.futopt.get_order_results.side_effect = [
            MagicMock(is_success=True, data=[order_row("X1", "10", filled=1, lot=3)]),
            MagicMock(is_success=True, data=[order_row("X1", "30", filled=1, lot=3)]),
            MagicMock(is_success=True, data=[order_row("X1", "30", filled=1, lot=3), order_row("X2", "50", filled=2, lot=2)]),
        ]
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X2", status="10")
        with patch.object(fubon_api_module.time, "sleep"):
            agent._mayday_futures("TXFL6", 36500, qty=3, position_direction="Buy", state=state)
        self.assertEqual(agent.sdk.futopt.place_order.call_args.args[1].lot, 2)

    def test_fully_filled_earlier_order_places_nothing(self):
        agent = make_down_agent()
        state = self._state_with_order(agent)
        set_order_results(agent, [order_row("X1", "50", filled=2, lot=2)])
        results = agent._mayday_futures(
            "TXFL6", 36500, qty=2, position_direction="Buy", state=state
        )
        agent.sdk.futopt.place_order.assert_not_called()
        self.assertTrue(results[-1]["success"])

    def test_unknown_outstanding_order_refuses_to_place_another(self):
        agent = make_down_agent()
        state = self._state_with_order(agent)
        set_order_results(agent, [])  # order X1 not visible
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._mayday_futures("TXFL6", 36500, qty=2, position_direction="Buy", state=state)
        agent.sdk.futopt.place_order.assert_not_called()

    def test_order_results_down_refuses_to_place_another(self):
        agent = make_down_agent()
        state = self._state_with_order(agent)
        agent.sdk.futopt.get_order_results.side_effect = RuntimeError("503")
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._mayday_futures("TXFL6", 36500, qty=2, position_direction="Buy", state=state)
        agent.sdk.futopt.place_order.assert_not_called()

    def test_failed_cancel_refuses_to_place_another(self):
        agent = make_down_agent()
        state = self._state_with_order(agent)
        set_order_results(agent, [order_row("X1", "10", filled=0, lot=2)])
        agent.sdk.futopt.cancel_order.return_value = MagicMock(is_success=False, message="too late")
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._mayday_futures("TXFL6", 36500, qty=2, position_direction="Buy", state=state)
        agent.sdk.futopt.place_order.assert_not_called()

    def test_repeated_rejects_stop_placing(self):
        agent = make_down_agent()
        state = self._state_with_order(agent)
        state["all_orders"].append({"order_id": "X2", "qty": 2, "direction": "Buy", "cancelled": False})
        set_order_results(
            agent, [order_row("X1", "90", lot=2), order_row("X2", "90", lot=2)]
        )
        with self.assertRaises(MayDayRetryUntilExpireError) as ctx:
            agent._mayday_futures("TXFL6", 36500, qty=2, position_direction="Buy", state=state)
        self.assertIn("rejected", str(ctx.exception))
        agent.sdk.futopt.place_order.assert_not_called()

    def test_third_fallback_attempt_goes_market(self):
        agent = make_down_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X9", status="10")
        set_order_results(agent, [order_row("X9", "50", filled=1)])
        state = agent._new_mayday_state()
        state["fallback_count"] = fubon_api_module.MAYDAY_FALLBACK_MARKET_AFTER
        with patch.object(fubon_api_module.time, "sleep"):
            agent._mayday_futures("TXFL6", 36500, qty=1, position_direction="Buy", state=state)
        self.assertEqual(agent.sdk.futopt.place_order.call_args.args[1].price, "0")

    def test_fallback_wait_times_out_into_retry_when_unfilled(self):
        agent = make_down_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        set_order_results(agent, [order_row("X1", "10", filled=0)])
        with (
            patch.object(fubon_api_module.time, "sleep"),
            self.assertRaises(MayDayRetryUntilExpireError),
        ):
            agent._mayday_futures("TXFL6", 36500, qty=1, position_direction="Buy")


class TestFillConfirmation(unittest.TestCase):
    def test_filled_close_is_success_when_position_query_dies_after_fill(self):
        """Shioaji MXFL6 analogue: close filled, check query fails -> not 'failed'."""
        agent = make_agent()
        agent.account_id = "0000001"
        agent.is_dry_run = False
        agent._get_market_ref_price = MagicMock(return_value=None)
        pos = MagicMock(symbol="FIMTX", buy_sell=BSAction.Buy, lot=2)
        calls = {"n": 0}

        def has_open(product, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                return {"api": "list_positions", "success": True, "result": "[]"}, [], [pos]
            return {"api": "list_positions", "success": False, "result": "timeout"}, None, None

        agent._has_open_interest = MagicMock(side_effect=has_open)
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        set_order_results(agent, [order_row("X1", "50", filled=2, lot=2)])

        with patch.object(fubon_api_module.time, "sleep"):
            result = agent.MayDay("MXFL6", 36500, qty=2, position_direction="Buy",
                                  expire_at=time.time() + 600)

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 1)  # never re-placed
        self.assertTrue(result[-1]["success"])
        self.assertEqual(json.loads(result[-1]["result"])["confirmed_by"], "order_results")

    def test_unfilled_close_is_not_reported_as_success(self):
        agent = make_agent()
        agent.account_id = "0000001"
        state = agent._new_mayday_state()
        state["target"] = {"Buy": 2}
        state["all_orders"].append({"order_id": "X1", "qty": 2, "direction": "Buy", "cancelled": False})
        set_order_results(agent, [order_row("X1", "10", filled=1, lot=2)])
        self.assertIsNone(agent._mayday_confirmed_filled_result("MXFL6", state))

    def test_confirmation_unknown_when_order_results_unavailable(self):
        agent = make_agent()
        state = agent._new_mayday_state()
        state["target"] = {"Buy": 1}
        state["all_orders"].append({"order_id": "X1", "qty": 1, "direction": "Buy", "cancelled": False})
        agent.sdk.futopt.get_order_results.side_effect = RuntimeError("503")
        self.assertIsNone(agent._mayday_confirmed_filled_result("MXFL6", state))

    def test_normal_path_records_orders_and_target_for_later_fallback(self):
        agent = make_agent()
        agent.account_id = "0000001"
        pos = MagicMock(symbol="FIMTX", buy_sell=BSAction.Sell, lot=2)
        agent._has_open_interest = MagicMock(return_value=(OK_RESP, [], [pos]))
        agent._check_order_info = MagicMock(side_effect=MayDayRetryUntilExpireError("down"))
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="X1", status="10")
        state = agent._new_mayday_state()
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._mayday_futures("MXFL6", None, state=state)
        self.assertEqual(state["target"], {"Sell": 2})
        self.assertEqual(state["all_orders"][0]["order_id"], "X1")
        self.assertEqual(state["all_orders"][0]["direction"], "Sell")

    def test_check_order_info_query_failure_is_retry_until_expire_error(self):
        agent = make_agent()
        agent._has_open_interest = MagicMock(
            return_value=({"api": "list_positions", "success": False, "result": "x"}, None, None)
        )
        with self.assertRaises(MayDayRetryUntilExpireError):
            agent._check_order_info("TXFL6", None, ["X1"], unavailable_max_retry=1)
        agent._has_open_interest.assert_called_with("TXFL6", unavailable_max_retry=1)
        # still a NeedRetryError for CloseAnd*/Buy callers
        self.assertTrue(issubclass(MayDayRetryUntilExpireError, NeedRetryError))

    def test_existing_filled_status_check_with_stale_positions_still_succeeds(self):
        """_check_order_info already treats all-ids-filled as flat despite stale rows."""
        agent = make_agent()
        stale = MagicMock(symbol="FIMTX", buy_sell=BSAction.Buy, lot=1)
        agent._has_open_interest = MagicMock(return_value=(OK_RESP, [], [stale]))
        set_order_results(agent, [order_row("X1", "50", filled=1)])
        resp = agent._check_order_info("MXFL6", None, ["X1"])
        self.assertTrue(resp["success"])


class TestBaseForwarding(unittest.TestCase):
    def test_run_forwards_qty_direction_and_expire_at(self):
        from tests.test_base import FakeOrderAgent, make_payload

        agent = FakeOrderAgent()
        expire = time.time() + 900
        payload = make_payload(
            AgentCommand.MAYDAY,
            props={"product": "TXFL6", "price": 100, "qty": 2, "position_direction": "Sell"},
            expire_at=expire,
        )
        agent.run(payload)
        self.assertEqual(
            agent.mayday_kwargs,
            {"qty": 2, "position_direction": "Sell", "expire_at": expire},
        )

    def test_run_is_backward_compatible_without_new_props(self):
        from tests.test_base import FakeOrderAgent, make_payload

        agent = FakeOrderAgent()
        payload = make_payload(AgentCommand.MAYDAY, props={"product": "TXFL6"})
        result = agent.run(payload)
        self.assertTrue(result[0]["success"])
        self.assertEqual(agent.mayday_kwargs["qty"], 0)
        self.assertIsNone(agent.mayday_kwargs["position_direction"])


if __name__ == "__main__":
    unittest.main()
