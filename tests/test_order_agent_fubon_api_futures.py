import importlib.metadata
import threading
import time
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import fubon_agent.api.fubon_api as fubon_api_module
from fubon_agent.api.base import NeedRetryError, NotEnoughMoneyError
from fubon_agent.api.fubon_api import (
    BSAction,
    FutOptOrderType,
    MAYDAY_MAX_OUTER_RETRY,
    ORDER_TYPE_SELL,
    OrderAgent,
    RateLimiter,
    USER_DEF_MAX_LEN,
    _sanitize_user_def,
    check_fubon_neo_version,
)


def make_agent():
    agent = OrderAgent()
    agent.sdk = MagicMock()
    agent.sdk.futopt_accounting = MagicMock()
    agent.current_account = MagicMock()
    agent.accounts = [MagicMock(account="0000001")]
    agent._connected = True
    agent._login_at = time.time()
    agent.trace_id = "test-trace"
    agent.agent_id = "test-agent"
    agent.is_dry_run = False
    # Default: empty book
    agent.sdk.futopt_accounting.query_single_position.return_value = MagicMock(
        is_success=True, data=[]
    )
    agent.sdk.futopt_accounting.query_hybrid_position.return_value = MagicMock(
        is_success=True, data=[]
    )
    agent.sdk.futopt.get_order_results.return_value = MagicMock(
        is_success=True, data=[]
    )
    return agent


class TestUnwrapSdkList(unittest.TestCase):
    """Fubon empty-book is_success=False must not hard-fail MayDay/list APIs."""

    def test_unwrap_empty_message_returns_empty_list(self):
        agent = make_agent()
        raw = MagicMock(is_success=False, message="查無任何資料", data=None)

        self.assertEqual(agent._unwrap_sdk_list(raw), [])

    def test_unwrap_empty_message_variants(self):
        agent = make_agent()
        for msg in ("查無資料", "無資料", "錯誤：查無任何資料"):
            raw = MagicMock(is_success=False, message=msg, data=None)
            self.assertEqual(agent._unwrap_sdk_list(raw), [], msg=msg)

    def test_unwrap_real_failure_still_raises(self):
        agent = make_agent()
        raw = MagicMock(is_success=False, message="連線逾時", data=None)

        with self.assertRaises(RuntimeError) as ctx:
            agent._unwrap_sdk_list(raw)
        self.assertIn("連線逾時", str(ctx.exception))

    def test_list_positions_empty_book_is_success_path(self):
        """Live 2026-07-31: query_single_position returned 查無任何資料."""
        agent = make_agent()
        agent.sdk.futopt_accounting.query_single_position.return_value = MagicMock(
            is_success=False, message="查無任何資料", data=None
        )
        agent.sdk.futopt.get_order_results.return_value = MagicMock(
            is_success=False, message="查無任何資料", data=None
        )

        response, trades, positions = agent._has_open_interest("MXFH6")

        self.assertTrue(response["success"])
        self.assertEqual(positions, [])
        self.assertEqual(trades, [])

    def test_mayday_empty_book_is_noop_success(self):
        agent = make_agent()
        agent.sdk.futopt_accounting.query_single_position.return_value = MagicMock(
            is_success=False, message="查無任何資料", data=None
        )
        agent.sdk.futopt.get_order_results.return_value = MagicMock(
            is_success=True, data=[]
        )

        results = agent._mayday_futures("TXFH6")

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["api"], "list_positions")
        self.assertTrue(results[0]["success"])
        agent.sdk.futopt.place_order.assert_not_called()


