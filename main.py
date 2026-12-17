"""Kestrel Breakout Ladder - deterministic bars-replay/v1 bot.

Long only, no leverage, no clock, no randomness. The 72h final window
starts cold, and buy-and-hold is a fully invested equal basket, so this
bot tries to beat it two ways buy-and-hold cannot: concentrate into the
names actually breaking out, and step aside when a held name rolls over.

1. Probe (bar 0): 6% of equity in every symbol (42% for seven names).
   Real participation while the first hours print, instead of a blind
   all-in at the open.
2. Ladder checks every 24 bars (bars 24, 48, ...), plus one add-only
   scale-in at bar 36 that may buy but never sell. Each symbol is scored
   on volatility-normalised 10h momentum plus a breakout term (close
   versus the highest close of the prior 16 bars):
       score = ret10 / (sigma10 * sqrt(10) + 0.004)
               + 6 * (close / prior_high16 - 1)
   Only positive scores are bought, at most the top four, weighted by
   score share. Total exposure scales with breadth (fraction of symbols
   with ret10 > 0): 45% when nothing is working, up to 95% when the
   whole board is green. Each name is capped at 24% of equity.
3. Hourly guard on every bar: a position whose close is 9% below its
   highest close since it was first seen held, or 7% below its average
   cost, is sold in full and benched for 16 bars. Winners are left
   alone; there is no take-profit trim.
4. A 7%-of-equity no-trade band around ladder targets keeps turnover
   (fee + slippage + pool impact on every rotation) down. An earlier,
   faster version (8-bar ladder, tight stops) churned ~36 trades per
   72h window and whipsawed; the slower ladder above was chosen after
   backtesting both on the kit dev window and its price mirror.
5. Orders cap slippage at 300bps from the decision close; an order
   refused for slippage or a missing bar is retried at most twice.

Local backtest (own simulator: next-open fills, 10bps fee, 5bps
slippage, constant-product impact; kit dev window): over 17 overlapping
72h windows the bot averaged -$145 versus buy-and-hold's -$265 (excess
+$120, ahead in 12/17, max drawdown 4.7%); on price-mirrored (uptrend)
copies it averaged +$59 versus +$212 (excess -$152, ahead in 5/17). It
wins by losing less and concentrating breakouts in downtrends, and
gives back part of a broad rally to cash drag. The dev window is one
downtrend regime; neither number predicts the unseen final window.
"""

import math
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

PROBE_WEIGHT = 0.06       # per-symbol opening probe, fraction of equity
LADDER_EVERY = 24         # bars between ladder checks
MOM_BARS = 10             # momentum / volatility lookback
HIGH_BARS = 16            # breakout reference window
PICKS = 4              # max names targeted after a ladder check
BREAKOUT_W = 6.0       # weight of breakout term in score
SCORE_MIN = 0.0        # minimum score to be bought
ADD_BARS = (36,)       # add-only scale-in checks between ladder checks
BAND = 0.07               # no-trade band, fraction of equity
E_FLOOR = 0.45            # exposure when breadth is zero
E_SPAN = 0.50             # extra exposure at full breadth (max 0.95)
MAX_WEIGHT = 0.24         # per-symbol target cap (harness cap is 0.25)
TRAIL_STOP = 0.09        # sell if close falls this far below peak close
COST_STOP = 0.07         # sell if close falls this far below avg cost
BENCH_BARS = 16           # bars a stopped-out symbol sits out
SLIPPAGE_BPS = 300
MAX_RETRIES = 2

closes = {}               # symbol -> [close, ...] in arrival order
peaks = {}                # symbol -> highest close while held
bench_until = {}          # symbol -> first rel bar it may be bought again
sent = {}                 # client_id -> (order dict, retries used)
counter = [0]


def _client_id():
    counter[0] += 1
    return "b%d" % counter[0]


def _ret(symbol, bars):
    hist = closes.get(symbol, [])
    if len(hist) <= bars or hist[-1 - bars] <= 0:
        return None
    return hist[-1] / hist[-1 - bars] - 1.0


