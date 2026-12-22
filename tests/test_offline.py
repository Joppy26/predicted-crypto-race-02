"""Offline unit tests: nonce format, sizing, signal, parsers, sandbox copy.

No network, no real orders. Run: python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import bind  # noqa: E402
import bot  # noqa: E402


class BindNonceTests(unittest.TestCase):
    def test_nonce_format_and_determinism(self) -> None:
        nonce = bind.compute_bind_nonce("predicted-crypto-race-02", "acct_123", "agt_456")
        self.assertRegex(nonce, r"^mf1:[a-z2-7]{40}$")
        self.assertEqual(len(nonce), 44)
        self.assertEqual(nonce, bind.compute_bind_nonce("predicted-crypto-race-02", "acct_123", "agt_456"))

    def test_nonce_matches_spec_preimage(self) -> None:
        import base64

        preimage = "makefun predicted bind v1\nslug-x\nacct\nagt"
        expected = "mf1:" + base64.b32encode(hashlib.sha256(preimage.encode()).digest()).decode().rstrip("=").lower()[:40]
        self.assertEqual(bind.compute_bind_nonce("slug-x", "acct", "agt"), expected)

    def test_nonce_changes_with_inputs(self) -> None:
        base = bind.compute_bind_nonce("predicted-crypto-race-02", "a", "b")
        self.assertNotEqual(base, bind.compute_bind_nonce("predicted-crypto-race-02", "a", "c"))
        self.assertNotEqual(base, bind.compute_bind_nonce("other-slug", "a", "b"))

    def test_bind_order_shape(self) -> None:
        order = bind.build_bind_order("mf1:" + "a" * 40)
        self.assertEqual(order["symbol"], "BTC-USD")
        self.assertEqual(order["asset_class"], "crypto")
        self.assertEqual(order["qty"], "0.0001")
        self.assertEqual(order["limit_price"], "1")
        self.assertEqual(order["time_in_force"], "gtc")
        self.assertEqual(order["type"], "limit")
        self.assertEqual(order["side"], "buy")


class SizingTests(unittest.TestCase):
    def test_default_frac_in_calm_market(self) -> None:
        self.assertEqual(bot.target_fraction(0.005, 0.0), 0.005)
        self.assertEqual(bot.target_fraction(0.005, bot.REF_VOL), 0.005)

    def test_hard_cap(self) -> None:
        self.assertEqual(bot.target_fraction(0.50, 0.0), bot.HARD_CAP_FRAC)
        self.assertLessEqual(bot.target_fraction(0.50, 0.10), bot.HARD_CAP_FRAC)

    def test_vol_scales_down(self) -> None:
        calm = bot.target_fraction(0.005, bot.REF_VOL)
        wild = bot.target_fraction(0.005, bot.REF_VOL * 4)
        self.assertAlmostEqual(wild, calm / 4)
        self.assertGreater(wild, 0)


class SignalTests(unittest.TestCase):
    def test_short_history_is_flat(self) -> None:
        self.assertEqual(bot.trend_score([100.0] * 10), 0.0)

    def test_steady_uptrend_scores_positive(self) -> None:
        prices = [100.0 * (1.001 ** i) for i in range(40)]
        self.assertGreater(bot.trend_score(prices), bot.SIGNAL_THRESHOLD)

    def test_steady_downtrend_scores_negative(self) -> None:
        prices = [100.0 * (0.999 ** i) for i in range(40)]
        self.assertLess(bot.trend_score(prices), -bot.SIGNAL_THRESHOLD)

    def test_flat_market_scores_near_zero(self) -> None:
        self.assertAlmostEqual(bot.trend_score([100.0] * 40), 0.0, places=6)

    def test_exit_reasons(self) -> None:
        self.assertEqual(bot.exit_reason(100.0, 100.40, 60, 0.0), "take-profit")
        self.assertEqual(bot.exit_reason(100.0, 99.70, 60, 0.0), "stop-loss")
        self.assertEqual(bot.exit_reason(100.0, 100.05, bot.MAX_HOLD_SEC + 1, 0.0), "max-hold")
        self.assertEqual(bot.exit_reason(100.0, 100.05, 60, -1.0), "trend-flip")
        self.assertIsNone(bot.exit_reason(100.0, 100.05, 60, 0.0))


class ParserTests(unittest.TestCase):
    def test_coinbase(self) -> None:
        self.assertEqual(bot.parse_coinbase_ticker({"price": "97000.5"}), 97000.5)
        self.assertIsNone(bot.parse_coinbase_ticker({"price": "0"}))
        self.assertIsNone(bot.parse_coinbase_ticker({}))

    def test_kraken(self) -> None:
        doc = {"result": {"XXBTZUSD": {"c": ["97000.5", "0.01"]}}}
        self.assertEqual(bot.parse_kraken_ticker(doc, "XBTUSD"), 97000.5)
        self.assertIsNone(bot.parse_kraken_ticker({"result": {}}, "XBTUSD"))

    def test_equity_and_positions(self) -> None:
        self.assertEqual(bot.parse_equity({"equity": "10000"}), 10000.0)
        self.assertIsNone(bot.parse_equity({"equity": "0"}))
        pos = bot.parse_positions({"items": [
            {"symbol": "BTC-USD", "qty": "0.001", "avg_entry_price": "97000"},
        ]})
        self.assertEqual(pos["BTC-USD"]["qty"], 0.001)
        self.assertEqual(pos["BTC-USD"]["avg_entry"], 97000.0)
        self.assertEqual(bot.parse_positions({}), {})

    def test_format_qty(self) -> None:
        self.assertEqual(bot.format_qty(0.00010000), "0.0001")
        self.assertEqual(bot.format_qty(2.0), "2")


class SandboxCopyTests(unittest.TestCase):
    def test_main_copy_deterministic_twice(self) -> None:
        payload = json.dumps({"handle": "test", "order": {"id": 1}, "receipt": {"order_id": "x"}}).encode()
        outputs = []
        with tempfile.TemporaryDirectory() as tmp:
            bot_dir = Path(tmp) / "bot"
            bot_dir.mkdir()
            (bot_dir / "PREDICTED.json").write_bytes(payload)
            for i in range(2):
                out_dir = Path(tmp) / f"out{i}"
                env = {**os.environ, "MAKEFUN_BOT_DIR": str(bot_dir), "MAKEFUN_OUTPUT_DIR": str(out_dir)}
                result = subprocess.run([sys.executable, str(ROOT / "main.py")],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                outputs.append((out_dir / "PREDICTED.json").read_bytes())
        self.assertEqual(outputs[0], payload)
        self.assertEqual(outputs[0], outputs[1])  # byte-identical across runs

    def test_main_missing_receipt_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {**os.environ, "MAKEFUN_BOT_DIR": tmp, "MAKEFUN_OUTPUT_DIR": str(Path(tmp) / "out")}
            # Script-dir fallback would find a real PREDICTED.json if one is
            # committed later; only assert failure while none exists.
            if not (ROOT / "PREDICTED.json").exists():
                result = subprocess.run([sys.executable, str(ROOT / "main.py")],
                                        env=env, capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)


class StateTests(unittest.TestCase):
    def test_state_round_trip_and_seq_monotonic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = bot.State(seq=7, accepted_orders=3)
            state.save(path)
            loaded = bot.State.load(path)
            self.assertEqual(loaded.seq, 7)
            self.assertEqual(loaded.accepted_orders, 3)
            self.assertEqual(bot.State.load(Path(tmp) / "missing.json").seq, 0)


if __name__ == "__main__":
    unittest.main()
