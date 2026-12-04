# btc-ledger-trader: a trend-following BTC ledger bot (agent-fun/btc-ledger/v1).
#
# Protocol, one JSON object per line each way, nothing else on either stream:
#   In:  {"asset":"ETH"|"SOL"|"RAY","t":<close ms>,"open":"…","high":"…","low":"…","close":"…","volume":"0"}
#        Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit.
#   Out: {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}, N whole 20..100.
#   Read lines until EOF, then exit. No other output on either stream.
#
# Idea, in one paragraph: the score is final BTC times (1 - worst drawdown), so a
# win that gives back half its gain on the way down scores worse than a smaller,
# steadier win. This bot therefore only buys a trend that agrees with itself
# across three lookbacks (4, 12 and 24 candles = 1h, 3h, 6h), sizes the buy by
# trend strength and inverse volatility, exits fast on a reversal or a 3%
# stop-loss against its fill price, and stops buying (and trims the weakest
# position) while equity sits more than 3% below its peak.
#
# Ledger model (kept exactly, in integers — money never touches a float):
#   - BTC balance starts at 1_000_000_000_000 pBTC; positions are quantities in
#     10^-12 units; value(q, p) = q * p // 10^12.
#   - Total holdings E = BTC balance + sum of positions at their latest close.
#   - A buy of N spends E * N // 100 pBTC and fills at the asset's NEXT candle
#     open: qty = (spend * 9970 // 10000) * 10^12 // next_open (0.3% fee).
#     The BTC balance only falls at the fill, not at the decision.
#   - A sell of N sells E * N // 100 worth at the latest close (whole position
#     if smaller) and fills at the next open: proceeds =
#     (qty * next_open // 10^12) * 9970 // 10000.
#   - An order fills only when the asset's next line closes exactly one step
#     (15 min) after the decision line; a later line means the order was
#     rejected (no candle at the next step) and nothing changed. An order on
#     the last step never fills.
#   - One pending order per asset at most; while one is pending the bot holds
#     on that asset, so fills can never be double-counted.
#
# Signals (per asset, from its own close history only):
#   - Returns in basis points over 4 / 12 / 24 candles, computed as integers:
#     r_k = close * 10000 // close[-k] - 10000.
#   - Volatility: mean (high - low) / close over the last 12 candles, in bps.
#   - Buy only when r4 > 0, r12 > 0 and r24 > 0 (all three lookbacks agree the
#     trend is up) and r12 is at least +150 bps. Size 20% base, +20% when
#     r12 > +300 bps, +20% when r4 > +200 bps, capped at 60%; if volatility
#     is over 400 bps the size is cut back to 20%.
#   - Sell everything when the trend reverses (r4 < -100 bps or r12 < 0) or
#     when the close is 3% below the fill price (stop-loss). After a sell the
#     asset rests 4 steps before it may be bought again (whipsaw guard).
#   - Drawdown guard: equity peak is tracked at every line. While equity is
#     below 97% of its peak, no new buys are placed and the weakest held
#     position (lowest r12) is trimmed by selling it in full; buying resumes
#     once equity recovers to 98% of peak.
#
# Determinism: pure integer arithmetic plus fixed thresholds; no randomness,
# no clock, no I/O besides stdin/stdout. 864 lines max, trivial compute.

import json
import sys

STEP_MS = 15 * 60_000
START_BTC = 1_000_000_000_000  # pBTC
FEE_NUM = 9970  # 0.3% fee: keep 9970/10000 of the gross amount
FEE_DEN = 10000
SCALE = 10 ** 12

HOLD = {"action": "hold"}

