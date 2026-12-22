#!/usr/bin/env python3
"""Conservative paper-trading bot for the predicted.gg crypto race.

Idea in one line: only lean with a clear 15-minute trend, keep total gross
exposure tiny (max 10% of equity, max 5% per coin), and protect the account
with a drawdown stop and a scheduled flatten before the deadline. This is
an MPPM-style posture with gamma=10: risk aversion is high, so position
sizes stay small relative to equity and shrink further when candles get
wild.

Signals come from Kraken public OHLC (15m). Orders go to predicted.gg.
Standard library only.

Environment:
  PREDICTED_API_KEY  Bearer key for predicted.gg (not needed in dry run)
  RACE_COMMIT8       8-char race commit tag used in client_order_id
  BOT_STATE          path of the JSON state file (default ./bot-state.json)
  BOT_DRY_RUN        "1" = print decisions, send nothing, no key needed

Usage:
  BOT_DRY_RUN=1 python3 bot.py --once
  PREDICTED_API_KEY=... RACE_COMMIT8=abcd1234 python3 bot.py
"""

import argparse
import json
import math
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

PREDICTED_BASE = "https://api.predicted.gg"
KRAKEN_OHLC = "https://api.kraken.com/0/public/OHLC?pair={pair}&interval=15"
BROWSER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Race deadline (UTC). Flattening starts 40 minutes before this.
DEADLINE = datetime(2026, 12, 22, 21, 15, 0, tzinfo=timezone.utc)
FLATTEN_LEAD = timedelta(minutes=40)
LOOP_SECONDS = 15 * 60

GAMMA = 10.0                 # MPPM risk aversion: high = small positions
MAX_GROSS_FRAC = 0.10        # total gross exposure cap, fraction of equity
MAX_ASSET_FRAC = 0.05        # per-asset exposure cap, fraction of equity
DEADBAND_FRAC = 0.0015       # ignore adjustments below 0.15% of equity
MAX_STEP_FRAC = 0.025        # move at most 2.5% of equity per asset per cycle
DRAWDOWN_STOP = 0.025        # flatten + stop if equity falls 2.5% from peak
MIN_FILLS = 12               # race expects at least this many fills
FILL_PUSH_HOURS = 6.0        # start nudging fill count this long before end
DRY_RUN_EQUITY = 10000.0     # assumed equity when dry-running

# predicted.gg expects pair-style symbols with the quote currency attached
# ("ETH-USD", not "ETH"); a bare base ticker is rejected with
# asset_class_mismatch. Every symbol in this bot therefore uses the
# "-USD" form: order payloads, position matching, and min-qty lookups.
ASSETS = {
    "BTC-USD": {"pair": "XBTUSD", "min_qty": 0.00006},
    "ETH-USD": {"pair": "ETHUSD", "min_qty": 0.002},
    "SOL-USD": {"pair": "SOLUSD", "min_qty": 0.05},
}

KNOWN_BASES = {"BTC", "ETH", "SOL"}


def canonical_symbol(raw):
    """Normalise any symbol spelling to the predicted.gg "-USD" form.

    Accepts "ETH", "ETHUSD", "ETH/USD", "ETH-USD" (and XBT for bitcoin)
    and always returns e.g. "ETH-USD" for the coins this bot trades.
    Unknown symbols pass through upper-cased so they simply never match
    ASSETS and are left alone.
    """
    text = str(raw or "").upper().strip().replace("/", "-").replace("_", "-")
    base = text
    if base.endswith("-USD"):
        base = base[: -len("-USD")]
    elif base.endswith("USD") and len(base) > len("USD"):
        base = base[: -len("USD")].rstrip("-")
    if base == "XBT":
        base = "BTC"
    if base in KNOWN_BASES:
        return f"{base}-USD"
    return text


def log(message):
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(f"[{stamp}] {message}", flush=True)


# --------------------------------------------------------------------------
# Small HTTP helper with bounded retries. Returns parsed JSON or None.
# --------------------------------------------------------------------------