class TestOrderBatching(unittest.TestCase):
    def test_mayday_splits_large_qty_into_batches_of_20(self):
        agent = make_agent()
        position = MagicMock(symbol="TXF", buy_sell=BSAction.Buy, lot=45)
        agent._has_open_interest = MagicMock(
            return_value=(dict(api="list_positions", success=True, result="[]"), [], [position])
        )
        agent._check_order_info = MagicMock(return_value=dict(api="check_order_info", success=True, result="{}"))
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="ord-1", status="10")

        results = agent._mayday_futures("TXF")

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 3)
        qtys = [call.args[1].lot for call in agent.sdk.futopt.place_order.call_args_list]
        self.assertEqual(qtys, [20, 20, 5])
        for placed in agent.sdk.futopt.place_order.call_args_list:
            self.assertEqual(placed.args[1].order_type, FutOptOrderType.Close)
        placed = [r for r in results if r.get("api") == "place_order"]
        self.assertTrue(all(r["success"] for r in placed))

    def test_mayday_closes_fitm_positions_when_product_is_tmfh6(self):
        """Regression: HybridPosition.symbol=FITM must close on MAYDAY TMFH6.

        Live 2026-07-31: strict symbol equality skipped all FITM rows; feedback
        was list_positions-only with success=true and no place_order.
        """
        agent = make_agent()
        # Live shape from roger-fubon feedback (two long lots, accounting symbol).
        pos1 = MagicMock(
            symbol="FITM",
            expiry_date="202608",
            buy_sell=BSAction.Buy,
            lot=1,
        )
        pos2 = MagicMock(
            symbol="FITM",
            expiry_date="202608",
            buy_sell=BSAction.Buy,
            lot=1,
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [pos1, pos2],
            )
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )
        agent.sdk.futopt.convert_symbol.return_value = "TMFH6"

        results = agent._mayday_futures("TMFH6", price=43573)

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 2)
        for call in agent.sdk.futopt.place_order.call_args_list:
            order = call.args[1]
            self.assertEqual(order.buy_sell, BSAction.Sell)
            self.assertEqual(order.lot, 1)
            self.assertEqual(order.order_type, FutOptOrderType.Close)
        placed = [r for r in results if r.get("api") == "place_order"]
        self.assertEqual(len(placed), 2)
        self.assertTrue(all(r["success"] for r in placed))

    def test_mayday_closes_fitx_positions_when_product_is_txfh6(self):
        """Same accounting→order mapping for TXF (FITX ↔ TXFH6)."""
        agent = make_agent()
        position = MagicMock(
            symbol="FITX",
            expiry_date="202608",
            buy_sell=BSAction.Sell,
            lot=3,
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [position],
            )
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )
        agent.sdk.futopt.convert_symbol.return_value = "TXFH6"

        results = agent._mayday_futures("TXFH6")

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 1)
        order = agent.sdk.futopt.place_order.call_args.args[1]
        # Short → close with Buy
        self.assertEqual(order.buy_sell, BSAction.Buy)
        self.assertEqual(order.lot, 3)
        self.assertEqual(order.order_type, FutOptOrderType.Close)
        placed = [r for r in results if r.get("api") == "place_order"]
        self.assertEqual(len(placed), 1)

    def test_mayday_uses_close_not_auto(self):
        """Live 2026-08-21: Auto after flatten opened 4 MXFI6 shorts (a0AaZ/a0Aaa/a0Aao).

        MAYDAY must send FutOptOrderType.Close so extra size is rejected, not 新倉.
        """
        agent = make_agent()
        pos1 = MagicMock(symbol="FIMTX", buy_sell=BSAction.Buy, lot=2)
        pos2 = MagicMock(symbol="FIMTX", buy_sell=BSAction.Buy, lot=1)
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [pos1, pos2],
            )
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="a0AaL", status="10"
        )
        agent.sdk.futopt.convert_symbol.return_value = "MXFI6"

        agent._mayday_futures("MXFI6", price=44717)

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 2)
        lots = []
        for placed in agent.sdk.futopt.place_order.call_args_list:
            order = placed.args[1]
            self.assertEqual(order.buy_sell, BSAction.Sell)
            self.assertEqual(order.order_type, FutOptOrderType.Close)
            self.assertNotEqual(order.order_type, FutOptOrderType.Auto)
            lots.append(order.lot)
        self.assertEqual(lots, [2, 1])

        estimate_order = agent.sdk.futopt.query_estimate_margin.call_args.args[1]
        self.assertEqual(estimate_order.order_type, FutOptOrderType.Close)

    def test_position_qty_ignores_orig_lots(self):
        """orig_lots is 原始口數, not remaining. Using it after flatten re-sold 新倉."""
        agent = make_agent()
        leftover = SimpleNamespace(
            orig_lots=3, tradable_lot=None, tradable_lots=None, lot=None, quantity=None
        )
        self.assertEqual(agent._position_qty(leftover), 0)

    def test_position_qty_zero_tradable_not_orig_lots(self):
        agent = make_agent()
        leftover = SimpleNamespace(tradable_lot=0, orig_lots=3, lot=3, quantity=3)
        self.assertEqual(agent._position_qty(leftover), 0)

    def test_position_qty_uses_tradable_lot(self):
        agent = make_agent()
        pos = SimpleNamespace(tradable_lot=2, orig_lots=5, lot=5)
        self.assertEqual(agent._position_qty(pos), 2)

    def test_mayday_skips_stale_orig_lots_rows_after_flatten(self):
        """Live 2026-08-21: after a0AaL/M closed 3 longs, query still showed orig 2+1."""
        agent = make_agent()
        leftover1 = SimpleNamespace(
            symbol="FIMTX", buy_sell=BSAction.Buy, orig_lots=2
        )
        leftover2 = SimpleNamespace(
            symbol="FIMTX", buy_sell=BSAction.Buy, orig_lots=1
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [leftover1, leftover2],
            )
        )

        results = agent._mayday_futures("MXFI6", price=44717)

        agent.sdk.futopt.place_order.assert_not_called()
        self.assertTrue(results[0]["success"])
        self.assertFalse(any(r.get("api") == "place_order" for r in results))

    def test_check_order_info_flatten_treats_zero_tradable_as_flat(self):
        agent = make_agent()
        leftover = SimpleNamespace(
            symbol="FIMTX",
            buy_sell=BSAction.Buy,
            tradable_lot=0,
            orig_lots=2,
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [leftover],
            )
        )

        result = agent._check_order_info("MXFI6", None)

        self.assertTrue(result["success"])
        self.assertEqual(result["api"], "check_order_info")

    def test_mayday_verifies_flatten_once_after_all_closes(self):
        """Per-order empty-book checks fail while the second 2+1 close is still open."""
        agent = make_agent()
        pos1 = MagicMock(symbol="FIMTX", buy_sell=BSAction.Buy, lot=2)
        pos2 = MagicMock(symbol="FIMTX", buy_sell=BSAction.Buy, lot=1)
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [pos1, pos2],
            )
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent.sdk.futopt.place_order.side_effect = [
            MagicMock(order_no="a0AaL", status="10"),
            MagicMock(order_no="a0AaM", status="10"),
        ]

        agent._mayday_futures("MXFI6")

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 2)
        agent._check_order_info.assert_called_once_with(
            "MXFI6", None, ["a0AaL", "a0AaM"], unavailable_max_retry=1
        )

    def test_mayday_chases_sell_limit_below_market_when_closing_longs(self):
        """Live 2026-08-21 21:30: Close S @45206 sat unfilled; chase must go below market."""
        agent = make_agent()
        pos = MagicMock(symbol="FIMTX", buy_sell=BSAction.Buy, lot=3)
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [pos],
            )
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent._get_market_ref_price = MagicMock(return_value=45100)
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="a04je", status="10"
        )
        agent.sdk.futopt.convert_symbol.return_value = "MXFI6"

        agent._mayday_futures("MXFI6", price=45206)

        order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order.buy_sell, BSAction.Sell)
        self.assertEqual(order.order_type, FutOptOrderType.Close)
        self.assertEqual(int(order.price), 45100 - fubon_api_module.PRICE_CHASE_BUFFER)
        self.assertEqual(agent._last_flatten_side, ORDER_TYPE_SELL)

    def test_check_order_info_flatten_succeeds_when_close_orders_filled(self):
        """Filled closes count as flatten even if query still shows leftover lots."""
        agent = make_agent()
        leftover = SimpleNamespace(
            symbol="FIMTX", buy_sell=BSAction.Buy, tradable_lot=2
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [leftover],
            )
        )
        agent.sdk.futopt.get_order_results.return_value = MagicMock(
            is_success=True,
            data=[
                SimpleNamespace(order_no="a04je", status="50", symbol="MXFI6"),
                SimpleNamespace(order_no="a04jf", status="50", symbol="MXFI6"),
            ],
        )

        result = agent._check_order_info("MXFI6", None, ["a04je", "a04jf"])

        self.assertTrue(result["success"])

    @patch("fubon_agent.api.fubon_api.time.sleep")
    def test_check_order_info_flatten_raises_when_limit_unfilled(self, _sleep):
        """Live 2026-08-21 21:30: status=10 never flattened; must NeedRetryError."""
        agent = make_agent()
        pos = SimpleNamespace(
            symbol="FIMTX", buy_sell=BSAction.Buy, tradable_lot=3
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [SimpleNamespace(order_no="a04je", status="10")],
                [pos],
            )
        )
        agent.sdk.futopt.get_order_results.return_value = MagicMock(
            is_success=True,
            data=[SimpleNamespace(order_no="a04je", status="10", symbol="MXFI6")],
        )

        with self.assertRaises(NeedRetryError) as ctx:
            agent._check_order_info("MXFI6", None, ["a04je"])
        self.assertIn("better price", str(ctx.exception))

    def test_place_order_defaults_to_auto_order_type(self):
        agent = make_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        agent._place_order("TXFD4", "B", price=0, qty=1)

        order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order.order_type, FutOptOrderType.Auto)
        self.assertEqual(order.user_def, "testtrace")

    def test_sanitize_user_def_strips_fubon_invalid_chars(self):
        """Live 2026-08-21 on_event 401: 無效字元[ ..---_-] from command_id."""
        raw = "TXF 1.3.2m-MXFI6-small-roger_fubon-1787250602929"
        cleaned = _sanitize_user_def(raw)
        self.assertEqual(cleaned, "TXF132mMXF")
        self.assertRegex(cleaned, r"^[A-Za-z0-9]{1,10}$")
        self.assertEqual(len(cleaned), USER_DEF_MAX_LEN)

    def test_sanitize_user_def_empty_falls_back(self):
        self.assertEqual(_sanitize_user_def(""), "FubonAgent")
        self.assertEqual(_sanitize_user_def(" --- "), "FubonAgent")
        self.assertLessEqual(len(_sanitize_user_def("FubonAgent")), USER_DEF_MAX_LEN)

    def test_create_futures_order_uses_sanitized_user_def(self):
        agent = make_agent()
        agent.trace_id = "TXF 1.3.2m-MXFI6-small-roger_fubon-1787250602929"
        order = agent._create_futures_order("S", 44717, 2, "MXFI6")
        self.assertEqual(order.user_def, "TXF132mMXF")
        self.assertEqual(len(order.user_def), USER_DEF_MAX_LEN)
        self.assertEqual(agent._last_user_def, order.user_def)

    def test_place_order_passes_contract_symbol_through(self):
        # convert_symbol needs accounting_sym+expiry; full order codes pass through.
        agent = make_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(order_no="ord-1", status="10")

        response = agent._place_order("TXFD4", "B", price=0, qty=1)

        self.assertTrue(response["success"])
        order_arg = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order_arg.symbol, "TXFD4")

    def test_place_order_status_90_raises_not_enough_money(self):
        agent = make_agent()
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="90", error_message="超過交易額度"
        )

        with self.assertRaises(NotEnoughMoneyError) as ctx:
            agent._place_order("TXF", "B", price=0, qty=1)

        self.assertIn("insufficient quota", str(ctx.exception))

    def test_place_order_status_90_on_result_data_raises(self):
        agent = make_agent()
        agent.sdk.futopt.place_order.return_value = SimpleNamespace(
            is_success=True,
            message=None,
            data=SimpleNamespace(
                order_no="ord-1", status=90, error_message="超過交易額度"
            ),
        )

        with self.assertRaises(NotEnoughMoneyError):
            agent._place_order("MXFH6", "S", price=0, qty=3)

    def test_dry_run_short_circuits_without_calling_sdk_place_order(self):
        agent = make_agent()
        agent.is_dry_run = True

        response = agent._place_order("TXF", "B", price=0, qty=1)

        self.assertTrue(response["success"])
        agent.sdk.futopt.place_order.assert_not_called()

    def test_place_order_limit_blocks_when_available_margin_below_estimate(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(estimate_margin=100000),
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(available_margin=50000),
        )

        with self.assertRaises(NotEnoughMoneyError) as ctx:
            agent._place_order("TMFH6", "S", price=44214, qty=1)

        self.assertIn("qty=1", str(ctx.exception))
        agent.sdk.futopt.place_order.assert_not_called()

    def test_place_order_limit_proceeds_when_available_covers_estimate(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(estimate_margin=30000),
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(available_margin=210000),
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        response = agent._place_order("TMFH6", "S", price=44214, qty=3)

        self.assertTrue(response["success"])
        order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(order.buy_sell, BSAction.Sell)
        self.assertEqual(order.lot, 3)
        self.assertEqual(order.price, "44214")

    def test_has_open_interest_index_family_single_call_for_mxf(self):
        """CHECK_OPEN_INTEREST on MXF expands to TXF+MXF+TMF via index_family."""
        agent = make_agent()
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [],
            )
        )

        result = agent.HasOpenInterest("MXF202404")

        agent._has_open_interest.assert_called_once_with(
            "MXF202404", index_family=True
        )
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]["success"])

    def test_has_open_interest_index_family_for_txf_and_tmf(self):
        agent = make_agent()
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [],
            )
        )

        agent.HasOpenInterest("TXFH6")
        agent.HasOpenInterest("TMFH6")

        self.assertEqual(
            agent._has_open_interest.call_args_list[0],
            call("TXFH6", index_family=True),
        )
        self.assertEqual(
            agent._has_open_interest.call_args_list[1],
            call("TMFH6", index_family=True),
        )

    def test_has_open_interest_non_family_keeps_exact_match(self):
        agent = make_agent()
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [],
            )
        )

        agent.HasOpenInterest("BRF")

        agent._has_open_interest.assert_called_once_with("BRF", index_family=False)

    def test_has_open_interest_returns_all_three_series_positions(self):
        """One list_positions book filtered to FITX+FIMTX+FITM for TMF query."""
        agent = make_agent()
        book = [
            MagicMock(symbol="FITX", buy_sell=BSAction.Buy, lot=1),
            MagicMock(symbol="FIMTX", buy_sell=BSAction.Sell, lot=2),
            MagicMock(symbol="FITM", buy_sell=BSAction.Buy, lot=3),
            MagicMock(symbol="BRF", buy_sell=BSAction.Buy, lot=1),
        ]
        agent.sdk.futopt_accounting.query_single_position.return_value = MagicMock(
            is_success=True, data=book
        )
        agent.sdk.futopt.get_order_results.return_value = MagicMock(
            is_success=True, data=[]
        )

        response, trades, positions = agent._has_open_interest(
            "TMFH6", index_family=True
        )

        self.assertTrue(response["success"])
        self.assertEqual(trades, [])
        self.assertEqual({p.symbol for p in positions}, {"FITX", "FIMTX", "FITM"})
        # Trading path: exact series only
        _, _, exact = agent._has_open_interest("TMFH6", index_family=False)
        self.assertEqual({p.symbol for p in exact}, {"FITM"})


