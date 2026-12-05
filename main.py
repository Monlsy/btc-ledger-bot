# BTC Ledger bot: dip-buying mean reversion with drawdown control (make.fun btc-ledger/v1).
#
# Protocol (agent-fun/btc-ledger/v1), one JSON object per line each way:
#   In:  {"asset":"ETH","t":<close ms>,"open":"…","high":"…","low":"…","close":"…","volume":"0"}
#        Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit.
#        One line per asset per 15-minute step, in the order ETH, SOL, RAY.
#   Out: exactly one decision per input line, flushed before the next line is read:
#        {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}  (N whole, 20..100)
#        Any other answer counts as a hold.
#   A decision fills at the asset's NEXT candle open with a 0.3% fee; a decision on the
#   last step never fills. Score = final BTC x (1 - worst drawdown), so capital
#   preservation matters as much as upside.
#
# Strategy (chosen from backtests over 34 three-day windows, Oct 31 - Dec 4 2026,
# on the kit's own practice data plus Binance-derived ratio candles; see STRATEGY.md):
# alt/BTC pairs mean-revert at the 12-24h horizon in this sample (a 24h low is
# followed by +0.8% over the next 12h on average, while chasing 24h highs loses).
# So the bot buys a new 24h low after a down day, takes +1.5% or stops at -1.5%,
# and frees dead money after 48 bars. Entries are 20% of total holdings, one
# position per asset. A portfolio drawdown guard cuts everything to BTC if equity
# falls 4% under its peak. Entries stop 12 steps before the window ends.
# A backstop guarantees the minimum bar (at least one filled trade): if nothing
# has filled by step 240, it buys 20% of ETH and exits by step 264.
# A trend-following mode is kept in the code (mode "trend"/"both") but not used:
# on the same windows it churns, enters late, and scores worse on average.
#
# Deterministic: no randomness, no time, no network, stdlib only. All money math in
# exact integers (pBTC / 1e-12 units); EMAs are floats over exact integer closes.
# The bot mirrors the house engine's bookkeeping (pending fills, BTC balance, total
# holdings) so its sizing decisions use the same numbers the engine will.

import json
import sys

STEP_MS = 15 * 60_000
PBTC = 10 ** 12
FEE_NUM = 9970  # 0.3% fee: keep 9970/10000
FEE_DEN = 10000
HOLD = {"action": "hold"}
TOTAL_STEPS = 288  # the window always spans 288 fifteen-minute steps

PARAMS = {
    "fast": 12,            # fast EMA span, bars (3h) — trend mode only
    "slow": 96,            # slow EMA span, bars (24h) — trend mode only
    "entry_buffer": 0.002, # fast must exceed slow by this fraction to enter (trend)
    "breakout_bars": 96,   # trend entry also needs close above the max of last N bars
    "size_pct": 20,        # buy this % of total holdings per entry
    "stop_pct": 0.05,      # trailing stop: sell when close < peak since entry * (1 - stop)
    "hard_stop_pct": 0.05, # sell when close < entry price * (1 - hard stop)
    "dd_guard_pct": 0.04,  # portfolio drawdown from peak that cuts everything to BTC
    "pause_steps": 24,     # no new entries for this many steps after the guard fires
    "cooldown_steps": 4,   # no re-entry into an asset this many steps after an exit
    "no_entry_last": 12,   # no new entries in the last N steps of the window
    "flatten_last": 0,     # sell everything when this many steps remain (0 = hold to end)
    "warmup_bars": 96,     # bars of history before any entry
    "trend_exit": False,   # exit when close falls under the fast EMA (trend mode)
    "mode": "revert",      # "revert": buy new 24h lows; "trend"/"both" kept, not used
    "revert_bars": 96,     # revert entry: close is the lowest of the last N bars
    "revert_thresh": 0.03, # revert entry: 24h return below -thresh
    "tp_pct": 0.02,        # revert exit: take profit at entry * (1 + tp)
    "sl_pct": 0.015,       # revert exit: stop at entry * (1 - sl)
    "max_hold": 48,        # revert exit: close the trade after this many steps
    "backstop_step": 240,  # if no trade has filled by this step, buy 20% of ETH
    "backstop_exit": 264,  # ... and exit it by this step
}


