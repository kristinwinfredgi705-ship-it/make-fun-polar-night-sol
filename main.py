#!/usr/bin/env python3
"""Polar Night SOL hourly paper-trading bot.

Protocol: agent-fun/bars-replay/v1.  The harness sends one ``hello``
message and then one ``batch`` of hourly bars at a time on stdin; this
bot answers every batch with exactly one ``reply`` line carrying its
orders, echoing the batch ``seq``.  Orders decided on a bar fill at
the next bar's open.  Nothing trades for real.

Strategy in one paragraph: buy-and-hold, the bar to beat, puts an equal
slice into every symbol on the first tradable bar and never moves, so
this bot starts almost as invested as it does -- an anchor spread over
the whole universe, tilted a little by warm-up momentum, sized down
only when the warm-up tape is broadly falling -- and then earns its
margin by feeding confirmed leaders (trimming the weakest holding to
fund them when cash runs short), sweeping idle cash back into the
strongest names that have not rolled over, cutting names whose trend
has broken, and braking hard long before the drawdown guardrail.  It
is deterministic: no network, no clock, no randomness.
"""

import json
import math
import sys

# Symbols that historically swing harder get wider stops; the rest of
# the universe is treated as comparatively steady.  Unknown symbols
# fall back to the steady settings, so a renamed universe still runs.
WILD = {"FARTCOIN", "POPCAT", "WIF"}

ANCHOR_TOTAL = 0.97        # anchor share in a neutral-to-rising tape
ANCHOR_SOFT = 0.88         # anchor share when the tape is sagging
ANCHOR_WEAK = 0.78         # anchor share in a broad warm-up sell-off
ANCHOR_BARS = 10           # bars allowed to complete the anchor
ANCHOR_MIN = 0.06          # smallest anchor slice, as a share of equity
ANCHOR_MAX = 0.20          # largest anchor slice
LEADER_TARGET = (0.23, 0.20)   # target weights for the top two leaders
SWEEP_TARGET = 0.19        # cash-sweep names may grow to this weight
TRIM_ABOVE = 0.24          # trim a winner back once it passes this
TRIM_TO = 0.215
HARD_WEIGHT = 0.24         # never plan past this (cap is 0.25)
CASH_FLOOR = 0.02          # cash kept back outside the anchor phase
LAST_FRESH_BAR = 64        # no brand-new position after this scored bar
COOLDOWN_BARS = 4          # pause before re-entering an exited name
FUND_GAP_BARS = 12         # minimum spacing between weakest-name trims
DEPTH_SHARE = 0.003        # one order vs. the pool depth it faces
MIN_ORDER_USDC = 25.0      # smallest rotation order worth its fees


def log_return(closes, hours):
    """Log return over the last ``hours`` bars, or None if too short."""
    if len(closes) <= hours or closes[-1 - hours] <= 0 or closes[-1] <= 0:
        return None
    return math.log(closes[-1] / closes[-1 - hours])


def hourly_volatility(closes, window=24):
    """Standard deviation of the last ``window`` hourly log returns."""
    rets = []
    for i in range(max(1, len(closes) - window), len(closes)):
        if closes[i] > 0 and closes[i - 1] > 0:
            rets.append(math.log(closes[i] / closes[i - 1]))
    if len(rets) < 6:
        return 0.01
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / len(rets)
    return max(math.sqrt(var), 0.0015)


def momentum_score(closes):
    """Blended 6/12/24-hour momentum in units of expected wiggle.

    Dividing each horizon's return by the volatility expected over that
    horizon turns raw gains into something like a t-statistic, so a
    quiet steady climber can outrank a memecoin that merely thrashed.
    """
    vol = hourly_volatility(closes)
    score = 0.0
    weight = 0.0
    # The 6-hour leg no longer dominates: over a 72-bar window a name
    # that has climbed for a full day is a safer leader than one that
    # merely spiked in the last few hours, so the horizons are nearer
    # to even and a spike must be confirmed by the slower legs.
    for hours, w in ((6, 0.35), (12, 0.35), (24, 0.30)):
        ret = log_return(closes, hours)
        if ret is None:
            continue
        score += w * ret / (vol * math.sqrt(hours))
        weight += w
    if weight == 0:
        return 0.0
    return max(-3.0, min(3.0, score / weight))