class TestBuyMaxQty(unittest.TestCase):
    """Pure BUY props.max_qty (etensword-agent a5009bd + d45a159)."""

    def test_buy_without_max_qty_places_full_qty(self):
        agent = make_agent()
        agent._has_open_interest = MagicMock(
            return_value=(dict(api="list_positions", success=True, result="[]"), [], [])
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        agent._buy_futures("TXF", price=100, qty=3, max_qty=0)

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 1)
        open_order = agent.sdk.futopt.place_order.call_args.args[1]
        self.assertEqual(open_order.lot, 3)
        self.assertEqual(open_order.order_type, FutOptOrderType.Auto)

    def test_buy_max_qty_caps_open_size_given_existing_long(self):
        # exist_buy=3, qty=3, max_qty=5 => place 2
        agent = make_agent()
        existing = MagicMock(symbol="TXF", buy_sell=BSAction.Buy, lot=3)
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [existing],
            )
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        agent._buy_futures("TXF", price=100, qty=3, max_qty=5)

        self.assertEqual(agent.sdk.futopt.place_order.call_count, 1)
        self.assertEqual(agent.sdk.futopt.place_order.call_args.args[1].lot, 2)

    def test_buy_max_qty_noop_when_already_at_cap(self):
        agent = make_agent()
        existing = MagicMock(symbol="TXF", buy_sell=BSAction.Buy, lot=5)
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [existing],
            )
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        results = agent._buy_futures("TXF", price=100, qty=3, max_qty=5)

        agent.sdk.futopt.place_order.assert_not_called()
        noop = [r for r in results if r.get("api") == "Buy"]
        self.assertEqual(len(noop), 1)
        self.assertTrue(noop[0]["success"])
        self.assertIn("No-op", noop[0]["result"])

    def test_buy_max_qty_noop_leaves_existing_working_orders_untouched(self):
        """d45a159: at max_qty must not cancel working orders."""
        agent = make_agent()
        existing = MagicMock(symbol="TXF", buy_sell=BSAction.Buy, lot=5)
        working_trade = MagicMock(
            symbol="TXF", buy_sell=BSAction.Buy, lot=1, order_no="open-1", status="10"
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [working_trade],
                [existing],
            )
        )
        agent._cancel_ongoing_trades = MagicMock()
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        results = agent._buy_futures("TXF", price=100, qty=2, max_qty=5)

        agent._cancel_ongoing_trades.assert_not_called()
        agent.sdk.futopt.place_order.assert_not_called()
        agent.sdk.futopt.cancel_order.assert_not_called()
        noop = [r for r in results if r.get("api") == "Buy"]
        self.assertTrue(noop[0]["success"])
        self.assertIn("No-op", noop[0]["result"])

    def test_buy_max_qty_noop_after_refresh_if_long_reaches_cap(self):
        """After cancel/refresh, re-check max_qty before close/open."""
        agent = make_agent()
        # First snapshot: long=4, working trade present → cancel allowed
        # Refresh: long already 5 → no-op, no open
        long_under = MagicMock(symbol="TXF", buy_sell=BSAction.Buy, lot=4)
        long_at_cap = MagicMock(symbol="TXF", buy_sell=BSAction.Buy, lot=5)
        working = MagicMock(symbol="TXF", order_no="w1", status="10")
        agent._has_open_interest = MagicMock(
            side_effect=[
                (
                    dict(api="list_positions", success=True, result="[]"),
                    [working],
                    [long_under],
                ),
                (
                    dict(api="list_positions", success=True, result="[]"),
                    [],
                    [long_at_cap],
                ),
            ]
        )
        agent._cancel_ongoing_trades = MagicMock()
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        results = agent._buy_futures("TXF", price=100, qty=3, max_qty=5)

        agent._cancel_ongoing_trades.assert_called_once()
        agent.sdk.futopt.place_order.assert_not_called()
        noop = [r for r in results if r.get("api") == "Buy"]
        self.assertEqual(len(noop), 1)
        self.assertIn("No-op", noop[0]["result"])

    def test_buy_max_qty_still_closes_shorts_before_cap(self):
        agent = make_agent()
        short = MagicMock(symbol="TXF", buy_sell=BSAction.Sell, lot=2)
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [short],
            )
        )
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="{}")
        )
        agent.sdk.futopt.place_order.return_value = MagicMock(
            order_no="ord-1", status="10"
        )

        # no existing long, max_qty=5, qty=4 => close 2 + open 4
        agent._buy_futures("TXF", price=100, qty=4, max_qty=5)

        lots = [c.args[1].lot for c in agent.sdk.futopt.place_order.call_args_list]
        self.assertEqual(lots, [2, 4])

    def test_buy_dispatch_passes_max_qty(self):
        agent = make_agent()
        with patch.object(agent, "_buy_futures", return_value=[]) as mock_buy:
            agent.Buy("TXF", price=100, qty=2, max_qty=7)
            mock_buy.assert_called_once_with("TXF", 100, 2, max_qty=7)