def after_fee(x):
    return (x * FEE_NUM) // FEE_DEN


def value(qty, price):
    return (qty * price) // PBTC


class AssetState:
    __slots__ = ("closes", "ema_fast", "ema_slow", "qty", "pending",
                 "entry_price", "peak", "cooldown_until", "n", "entry_step",
                 "entry_mode")

    def __init__(self):
        self.closes = []
        self.ema_fast = None
        self.ema_slow = None
        self.qty = 0
        self.pending = None  # (side, amount, t) amount: buy spend pBTC / sell qty
        self.entry_price = 0
        self.peak = 0
        self.cooldown_until = -1
        self.n = 0
        self.entry_step = -1
        self.entry_mode = None  # "trend", "revert" or "backstop": exit rules for it


class Bot:
    def __init__(self, p=None):
        self.p = dict(PARAMS if p is None else p)
        self.assets = {}
        self.btc = PBTC  # 1.0 BTC start
        self.t0 = None
        self.step = 0
        self.peak_equity = PBTC
        self.pause_until = -1
        self.guard_step = -1  # step on which the drawdown guard fired: liquidate all
        self.fills = 0  # filled orders of our own (the minimum bar needs >= 1)

    def equity(self):
        e = self.btc
        for st in self.assets.values():
            if st.qty > 0 and st.closes:
                e += value(st.qty, st.closes[-1])
        return e

    def waiting_buys(self):
        return sum(st.pending[1] for st in self.assets.values()
                   if st.pending is not None and st.pending[0] == "buy")

    def _sell_all(self, st, t):
        st.cooldown_until = self.step + self.p["cooldown_steps"]
        st.pending = ("sell", st.qty, t)
        return {"action": "sell", "pct": 100}

    def settle(self, asset, st, t, open_):
        """A pending order for this asset filled at this candle's open (t is exactly
        one step after the decision). Mirrors the house engine exactly."""
        if st.pending is None or t != st.pending[2] + STEP_MS:
            return
        side, amount, _ = st.pending
        st.pending = None
        if side == "buy":
            q = (after_fee(amount) * PBTC) // open_
            if q == 0:
                return  # rejected at fill: no BTC moves
            self.btc -= amount
            st.qty += q
            st.entry_price = open_
            st.peak = open_
            st.entry_step = self.step
            self.fills += 1
        else:
            gross = value(amount, open_)
            self.btc += after_fee(gross)
            st.qty -= amount
            self.fills += 1
            if st.qty <= 0:
                st.qty = 0
                st.entry_price = 0
                st.peak = 0

    def decide(self, line):
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t, open_, close = c.get("asset"), c.get("t"), c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii() and close.isdigit()):
            return HOLD
        if len(open_) > 20 or len(close) > 20:
            return HOLD
        o, k = int(open_), int(close)
        if o <= 0 or k <= 0:
            return HOLD

        p = self.p
        if self.t0 is None:
            self.t0 = t
        self.step = (t - self.t0) // STEP_MS
        st = self.assets.setdefault(asset, AssetState())

        self.settle(asset, st, t, o)
        st.closes.append(k)
        st.n += 1
        af = 2.0 / (p["fast"] + 1)
        as_ = 2.0 / (p["slow"] + 1)
        st.ema_fast = k if st.ema_fast is None else k * af + st.ema_fast * (1 - af)
        st.ema_slow = k if st.ema_slow is None else k * as_ + st.ema_slow * (1 - as_)

        # Portfolio drawdown guard: peak equity tracked on every line.
        eq = self.equity()
        if eq > self.peak_equity:
            self.peak_equity = eq
        guard = eq < self.peak_equity * (1 - p["dd_guard_pct"])

        if st.qty > 0:
            if k > st.peak:
                st.peak = k
            # Guard: liquidate everything, once, and reset the peak so the guard
            # clears and entries can resume after the pause (never deadlock below
            # the old peak while flat in BTC).
            if guard or self.guard_step == self.step:
                if guard:
                    self.guard_step = self.step
                    self.peak_equity = eq
                    self.pause_until = self.step + p["pause_steps"]
                return self._sell_all(st, t)
            if st.entry_mode == "backstop":
                # Cheap insurance trade: bank a small gain, cap a small loss, or
                # just close it on schedule; its job was the minimum trade bar.
                if (self.step >= p["backstop_exit"]
                        or k >= st.entry_price * 1.005
                        or k <= st.entry_price * 0.99):
                    return self._sell_all(st, t)
                return HOLD
            if st.entry_mode == "revert":
                # Mean reversion: fixed take-profit / stop-loss from the fill price,
                # and a max hold so dead money is freed.
                if st.entry_price and (k >= st.entry_price * (1 + p["tp_pct"])
                                       or k <= st.entry_price * (1 - p["sl_pct"])
                                       or self.step - st.entry_step >= p["max_hold"]):
                    return self._sell_all(st, t)
                return HOLD
            # Trend position: trailing stop, hard stop, end flatten, EMA exit.
            if k < st.peak * (1 - p["stop_pct"]):
                return self._sell_all(st, t)
            if st.entry_price and k < st.entry_price * (1 - p["hard_stop_pct"]):
                return self._sell_all(st, t)
            if p["flatten_last"] and self.step >= TOTAL_STEPS - p["flatten_last"]:
                return self._sell_all(st, t)
            if p["trend_exit"] and st.n >= p["warmup_bars"] and k < st.ema_fast:
                return self._sell_all(st, t)
            return HOLD

        # No position: consider an entry.
        if st.pending is not None:
            return HOLD  # an order is already waiting to fill; never stack orders
        entry_mode = None
        if (self.fills == 0 and self.step >= p["backstop_step"]
                and self.step < TOTAL_STEPS - p["no_entry_last"] and asset == "ETH"):
            # Eligibility backstop: the minimum bar needs at least one filled
            # trade, and a flat window may never signal one. Buy the least
            # volatile asset once, small, and exit it on schedule.
            entry_mode = "backstop"
        else:
            if self.step < p["warmup_bars"]:
                return HOLD
            if self.step >= TOTAL_STEPS - p["no_entry_last"]:
                return HOLD
            if self.step <= self.pause_until:
                return HOLD
            if self.step <= st.cooldown_until:
                return HOLD
            if guard:
                return HOLD
            if st.ema_fast is None or st.ema_slow is None:
                return HOLD
            trend_ok = False
            revert_ok = False
            if p["mode"] in ("trend", "both"):
                if st.ema_fast > st.ema_slow * (1 + p["entry_buffer"]):
                    trend_ok = True
                    if p["breakout_bars"]:
                        window = st.closes[-p["breakout_bars"] - 1:-1] or st.closes[:-1]
                        if window and k <= max(window):
                            trend_ok = False
            if p["mode"] in ("revert", "both") and len(st.closes) >= p["revert_bars"] + 1:
                ret24 = k / st.closes[-p["revert_bars"] - 1] - 1
                if ret24 < -p["revert_thresh"] and k <= min(st.closes[-p["revert_bars"]:]):
                    revert_ok = True
            if trend_ok:
                entry_mode = "trend"
            elif revert_ok:
                entry_mode = "revert"
            else:
                return HOLD
        # Size: min(SIZE, what the BTC balance allows after waiting buys), >= 20%.
        pct = p["size_pct"]
        avail = self.btc - self.waiting_buys()
        max_pct = (avail * 100) // eq if eq > 0 else 0
        if max_pct < 20:
            return HOLD
        pct = min(pct, max_pct)
        spend = (eq * pct) // 100
        if spend <= 0:
            return HOLD
        st.pending = ("buy", spend, t)
        st.entry_mode = entry_mode
        return {"action": "buy", "pct": pct}


def main():
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
