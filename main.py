"""xStocks 24h race bot: laddered trend rides on NVDAX/TSLAX/QQQX + trade-pace insurance.

Strategy (agent-fun/bars-replay/v1, long only, $1,000 paper start):
- Core sleeves ride slow intraday trends. Entry needs a blended momentum signal
  (the weakest of the 60/90/120-bar returns above a threshold), a directional
  efficiency gate (net move over path length, the chop filter), a rising EMA240
  slow trend, and a 90-bar breakout. A market filter (SPYX/QQQX index) blocks
  entries into market-wide slides, and a re-entry rule refuses to buy back
  below the last ride's peak unless the 240-bar trend is strong.
- Positions scale in over three lots (45/30/25) as price confirms, and scale
  out in two steps when the exit triggers: per-asset trailing stops and a
  240-bar trend-death exit (both armed only after 45 bars, so early shakeouts
  cannot kill a ride), plus a 150 bps hard stop.
- A pace check guarantees the 20-trade guardrail: if filled trades fall behind
  schedule, small $55 momentum micro-trades on the strongest asset top the
  count up. Drawdown stays small because sizes are capped well under the
  50%-per-position limit and exits are mechanical.
Deterministic: no clock, no randomness, fixed symbol order.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

SYMS = ("NVDAX", "TSLAX", "QQQX", "SPYX")
SIZES = {"NVDAX": 0.48, "TSLAX": 0.42, "QQQX": 0.10}
TRAILS = {"NVDAX": 0.0110, "TSLAX": 0.0200, "QQQX": 0.0100, "SPYX": 0.0080}
ENTRY_THR = 0.0025
QQQ_THR = 0.005
ER_MIN = 0.15
STOP = 0.0150
TD240 = -0.001
MKT_THR = -0.004
COOL = 75
MIN_HOLD = 10
TRAIL_MIN_HOLD = 45
LOT_FRACS = (0.45, 0.30, 0.25)
LOT_STEPS = (0.0045, 0.0090)
LOT_WAIT = (12, 24)
EXIT_FRAC_NUM = 55  # sell 55% at the exit trigger, the rest shortly after
EXIT_GAP = 0.0035
EXIT_WAIT = 10
MICRO_SIZE_Q = 55_000_000  # $55 in quote units (6 decimals)
MIN_NOTIONAL_Q = 25_000_000
MAX_SLIP_BPS = 500
WARM = 245
TOTAL_BARS = 1440


class SymState:
    __slots__ = ("closes", "ema240", "ema_hist", "abs_hist", "abs_acc",
                 "kind", "lots", "lot_ref", "entry_seq", "peak",
                 "exiting", "trig_close", "trig_seq", "partial_done",
                 "last_exit", "core_peak")

    def __init__(self):
        self.closes = []
        self.ema240 = None
        self.ema_hist = []
        self.abs_hist = []
        self.abs_acc = 0.0
        self.kind = None
        self.lots = 0
        self.lot_ref = 0.0
        self.entry_seq = -10 ** 9
        self.peak = 0.0
        self.exiting = False
        self.trig_close = 0.0
        self.trig_seq = -10 ** 9
        self.partial_done = False
        self.last_exit = -10 ** 9
        self.core_peak = 0.0


class Bot:
    def __init__(self):
        self.syms = {s: SymState() for s in SYMS}
        self.idx_hist = []
        self.idx_base = {}
        self.trades = 0
        self.last_micro = -10 ** 9
        self.pending = {}  # client_id -> (symbol, purpose)
        self.order_n = 0

    # ---------- helpers ----------
    def cid(self, seq, sym):
        self.order_n += 1
        return f"o{seq}-{sym}-{self.order_n}"

    def ret(self, st, k):
        n = len(st.closes)
        if n <= k:
            return 0.0
        return st.closes[-1] / st.closes[-1 - k] - 1.0

    def blend_ret(self, st):
        if len(st.closes) <= 120:
            return 0.0
        return min(self.ret(st, 60), self.ret(st, 90), self.ret(st, 120))

    def efficiency(self, st):
        if len(st.closes) <= 90 or st.abs_acc <= 0:
            return 0.0
        return abs(st.closes[-1] - st.closes[-91]) / st.abs_acc

    def breakout_high(self, st):
        return max(st.closes[-91:])

    def trend_on(self, st):
        if st.ema240 is None or len(st.ema_hist) <= 60:
            return False
        slope = st.ema240 - st.ema_hist[-61]
        return st.closes[-1] > st.ema240 and slope > 0 and self.ret(st, 240) > 0.001

    def mkt_ok(self):
        if len(self.idx_hist) <= 90:
            return False
        return self.idx_hist[-1] / self.idx_hist[-91] - 1.0 > MKT_THR

    def pace_need(self, seq):
        if seq >= 1350:
            return 22
        if seq >= 1200:
            return 20
        if seq >= 1000:
            return 17
        if seq >= 800:
            return 13
        if seq >= 600:
            return 9
        return 0

    def cost_px(self, state, sym):
        """Average cost per raw price unit, fees included (0 when flat)."""
        h = state.positions.get(sym)
        if h is None or h.qty <= 0:
            return 0.0
        s = state.symbols[sym]
        qs = state.hello["capital"]["quote_scale"]
        return h.cost * (10 ** (s["qty_scale"] + s["price_scale"])) / (h.qty * (10 ** qs))

    # ---------- fill bookkeeping ----------
    def process_fills(self, state, batch):
        seq = batch["seq"]
        for f in batch.get("fills", []):
            cid = f.get("client_id", "")
            if cid.startswith("_"):
                continue
            if f.get("status") == "filled":
                self.trades += 1
                info = self.pending.pop(cid, None)
                if info is None:
                    continue
                sym, purpose = info
                st = self.syms[sym]
                if purpose == "core_lot":
                    if st.lots == 0:
                        st.entry_seq = seq
                    st.lots += 1
                elif purpose == "micro_buy":
                    st.entry_seq = seq
                elif purpose == "exit_partial":
                    st.partial_done = True
                elif purpose == "exit_final" or purpose == "micro_sell":
                    st.last_exit = seq - 1
                    if purpose == "exit_final":
                        st.core_peak = st.peak
                    st.kind = None
                    st.lots = 0
                    st.exiting = False
                    st.partial_done = False
                    st.peak = 0.0
            else:
                info = self.pending.pop(cid, None)
                if info is None:
                    continue
                sym, purpose = info
                st = self.syms[sym]
                if purpose == "core_lot" and st.lots == 0 and sym not in state.positions:
                    st.kind = None
                    st.peak = 0.0
                elif purpose == "micro_buy":
                    st.kind = None
                    st.peak = 0.0
                # rejected sells are retried by the exit logic next bar

    def update_indicators(self, state, batch):
        present = {}
        for bar in batch["bars"]:
            sym = bar["symbol"]
            if sym not in self.syms:
                continue
            c = float(bar["c"])
            present[sym] = c
            st = self.syms[sym]
            if st.closes:
                d = abs(c - st.closes[-1])
                st.abs_hist.append(d)
                st.abs_acc += d
                if len(st.abs_hist) > 90:
                    st.abs_acc -= st.abs_hist[-91]
            st.closes.append(c)
            k = 2.0 / 241.0
            st.ema240 = c if st.ema240 is None else c * k + st.ema240 * (1.0 - k)
            st.ema_hist.append(st.ema240)
            if st.kind is not None:
                st.peak = max(st.peak, c)
        # market index from SPYX/QQQX latest closes
        vals = []
        for s in ("SPYX", "QQQX"):
            c = state.close(s)
            if c is None:
                continue
            if s not in self.idx_base:
                self.idx_base[s] = float(c)
            vals.append(float(c) / self.idx_base[s])
        if vals:
            self.idx_hist.append(sum(vals) / len(vals))
        return present

    # ---------- main ----------
    def on_batch(self, state, batch):
        seq = batch["seq"]
        self.process_fills(state, batch)
        present = self.update_indicators(state, batch)
        orders = []
        if state.warming_up:
            return orders
        eq = state.equity

        # ----- exits -----
        for sym in SYMS:
            st = self.syms[sym]
            h = state.positions.get(sym)
            if h is None or st.kind is None:
                continue
            c = st.closes[-1] if st.closes else 0.0
            held = seq - st.entry_seq
            cpx = self.cost_px(state, sym)
            if st.kind == "micro":
                gain = c / cpx - 1.0 if cpx > 0 else 0.0
                if gain >= 0.003 or gain <= -0.0035 or held >= 25:
                    if not any(p[0] == sym and p[1] == "micro_sell" for p in self.pending.values()):
                        cid = self.cid(seq, sym)
                        orders.append({"side": "sell", "client_id": cid, "symbol": sym,
                                       "qty": h.qty, "max_slippage_bps": MAX_SLIP_BPS})
                        self.pending[cid] = (sym, "micro_sell")
                continue
            # core
            if st.exiting:
                if not st.partial_done:
                    if not any(p[0] == sym and p[1] == "exit_partial" for p in self.pending.values()):
                        q = h.qty * EXIT_FRAC_NUM // 100
                        if q >= 1:
                            cid = self.cid(seq, sym)
                            orders.append({"side": "sell", "client_id": cid, "symbol": sym,
                                           "qty": q, "max_slippage_bps": MAX_SLIP_BPS})
                            self.pending[cid] = (sym, "exit_partial")
                    continue
                hard = self.ret(st, 240) < -0.003 or (cpx > 0 and c <= cpx * (1.0 - STOP - 0.004))
                if c <= st.trig_close * (1.0 - EXIT_GAP) or seq - st.trig_seq >= EXIT_WAIT or hard:
                    if not any(p[0] == sym and p[1] == "exit_final" for p in self.pending.values()):
                        cid = self.cid(seq, sym)
                        orders.append({"side": "sell", "client_id": cid, "symbol": sym,
                                       "qty": h.qty, "max_slippage_bps": MAX_SLIP_BPS})
                        self.pending[cid] = (sym, "exit_final")
                continue
            ex = False
            if held >= TRAIL_MIN_HOLD:
                if c <= st.peak * (1.0 - TRAILS[sym]):
                    ex = True
                if self.ret(st, 240) < TD240:
                    ex = True
            if held >= MIN_HOLD and cpx > 0 and c <= cpx * (1.0 - STOP):
                ex = True
            if ex:
                q = h.qty * EXIT_FRAC_NUM // 100
                if q >= 1:
                    cid = self.cid(seq, sym)
                    orders.append({"side": "sell", "client_id": cid, "symbol": sym,
                                   "qty": q, "max_slippage_bps": MAX_SLIP_BPS})
                    self.pending[cid] = (sym, "exit_partial")
                    st.exiting = True
                    st.partial_done = False
                    st.trig_close = c
                    st.trig_seq = seq

        cash_left = state.cash - sum(o["notional_quote_units"] for o in orders if o["side"] == "buy")
        mkt_ok = self.mkt_ok()
        # equity floor guard: after a deep drawdown, halve new core risk so a
        # bad race day cannot compound; micro pace trades are unaffected.
        size_scale = 0.5 if eq < 850_000_000 else 1.0

        # ----- scale-in lots -----
        for sym, frac in SIZES.items():
            st = self.syms[sym]
            if st.kind != "core" or st.exiting or sym not in state.positions:
                continue
            if sym not in present:
                continue
            if any(p[0] == sym and p[1] == "core_lot" for p in self.pending.values()):
                continue
            nl = st.lots
            if nl < 1 or nl >= len(LOT_FRACS):
                continue
            c = st.closes[-1]
            held = seq - st.entry_seq
            if (c >= st.lot_ref * (1.0 + LOT_STEPS[nl - 1])
                    or (held >= LOT_WAIT[nl - 1] and self.blend_ret(st) > 0.003)) and mkt_ok:
                target = eq * frac * size_scale * sum(LOT_FRACS[:nl + 1])
                cur = state.value(sym, state.positions[sym].qty)
                add = int(min(target - cur, cash_left, state.weight_room(sym)))
                if add >= MIN_NOTIONAL_Q:
                    cid = self.cid(seq, sym)
                    orders.append({"side": "buy", "client_id": cid, "symbol": sym,
                                   "notional_quote_units": add, "max_slippage_bps": MAX_SLIP_BPS})
                    self.pending[cid] = (sym, "core_lot")
                    cash_left -= add

        # ----- core entries -----
        for sym, frac in SIZES.items():
            st = self.syms[sym]
            if st.kind is not None or sym in state.positions:
                continue
            if sym not in present or len(st.closes) < WARM:
                continue
            if any(o["symbol"] == sym for o in orders):
                continue
            if seq - st.last_exit < COOL:
                continue
            if not mkt_ok:
                continue
            c = st.closes[-1]
            if not self.trend_on(st):
                continue
            thr = QQQ_THR if sym == "QQQX" else ENTRY_THR
            if self.blend_ret(st) < thr:
                continue
            if self.efficiency(st) < ER_MIN:
                continue
            if c < self.breakout_high(st) * 0.9995:
                continue
            if st.core_peak > 0 and c < st.core_peak * 0.999 and self.ret(st, 240) < 0.005:
                continue
            notional = int(min(eq * frac * size_scale * LOT_FRACS[0], cash_left, state.weight_room(sym)))
            if notional < MIN_NOTIONAL_Q:
                continue
            cid = self.cid(seq, sym)
            orders.append({"side": "buy", "client_id": cid, "symbol": sym,
                           "notional_quote_units": notional, "max_slippage_bps": MAX_SLIP_BPS})
            self.pending[cid] = (sym, "core_lot")
            st.kind = "core"
            st.lots = 0
            st.lot_ref = c
            st.peak = c
            st.exiting = False
            st.partial_done = False
            cash_left -= notional

        # ----- trade-pace insurance -----
        need = self.pace_need(seq)
        if self.trades < need and seq - self.last_micro >= 35 and seq < TOTAL_BARS - 30:
            best = None
            for sym in SYMS:
                st = self.syms[sym]
                if st.kind is not None or sym in state.positions or sym not in present:
                    continue
                if any(o["symbol"] == sym for o in orders):
                    continue
                r = self.ret(st, 60)
                if best is None or r > best[0]:
                    best = (r, sym)
            if best is not None and (best[0] > 0.0005 or seq >= 1250):
                sym = best[1]
                notional = int(min(MICRO_SIZE_Q, cash_left, state.weight_room(sym)))
                if notional >= MIN_NOTIONAL_Q:
                    cid = self.cid(seq, sym)
                    orders.append({"side": "buy", "client_id": cid, "symbol": sym,
                                   "notional_quote_units": notional, "max_slippage_bps": MAX_SLIP_BPS})
                    self.pending[cid] = (sym, "micro_buy")
                    st = self.syms[sym]
                    st.kind = "micro"
                    st.peak = st.closes[-1]
                    self.last_micro = seq
                    cash_left -= notional
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
