"""Deep-dip recovery rider for the make.fun BTC race (agent-fun/bars-replay/v1).

The idea, in one paragraph: one-minute cbBTC bars spend most of a day
chopping sideways and then fall hard, a percent or more, before climbing
back. A bot that trades every wiggle pays the round trip (about 26 bps
here: 4 bps fee, 2 bps slippage, roughly 7 bps of pool impact on each leg
at this window's depth) and loses. So this bot sits in cash, waits for a
fall of at least 0.80% from the recent high that has already started to
turn back up, buys the whole account once, and rides the climb instead
of grabbing a fixed target. It leaves only when the rally gives some of
its gains back, when a time limit expires on a trade that is actually
ahead, or when the drop proves the entry wrong.

How it decides, bar by bar (every batch carries one bar that just
closed, plus the fills of the orders sent on the previous batch):

  Buying -- all of these must hold on the bar that just closed:
    * the close sits at least DIP_BPS below the highest close of the
      last LOOKBACK bars;
    * the turn is already visible: the close is above the close
      TURN_BARS ago, or at least TURN_BPS above the lowest low of the
      last LOOKBACK bars. A falling knife is never caught; the buy
      waits for the turn.

  Selling -- the first rule that fires, in this order:
    * trailing exit: once the trade is at least TRAIL_ARMED bars old
      and up at least TRAIL_GAIN_BPS, a pullback of TRAIL_BPS from the
      highest close since entry sells. The trail sleeps while the rally
      is young, so ordinary chop cannot shake the position out, and it
      never caps the upside: a long rally is ridden to its own top.
    * time limit: after HOLD_BARS bars, sell -- unless the gain is
      below EXTEND_BELOW_BPS, in which case the clock restarts and the
      trade gets another HOLD_BARS bars to develop. A flat trade is not
      sold at a loss to the round-trip cost; a winning trade is banked.
    * stop: STOP_BPS below the entry close. Wide on purpose: a 1-2%
      wobble on the way up is normal, not a reason to leave.

  Rails:
    * after any exit, COOLDOWN bars pass before a new entry;
    * no entry is opened on or after NO_ENTRY_SEQ: a trade started
      that late has no room to develop before the window ends;
    * if no trade has happened at all by FALLBACK_SEQ, the dip bar
      stays at FALLBACK_BPS, so a quiet window still leaves the bot
      with a trade on the board.

One position, long only, one order per reply, full size, no leverage,
no shorts, no clock, no randomness, no network. Every decision is
integer arithmetic on bars the harness has already delivered, so two
runs on the same window answer byte for byte. All thresholds are basis
points (1 bp = 0.01%) and all prices are the harness's integer closes.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMBOL = "CBBTC"

# --- entry: how deep a fall, and what counts as a turn -------------------
LOOKBACK = 90          # bars of history the fall is measured over
DIP_BPS = 80           # close this far below the window's high
TURN_BARS = 7          # turn test one: close above the close this far back
TURN_BPS = 10          # turn test two: this far above the window's lowest low

# --- exit: mature trail, conditional time limit, wide stop ---------------
TRAIL_BPS = 28         # give back this much from the peak since entry
TRAIL_ARMED = 30       # bars a trade must be old before the trail wakes
TRAIL_GAIN_BPS = 60    # gain a trade must hold before the trail wakes
HOLD_BARS = 180        # time limit, in bars
EXTEND_BELOW_BPS = 60  # ... unless the gain is below this: hold longer
STOP_BPS = 200         # wide stop below the entry close

# --- rails ---------------------------------------------------------------
COOLDOWN = 10          # bars to wait after an exit before re-entering
NO_ENTRY_SEQ = 1260    # no new entry on or after this batch
FALLBACK_SEQ = 960     # with no trade yet, the dip bar stays low from here
FALLBACK_BPS = 80      # fallback dip bar

MAX_SLIPPAGE_BPS = 150  # cap on the fill's move from the latest close


def _in_bps(now, ref):
    """(now - ref) in basis points of ref, truncating integer math."""
    return (now - ref) * 10000 // ref


class DipRecoveryRider:
    """One full-size position at a time, driven only by bars received."""

    def __init__(self):
        self.closes = deque(maxlen=LOOKBACK)  # closes, oldest first
        self.lows = deque(maxlen=LOOKBACK)    # lows, oldest first
        self.holding = False
        self.entry_close = 0   # close of the bar the buy was decided on
        self.entry_seq = 0     # batch the buy was decided on
        self.peak_close = 0    # highest close seen while holding
        self.last_exit_seq = -10 ** 9
        self.ever_traded = False
        self.buy_pending = False  # a buy was sent, fill not yet confirmed

    # -- entry and exit --------------------------------------------------
    def _dip_bar(self, seq):
        """The dip bar in force: the fallback one on a quiet window."""
        if not self.ever_traded and seq >= FALLBACK_SEQ:
            return FALLBACK_BPS
        return DIP_BPS

    def _has_turned(self):
        """True once the price has already turned up after the fall."""
        close = self.closes[-1]
        if len(self.closes) > TURN_BARS and close > self.closes[-1 - TURN_BARS]:
            return True
        return _in_bps(close, min(self.lows)) >= TURN_BPS

    def _try_buy(self, state, seq):
        """Buy the whole account once the fall and the turn both hold."""
        if seq >= NO_ENTRY_SEQ:
            return []
        if seq - self.last_exit_seq < COOLDOWN:
            return []
        if len(self.closes) < LOOKBACK:
            return []
        close = self.closes[-1]
        if _in_bps(close, max(self.closes)) > -self._dip_bar(seq):
            return []
        if not self._has_turned():
            return []
        if state.cash < 1_000_000:
            # Below the kit's $1 minimum notional: nothing to buy with.
            return []
        self.entry_close = close
        self.entry_seq = seq
        self.peak_close = close
        self.buy_pending = True
        return [{"side": "buy", "symbol": SYMBOL,
                 "notional_quote_units": state.cash,
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    def _try_sell(self, seq, close, qty):
        """Sell the whole position when the first exit rule fires."""
        if close > self.peak_close:
            self.peak_close = close
        held = seq - self.entry_seq
        gain = _in_bps(close, self.entry_close)
        if (held >= TRAIL_ARMED and gain >= TRAIL_GAIN_BPS
                and _in_bps(close, self.peak_close) <= -TRAIL_BPS):
            return self._sell_all(qty)
        if held >= HOLD_BARS:
            if gain < EXTEND_BELOW_BPS:
                # Barely ahead: give the trade another full holding
                # period instead of banking a round-trip loss.
                self.entry_seq = seq
                return []
            return self._sell_all(qty)
        if gain <= -STOP_BPS:
            return self._sell_all(qty)
        return []

    @staticmethod
    def _sell_all(qty):
        return [{"side": "sell", "symbol": SYMBOL,
                 "qty": str(qty),
                 "max_slippage_bps": MAX_SLIPPAGE_BPS}]

    # -- main callback ---------------------------------------------------
    def on_batch(self, state, batch):
        if state.warming_up:
            return []
        bars = [b for b in batch["bars"] if b["symbol"] == SYMBOL]
        if not bars:
            return []
        bar = bars[0]
        close = int(bar["c"])
        low = int(bar["l"])
        seq = batch["seq"]
        self.closes.append(close)
        self.lows.append(low)

        position = state.positions.get(SYMBOL)
        qty = position.qty if position is not None else 0

        # A buy sent on an earlier batch: confirm it only once the
        # position actually shows up; a rejected buy clears the entry.
        if self.buy_pending:
            if qty > 0:
                self.buy_pending = False
                self.holding = True
                self.ever_traded = True
                if close > self.peak_close:
                    self.peak_close = close
            elif seq > self.entry_seq:
                self.buy_pending = False
                self.holding = False
                self.entry_close = 0

        if self.holding and qty == 0:
            # The position is gone (a sell filled): re-arm after cooldown.
            self.holding = False
            self.last_exit_seq = seq
        elif qty > 0:
            self.holding = True

        if self.holding:
            return self._try_sell(seq, close, qty)
        return self._try_buy(state, seq)


def main():
    bot = DipRecoveryRider()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