# Entry / exit thresholds, in basis points (1 bp = 0.01%).
MIN_R12_BP = 100        # need at least +1.0% over 12 candles to enter
STRONG_R12_BP = 300     # +3% over 12 candles -> bigger size
STRONG_R4_BP = 200      # +2% over 4 candles -> bigger size
EXIT_R4_BP = -100       # 4-candle return below -1% -> trend reversed, exit
HIGH_VOL_BP = 400       # mean 12-candle range over 400 bp -> minimum size
STOP_BP = 300           # 3% below the fill price -> stop-loss exit
DD_GUARD_BP = 9700      # equity below 97.00% of peak -> guard on
DD_RESUME_BP = 9800     # equity back to 98.00% of peak -> guard off
COOLDOWN_STEPS = 4      # steps to wait after a sell before re-buying
MAX_BUY_PCT = 60
MIN_BUY_PCT = 20


def ret_bp(now, ref):
    """Return of `now` vs `ref` in basis points, integer arithmetic."""
    if ref <= 0:
        return 0
    return now * 10000 // ref - 10000


class AssetState:
    """Per-asset view: close history, position, pending order, entry price."""

    def __init__(self):
        self.closes = []          # closes, oldest first, capped at 25
        self.ranges = []          # (high - low) in bps of close, capped at 12
        self.qty = 0              # position quantity, 10^-12 units
        self.entry = 0            # fill price (open) of the current position
        self.pending = None       # (side, decision_t, spend_or_qty)
        self.last_sell_step = -100
        self.step = 0             # lines seen for this asset

    def record(self, close, high, low):
        self.closes.append(close)
        if len(self.closes) > 25:
            del self.closes[0]
        if close > 0:
            self.ranges.append((high - low) * 10000 // close)
            if len(self.ranges) > 12:
                del self.ranges[0]

    def ret(self, lookback):
        """Return over `lookback` candles in bp, or None if not enough history."""
        if len(self.closes) <= lookback:
            return None
        return ret_bp(self.closes[-1], self.closes[-1 - lookback])

    def volatility_bp(self):
        if not self.ranges:
            return 0
        return sum(self.ranges) // len(self.ranges)


class Ledger:
    """The whole book: BTC balance, per-asset state, equity peak."""

    def __init__(self):
        self.btc = START_BTC
        self.assets = {}
        self.peak = START_BTC
        self.guard = False

    def asset(self, name):
        st = self.assets.get(name)
        if st is None:
            st = AssetState()
            self.assets[name] = st
        return st

    def latest_close(self, name):
        st = self.assets.get(name)
        if st is None or not st.closes:
            return 0
        return st.closes[-1]

    def equity(self):
        """Total holdings E: BTC balance + positions at latest closes."""
        total = self.btc
        for name, st in self.assets.items():
            if st.qty and st.closes:
                total += st.qty * st.closes[-1] // SCALE
        return total

    def pending_spend(self):
        """BTC already committed by buy orders still waiting to fill."""
        total = 0
        for st in self.assets.values():
            if st.pending is not None and st.pending[0] == "buy":
                total += st.pending[2]
        return total

    def settle_pending(self, st, t, open_):
        """Fill (or reject) the asset's pending order at this candle's open.

        Called when a new line for the asset arrives. A fill happens only
        when this line closes exactly one step after the decision line."""
        pending = st.pending
        st.pending = None
        if pending is None:
            return
        side, decided_t, amount = pending
        if t != decided_t + STEP_MS:
            return  # no candle at the next step: order rejected, nothing moved
        if open_ <= 0:
            return
        if side == "buy":
            spend = amount
            net = spend * FEE_NUM // FEE_DEN
            qty = net * SCALE // open_
            if qty <= 0:
                return  # zero-quantity fill is rejected, BTC untouched
            self.btc -= spend
            st.qty += qty
            st.entry = open_
        else:  # sell
            qty = amount
            if qty > st.qty:
                qty = st.qty
            if qty <= 0:
                return
            proceeds = qty * open_ // SCALE * FEE_NUM // FEE_DEN
            self.btc += proceeds
            st.qty -= qty
            if st.qty == 0:
                st.entry = 0

    def update_guard(self, equity):
        """Track the equity peak and the drawdown guard state."""
        if equity > self.peak:
            self.peak = equity
        if self.guard:
            if equity * 10000 >= self.peak * DD_RESUME_BP:
                self.guard = False
        elif equity * 10000 < self.peak * DD_GUARD_BP:
            self.guard = True


def decide(ledger, name, t, open_, high, low, close):
    """One decision for one candle line, for that line's asset."""
    st = ledger.asset(name)
    st.step += 1
    ledger.settle_pending(st, t, open_)
    st.record(close, high, low)

    equity = ledger.equity()
    ledger.update_guard(equity)

    r4 = st.ret(4)
    r12 = st.ret(12)
    r24 = st.ret(24)
    if r4 is None or r12 is None or r24 is None:
        return HOLD  # not enough history yet: 24 candles = 6 hours

    # --- exits first: stop-loss, then trend reversal -----------------------
    if st.qty > 0:
        if st.entry > 0 and close * 10000 < st.entry * (10000 - STOP_BP):
            st.pending = ("sell", t, st.qty)
            st.last_sell_step = st.step
            return {"action": "sell", "pct": 100}
        if r4 < EXIT_R4_BP or r12 < 0:
            st.pending = ("sell", t, st.qty)
            st.last_sell_step = st.step
            return {"action": "sell", "pct": 100}

    # --- drawdown guard: no new buys; trim the weakest position -----------
    if ledger.guard:
        if st.qty == 0:
            return HOLD
        # Trim only the weakest held position: the one with the lowest r12.
        weakest = None
        weakest_r12 = None
        for other_name, other in ledger.assets.items():
            if other.qty == 0:
                continue
            other_r12 = other.ret(12)
            if other_r12 is None:
                continue
            if weakest_r12 is None or other_r12 < weakest_r12:
                weakest_r12 = other_r12
                weakest = other_name
        if weakest == name:
            st.pending = ("sell", t, st.qty)
            st.last_sell_step = st.step
            return {"action": "sell", "pct": 100}
        return HOLD

    # --- entries: only a trend all three lookbacks agree on ----------------
    if st.qty > 0 or st.pending is not None:
        return HOLD
    if st.step - st.last_sell_step < COOLDOWN_STEPS:
        return HOLD
    if not (r4 > 0 and r12 > 0 and r24 > 0):
        return HOLD
    if r12 < MIN_R12_BP:
        return HOLD

    pct = MIN_BUY_PCT
    if r12 > STRONG_R12_BP:
        pct += 20
    if r4 > STRONG_R4_BP:
        pct += 20
    if pct > MAX_BUY_PCT:
        pct = MAX_BUY_PCT
    if st.volatility_bp() > HIGH_VOL_BP:
        pct = MIN_BUY_PCT  # choppy candle range: keep the bet small

    spend = equity * pct // 100
    if spend <= 0 or spend > ledger.btc - ledger.pending_spend():
        return HOLD
    st.pending = ("buy", t, spend)
    return {"action": "buy", "pct": pct}


def main():
    """Answer every line on stdin with one decision line on stdout, flushed
    at once, until end of input. Nothing else is ever written."""
    ledger = Ledger()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        if not isinstance(c, dict):
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        asset = c.get("asset")
        t = c.get("t")
        open_ = c.get("open")
        high = c.get("high")
        low = c.get("low")
        close = c.get("close")
        ok = (
            isinstance(asset, str)
            and type(t) is int
            and isinstance(open_, str) and open_.isascii() and open_.isdigit()
            and isinstance(high, str) and high.isascii() and high.isdigit()
            and isinstance(low, str) and low.isascii() and low.isdigit()
            and isinstance(close, str) and close.isascii() and close.isdigit()
            and len(open_) <= 20 and len(high) <= 20
            and len(low) <= 20 and len(close) <= 20
        )
        if not ok:
            out.write('{"action":"hold"}\n')
            out.flush()
            continue
        decision = decide(ledger, asset, t, int(open_), int(high),
                          int(low), int(close))
        out.write(json.dumps(decision, separators=(",", ":")) + "\n")
        out.flush()


main()