class TestPriceChasingRetry(unittest.TestCase):
    def test_close_and_buy_chases_price_up_on_retry_then_succeeds(self):
        agent = make_agent()
        call_prices = []
        # No market ref → pure step chase (PRICE_RETRY_STEP=50)
        agent._get_market_ref_price = MagicMock(return_value=None)

        def fake_close_and_buy(product, price, qty=1):
            call_prices.append(price)
            if len(call_prices) < 3:
                raise NeedRetryError("not filled yet")
            return [dict(api="place_order", success=True, result="ok")]

        agent._close_and_buy_futures = MagicMock(side_effect=fake_close_and_buy)
        result = agent.CloseAndBuy("TXF", price=100, qty=1)

        self.assertEqual(call_prices, [100, 150, 200])
        self.assertTrue(result[-1]["success"])

    def test_close_and_buy_gives_up_after_bounded_retries_price_never_exceeds_cap(self):
        agent = make_agent()
        call_prices = []
        agent._get_market_ref_price = MagicMock(return_value=None)

        def fake_close_and_buy(product, price, qty=1):
            call_prices.append(price)
            raise NeedRetryError("still not filled")

        agent._close_and_buy_futures = MagicMock(side_effect=fake_close_and_buy)
        result = agent.CloseAndBuy("TXF", price=100, qty=1)

        self.assertFalse(result[-1]["success"])
        soft_cap = 100 + fubon_api_module.PRICE_RETRY_LIMIT_OFFSET
        self.assertTrue(all(p <= soft_cap for p in call_prices))
        # initial + CLOSE_OPEN_MAX_OUTER_RETRY retries
        self.assertEqual(len(call_prices), fubon_api_module.CLOSE_OPEN_MAX_OUTER_RETRY + 1)

    def test_close_and_sell_chases_price_down_on_retry(self):
        agent = make_agent()
        call_prices = []
        agent._get_market_ref_price = MagicMock(return_value=None)

        def fake_close_and_sell(product, price, qty=1):
            call_prices.append(price)
            if len(call_prices) < 2:
                raise NeedRetryError("not filled yet")
            return [dict(api="place_order", success=True, result="ok")]

        agent._close_and_sell_futures = MagicMock(side_effect=fake_close_and_sell)
        result = agent.CloseAndSell("TXF", price=100, qty=1)

        self.assertEqual(call_prices, [100, 50])
        self.assertTrue(result[-1]["success"])

    def test_mayday_chases_sell_price_down_on_retry(self):
        """MayDay used to re-place the same limit; must chase like CloseAndSell."""
        agent = make_agent()
        agent._get_market_ref_price = MagicMock(return_value=None)
        agent._last_flatten_side = ORDER_TYPE_SELL
        call_prices = []

        def fake_mayday(product, price=None, **kwargs):
            call_prices.append(price)
            if len(call_prices) < 3:
                raise NeedRetryError("not filled yet")
            return [dict(api="place_order", success=True, result="ok")]

        agent._mayday_futures = MagicMock(side_effect=fake_mayday)
        result = agent.MayDay("MXFI6", price=45206)

        self.assertEqual(call_prices, [45206, 45156, 45106])
        self.assertTrue(result[-1]["success"])

    def test_mayday_gives_up_after_bounded_retries(self):
        agent = make_agent()
        agent._get_market_ref_price = MagicMock(return_value=None)
        agent._last_flatten_side = ORDER_TYPE_SELL
        call_prices = []

        def fake_mayday(product, price=None, **kwargs):
            call_prices.append(price)
            raise NeedRetryError("still not filled")

        agent._mayday_futures = MagicMock(side_effect=fake_mayday)
        result = agent.MayDay("MXFI6", price=45206)

        self.assertFalse(result[-1]["success"])
        self.assertEqual(result[-1]["api"], "MayDay")
        self.assertEqual(len(call_prices), MAYDAY_MAX_OUTER_RETRY + 1)
        self.assertEqual(call_prices[0], 45206)
        self.assertEqual(call_prices[1], 45156)

    def test_close_and_buy_chases_above_soft_cap_when_market_runs(self):
        agent = make_agent()
        call_prices = []
        # Market far above strategy → allow above soft_cap to fill
        agent._get_market_ref_price = MagicMock(return_value=400)

        def fake_close_and_buy(product, price, qty=1):
            call_prices.append(price)
            if len(call_prices) < 2:
                raise NeedRetryError("not filled yet")
            return [dict(api="place_order", success=True, result="ok")]

        agent._close_and_buy_futures = MagicMock(side_effect=fake_close_and_buy)
        result = agent.CloseAndBuy("TXF", price=100, qty=1)

        soft_cap = 100 + fubon_api_module.PRICE_RETRY_LIMIT_OFFSET
        self.assertEqual(call_prices[0], 100)
        self.assertGreater(call_prices[1], soft_cap)
        self.assertTrue(result[-1]["success"])

    def test_close_and_buy_qty_decrements_on_not_enough_money(self):
        agent = make_agent()
        qtys_seen = []

        def fake_close_and_buy(product, price, qty=1):
            qtys_seen.append(qty)
            if qty > 1:
                raise NotEnoughMoneyError("insufficient margin")
            return [dict(api="place_order", success=True, result="ok")]

        agent._close_and_buy_futures = MagicMock(side_effect=fake_close_and_buy)
        result = agent.CloseAndBuy("TXF", price=100, qty=3)

        self.assertEqual(qtys_seen, [3, 2, 1])
        self.assertTrue(result[-1]["success"])

    def test_close_and_sell_reduces_qty_on_place_status_90(self):
        agent = make_agent()
        agent._get_market_ref_price = MagicMock(return_value=None)
        agent._check_order_info = MagicMock(
            return_value=dict(api="check_order_info", success=True, result="[]")
        )
        agent._has_open_interest = MagicMock(
            return_value=(
                dict(api="list_positions", success=True, result="[]"),
                [],
                [],
            )
        )
        lots = []

        def place(_account, order):
            lots.append(order.lot)
            if order.lot > 1:
                return MagicMock(
                    order_no="ord-fail",
                    status="90",
                    error_message="超過交易額度",
                )
            return MagicMock(order_no="ord-ok", status="10")

        agent.sdk.futopt.place_order.side_effect = place
        result = agent.CloseAndSell("MXFH6", price=44487, qty=3)

        self.assertEqual(lots, [3, 2, 1])
        placed = [r for r in result if r.get("api") == "place_order"]
        self.assertTrue(placed[-1]["success"])

    def test_classify_status_90_is_not_enough_money(self):
        agent = make_agent()
        err = agent._classify_order_failure("90", "超過交易額度")
        self.assertIsInstance(err, NotEnoughMoneyError)

    def test_classify_other_status_is_need_retry(self):
        agent = make_agent()
        err = agent._classify_order_failure("10", "not failed")
        self.assertIsInstance(err, NeedRetryError)