def http_json(method, url, api_key=None, payload=None, attempts=3):
    body = None
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/json"}
    if payload is not None:
        body = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    last_error = None
    for attempt in range(attempts):
        request = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=20) as response:
                raw = response.read().decode("utf-8", "replace")
            return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", "replace")[:300]
            except Exception:
                pass
            last_error = f"HTTP {exc.code} {detail}".strip()
            if exc.code < 500 and exc.code != 429:
                break  # client errors will not heal by retrying
        except Exception as exc:  # DNS, timeout, reset, bad JSON, ...
            last_error = f"{type(exc).__name__}: {exc}"
        if attempt + 1 < attempts:
            time.sleep(2 * (attempt + 1))
    log(f"request failed {method} {url.split('?')[0]} -> {last_error}")
    return None


# --------------------------------------------------------------------------
# Persistent state: order counter, equity peak, fill estimate, stop flag.
# --------------------------------------------------------------------------

class State:
    def __init__(self, path, persist=True):
        self.path = path
        # Dry runs keep counters in memory only, so a rehearsal can never
        # inflate the live fill count, equity peak, or order sequence.
        self.persist = persist
        self.next_n = 1
        self.peak_equity = 0.0
        self.fills = 0
        self.stopped = False
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
            self.next_n = int(data.get("next_n", 1))
            self.peak_equity = float(data.get("peak_equity", 0.0))
            self.fills = int(data.get("fills", 0))
            self.stopped = bool(data.get("stopped", False))
        except (OSError, ValueError, TypeError):
            pass  # fresh start

    def save(self):
        if not self.persist:
            return
        data = {
            "next_n": self.next_n,
            "peak_equity": self.peak_equity,
            "fills": self.fills,
            "stopped": self.stopped,
        }
        tmp = self.path + ".tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True)
            os.replace(tmp, self.path)
        except OSError as exc:
            log(f"could not save state {self.path}: {exc}")


# --------------------------------------------------------------------------
# Market data and signal maths
# --------------------------------------------------------------------------

def fetch_closes(pair):
    """Return list of 15m closes from Kraken, oldest first, or []."""
    data = http_json("GET", KRAKEN_OHLC.format(pair=pair))
    if not isinstance(data, dict) or data.get("error"):
        if data:
            log(f"kraken {pair} error: {data.get('error')}")
        return []
    result = data.get("result") or {}
    for key, candles in result.items():
        if key == "last" or not isinstance(candles, list):
            continue
        closes = []
        for candle in candles:
            try:
                closes.append(float(candle[4]))  # [t,o,h,l,c,vwap,vol,n]
            except (TypeError, ValueError, IndexError):
                continue
        return closes
    return []


def ema(values, period):
    if not values:
        return 0.0
    k = 2.0 / (period + 1.0)
    current = values[0]
    for value in values[1:]:
        current = value * k + current * (1.0 - k)
    return current


def realised_vol(closes, window=32):
    """Stdev of log returns over the recent window (per 15m candle)."""
    sample = closes[-(window + 1):]
    if len(sample) < 3:
        return 0.0
    returns = [math.log(b / a) for a, b in zip(sample, sample[1:]) if a > 0 and b > 0]
    if len(returns) < 2:
        return 0.0
    mean = sum(returns) / len(returns)
    variance = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    return math.sqrt(variance)


