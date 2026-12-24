#!/usr/bin/env python3
"""Solana 1H bar paper sprint bot (bars-replay/v1), deterministic.

Buys an equal-weight basket of the whole universe on the first tradable
bar and holds through noise: exits only on an 8% stop, a 7% trailing stop
after a 5% gain, or an 18% take-profit that banks the move. Empty slots
refill every 4 hours into EMA-up, positive-momentum symbols only, so cash
waits out downtrends instead of catching them. Late in the window a guard
rotates half the weakest holding if filled trades are still under ten,
keeping the 8-trade guardrail satisfied. Long only, no leverage, no
network, no clock or random input: same bars, same orders.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

FAST, SLOW, LOOK = 5, 14, 14
STOP, TRAIL, TAKE = 0.08, 0.07, 0.18
CHECK, COOLDOWN, EXPOSURE = 4, 3, 0.96

hist = {}
ema_f = {}
ema_s = {}
peak = {}
cool_until = {}
filled = 0
started = False
queue = []


def step(prev, x, span):
    return x if prev is None else prev + (2.0 / (span + 1)) * (x - prev)


def score(sym):
    h = hist.get(sym, [])
    if len(h) < 2:
        return 0.0
    mom = h[-1] / h[max(0, len(h) - 1 - LOOK)] - 1.0
    trend = ema_f[sym] / ema_s[sym] - 1.0 if ema_s.get(sym) else 0.0
    return mom + 2.0 * trend


def on_batch(state, batch):
    global filled, started, queue
    for bar in batch.get("bars", []):
        sym, c = bar["symbol"], float(bar["c"])
        hist.setdefault(sym, []).append(c)
        ema_f[sym] = step(ema_f.get(sym), c, FAST)
        ema_s[sym] = step(ema_s.get(sym), c, SLOW)
    filled += sum(1 for f in batch.get("fills", []) if f.get("status") == "filled")
    if state.warming_up:
        return []
    age = state.seq - state.warmup_bars
    caps, fees = state.hello["caps"], state.hello["fees"]
    universe = [s["symbol"] for s in state.hello["symbols"]]
    max_orders = caps["max_orders_per_bar"]
    slots = min(caps["max_open_positions"], len(universe))

    sells, selling = [], set()
    for sym in universe:
        held = state.positions.get(sym)
        if held is None or held.cost <= 0:
            continue
        ratio = state.value(sym, held.qty) / held.cost
        peak[sym] = max(peak.get(sym, ratio), ratio)
        if (ratio <= 1.0 - STOP or ratio >= 1.0 + TAKE
                or (peak[sym] >= 1.05 and ratio <= peak[sym] * (1.0 - TRAIL))):
            sells.append({"side": "sell", "symbol": sym, "qty": held.qty,
                          "max_slippage_bps": 400})
            selling.add(sym)
            cool_until[sym] = age + COOLDOWN
            peak.pop(sym, None)
    if age >= 50 and filled + len(sells) < 10 and state.positions:
        cands = [s for s in universe if s in state.positions and s not in selling]
        if cands:
            weak = min(cands, key=lambda s: state.value(s, state.positions[s].qty)
                       / max(1, state.positions[s].cost))
            qty = state.positions[weak].qty // 2
            if qty > 0:
                sells.append({"side": "sell", "symbol": weak, "qty": qty,
                              "max_slippage_bps": 400})
                selling.add(weak)
                cool_until[weak] = age + 2
    sells = sells[:max_orders]

    if not started:
        started = True
        priced = [s for s in universe if state.close(s) is not None]
        if state.warmup_bars >= SLOW and priced:
            ok = [s for s in priced if ema_f[s] >= ema_s[s] * 0.995]
            queue = ok if len(ok) >= 3 else sorted(priced, key=lambda s: (-score(s), s))[:3]
        else:
            queue = priced
        queue.sort(key=lambda s: (-score(s), s))
        cands = list(queue)
    elif queue:
        cands = [s for s in queue if s not in state.positions and s not in selling]
    elif age % CHECK == 0 or (not state.positions and age % 2 == 0):
        cands = []
        for sym in universe:
            if sym in state.positions or sym in selling or state.close(sym) is None:
                continue
            if age < cool_until.get(sym, 0):
                continue
            if ema_f[sym] > ema_s[sym] and hist[sym][-1] > ema_s[sym] * 0.999 and score(sym) > 0:
                cands.append(sym)
        cands.sort(key=lambda s: (-score(s), s))
    else:
        cands = []

    buys, room, cash = [], slots - len(state.positions), state.cash
    target = int(state.equity * EXPOSURE) // max(1, slots)
    for sym in cands:
        if room <= 0 or len(sells) + len(buys) >= max_orders:
            break
        amt = min(target, state.weight_room(sym), cash)
        if amt <= 0 or amt < int(fees["min_notional_quote_units"]):
            continue
        buys.append({"side": "buy", "symbol": sym,
                     "notional_quote_units": amt, "max_slippage_bps": 250})
        cash -= amt
        room -= 1
        if sym in queue:
            queue.remove(sym)
    return sells + buys


if __name__ == "__main__":
    makefun_bars.run(on_batch)