class TestMarginPreCheck(unittest.TestCase):
    """query_estimate_margin has no is_sufficient; compare vs available_margin.

    Regression: 2026-08-05 CLOSE_AND_SELL TMFH6 treated is_success=False as
    insufficient margin despite ~210k available.
    """

    def test_estimate_query_failure_proceeds(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=False, message="查無任何資料", data=None
        )

        self.assertTrue(
            agent._check_margin_sufficient("TMFH6", 1, buy_sell="S", price=44214)
        )
        agent.sdk.futopt_accounting.query_margin_equity.assert_not_called()

    def test_equity_query_failure_proceeds(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True, data=MagicMock(estimate_margin=30000)
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=False, message="timeout", data=None
        )

        self.assertTrue(
            agent._check_margin_sufficient("TMFH6", 1, buy_sell="S", price=44214)
        )

    def test_missing_estimate_margin_proceeds(self):
        agent = make_agent()
        # Official fields only; no is_sufficient. Missing estimate → proceed.
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(date="2024/01/01", currency="TWD"),
        )

        self.assertTrue(
            agent._check_margin_sufficient("TMFH6", 1, buy_sell="S", price=44214)
        )

    def test_available_below_estimate_is_insufficient(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(estimate_margin=100000),
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(available_margin=50000),
        )

        self.assertFalse(
            agent._check_margin_sufficient("TMFH6", 3, buy_sell="S", price=44214)
        )

    def test_available_covers_estimate_is_sufficient(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(estimate_margin=30000),
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(available_margin=210000),
        )

        self.assertTrue(
            agent._check_margin_sufficient("TMFH6", 3, buy_sell="S", price=44214)
        )

    def test_uses_actual_side_and_limit_price_for_estimate_order(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(estimate_margin=1),
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(available_margin=999999),
        )

        agent._check_margin_sufficient("TMFH6", 3, buy_sell="S", price=44214)

        order = agent.sdk.futopt.query_estimate_margin.call_args.args[1]
        self.assertEqual(order.buy_sell, BSAction.Sell)
        self.assertEqual(order.symbol, "TMFH6")
        self.assertEqual(order.price, "44214")
        self.assertEqual(order.lot, 3)
        self.assertEqual(order.order_type, FutOptOrderType.Auto)

    def test_margin_estimate_uses_explicit_close_order_type(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(estimate_margin=1),
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(available_margin=999999),
        )

        agent._check_margin_sufficient(
            "MXFI6",
            2,
            buy_sell="S",
            price=44717,
            order_type=FutOptOrderType.Close,
        )

        order = agent.sdk.futopt.query_estimate_margin.call_args.args[1]
        self.assertEqual(order.order_type, FutOptOrderType.Close)

    def test_camel_case_field_aliases(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(estimateMargin=40000),
        )
        agent.sdk.futopt_accounting.query_margin_equity.return_value = MagicMock(
            is_success=True,
            data=SimpleNamespace(availableMargin=10000),
        )

        self.assertFalse(
            agent._check_margin_sufficient("TMFH6", 1, buy_sell="S", price=1)
        )

    def test_exception_proceeds(self):
        agent = make_agent()
        agent.sdk.futopt.query_estimate_margin.side_effect = RuntimeError("sdk boom")

        self.assertTrue(
            agent._check_margin_sufficient("TMFH6", 1, buy_sell="S", price=44214)
        )


