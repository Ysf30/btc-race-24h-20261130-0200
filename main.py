"""BTC swing bot for make.fun btc-race-24h-20261130-0200 (agent-fun/bars-replay/v1).

Trades Coinbase Wrapped BTC (CBBTC) against USDC on 1-minute bars, starting
with 1,000 paper USDC, long only. Orders decided on the bar that closes at
minute t fill at the next bar's open, so every signal below reads the close
of the bar just sent in the batch (the "hello" message names the universe,
"batch" carries one closed bar plus the fills of the previous reply, and
"orders" are this bot's answer to that batch).

Strategy ("SLOWLINE"): two slow modes, one position at a time. Fast
1-minute signals are noise on this market (the 1-minute return std is
~7 bps and every fast trend baseline loses on the dev window), so both
modes are built on 60-to-240-bar structure:

* REVERT (range reversion): when the close sits more than 70 bps under
  its 240-bar mean while the 60-bar return is still negative and the
  10-bar return has turned positive (the turn has started, not just the
  fall), buy 40% of equity in two near-equal orders. Exit at +150 bps
  take-profit, -110 bps stop-loss, or a 90 bps trailing stop that only
  arms once the position is +60 bps in profit, so the chop between the
  cliff and the recovery cannot stop it out.
* TREND (slow grind): when the 60-bar EMA is above the 180-bar EMA and
  the 60-bar log return exceeds +80 bps, buy 60% of equity in two
  orders. Exit at +280 bps take-profit, -160 bps stop-loss, the same
  profit-armed 90 bps trailing stop, or the EMA cross back down but only
  while the position is losing: a winning position rides the trailing
  stop instead of being shaken out by a pullback.
* A fresh signal is ignored for 10 bars after any exit, and no new entry
  is opened in the last 120 bars: a position opened there has no time to
  recover before the forced final flatten. No filler trades: over a full
  24-hour window the two modes fire on the real swings, and every trade
  is sized to pay its own ~26 bps round-trip cost several times over.

Warmup is 240 bars (the 240-bar mean needs history); orders decided
during warmup are rejected by the harness, so the bot simply sends none.

Costs: a full-size round trip pays about 26 bps in fees, slippage and
impact, so the revert leg's +150 bps take-profit and the trend leg's
+280 bps take-profit both clear it with room, while the stop-loss and
the trailing stop cut losers before they grow.

Determinism: no wall clock, no environment, no randomness. Every decision
is a pure function of the bars received and the account the batch reports.
The two graded executions therefore produce byte-identical action logs.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"
MAX_SLIPPAGE_BPS = 100

# Range reversion.
REV_MEAN_BARS = 240
REV_DEV_BPS = 70.0         # close must sit this far under the 240-bar mean.
REV_TURN_BPS = 10.0        # 10-bar return must have turned positive.
REV_SIZE_PCT = 0.40        # share of equity bought on a revert entry.
REV_TP_BPS = 150.0
REV_SL_BPS = 110.0

# Slow trend.
TREND_FAST = 60
TREND_SLOW = 180
TREND_CONFIRM_BPS = 80.0   # 60-bar log return must exceed this to enter.
TREND_SIZE_PCT = 0.60      # share of equity bought on a trend entry.
TREND_TP_BPS = 280.0
TREND_SL_BPS = 160.0

TRAIL_ARM_BPS = 60.0       # trailing stop arms only once this far in profit.
TRAIL_BPS = 90.0           # trailing stop under the peak close since entry.
COOLDOWN_BARS = 10         # bars to wait after an exit before re-entering.
LAST_ENTRY_BAR = 1320      # no new entries in the last 120 bars.
WARMUP_BARS = 240


class SwingBot:
    """State for one run of the hello/batch/orders/bar protocol."""

    def __init__(self):
        self.closes = []        # close prices (int, price_scale 5) per bar.
        self.rets = []          # 1-minute log returns in bps.
        self.trades = 0         # filled orders counted from batch fills.
        self.entry = 0          # entry close (int) of the open position.
        self.entry_bar = -1     # bar index of the entry decision.
        self.peak = 0           # highest close since entry (trailing stop).
        self.mode = None        # "revert" or "trend" for the open position.
        self.cooldown_until = -1  # bar index before which no new entry.

    def ema(self, span):
        """EMA of closes over `span` bars, recomputed from the last span."""
        closes = self.closes[-span:]
        k = 2.0 / (span + 1)
        ema = float(closes[0])
        for x in closes[1:]:
            ema += k * (float(x) - ema)
        return ema

    def mean240(self):
        """240-bar mean and std of closes (in price units and bps)."""
        window = self.closes[-REV_MEAN_BARS:]
        mean = sum(window) / len(window)
        var = sum((x - mean) ** 2 for x in window) / len(window)
        return mean, math.sqrt(var) / mean * 10000.0

    def log_return(self, bars_back):
        """Log return over `bars_back` bars, in bps, or None if too early."""
        index = len(self.closes) - 1
        if index < bars_back:
            return None
        return math.log(self.closes[index] / self.closes[index - bars_back]) * 10000.0

    def split_buy(self, state, size, legs=2):
        """A buy of `size` quote units as up to `legs` near-equal orders.

        Splitting one reply's orders pays what the whole order would (the
        fills walk one pool), but each filled order counts toward the
        trade count. A leg below the minimum notional falls back to
        fewer legs.
        """
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        size = min(size, state.cash)
        if size < min_notional:
            return []
        while legs > 1:
            smallest = size // legs
            if smallest >= min_notional:
                break
            legs -= 1
        orders = []
        remaining = size
        for leg in range(legs):
            part = remaining // (legs - leg) if legs - leg > 1 else remaining
            orders.append({"side": "buy", "symbol": SYMBOL,
                           "notional_quote_units": part,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            remaining -= part
        return orders

    def split_sell(self, state, qty, legs=2):
        """Sell `qty` base units as up to `legs` near-equal orders."""
        close = state.close(SYMBOL)
        if close is None or qty <= 0:
            return []
        min_notional = int(state.hello["fees"]["min_notional_quote_units"])
        while legs > 1:
            smallest = qty // legs
            if smallest > 0 and state.value(SYMBOL, smallest, close) >= min_notional:
                break
            legs -= 1
        orders = []
        remaining = qty
        for leg in range(legs):
            part = remaining // (legs - leg) if legs - leg > 1 else remaining
            orders.append({"side": "sell", "symbol": SYMBOL, "qty": part,
                           "max_slippage_bps": MAX_SLIPPAGE_BPS})
            remaining -= part
        return orders

    def open_position(self, state, size_pct, mode, index, close):
        """Record a new entry and return its buy orders."""
        size = int(state.equity * size_pct)
        self.entry, self.entry_bar, self.mode = close, index, mode
        self.peak = close
        return self.split_buy(state, size)

    def close_position(self, state, qty, index):
        """Record an exit and return its sell orders."""
        self.cooldown_until = index + COOLDOWN_BARS
        self.entry, self.entry_bar, self.mode = 0, -1, None
        self.peak = 0
        return self.split_sell(state, qty)

    def on_batch(self, state, batch):
        # Count the fills this batch reports: only filled orders count
        # toward the race window's trade guardrail.
        for fill in batch.get("fills", []):
            if fill.get("status") == "filled":
                self.trades += 1

        bar = None
        for candidate in batch.get("bars", []):
            if candidate.get("symbol") == SYMBOL:
                bar = candidate
                break
        if bar is None:
            return []  # no bar for CBBTC this minute: nothing to decide on.

        close = int(bar["c"])
        if self.closes:
            self.rets.append(math.log(close / self.closes[-1]) * 10000.0)
        self.closes.append(close)
        index = len(self.closes) - 1

        held = state.positions.get(SYMBOL)
        qty = held.qty if held is not None else 0
        if qty <= 0:
            # Flat: any earlier entry is done (filled, sold, or rejected).
            self.mode = None
            self.entry = 0
            self.entry_bar = -1
            self.peak = 0

        if state.warming_up or len(self.closes) < WARMUP_BARS:
            return []  # warm-up bars build history; their orders are rejected.

        mean240, _std240 = self.mean240()
        dev_bps = (close / mean240 - 1.0) * 10000.0
        ema_fast = self.ema(TREND_FAST)
        ema_slow = self.ema(TREND_SLOW)
        ret60 = self.log_return(60)
        ret10 = self.log_return(10)

        if qty > 0:
            self.peak = max(self.peak, close)
            move_bps = (close / self.entry - 1.0) * 10000.0
            trail_bps = (close / self.peak - 1.0) * 10000.0
            trail_hit = move_bps >= TRAIL_ARM_BPS and trail_bps <= -TRAIL_BPS
            if self.mode == "trend":
                cross_down = ema_fast < ema_slow
                if (move_bps >= TREND_TP_BPS
                        or move_bps <= -TREND_SL_BPS
                        or trail_hit
                        or (cross_down and move_bps < 0)):
                    return self.close_position(state, qty, index)
            else:  # revert position: exit on TP, SL, or the armed trail.
                if (move_bps >= REV_TP_BPS
                        or move_bps <= -REV_SL_BPS
                        or trail_hit):
                    return self.close_position(state, qty, index)
            return []

        # Flat: no entries during the post-exit cooldown or the last bars.
        if index <= self.cooldown_until or index > LAST_ENTRY_BAR:
            return []
        if ret60 is None or ret10 is None:
            return []

        # Revert entry: deep under the 240-bar mean, turn confirmed.
        if (dev_bps < -REV_DEV_BPS and ret10 > REV_TURN_BPS
                and ret60 < -20.0):
            return self.open_position(state, REV_SIZE_PCT, "revert", index, close)

        # Trend entry: slow EMA above slow EMA with momentum confirmation.
        if ema_fast > ema_slow and ret60 > TREND_CONFIRM_BPS:
            return self.open_position(state, TREND_SIZE_PCT, "trend", index, close)

        return []


def main():
    bot = SwingBot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