def target_fraction(closes):
    """Signed target weight for one asset, in [-MAX_ASSET_FRAC, +cap].

    Requires the fast EMA, slow EMA and 24-candle momentum to agree on
    direction; otherwise the target is flat. Size grows with trend
    strength, is divided by gamma-driven caution, and is scaled down
    when recent candle volatility is elevated.
    """
    if len(closes) < 48:
        return 0.0, "not enough candles"
    price = closes[-1]
    fast = ema(closes, 8)
    slow = ema(closes, 21)
    momentum = closes[-1] / closes[-25] - 1.0  # 24 candles = 6 hours
    trend_gap = (fast - slow) / price if price else 0.0

    long_ok = fast > slow and momentum > 0.002 and trend_gap > 0.0005
    short_ok = fast < slow and momentum < -0.002 and trend_gap < -0.0005
    if not long_ok and not short_ok:
        return 0.0, f"no clear trend gap={trend_gap:+.4%} mom24={momentum:+.4%}"

    # Strength 0..1 from trend gap and momentum, then MPPM-flavoured
    # sizing: full cap only for a strong, calm trend.
    strength = min(1.0, abs(trend_gap) / 0.01 * 0.6 + abs(momentum) / 0.04 * 0.4)
    vol = realised_vol(closes)
    # Calm 15m vol is roughly 0.15-0.35%; scale down above that.
    vol_scale = 1.0 if vol <= 0.0035 else max(0.25, 0.0035 / vol)
    size = MAX_ASSET_FRAC * (0.35 + 0.65 * strength) * vol_scale
    size = min(size, MAX_ASSET_FRAC)
    sign = 1.0 if long_ok else -1.0
    note = (
        f"{'long' if long_ok else 'short'} gap={trend_gap:+.4%} "
        f"mom24={momentum:+.4%} vol={vol:.4%} strength={strength:.2f}"
    )
    return sign * size, note


# --------------------------------------------------------------------------
# predicted.gg account / positions / orders
# --------------------------------------------------------------------------

def parse_equity(data):
    if not isinstance(data, dict):
        return None
    for container in (data, data.get("account") or {}, data.get("data") or {}):
        if isinstance(container, dict):
            for field in ("equity", "portfolio_value", "cash", "balance"):
                try:
                    value = float(container[field])
                except (KeyError, TypeError, ValueError):
                    continue
                if value > 0:
                    return value
    return None


def parse_positions(data):
    """Map symbol -> signed quantity (long positive, short negative)."""
    positions = {}
    rows = []
    if isinstance(data, list):
        rows = data
    elif isinstance(data, dict):
        for field in ("positions", "data", "items"):
            if isinstance(data.get(field), list):
                rows = data[field]
                break
    for row in rows:
        if not isinstance(row, dict):
            continue
        # Match positions against the same "-USD" keys used for orders,
        # whatever spelling the API returns for the symbol.
        symbol = canonical_symbol(row.get("symbol"))
        qty = None
        for field in ("qty", "quantity", "position", "size", "amount"):
            try:
                qty = float(row[field])
                break
            except (KeyError, TypeError, ValueError):
                continue
        if not symbol or qty is None:
            continue
        side = str(row.get("side") or "").lower()
        if side == "short" and qty > 0:
            qty = -qty
        positions[symbol] = positions.get(symbol, 0.0) + qty
    return positions