class TestLoginMethod(unittest.TestCase):
    def test_sdk_authenticate_uses_apikey_by_default(self):
        agent = make_agent()
        agent.login_method = "apikey"
        agent.api_key = "SECRET_KEY"
        agent.person_id = "A123456789"
        agent.cert_path = "/tmp/x.pfx"
        agent.cert_password = "cpw"
        sdk = MagicMock()
        sdk.apikey_login.return_value = MagicMock(is_success=True, data=[MagicMock()])

        agent._sdk_authenticate(sdk)

        sdk.apikey_login.assert_called_once_with(
            "A123456789", "SECRET_KEY", "/tmp/x.pfx", "cpw"
        )
        sdk.login.assert_not_called()

    def test_sdk_authenticate_password_when_configured(self):
        agent = make_agent()
        agent.login_method = "password"
        agent.password = "pw"
        agent.person_id = "A123456789"
        agent.cert_path = "/tmp/x.pfx"
        agent.cert_password = "cpw"
        sdk = MagicMock()
        sdk.login.return_value = MagicMock(is_success=True, data=[MagicMock()])

        agent._sdk_authenticate(sdk)

        sdk.login.assert_called_once_with("A123456789", "pw", "/tmp/x.pfx", "cpw")
        sdk.apikey_login.assert_not_called()

    def test_sdk_authenticate_apikey_requires_key(self):
        agent = make_agent()
        agent.login_method = "apikey"
        agent.api_key = ""
        with self.assertRaises(RuntimeError) as ctx:
            agent._sdk_authenticate(MagicMock())
        self.assertIn("api_key", str(ctx.exception))

    def test_do_login_wires_apikey_and_accounts(self):
        agent = make_agent()
        agent.login_method = "apikey"
        agent.api_key = "SECRET_KEY"
        agent.person_id = "A123456789"
        agent.cert_path = "/tmp/x.pfx"
        agent.cert_password = "cpw"
        agent._connected = False
        agent._login_at = 0.0
        agent.accounts = []
        agent.sdk = None

        account = MagicMock(account="28")
        mock_sdk = MagicMock()
        mock_sdk.apikey_login.return_value = MagicMock(
            is_success=True, message=None, data=[account]
        )

        with patch.object(fubon_api_module, "FubonSDK", return_value=mock_sdk):
            agent._do_login()

        mock_sdk.apikey_login.assert_called_once()
        mock_sdk.login.assert_not_called()
        self.assertTrue(agent._connected)
        self.assertEqual(agent.accounts, [account])
        self.assertGreater(agent._login_at, 0)
        mock_sdk.set_on_event.assert_called()