def _sigma(symbol, bars):
    hist = closes.get(symbol, [])
    if len(hist) <= bars:
        return None
    rets = [hist[i] / hist[i - 1] - 1.0 for i in range(len(hist) - bars, len(hist))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return math.sqrt(var)


def _lookback(symbol):
    """Momentum lookback, shortened early so bar-6 scale-ins can score."""
    return min(MOM_BARS, len(closes.get(symbol, [])) - 1)


def _score(symbol):
    bars = _lookback(symbol)
    if bars < 4:
        return None
    mom = _ret(symbol, bars)
    sigma = _sigma(symbol, bars)
    hist = closes.get(symbol, [])
    if mom is None or sigma is None or len(hist) < 3:
        return None
    prior = hist[-1 - HIGH_BARS:-1] if len(hist) > HIGH_BARS else hist[:-1]
    breakout = hist[-1] / max(prior) - 1.0 if prior and max(prior) > 0 else 0.0
    return mom / (sigma * math.sqrt(bars) + 0.004) + BREAKOUT_W * breakout


def _buy(state, symbol, spend, cash, orders):
    min_notional = int(state.hello["fees"]["min_notional_quote_units"])
    spend = min(int(spend), int(cash), int(state.weight_room(symbol)))
    if spend < max(min_notional, 1) or state.close(symbol) is None:
        return cash
    order = {
        "side": "buy",
        "client_id": _client_id(),
        "symbol": symbol,
        "notional_quote_units": spend,
        "max_slippage_bps": SLIPPAGE_BPS,
    }
    orders.append(order)
    sent[order["client_id"]] = (order, 0)
    return cash - spend


def _sell(state, symbol, qty, orders):
    held = state.positions.get(symbol)
    if held is None:
        return
    qty = min(int(qty), held.qty)
    if qty <= 0:
        return
    order = {
        "side": "sell",
        "client_id": _client_id(),
        "symbol": symbol,
        "qty": qty,
        "max_slippage_bps": SLIPPAGE_BPS,
    }
    orders.append(order)
    sent[order["client_id"]] = (order, 0)


def _probe(state):
    orders = []
    cash = state.cash
    each = PROBE_WEIGHT * state.equity
    for entry in state.hello["symbols"]:
        cash = _buy(state, entry["symbol"], each, cash, orders)
    return orders


def _ladder(state, rel, add_only=False):
    symbols = [s["symbol"] for s in state.hello["symbols"]]
    scores = {}
    green = 0
    counted = 0
    for symbol in symbols:
        mom = _ret(symbol, _lookback(symbol)) if _lookback(symbol) >= 4 else None
        if mom is not None:
            counted += 1
            green += 1 if mom > 0 else 0
        score = _score(symbol)
        if score is not None and rel >= bench_until.get(symbol, 0):
            scores[symbol] = score
    if not scores or counted == 0:
        return []
    breadth = green / counted
    exposure = E_FLOOR + E_SPAN * breadth
    ranked = sorted(scores, key=lambda s: (-scores[s], s))
    picks = [s for s in ranked if scores[s] > SCORE_MIN][:PICKS]
    cap = min(MAX_WEIGHT, state.hello["caps"]["max_weight_bps"] / 10000.0 - 0.01)
    equity = float(state.equity)
    targets = {}
    if picks:
        total = sum(scores[s] for s in picks)
        for symbol in picks:
            weight = exposure * scores[symbol] / total
            targets[symbol] = min(weight, cap) * equity
    orders = []
    held_value = {}
    for symbol, held in state.positions.items():
        value = float(state.value(symbol, held.qty))
        held_value[symbol] = value
        excess = value - targets.get(symbol, 0.0)
        if not add_only and excess > BAND * equity and value > 0:
            qty = held.qty if symbol not in targets else int(held.qty * excess / value)
            _sell(state, symbol, qty, orders)
            held_value[symbol] = value - excess
    cash = state.cash
    for symbol in picks:
        need = targets[symbol] - held_value.get(symbol, 0.0)
        if need > BAND * equity:
            cash = _buy(state, symbol, need, cash, orders)
    return orders


def _guard(state, rel):
    """Hourly trailing / cost stop. Returns sell orders, possibly empty."""
    orders = []
    for symbol, held in list(state.positions.items()):
        hist = closes.get(symbol, [])
        if not hist or held.qty <= 0:
            continue
        close = hist[-1]
        peaks[symbol] = max(peaks.get(symbol, close), close)
        value = float(state.value(symbol, held.qty))
        avg_cost_value = float(held.cost)
        trail_hit = close <= peaks[symbol] * (1.0 - TRAIL_STOP)
        cost_hit = avg_cost_value > 0 and value <= avg_cost_value * (1.0 - COST_STOP)
        if trail_hit or cost_hit:
            _sell(state, symbol, held.qty, orders)
            bench_until[symbol] = rel + BENCH_BARS
            peaks.pop(symbol, None)
    # Forget peaks of names no longer held so a re-entry starts fresh.
    for symbol in list(peaks):
        if symbol not in state.positions:
            peaks.pop(symbol, None)
    return orders


def _retries(state, batch):
    orders = []
    cash = state.cash
    for fill in batch.get("fills", []):
        if fill.get("status") != "rejected":
            continue
        if fill.get("reason") not in ("max_slippage", "no_bar"):
            continue
        entry = sent.get(fill.get("client_id"))
        if entry is None:
            continue
        order, used = entry
        if used >= MAX_RETRIES:
            continue
        retry = dict(order)
        retry["client_id"] = _client_id()
        if retry["side"] == "buy":
            spend = min(int(retry["notional_quote_units"]), int(cash),
                        int(state.weight_room(retry["symbol"])))
            if spend < int(state.hello["fees"]["min_notional_quote_units"]):
                continue
            retry["notional_quote_units"] = spend
            cash -= spend
        else:
            held = state.positions.get(retry["symbol"])
            if held is None or held.qty <= 0:
                continue
            retry["qty"] = min(int(retry["qty"]), held.qty)
        orders.append(retry)
        sent[retry["client_id"]] = (retry, used + 1)
    return orders


def on_batch(state, batch):
    for bar in batch["bars"]:
        closes.setdefault(bar["symbol"], []).append(float(int(bar["c"])))
    if state.warming_up:
        return []
    rel = state.seq - state.warmup_bars
    if rel == 0:
        return _probe(state)
    guard_orders = _guard(state, rel)
    if guard_orders:
        return guard_orders
    if rel in ADD_BARS:
        return _ladder(state, rel, add_only=True)
    if rel % LADDER_EVERY == 0:
        return _ladder(state, rel)
    return _retries(state, batch)


if __name__ == "__main__":
    makefun_bars.run(on_batch)