class Trader:
    def __init__(self, api_key, commit8, state, dry_run):
        self.api_key = api_key
        self.commit8 = commit8
        self.state = state
        self.dry_run = dry_run

    def equity_and_positions(self):
        if self.dry_run:
            return DRY_RUN_EQUITY, {}
        account = http_json("GET", f"{PREDICTED_BASE}/v1/account", self.api_key)
        equity = parse_equity(account)
        raw_positions = http_json("GET", f"{PREDICTED_BASE}/v1/positions", self.api_key)
        positions = parse_positions(raw_positions)
        return equity, positions

    def send_order(self, symbol, side, qty):
        """Send one market order. Returns True if accepted (or dry-run)."""
        # Last line of defence: never let a bare ticker reach the payload
        # (or the log), even if a caller passes one.
        symbol = canonical_symbol(symbol)
        qty = round(abs(qty), 8)
        if qty <= 0:
            return False
        client_id = f"mf1.{self.commit8}.{self.state.next_n}"
        self.state.next_n += 1
        self.state.save()
        if self.dry_run:
            log(f"DRY order {client_id} {side} {qty:.8f} {symbol}")
            self.state.fills += 1
            self.state.save()
            return True
        payload = {
            "client_order_id": client_id,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
            "qty": f"{qty:.8f}",
        }
        result = http_json("POST", f"{PREDICTED_BASE}/v1/orders", self.api_key, payload)
        if result is None:
            log(f"order rejected/failed {client_id} {side} {qty:.8f} {symbol}; continuing")
            return False
        self.state.fills += 1
        self.state.save()
        log(f"order accepted {client_id} {side} {qty:.8f} {symbol}")
        return True

    def adjust(self, symbol, delta_notional, price, equity):
        """Move a position by delta_notional dollars (signed)."""
        if price <= 0 or delta_notional == 0:
            return
        side = "buy" if delta_notional > 0 else "sell"
        total_qty = abs(delta_notional) / price
        min_qty = ASSETS[symbol]["min_qty"]
        if total_qty < min_qty:
            total_qty = min_qty
        # Split large adjustments so a single decision can still produce
        # several fills toward the race minimum, without spraying orders.
        chunks = 1
        if abs(delta_notional) > 0.02 * equity:
            chunks = 3
        elif abs(delta_notional) > 0.01 * equity:
            chunks = 2
        per_chunk = round(total_qty / chunks, 8)
        if per_chunk < min_qty:
            chunks = 1
            per_chunk = round(total_qty, 8)
        sent = 0.0
        for index in range(chunks):
            qty = per_chunk if index + 1 < chunks else round(total_qty - sent, 8)
            if qty < min_qty:
                qty = min_qty
            if self.send_order(symbol, side, qty):
                sent += qty

    def flatten(self, positions, prices, reason):
        log(f"flattening ({reason}); positions={positions}")
        for symbol, qty in sorted(positions.items()):
            if abs(qty) < 1e-12 or symbol not in ASSETS:
                continue
            side = "sell" if qty > 0 else "buy"
            remaining = abs(qty)
            min_qty = ASSETS[symbol]["min_qty"]
            # Close in up to three slices; final slice takes the rest
            # even if it is below the usual minimum (it is a close).
            slices = 3 if remaining >= 3 * min_qty else 1
            per_slice = round(remaining / slices, 8)
            sent = 0.0
            for index in range(slices):
                chunk = per_slice if index + 1 < slices else round(remaining - sent, 8)
                if chunk > 0 and self.send_order(symbol, side, chunk):
                    sent += chunk
            log(f"flatten {symbol}: sent {sent:.8f} of {remaining:.8f} @~{prices.get(symbol, 0):.2f}")


# --------------------------------------------------------------------------
# One decision cycle
# --------------------------------------------------------------------------