class TestTradeCallbackFilter(unittest.TestCase):
    def test_stock_fill_is_filtered_out(self):
        agent = make_agent()
        agent.account_id = "617725"
        agent.agent_account_mapping = {"test-agent": "617725"}
        stock_fill = MagicMock()
        stock_fill.account = "71247"
        stock_fill.order_type = "Stock"
        stock_fill.stock_no = "2501"
        stock_fill.symbol = None
        stock_fill.order_symbol = None
        stock_fill.market_type = "Common"
        self.assertFalse(agent._should_handle_trade_callback(stock_fill))

    def test_futures_fill_for_our_account_is_accepted(self):
        agent = make_agent()
        agent.account_id = "617725"
        agent.agent_account_mapping = {"test-agent": "617725"}
        fut_fill = MagicMock()
        fut_fill.account = "617725"
        fut_fill.order_type = "FutOpt"
        fut_fill.symbol = "TMFH6"
        fut_fill.stock_no = None
        fut_fill.market_type = "Future"
        self.assertTrue(agent._should_handle_trade_callback(fut_fill))

    def test_futures_fill_for_other_account_is_filtered(self):
        agent = make_agent()
        agent.account_id = "617725"
        agent.agent_account_mapping = {"test-agent": "617725"}
        other = MagicMock()
        other.account = "999999"
        other.order_type = "FutOpt"
        other.symbol = "TXFD4"
        self.assertFalse(agent._should_handle_trade_callback(other))

    @patch("fubon_agent.api.fubon_api.feedback_execution_result")
    def test_on_filled_skips_feedback_for_stock(self, mock_fb):
        agent = make_agent()
        agent.account_id = "617725"
        agent.agent_account_mapping = {"test-agent": "617725"}
        stock_fill = MagicMock()
        stock_fill.account = "71247"
        stock_fill.order_type = "Stock"
        stock_fill.stock_no = "2501"
        stock_fill.symbol = None
        stock_fill.order_symbol = None
        stock_fill.market_type = "Common"
        agent._on_filled(None, stock_fill)
        mock_fb.assert_not_called()

    @patch("fubon_agent.api.fubon_api.feedback_execution_result")
    def test_on_filled_sends_feedback_for_our_futures(self, mock_fb):
        agent = make_agent()
        agent.agent_id = "test-agent"
        agent.account_id = "617725"
        agent.agent_account_mapping = {"test-agent": "617725"}
        fut_fill = MagicMock()
        fut_fill.account = "617725"
        fut_fill.order_type = "FutOpt"
        fut_fill.symbol = "TMFH6"
        fut_fill.stock_no = None
        fut_fill.market_type = "Future"
        agent._on_filled(None, fut_fill)
        mock_fb.assert_called_once()


