"""Unit tests for TXF/MXF/TMF open-interest product matching (Fubon port)."""

import unittest

from fubon_agent.api.fubon_api import (
    is_index_futures_code,
    is_index_futures_family,
)


class TestIndexFuturesFamily(unittest.TestCase):
    def test_roots_and_contracts(self) -> None:
        for p in (
            "TXF",
            "MXF",
            "TMF",
            "TXFH6",
            "MXFR1",
            "TMFR2",
            "TXF202608",
            "txfh6",
        ):
            self.assertTrue(is_index_futures_family(p), p)

    def test_non_family(self) -> None:
        for p in ("", "2330", "BRF", "TX", "MX", "TM", "__ALL__"):
            self.assertFalse(is_index_futures_family(p), p)


class TestIndexFuturesCode(unittest.TestCase):
    def test_order_roots(self) -> None:
        for code in ("TXFH6", "MXFH6", "TMFH6", "TXFR1", "MXFR2", "TMFR1", "TXF"):
            self.assertTrue(is_index_futures_code(code), code)

    def test_accounting_symbols(self) -> None:
        for code in ("FITX", "FIMTX", "FITM", "fitx", "fimtx"):
            self.assertTrue(is_index_futures_code(code), code)

    def test_non_family_codes(self) -> None:
        for code in ("", "BRF", "2330", "FIT", "FI", "TX", "STOCK"):
            self.assertFalse(is_index_futures_code(code), code)


if __name__ == "__main__":
    unittest.main()