def run_cycle(trader):
    now = datetime.now(timezone.utc)
    equity, positions = trader.equity_and_positions()
    if equity is None or equity <= 0:
        log("equity unavailable; skipping cycle")
        return False
    state = trader.state
    if equity > state.peak_equity:
        state.peak_equity = equity
        state.save()
    log(f"equity={equity:.2f} peak={state.peak_equity:.2f} fills~{state.fills} positions={positions}")

    prices = {}
    targets = {}
    for symbol, spec in ASSETS.items():
        closes = fetch_closes(spec["pair"])
        if not closes:
            log(f"{symbol}: no Kraken data, holding")
            continue
        prices[symbol] = closes[-1]
        fraction, note = target_fraction(closes)
        targets[symbol] = fraction * equity
        current = positions.get(symbol, 0.0) * closes[-1]
        log(
            f"{symbol} price={closes[-1]:.2f} {note} "
            f"target=${targets[symbol]:+.2f} current=${current:+.2f}"
        )

    # Drawdown guard: protect first, ask questions never.
    if state.peak_equity > 0 and equity < state.peak_equity * (1.0 - DRAWDOWN_STOP):
        log(f"drawdown guard tripped: equity {equity:.2f} vs peak {state.peak_equity:.2f}")
        trader.flatten(positions, prices, "drawdown guard")
        state.stopped = True
        state.save()
        return True

    # Scheduled flatten near the deadline, staged across cycles.
    if now >= DEADLINE - FLATTEN_LEAD:
        if any(abs(q) > 1e-12 for q in positions.values()):
            trader.flatten(positions, prices, "deadline flatten")
        else:
            log("deadline window: already flat")
        return now >= DEADLINE

    if state.stopped:
        log("stopped flag set; not trading")
        return False

    # Enforce the gross cap by scaling every target down together.
    gross = sum(abs(v) for v in targets.values())
    cap = MAX_GROSS_FRAC * equity
    if gross > cap and gross > 0:
        scale = cap / gross
        targets = {k: v * scale for k, v in targets.items()}
        log(f"gross cap: scaled targets by {scale:.3f} to ${cap:.2f}")

    deadband = DEADBAND_FRAC * equity
    for symbol, target in sorted(targets.items()):
        price = prices[symbol]
        current = positions.get(symbol, 0.0) * price
        delta = target - current
        if abs(delta) <= deadband:
            log(f"{symbol}: delta ${delta:+.2f} inside deadband ${deadband:.2f}, no order")
            continue
        # Stage entries/exits: one cycle never moves more than
        # MAX_STEP_FRAC of equity in a single asset, so a sudden signal
        # flip cannot slam the account from flat to full size (or the
        # reverse) in one print. The next cycle continues if warranted.
        step_cap = MAX_STEP_FRAC * equity
        if abs(delta) > step_cap:
            log(f"{symbol}: delta ${delta:+.2f} capped to step ${step_cap:.2f} this cycle")
            delta = math.copysign(step_cap, delta)
        log(f"{symbol}: adjusting by ${delta:+.2f}")
        trader.adjust(symbol, delta, price, equity)

    # Fill-count nudge: if we are short of the minimum late in the race,
    # trim a small slice of an existing position. The next cycle's
    # target comparison naturally rebuilds it if the trend still holds,
    # so exposure stays near target while fills accrue. One trim per
    # cycle at most, and only while genuinely behind pace.
    hours_left = (DEADLINE - now).total_seconds() / 3600.0
    if hours_left <= FILL_PUSH_HOURS and state.fills < MIN_FILLS:
        for symbol in sorted(positions):
            qty = positions[symbol]
            price = prices.get(symbol, 0.0)
            if symbol not in ASSETS or price <= 0 or abs(qty) * price < 0.004 * equity:
                continue
            trim_notional = min(0.002 * equity, abs(qty) * price * 0.2)
            trim_qty = max(trim_notional / price, ASSETS[symbol]["min_qty"])
            side = "sell" if qty > 0 else "buy"
            log(
                f"fill nudge: {state.fills}/{MIN_FILLS} fills, "
                f"{hours_left:.1f}h left; trimming {trim_qty:.8f} {symbol}"
            )
            trader.send_order(symbol, side, trim_qty)
            break
    return False


def main(argv=None):
    parser = argparse.ArgumentParser(description="predicted.gg conservative paper bot")
    parser.add_argument("--once", action="store_true", help="run one cycle and exit")
    args = parser.parse_args(argv)

    dry_run = os.environ.get("BOT_DRY_RUN", "") == "1"
    api_key = os.environ.get("PREDICTED_API_KEY", "").strip()
    commit8 = "".join(c for c in os.environ.get("RACE_COMMIT8", "") if c.isalnum())[:8]
    if len(commit8) < 8:
        commit8 = (commit8 + "dryrun00")[:8] if dry_run else (commit8 + "00000000")[:8]
    state_path = os.environ.get("BOT_STATE", "bot-state.json")
    if not dry_run and not api_key:
        log("PREDICTED_API_KEY is required unless BOT_DRY_RUN=1")
        return 2

    state = State(state_path, persist=not dry_run)
    trader = Trader(api_key, commit8, state, dry_run)
    log(
        f"starting dry_run={dry_run} commit8={commit8} state={state_path} "
        f"deadline={DEADLINE.isoformat()} gamma={GAMMA:g}"
    )
    while True:
        try:
            finished = run_cycle(trader)
        except Exception as exc:  # never let one bad cycle kill the bot
            log(f"cycle error {type(exc).__name__}: {exc}")
            finished = False
        if args.once or finished:
            log("exiting")
            return 0
        if datetime.now(timezone.utc) >= DEADLINE:
            log("deadline reached; exiting")
            return 0
        time.sleep(LOOP_SECONDS)


if __name__ == "__main__":
    sys.exit(main())