class TestReconnect(unittest.TestCase):
    def test_on_event_disconnect_code_flips_connected_flag(self):
        agent = make_agent()
        agent._connected = True
        agent._on_event(None, {"code": "300"})
        self.assertFalse(agent._connected)

    def test_on_event_accepts_code_as_first_arg(self):
        """Fubon reconnect sample uses on_event(code, content)."""
        agent = make_agent()
        agent._connected = True
        agent._on_event("301", "pong timeout")
        self.assertFalse(agent._connected)

    def test_on_event_api_key_revoked_marks_dead(self):
        agent = make_agent()
        agent._connected = True
        agent._on_event("304", "api key revoked")
        self.assertFalse(agent._connected)

    def test_on_event_unrelated_code_keeps_connected_flag(self):
        agent = make_agent()
        agent._connected = True
        agent._on_event(None, {"code": "100"})
        self.assertTrue(agent._connected)

    def test_on_event_401_user_def_does_not_mark_session_dead(self):
        agent = make_agent()
        agent._connected = True
        agent.trace_id = "TXF 1.3.2m-MXFI6"
        agent._last_user_def = "TXF132mMXFI6"
        agent._on_event(
            "401",
            "[委託單資訊] 自訂欄位包含無效字元[ ..---_-]，已清空該欄位；請使用英數字 (a-z, A-Z, 0-9)。",
        )
        self.assertTrue(agent._connected)

    @patch("fubon_agent.api.fubon_api.logger")
    def test_on_event_401_logs_user_def_context(self, mock_logger):
        agent = make_agent()
        agent.trace_id = "TXF 1.3.2m-MXFI6-small-roger_fubon-1787250602929"
        agent._last_user_def = "TXF132mMXFI6smallrogerfubon1787250602929"
        agent._on_event(
            "401",
            "[委託單資訊] 自訂欄位包含無效字元[ ..---_-]，已清空該欄位",
        )
        warning_text = " ".join(
            str(c.args[0]) if c.args else str(c)
            for c in mock_logger.warning.call_args_list
        )
        self.assertIn("user_def rejected", warning_text)
        self.assertIn("last_user_def=", warning_text)
        self.assertIn(agent._last_user_def, warning_text)
        self.assertIn(agent.trace_id, warning_text)

    @patch("fubon_agent.api.fubon_api.logger")
    def test_on_event_400_length_does_not_log_401_rejected(self, mock_logger):
        """Live 2026-08-21 21:30: code 400 length-truncate was logged as 401 reject."""
        agent = make_agent()
        agent._connected = True
        agent.trace_id = "TXF 1.3.2m-MXFI6"
        agent._last_user_def = "TXF132mMXF"
        agent._on_event(
            "400",
            "[委託單資訊] 自訂欄位長度超過10位元，您的文字[TXF132mMXFI6smallrogerfubon1787320802859]，"
            "系統將進行自動截取；請檢視自訂欄位的長度。",
        )
        self.assertTrue(agent._connected)
        warning_text = " ".join(
            str(c.args[0]) if c.args else str(c)
            for c in mock_logger.warning.call_args_list
        )
        info_text = " ".join(
            str(c.args[0]) if c.args else str(c)
            for c in mock_logger.info.call_args_list
        )
        self.assertNotIn("user_def rejected", warning_text)
        self.assertIn("user_def truncated", info_text)

    @patch.object(OrderAgent, "_do_login")
    def test_reconnect_logs_out_and_relogins(self, mock_do_login):
        agent = make_agent()
        sdk = agent.sdk
        agent.reconnect()
        sdk.logout.assert_called_once()
        self.assertIsNone(agent.sdk)  # cleared by _safe_reset_sdk before re-login
        mock_do_login.assert_called_once()

    @patch.object(OrderAgent, "_do_login")
    def test_concurrent_reconnect_second_caller_waits_without_double_login(
        self, mock_do_login
    ):
        agent = make_agent()
        started = threading.Event()
        release_first = threading.Event()

        def slow_login():
            started.set()
            release_first.wait(timeout=2)

        mock_do_login.side_effect = slow_login

        t1 = threading.Thread(target=agent.reconnect)
        t1.start()
        self.assertTrue(started.wait(timeout=1))
        t2 = threading.Thread(target=agent.reconnect)
        t2.start()
        # Give t2 time to block on the reconnect lock
        time.sleep(0.05)
        release_first.set()
        t1.join(timeout=2)
        t2.join(timeout=2)
        self.assertEqual(mock_do_login.call_count, 1)

    def test_get_or_create_agent_uses_ensure_logged_in(self):
        fubon_api_module._singleton_agent = None
        try:
            with patch.object(OrderAgent, "ensure_logged_in") as mock_ensure, patch.object(
                OrderAgent, "__init__", return_value=None
            ):
                # Manually craft a half-init singleton like production path
                agent = OrderAgent.__new__(OrderAgent)
                agent._connected = False
                agent.sdk = None
                fubon_api_module._singleton_agent = agent
                out = fubon_api_module.get_or_create_agent()
                self.assertIs(out, agent)
                mock_ensure.assert_called_once()
        finally:
            fubon_api_module._singleton_agent = None


class TestRateLimiter(unittest.TestCase):
    def test_limiter_throttles_calls_beyond_the_configured_rate(self):
        limiter = RateLimiter(max_calls=5, period=0.2)
        start = time.monotonic()
        for _ in range(6):
            limiter.acquire()
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.2)


if __name__ == "__main__":
    unittest.main()


class TestFubonNeo250EmptyShape(unittest.TestCase):
    """SDK >= 2.5.0: no rows => is_success=True, data=[] (was is_success=False)."""

    def test_unwrap_success_with_empty_list(self):
        agent = make_agent()
        raw = MagicMock(is_success=True, message=None, data=[])
        self.assertEqual(agent._unwrap_sdk_list(raw), [])

    def test_has_open_interest_success_with_empty_lists(self):
        agent = make_agent()
        agent.sdk.futopt_accounting.query_single_position.return_value = MagicMock(
            is_success=True, message=None, data=[]
        )
        agent.sdk.futopt.get_order_results.return_value = MagicMock(
            is_success=True, message=None, data=[]
        )

        response, trades, positions = agent._has_open_interest("TXFL6")

        self.assertTrue(response["success"])
        self.assertEqual(positions, [])
        self.assertEqual(trades, [])

    def test_mayday_success_with_empty_book_is_noop(self):
        agent = make_agent()
        agent.sdk.futopt_accounting.query_single_position.return_value = MagicMock(
            is_success=True, message=None, data=[]
        )
        agent.sdk.futopt.get_order_results.return_value = MagicMock(
            is_success=True, message=None, data=[]
        )

        results = agent._mayday_futures("TXFL6")

        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["success"])
        agent.sdk.futopt.place_order.assert_not_called()


class TestFubonNeoVersionCheck(unittest.TestCase):
    def _check(self, version):
        with patch("importlib.metadata.version", return_value=version):
            return check_fubon_neo_version()

    def test_250_and_newer_ok(self):
        for v in ("2.5.0", "2.5.1", "2.10.0", "3.0.0"):
            self.assertEqual(self._check(v), (v, True), msg=v)

    def test_older_warns_but_does_not_raise(self):
        for v in ("2.2.8", "2.4.0", "2.4.9"):
            self.assertEqual(self._check(v), (v, False), msg=v)

    def test_missing_package_does_not_raise(self):
        with patch("importlib.metadata.version", side_effect=importlib.metadata.PackageNotFoundError("fubon-neo")):
            self.assertEqual(check_fubon_neo_version(), (None, False))