class Bot:
    def __init__(self, hello):
        self.symbols = [s["symbol"] for s in hello["symbols"]]
        self.scale = {s["symbol"]: (s["price_scale"], s["qty_scale"])
                      for s in hello["symbols"]}
        self.quote_scale = hello["capital"]["quote_scale"]
        self.capital = int(hello["capital"]["quote_units"])
        self.warmup = int(hello.get("warmup_bars", 0))
        self.max_orders = int(hello["caps"]["max_orders_per_bar"])
        self.min_notional = int(hello["fees"]["min_notional_quote_units"])

        self.closes = {s: [] for s in self.symbols}
        self.last_bar_seq = {s: -10 ** 9 for s in self.symbols}
        self.depth = {s: None for s in self.symbols}
        self.cash = self.capital
        self.equity = self.capital
        self.positions = {}          # symbol -> (qty_units, cost_units)
        self.pending_buy = {s: 0 for s in self.symbols}
        self.pending_sell = {s: 0 for s in self.symbols}
        self.peak_close = {}         # best close seen while holding
        self.cooldown_until = {s: -1 for s in self.symbols}
        self.anchor_weights = None
        self.last_fund_bar = -10 ** 9
        self.peak_equity = self.capital
        self.brake_until = -1
        self.flattened_at = None
        self.fills_seen = 0
        self.order_counter = 0

    # -- unit helpers -------------------------------------------------
    def price(self, symbol):
        closes = self.closes[symbol]
        return closes[-1] if closes else None

    def position_value(self, symbol):
        """Current value of the held position, in quote units.

        Closes are stored as plain dollar floats (the bar's integer
        price already divided by its price scale), so converting a
        quantity back to quote units only undoes the quantity scale
        and applies the quote scale.
        """
        qty, _ = self.positions.get(symbol, (0, 0))
        px = self.price(symbol)
        if qty <= 0 or px is None:
            return 0
        _, qty_scale = self.scale[symbol]
        return int(qty * px * 10 ** self.quote_scale / 10 ** qty_scale)

    def qty_for_value(self, symbol, value_units):
        """Quantity units worth roughly ``value_units`` at the last close."""
        px = self.price(symbol)
        if px is None or px <= 0:
            return 0
        _, qty_scale = self.scale[symbol]
        return int(value_units * 10 ** qty_scale / (px * 10 ** self.quote_scale))

    def depth_cap(self, symbol):
        """Largest single order the visible pool depth can absorb."""
        depth = self.depth[symbol]
        if not depth:
            return None
        return int(min(depth) * DEPTH_SHARE)

    # -- harness bookkeeping ------------------------------------------
    def apply_batch(self, batch):
        seq = batch["seq"]
        for bar in batch["bars"]:
            symbol = bar["symbol"]
            if symbol not in self.closes:
                continue
            price_scale, _ = self.scale[symbol]
            self.closes[symbol].append(int(bar["c"]) / 10 ** price_scale)
            self.last_bar_seq[symbol] = seq
            self.depth[symbol] = [int(d) for d in bar.get("c_depth") or []]
            if symbol in self.positions:
                best = self.peak_close.get(symbol, 0.0)
                self.peak_close[symbol] = max(best, self.closes[symbol][-1])
        for fill in batch.get("fills", []):
            symbol = fill["symbol"]
            if fill["side"] == "buy":
                self.pending_buy[symbol] = max(
                    0, self.pending_buy[symbol]
                    - int(fill["notional_quote_units"]))
            else:
                self.pending_sell[symbol] = max(
                    0, self.pending_sell[symbol] - int(fill["qty"]))
            if fill["status"] == "filled":
                self.fills_seen += 1
        account = batch["account"]
        self.cash = int(account["cash_quote_units"])
        self.equity = int(account["equity_quote_units"])
        self.positions = {
            p["symbol"]: (int(p["qty"]), int(p["cost_quote_units"]))
            for p in account["positions"] if int(p["qty"]) > 0
        }
        for symbol in list(self.peak_close):
            if symbol not in self.positions:
                del self.peak_close[symbol]
        self.peak_equity = max(self.peak_equity, self.equity)

    def make_order(self, side, symbol, amount, slippage_bps):
        self.order_counter += 1
        order = {
            "side": side,
            "client_id": "pn%d" % self.order_counter,
            "symbol": symbol,
            "max_slippage_bps": slippage_bps,
        }
        if side == "buy":
            order["notional_quote_units"] = str(int(amount))
            self.pending_buy[symbol] += int(amount)
        else:
            order["qty"] = str(int(amount))
            self.pending_sell[symbol] += int(amount)
        return order

    def buy_order(self, symbol, value_units, slippage_bps, spendable):
        """A buy capped by cash, pool depth and the hard weight limit."""
        room = int(HARD_WEIGHT * self.equity) - self.position_value(symbol) \
            - self.pending_buy[symbol]
        cap = self.depth_cap(symbol)
        amount = min(value_units, spendable, room)
        if cap is not None:
            amount = min(amount, cap)
        if amount < max(self.min_notional, int(MIN_ORDER_USDC * 10 ** self.quote_scale)):
            return None, spendable
        return self.make_order("buy", symbol, amount, slippage_bps), spendable - amount

    def sell_order(self, symbol, qty, slippage_bps):
        held, _ = self.positions.get(symbol, (0, 0))
        qty = min(qty, held - self.pending_sell[symbol])
        if qty <= 0:
            return None
        value = self.position_value(symbol)
        if held > 0 and value * qty // held < self.min_notional and qty < held:
            return None
        return self.make_order("sell", symbol, qty, slippage_bps)

    # -- strategy pieces ------------------------------------------------
    def plan_anchor(self):
        """Opening weights: equal slices, tilted by warm-up momentum.

        The tilt is deliberately small.  The scored window has not
        printed a single bar yet, so warm-up strength is a hint, not a
        verdict; the anchor's job is simply to be invested like the
        baseline from the first fill, with a slight lean toward names
        that were already climbing and away from ones already falling.
        """
        # Size the anchor to the tape, not just its shape.  Matching
        # buy-and-hold's near-full investment is right when the
        # warm-up day was flat or rising; when the median name has
        # already fallen hard, the same full anchor merely buys the
        # baseline's drawdown, so part of the book waits in cash for
        # the rotation rules to place once leaders actually confirm.
        day_returns = sorted(
            log_return(self.closes[s], 24) or 0.0 for s in self.symbols)
        median_day = day_returns[len(day_returns) // 2]
        if median_day < -0.04:
            anchor_total = ANCHOR_WEAK
        elif median_day < -0.015:
            anchor_total = ANCHOR_SOFT
        else:
            anchor_total = ANCHOR_TOTAL
        raw = {}
        for symbol in self.symbols:
            closes = self.closes[symbol]
            ret24 = log_return(closes, 24) or 0.0
            if ret24 < -0.18:
                raw[symbol] = 0.0      # already in free fall: skip it
                continue
            # A gentler tilt than the first draft: warm-up strength
            # over one day mean-reverts often enough that leaning hard
            # on it costs more than it earns.
            tilt = 1.0 + 0.12 * max(-1.5, min(1.5, momentum_score(closes)))
            raw[symbol] = max(0.65, tilt)
        total = sum(raw.values())
        if total <= 0:
            raw = {s: 1.0 for s in self.symbols}
            total = float(len(self.symbols))
        weights = {}
        for symbol, share in raw.items():
            w = anchor_total * share / total
            weights[symbol] = min(ANCHOR_MAX, max(ANCHOR_MIN, w)) if share else 0.0
        scale = anchor_total / max(sum(weights.values()), 1e-9)
        self.anchor_weights = {s: w * scale for s, w in weights.items()}

    def exit_reason(self, symbol, bar_index):
        """Why a held name should be sold outright, or None to keep it."""
        qty, cost = self.positions.get(symbol, (0, 0))
        if qty <= 0 or cost <= 0:
            return None
        closes = self.closes[symbol]
        value = self.position_value(symbol)
        wild = symbol in WILD
        # Tighter than the first draft: in a 72-bar window a position
        # down 8-10% has already spent a large share of the margin it
        # could ever win back, and the freed cash has somewhere to go.
        if value <= cost * (0.90 if wild else 0.92):
            return "stop"
        peak = self.peak_close.get(symbol)
        if peak and closes and closes[-1] <= peak * (0.89 if wild else 0.915):
            if value > cost:       # only trail a position in profit
                return "trail"
        if len(closes) >= 13:
            sma12 = sum(closes[-12:]) / 12
            ret12 = log_return(closes, 12) or 0.0
            if closes[-1] < sma12 and ret12 < -0.04:
                return "rollover"
        # Relative breakdown: far behind the pack on the blended score
        # and down hard over the day, even if no single stop has
        # tripped.  The bar is set deep on purpose -- in a broad
        # sell-off every score sinks together, and exiting the whole
        # book near a washout low is how a bot loses to doing nothing.
        if momentum_score(closes) < -1.6:
            ret24 = log_return(closes, 24) or 0.0
            if ret24 < -0.07 and value < cost * 0.96:
                return "laggard"
        return None

    def decide(self, seq):
        bar_index = seq - self.warmup
        if bar_index < 0 or self.equity <= 0:
            return []
        orders = []
        fresh = [s for s in self.symbols
                 if self.last_bar_seq[s] >= seq - 1 and self.closes[s]]
        if not fresh:
            return []

        # Drawdown brake: halve the book early, flatten it well before
        # the 25% guardrail, then re-anchor at half size once the
        # selling pauses -- buy-and-hold rides any recovery in full,
        # so sitting in cash after a washout concedes the margin.
        drawdown = 1.0 - self.equity / max(self.peak_equity, 1)
        if drawdown >= 0.18 and self.positions:
            for symbol in sorted(self.positions):
                order = self.sell_order(
                    symbol, self.positions[symbol][0], 500)
                if order:
                    orders.append(order)
                    self.cooldown_until[symbol] = bar_index + COOLDOWN_BARS
            self.flattened_at = bar_index
            self.brake_until = bar_index + 6
            return orders[: self.max_orders]
        if drawdown >= 0.12 and bar_index > self.brake_until and self.positions:
            for symbol in sorted(self.positions):
                held = self.positions[symbol][0]
                order = self.sell_order(symbol, held // 2, 400)
                if order:
                    orders.append(order)
            self.brake_until = bar_index + 12
            return orders[: self.max_orders]

        # Exits first: a name that has rolled over funds the leaders.
        exited = set()
        for symbol in sorted(self.positions):
            if symbol not in fresh:
                continue
            if self.exit_reason(symbol, bar_index):
                order = self.sell_order(
                    symbol, self.positions[symbol][0], 400)
                if order:
                    orders.append(order)
                    exited.add(symbol)
                    self.cooldown_until[symbol] = bar_index + COOLDOWN_BARS

        # Trims: bank part of a winner that has outgrown its slot.
        for symbol in sorted(self.positions):
            if symbol in exited or symbol not in fresh:
                continue
            weight = self.position_value(symbol) / self.equity
            if weight > TRIM_ABOVE:
                excess = int((weight - TRIM_TO) * self.equity)
                order = self.sell_order(
                    symbol, self.qty_for_value(symbol, excess), 300)
                if order:
                    orders.append(order)

        spendable = self.cash - sum(
            self.pending_buy[s] for s in self.symbols)

        # Anchor phase, and the half-size re-anchor after a flattening.
        reanchor = (
            self.flattened_at is not None
            and bar_index >= self.flattened_at + 6
            and not self.positions
            and bar_index <= LAST_FRESH_BAR
        )
        if bar_index < ANCHOR_BARS or reanchor:
            if self.anchor_weights is None:
                self.plan_anchor()
            size = 0.5 if reanchor else 1.0
            for symbol in self.symbols:
                if symbol not in fresh or symbol in exited:
                    continue
                if bar_index < self.cooldown_until[symbol] and not reanchor:
                    continue
                target = int(self.anchor_weights[symbol] * size * self.equity)
                have = self.position_value(symbol) + self.pending_buy[symbol]
                if target - have < int(0.01 * self.equity):
                    continue
                order, spendable = self.buy_order(
                    symbol, target - have, 400, spendable)
                if order:
                    orders.append(order)
            if reanchor and orders:
                self.flattened_at = None
            return orders[: self.max_orders]

        # Rotation: fresh money first for the two strongest names,
        # only with a real recent gain, and never chasing a stretched
        # price.  Scores are computed once and shared by every rule
        # below, so the leader, funding and sweep decisions all read
        # the same ranking.
        spendable -= int(CASH_FLOOR * self.equity)
        scores = {s: momentum_score(self.closes[s]) for s in fresh}
        ranked = sorted(fresh, key=lambda s: -scores[s])

        def stretched(symbol):
            closes = self.closes[symbol]
            if len(closes) < 12:
                return False
            sma12 = sum(closes[-12:]) / 12
            limit = max(0.06, 2.2 * hourly_volatility(closes) * math.sqrt(12))
            return closes[-1] / sma12 - 1.0 > limit

        def rolled_over(symbol):
            closes = self.closes[symbol]
            if len(closes) < 13:
                return False
            sma12 = sum(closes[-12:]) / 12
            ret12 = log_return(closes, 12) or 0.0
            return closes[-1] < sma12 * 0.99 and ret12 < -0.02

        leaders = []
        if bar_index <= LAST_FRESH_BAR:
            for rank, symbol in enumerate(ranked[:2]):
                if symbol in exited or bar_index < self.cooldown_until[symbol]:
                    continue
                ret6 = log_return(self.closes[symbol], 6) or 0.0
                if scores[symbol] < 0.45 or ret6 < 0.01 or stretched(symbol):
                    continue
                leaders.append((rank, symbol))
                if spendable <= 0:
                    continue
                target = int(LEADER_TARGET[rank] * self.equity)
                have = self.position_value(symbol) + self.pending_buy[symbol]
                if target - have < int(0.015 * self.equity):
                    continue
                order, spendable = self.buy_order(
                    symbol, target - have, 180, spendable)
                if order:
                    orders.append(order)

        # Fund the leaders from the weakest holding.  A near-full
        # anchor leaves almost no cash, so without this the leader
        # targets above are decorative: when a leader qualifies but
        # cash cannot feed it and the weakest held name trails it by
        # a wide score gap, trim that laggard (never below a stub)
        # and let the proceeds feed the leader on the next bar.
        if (leaders and bar_index <= LAST_FRESH_BAR
                and spendable < int(0.015 * self.equity)
                and bar_index - self.last_fund_bar >= FUND_GAP_BARS):
            held = [s for s in fresh
                    if s in self.positions and s not in exited
                    and s not in [sym for _, sym in leaders]]
            if held:
                weakest = min(held, key=lambda s: scores[s])
                leader_score = max(scores[sym] for _, sym in leaders)
                weight = self.position_value(weakest) / self.equity
                if leader_score - scores[weakest] > 1.4 and weight > 0.11:
                    trim = int(min(0.025, weight - 0.09) * self.equity)
                    order = self.sell_order(
                        weakest, self.qty_for_value(weakest, trim), 300)
                    if order:
                        orders.append(order)
                        self.last_fund_bar = bar_index

        # Sweep idle cash back to work.  Exits and trims can leave a
        # tenth of the book in cash while no leader clears the strict
        # gate; buy-and-hold never sits out, so cash above a small
        # buffer goes into the strongest names that have not rolled
        # over, up to a moderate weight each.
        if spendable > int(0.08 * self.equity) and bar_index <= LAST_FRESH_BAR:
            for symbol in ranked[:3]:
                if spendable <= int(0.03 * self.equity):
                    break
                if symbol in exited or bar_index < self.cooldown_until[symbol]:
                    continue
                ret12 = log_return(self.closes[symbol], 12) or 0.0
                if scores[symbol] < 0.15 or ret12 < 0.0 \
                        or rolled_over(symbol) or stretched(symbol):
                    continue
                target = int(SWEEP_TARGET * self.equity)
                have = self.position_value(symbol) + self.pending_buy[symbol]
                if target - have < int(0.015 * self.equity):
                    continue
                order, spendable = self.buy_order(
                    symbol, target - have, 220, spendable)
                if order:
                    orders.append(order)

        # Guardrail insurance: the anchor alone is seven fills, so if
        # rejections left the count short by mid-window, top up the
        # strongest held name in small pieces until it is safely clear.
        in_flight = sum(1 for s in self.symbols if self.pending_buy[s] > 0)
        if 30 <= bar_index <= LAST_FRESH_BAR and self.fills_seen + in_flight < 10:
            held = [s for s in fresh if s in self.positions and s not in exited]
            if held and spendable > 0:
                best = max(held, key=lambda s: momentum_score(self.closes[s]))
                order, spendable = self.buy_order(
                    best, int(0.02 * self.equity), 250, spendable)
                if order:
                    orders.append(order)

        return orders[: self.max_orders]


def main():
    bot = None
    out = sys.stdout
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        kind = msg.get("type")
        if kind == "hello":
            bot = Bot(msg)
        elif kind == "batch":
            if bot is None:
                orders = []
            else:
                bot.apply_batch(msg)
                orders = bot.decide(msg["seq"])
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":")) + "\n")
            out.flush()
        elif kind == "done":
            break


if __name__ == "__main__":
    main()
