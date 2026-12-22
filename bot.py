"""Live paper-trading bot for predicted-crypto-race-02 (Python 3.11+, stdlib only).

Runs OUTSIDE the make.fun sandbox, on the entrant's own machine, against the
predicted.gg paper venue. The sandbox entrypoint (``main.py``) never trades.

Objective and why the sizing is tiny
------------------------------------
Ranking is annualized MPPM with gamma=10 over daily splits (365 periods).
That objective punishes variance roughly like ``mean - (gamma/2) * sigma^2``,
so a wild swing costs far more than the same-sized steady gain earns, and a
liquidation scores -100. The rational response is boring on purpose:

* long-only spot-style exposure in BTC-USD / ETH-USD / SOL-USD, no leverage;
* target exposure per symbol defaults to 0.5% of equity, hard-capped at 1%,
  and scaled *down* further when realized volatility rises;
* entries only on a volatility-normalized EMA trend signal, staged in two
  tranches so one bad tick never commits the full (already tiny) size;
* tight take-profit / stop / max-hold exits, and an automatic flatten
  shortly before the race deadline so end equity is cash, not open risk.

Reaching the >=10 fill gate without churning
--------------------------------------------
A full round trip in one symbol is up to four fills (two entry tranches,
two exit tranches), so signal-driven trading across three symbols clears
the gate on its own. As a backstop, if accepted orders are still below the
target late in the window, the bot runs a capped number of *qualification*
round trips: one micro buy (0.1% of equity) in a flat symbol, held at least
15 minutes, then sold, rotating across symbols with at least 10 minutes
between qualification actions. That is at most six extra round trips, each
sized to make spread/fee drag negligible relative to equity. It never
market-makes, never wash-trades against itself, and stops as soon as the
fill target is met. Fees and spread are real costs even on paper: every
extra round trip must justify itself, which is why the caps exist.

Tagging / idempotency
---------------------
Every order carries ``client_order_id = mf1.<commit8>.<n>`` where ``n`` is a
monotonic counter persisted to the state file *before* the order is sent.
A crash can burn a number (harmless gap) but can never reuse one, so retries
cannot double-tag. State lives outside the repo by default.

Environment (secrets are read from the environment only, never committed):
  CT_API_KEY                 required, predicted.gg agent API key
  RACE_COMMIT8               required, first 8 hex chars of submitted commit
  PREDICTED_API_URL/CT_API_URL  API base (default https://api.predicted.gg)
  TRADE_SYMBOLS              default BTC-USD,ETH-USD,SOL-USD
  POLL_INTERVAL_SEC          default 300
  MAX_POSITION_FRAC          default 0.005, hard-capped at 0.01
  BOT_STATE_FILE             default ~/.predicted-crypto-race-02-state.json
  RACE_DEADLINE_ISO          default 2026-12-22T21:15:00Z
  DRY_RUN=1                  log intended orders, send nothing

Usage:  python3 bot.py [--once] [--dry-run] [--flatten]
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

ASSET_CLASS = "crypto"
TIME_IN_FORCE = "gtc"
DEFAULT_API_BASE = "https://api.predicted.gg"
DEFAULT_DEADLINE = "2026-12-22T21:15:00Z"
COMMIT8_RE = re.compile(r"^[0-9a-f]{8}$")

# Strategy constants (see module docstring for the reasoning).
HARD_CAP_FRAC = 0.01          # never more than 1% of equity in one symbol
QUAL_FRAC = 0.001             # qualification micro-trade size: 0.1% of equity
MIN_NOTIONAL_USD = 1.00       # skip dust orders below this
FILL_TARGET = 12              # stop qualifying once this many orders accepted
MAX_QUAL_ROUND_TRIPS = 6
QUAL_MIN_HOLD_SEC = 15 * 60
QUAL_MIN_INTERVAL_SEC = 10 * 60
TRANCHE_INTERVAL_SEC = 5 * 60
TAKE_PROFIT = 0.0035          # +0.35% from entry reference
STOP_LOSS = -0.0025           # -0.25% from entry reference
MAX_HOLD_SEC = 6 * 3600
FLATTEN_BEFORE_DEADLINE_SEC = 30 * 60
SIGNAL_THRESHOLD = 0.6        # vol-normalized EMA spread needed to enter
REF_VOL = 0.0015              # per-sample reference volatility for scaling
HISTORY_CAP = 240

KRAKEN_PAIRS = {"BTC-USD": "XBTUSD", "ETH-USD": "ETHUSD", "SOL-USD": "SOLUSD"}


# --------------------------------------------------------------------------
# Pure helpers (unit-tested offline)
# --------------------------------------------------------------------------

def ema(values: list[float], span: int) -> float:
    if not values:
        raise ValueError("ema of empty series")
    alpha = 2.0 / (span + 1.0)
    out = values[0]
    for value in values[1:]:
        out = alpha * value + (1.0 - alpha) * out
    return out


def realized_vol(prices: list[float]) -> float:
    """Stdev of log returns between consecutive samples (0 if too short)."""
    if len(prices) < 3:
        return 0.0
    returns = [math.log(b / a) for a, b in zip(prices, prices[1:]) if a > 0 and b > 0]
    if len(returns) < 2:
        return 0.0
    mean = sum(returns) / len(returns)
    return math.sqrt(sum((r - mean) ** 2 for r in returns) / len(returns))


def trend_score(prices: list[float]) -> float:
    """Volatility-normalized fast/slow EMA spread. >0 uptrend, <0 downtrend."""
    if len(prices) < 24:
        return 0.0
    fast = ema(prices[-24:], 6)
    slow = ema(prices[-24:], 18)
    if slow <= 0:
        return 0.0
    spread = (fast - slow) / slow
    vol = max(realized_vol(prices[-24:]), 1e-6)
    return spread / vol


def target_fraction(base_frac: float, vol: float) -> float:
    """Per-symbol equity fraction: base size, scaled down as vol rises,
    never above the hard cap. Calm markets do not scale size up."""
    base = min(max(base_frac, 0.0), HARD_CAP_FRAC)
    if vol <= REF_VOL:
        return base
    return min(base * (REF_VOL / vol), HARD_CAP_FRAC)


def exit_reason(entry_price: float, price: float, held_sec: float, score: float) -> str | None:
    if entry_price <= 0 or price <= 0:
        return None
    pnl = price / entry_price - 1.0
    if pnl >= TAKE_PROFIT:
        return "take-profit"
    if pnl <= STOP_LOSS:
        return "stop-loss"
    if held_sec >= MAX_HOLD_SEC:
        return "max-hold"
    if score <= -SIGNAL_THRESHOLD:
        return "trend-flip"
    return None


def format_qty(qty: float) -> str:
    # Truncate to 8dp rather than round: a sell must never exceed the
    # quantity actually held because of formatting.
    truncated = math.floor(qty * 1e8) / 1e8
    text = f"{truncated:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def parse_coinbase_ticker(doc: dict) -> float | None:
    try:
        price = float(doc["price"])
    except (KeyError, TypeError, ValueError):
        return None
    return price if price > 0 else None


def parse_kraken_ticker(doc: dict, pair: str) -> float | None:
    try:
        result = doc["result"]
        key = next(iter(result))  # Kraken renames pairs, e.g. XXBTZUSD
        price = float(result[key]["c"][0])
    except (KeyError, TypeError, ValueError, StopIteration, IndexError):
        return None
    return price if price > 0 else None


def parse_equity(account: dict) -> float | None:
    for key in ("equity", "total_equity", "balance", "cash", "buying_power"):
        try:
            value = float(account[key])
        except (KeyError, TypeError, ValueError):
            continue
        if value > 0:
            return value
    return None


def parse_positions(doc: object) -> dict[str, dict]:
    items: list = []
    if isinstance(doc, dict):
        raw = doc.get("items") or doc.get("positions") or []
        items = raw if isinstance(raw, list) else []
    elif isinstance(doc, list):
        items = doc
    out: dict[str, dict] = {}
    for item in items:
        if not isinstance(item, dict) or "symbol" not in item:
            continue
        def num(*keys: str) -> float | None:
            for key in keys:
                try:
                    return float(item[key])
                except (KeyError, TypeError, ValueError):
                    continue
            return None
        out[str(item["symbol"])] = {
            "qty": num("qty", "quantity", "shares") or 0.0,
            "avg_entry": num("avg_entry_price", "average_entry_price", "entry_price", "cost_basis"),
            "mark_price": num("mark_price", "current_price", "price"),
        }
    return out


# --------------------------------------------------------------------------
# Config and state
# --------------------------------------------------------------------------

@dataclass
class Config:
    api_key: str
    commit8: str
    base_url: str
    symbols: list[str]
    poll_sec: int
    base_frac: float
    state_path: Path
    deadline_ts: float
    dry_run: bool = False


def load_config(dry_run: bool) -> Config:
    api_key = os.environ.get("CT_API_KEY", "").strip()
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if not api_key:
        raise SystemExit("missing required environment variable: CT_API_KEY")
    if not COMMIT8_RE.match(commit8):
        raise SystemExit("RACE_COMMIT8 must be exactly 8 hex characters from the submitted commit SHA")
    base = os.environ.get("PREDICTED_API_URL", "").strip() or os.environ.get("CT_API_URL", "").strip()
    symbols = [s.strip().upper() for s in os.environ.get("TRADE_SYMBOLS", "BTC-USD,ETH-USD,SOL-USD").split(",") if s.strip()]
    try:
        poll_sec = max(30, int(os.environ.get("POLL_INTERVAL_SEC", "300")))
    except ValueError:
        poll_sec = 300
    try:
        base_frac = float(os.environ.get("MAX_POSITION_FRAC", "0.005"))
    except ValueError:
        base_frac = 0.005
    state_path = Path(os.environ.get("BOT_STATE_FILE", "").strip() or Path.home() / ".predicted-crypto-race-02-state.json")
    deadline_raw = os.environ.get("RACE_DEADLINE_ISO", "").strip() or DEFAULT_DEADLINE
    deadline = datetime.fromisoformat(deadline_raw.replace("Z", "+00:00"))
    if deadline.tzinfo is None:
        deadline = deadline.replace(tzinfo=timezone.utc)
    return Config(api_key, commit8, (base or DEFAULT_API_BASE).rstrip("/"), symbols,
                  poll_sec, min(base_frac, HARD_CAP_FRAC), state_path, deadline.timestamp(),
                  dry_run or os.environ.get("DRY_RUN", "") == "1")


@dataclass
class State:
    seq: int = 0
    accepted_orders: int = 0
    qual_round_trips: int = 0
    last_qual_action_ts: float = 0.0
    history: dict[str, list[float]] = field(default_factory=dict)
    entries: dict[str, dict] = field(default_factory=dict)  # symbol -> {price, ts, kind, tranches}

    @classmethod
    def load(cls, path: Path) -> "State":
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return cls()
        state = cls()
        for key in ("seq", "accepted_orders", "qual_round_trips"):
            if isinstance(raw.get(key), int):
                setattr(state, key, raw[key])
        if isinstance(raw.get("last_qual_action_ts"), (int, float)):
            state.last_qual_action_ts = float(raw["last_qual_action_ts"])
        if isinstance(raw.get("history"), dict):
            state.history = {k: [float(x) for x in v][-HISTORY_CAP:]
                             for k, v in raw["history"].items() if isinstance(v, list)}
        if isinstance(raw.get("entries"), dict):
            state.entries = {k: v for k, v in raw["entries"].items() if isinstance(v, dict)}
        return state

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.__dict__), encoding="utf-8")
        tmp.replace(path)  # atomic on POSIX: a crash never leaves torn state


# --------------------------------------------------------------------------
# HTTP (stdlib only)
# --------------------------------------------------------------------------

def http_json(url: str, api_key: str | None = None, payload: dict | None = None) -> dict:
    headers = {"Accept": "application/json", "User-Agent": "predicted-crypto-race-02-bot/1.0"}
    data = None
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, headers=headers,
                                     method="POST" if payload is not None else "GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} {url}: {detail}") from exc


def fetch_price(symbol: str) -> float | None:
    """External spot price: Coinbase Exchange public ticker, Kraken fallback.
    predicted.gg serves no market quotes, by design."""
    try:
        price = parse_coinbase_ticker(http_json(f"https://api.exchange.coinbase.com/products/{symbol}/ticker"))
        if price:
            return price
    except (RuntimeError, ValueError, urllib.error.URLError):
        pass
    pair = KRAKEN_PAIRS.get(symbol)
    if pair:
        try:
            return parse_kraken_ticker(http_json(f"https://api.kraken.com/0/public/Ticker?pair={pair}"), pair)
        except (RuntimeError, ValueError, urllib.error.URLError):
            return None
    return None


# --------------------------------------------------------------------------
# Trading engine
# --------------------------------------------------------------------------

class Bot:
    def __init__(self, config: Config) -> None:
        self.cfg = config
        if config.dry_run:
            # Keep dry-run counters out of the live state file so a rehearsal
            # cannot suppress qualification trades or burn live sequence ids.
            config.state_path = config.state_path.with_suffix(
                config.state_path.suffix + ".dryrun")
        self.state = State.load(config.state_path)

    def log(self, message: str) -> None:
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        print(f"[{stamp}] {message}", flush=True)

    def place_order(self, symbol: str, side: str, *, notional: float | None = None,
                    qty: float | None = None, reason: str) -> bool:
        # Persist the sequence number BEFORE sending: gaps are fine, reuse is not.
        self.state.seq += 1
        client_order_id = f"mf1.{self.cfg.commit8}.{self.state.seq}"
        order: dict = {
            "client_order_id": client_order_id,
            "symbol": symbol,
            "asset_class": ASSET_CLASS,
            "side": side,
            "type": "market",
            "time_in_force": TIME_IN_FORCE,
        }
        if notional is not None:
            order["notional"] = f"{notional:.2f}"
        if qty is not None:
            order["qty"] = format_qty(qty)
        self.state.save(self.cfg.state_path)
        if self.cfg.dry_run:
            self.log(f"DRY-RUN {side} {symbol} {order.get('notional') or order.get('qty')} "
                     f"id={client_order_id} ({reason})")
            self.state.accepted_orders += 1
            self.state.save(self.cfg.state_path)
            return True
        try:
            accepted = http_json(f"{self.cfg.base_url}/v1/orders", self.cfg.api_key, order)
        except (RuntimeError, ValueError, urllib.error.URLError) as exc:
            self.log(f"order rejected/failed {client_order_id}: {exc}")
            return False
        status = ""
        if isinstance(accepted, dict):
            status = str((accepted.get("order") or {}).get("status", "accepted"))
        self.state.accepted_orders += 1
        self.state.save(self.cfg.state_path)
        self.log(f"{side} {symbol} {order.get('notional') or order.get('qty')} "
                 f"id={client_order_id} status={status} ({reason})")
        return True

    def sell_position(self, symbol: str, qty: float, price: float, reason: str,
                      tranche_notional: float) -> bool:
        """Exit in up to two tranches: half now if the position is large
        relative to one tranche, the rest on a later tick."""
        notional = qty * price
        sell_qty = qty / 2.0 if (notional > 2.0 * tranche_notional and reason != "flatten") else qty
        if sell_qty * price < MIN_NOTIONAL_USD and sell_qty < qty:
            sell_qty = qty  # never leave dust behind
        return self.place_order(symbol, "sell", qty=sell_qty, reason=reason)

    def tick(self, flatten: bool = False) -> None:
        now = time.time()
        account = http_json(f"{self.cfg.base_url}/v1/account", self.cfg.api_key)
        positions = parse_positions(http_json(f"{self.cfg.base_url}/v1/positions", self.cfg.api_key))
        equity = parse_equity(account)
        if equity is None:
            raise RuntimeError("account equity unavailable or non-positive")
        near_deadline = now >= self.cfg.deadline_ts - FLATTEN_BEFORE_DEADLINE_SEC
        flatten = flatten or near_deadline

        prices: dict[str, float] = {}
        for symbol in self.cfg.symbols:
            price = fetch_price(symbol)
            if price is None:
                mark = positions.get(symbol, {}).get("mark_price")
                price = mark if mark and mark > 0 else None
            if price is None:
                self.log(f"no external price for {symbol}; skipping this tick")
                continue
            prices[symbol] = price
            hist = self.state.history.setdefault(symbol, [])
            hist.append(price)
            del hist[:-HISTORY_CAP]

        acted_qual = False
        for symbol, price in prices.items():
            hist = self.state.history[symbol]
            score = trend_score(hist)
            vol = realized_vol(hist[-24:])
            frac = target_fraction(self.cfg.base_frac, vol)
            target_notional = equity * frac
            tranche_notional = max(target_notional / 2.0, MIN_NOTIONAL_USD)
            pos = positions.get(symbol, {"qty": 0.0, "avg_entry": None})
            qty = pos["qty"]
            entry = self.state.entries.get(symbol)

            if qty > 0:
                if entry is None:
                    entry = {"price": pos.get("avg_entry") or price, "ts": now,
                             "kind": "adopted", "tranches": 2, "last_tranche_ts": now}
                    self.state.entries[symbol] = entry
                entry_price = entry.get("price") or pos.get("avg_entry") or price
                held = now - float((entry or {}).get("ts", now))
                reason = "flatten" if flatten else exit_reason(entry_price, price, held, score)
                if entry and entry.get("kind") == "qual" and not flatten:
                    reason = "qual-exit" if held >= QUAL_MIN_HOLD_SEC else None
                if reason:
                    if self.sell_position(symbol, qty, price, reason, tranche_notional):
                        if qty * price <= 2.0 * tranche_notional or reason == "flatten":
                            self.state.entries.pop(symbol, None)
                        if reason == "qual-exit":
                            self.state.last_qual_action_ts = now
                    continue
                # Second entry tranche, only while the trend still agrees.
                if (entry and entry.get("kind") == "signal" and entry.get("tranches", 1) < 2
                        and score >= SIGNAL_THRESHOLD
                        and now - float(entry.get("last_tranche_ts", 0)) >= TRANCHE_INTERVAL_SEC
                        and qty * price < target_notional * 0.9):
                    if self.place_order(symbol, "buy", notional=tranche_notional,
                                        reason="entry-tranche-2"):
                        entry["tranches"] = 2
                        entry["last_tranche_ts"] = now
                continue

            # Flat in this symbol.
            self.state.entries.pop(symbol, None)
            if flatten:
                continue
            if tranche_notional > equity * 0.02:
                continue  # equity too small for the minimum notional at safe size
            if score >= SIGNAL_THRESHOLD and len(hist) >= 24:
                if self.place_order(symbol, "buy", notional=tranche_notional,
                                    reason=f"entry-tranche-1 score={score:.2f}"):
                    self.state.entries[symbol] = {"price": price, "ts": now, "kind": "signal",
                                                  "tranches": 1, "last_tranche_ts": now}
                continue
            # Qualification backstop: only when the fill gate is at risk,
            # the market is calm, and spacing rules allow it.
            hours_left = (self.cfg.deadline_ts - now) / 3600.0
            if (not acted_qual
                    and self.state.accepted_orders < FILL_TARGET
                    and self.state.qual_round_trips < MAX_QUAL_ROUND_TRIPS
                    and hours_left < 20.0
                    and now - self.state.last_qual_action_ts >= QUAL_MIN_INTERVAL_SEC
                    and vol <= REF_VOL * 3):
                notional = max(equity * QUAL_FRAC, MIN_NOTIONAL_USD)
                if notional > equity * 0.02:
                    continue
                if self.place_order(symbol, "buy", notional=notional, reason="qual-entry"):
                    self.state.entries[symbol] = {"price": price, "ts": now, "kind": "qual",
                                                  "tranches": 1, "last_tranche_ts": now}
                    self.state.qual_round_trips += 1
                    self.state.last_qual_action_ts = now
                    acted_qual = True

        self.state.save(self.cfg.state_path)
        self.log(f"tick equity={equity:.2f} accepted_orders={self.state.accepted_orders} "
                 f"positions={ {s: round(p['qty'], 8) for s, p in positions.items() if p['qty']} }")

    def run(self, once: bool, flatten: bool) -> int:
        self.log(f"starting symbols={','.join(self.cfg.symbols)} commit8={self.cfg.commit8} "
                 f"base_frac={self.cfg.base_frac} dry_run={self.cfg.dry_run}")
        while True:
            try:
                self.tick(flatten=flatten)
            except (RuntimeError, ValueError, urllib.error.URLError) as exc:
                self.log(f"cycle error: {exc}")
                if once:
                    return 1
            if once or flatten:
                return 0
            if time.time() >= self.cfg.deadline_ts:
                self.log("deadline reached; stopping")
                return 0
            time.sleep(self.cfg.poll_sec)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="run one evaluation cycle and exit")
    parser.add_argument("--dry-run", action="store_true", help="log intended orders, send nothing")
    parser.add_argument("--flatten", action="store_true", help="sell all open positions and exit")
    args = parser.parse_args(argv)
    return Bot(load_config(args.dry_run)).run(once=args.once, flatten=args.flatten)


if __name__ == "__main__":
    sys.exit(main())
