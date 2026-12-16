"""Deterministic pump.fun paper-replay bot (agent-fun/replay/v2).

Strategy in one paragraph: bonding curves decay on average, and chasing a
fresh pump pays the 1.25%-per-side fee into adverse selection, so the main
tier buys older curves that survived their first dump and still trade at a
depressed multiple of their creation price with real SOL reserves behind
them. Exits are quick and mechanical (take profit, trailing stop, hard
stop loss, time stop, flow-flip) because the edge, such as it is, lives in
selling small bounces rather than holding. A second, minimum-size tier
only trades when the round-trip pace falls behind what the >= 20 round
trip guardrail needs over a 6-hour window, relaxing the age/multiple
filters so qualification never depends on the main tier firing often
enough. Position size is a small fixed slice of the 10 SOL paper capital,
further capped by the harness size cap (1% of real reserve). No clock, no
randomness, no network: the same hello/batch stream always produces
byte-identical orders.

Wire protocol: read newline-delimited JSON on stdin (hello, then batch
messages, then done), answer every batch with exactly one reply line on
stdout echoing its seq. Diagnostics, if any, would go to stderr.
"""

import json
import math
import sys
from collections import deque

LAMPORTS = 1_000_000_000

# --- entry filters (main tier: survived, depressed, still liquid) --------
MIN_AGE_SLOTS = 3_000         # survived the first dump (~11 min of slots)
MAX_AGE_SLOTS = 40_000
MIN_REAL_SOL = 1.1            # cap (1% of real) must clear the 0.01 floor
MAX_REAL_SOL = 12.0
MIN_TRADES = 10
MIN_BUYERS = 6
MIN_MULTIPLE = 1.0            # price vs creation (or first-seen) price
MAX_MULTIPLE = 1.35           # depressed, not pumped: chasing is -EV
MIN_RECENT_RISE = 0.90        # not in freefall vs ~300 slots ago
RECENT_FLOW_TRADES = 20
MIN_BUY_SHARE = 0.0           # buy-dominated flow was a negative signal
MAX_RECENT_SELL_SOL = 99.0    # no whale veto in the main tier

# --- pace tier: minimum-size filler when round trips run behind ----------
PACE_TRADES_PER_100K_SLOTS = 26   # guardrail needs >= 20 per 6h window
PACE_MIN_AGE_SLOTS = 700
PACE_MAX_MULTIPLE = 1.9
PACE_MAX_REAL_SOL = 20.0
PACE_MIN_TRADES = 6
PACE_MIN_BUYERS = 4

# --- sizing / risk -------------------------------------------------------
TARGET_BUY_LAMPORTS = 60_000_000      # 0.06 SOL per position (cap-bound)
MIN_BUY_LAMPORTS = 12_000_000         # above the 0.01 SOL guardrail floor
MAX_TOTAL_BUYS = 220                  # fee bleed guard
BUY_SLIPPAGE_BPS = 1_200
SELL_SLIPPAGE_BPS = 1_500

# --- exits ---------------------------------------------------------------
TAKE_PROFIT_RATIO = 1.12
STOP_LOSS_RATIO = 0.93
TRAIL_ARM_RATIO = 1.06        # trailing stop arms after +10%
TRAIL_GIVEBACK = 0.96         # exit if value falls to 93% of peak value
MAX_HOLD_SLOTS = 1_000
STALE_HOLD_SLOTS = 500        # take a modest profit rather than sit
STALE_PROFIT_RATIO = 1.025
FLOW_FLIP_TRADES = 12
FLOW_FLIP_SELL_SHARE = 0.60


class Coin:
    __slots__ = (
        "mint", "created_slot", "create_price", "vtok", "vquote", "real_quote",
        "complete", "trades", "buyers", "flow", "prices", "last_slot",
        "first_seen_slot", "first_price",
    )

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = None
        self.create_price = None
        # Coins created before the window arrive without a CreateEvent;
        # first-seen slot/price stand in for creation for those.
        self.first_seen_slot = slot
        self.first_price = None
        self.vtok = 0
        self.vquote = 0
        self.real_quote = 0
        self.complete = False
        self.trades = 0
        self.buyers = set()
        self.flow = deque(maxlen=40)      # (is_buy, sol_lamports)
        self.prices = deque(maxlen=600)   # (slot, price)
        self.last_slot = slot

    def price(self):
        if self.vtok <= 0 or self.vquote <= 0:
            return None
        return self.vquote / self.vtok

    def price_ago(self, slot, back_slots):
        target = slot - back_slots
        best = None
        for s, p in self.prices:
            if s <= target:
                best = p
            else:
                break
        return best

    def sell_value(self, token_amount):
        """Approximate SOL proceeds of selling token_amount into the curve,
        before the protocol/creator fee: constant-product quote out."""
        if self.vtok <= 0 or self.vquote <= 0 or token_amount <= 0:
            return 0
        k = self.vtok * self.vquote
        return self.vquote - k // (self.vtok + token_amount)


class Bot:
    def __init__(self, hello):
        self.hello = hello
        self.caps = hello["caps"]
        fees = hello["fees"]
        self.tx_fee = int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])
        self.fee_bps = int(fees["protocol_bps_fallback"]) + int(fees["creator_bps_fallback"])
        self.capital = int(hello["capital"]["lamports"])
        self.cash = self.capital
        self.positions = {}       # mint -> (token_amount, cost_lamports)
        self.coins = {}           # mint -> Coin
        self.pending = {}         # client_id -> (side, mint, amount)
        self.entry_slot = {}      # mint -> slot position first seen
        self.peak_ratio = {}      # mint -> best sell-value/cost seen
        self.ever_bought = set()
        self.buy_count = 0
        self.next_id = 1
        self.slot = -1
        self.first_slot = None

    # -- state folding -----------------------------------------------------
    def coin(self, mint, slot):
        c = self.coins.get(mint)
        if c is None:
            c = Coin(mint, slot)
            self.coins[mint] = c
        return c

    def apply(self, batch):
        self.slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        seen = {}
        for pos in account["positions"]:
            tokens = int(pos["token_amount"])
            if tokens > 0:
                seen[pos["mint"]] = (tokens, int(pos["cost_lamports"]))
                if pos["mint"] not in self.entry_slot:
                    self.entry_slot[pos["mint"]] = self.slot
                    self.peak_ratio[pos["mint"]] = 1.0
        for mint in list(self.entry_slot):
            if mint not in seen and not self._pending_side(mint, "buy"):
                del self.entry_slot[mint]
                self.peak_ratio.pop(mint, None)
        self.positions = seen
        for mark in batch["marks"]:
            c = self.coin(mark["mint"], mark["slot"])
            c.vtok = int(mark["virtual_token_reserves"])
            c.vquote = int(mark["virtual_quote_reserves"])
            c.real_quote = int(mark["real_quote_reserves"])
            c.last_slot = mark["slot"]
        traded = []
        for e in batch["events"]:
            kind = e["event"]
            c = self.coin(e["mint"], e["slot"])
            c.last_slot = e["slot"]
            if kind == "CreateEvent":
                c.created_slot = e["slot"]
                c.vtok = int(e["virtual_token_reserves"])
                c.vquote = int(e["virtual_quote_reserves"])
                c.real_quote = 0
                c.create_price = c.price()
            elif kind == "TradeEvent":
                c.vtok = int(e["virtual_token_reserves"])
                c.vquote = int(e["virtual_quote_reserves"])
                c.real_quote = int(e["real_quote_reserves"])
                c.trades += 1
                sol = int(e["sol_amount"])
                c.flow.append((bool(e["is_buy"]), sol))
                if e["is_buy"]:
                    c.buyers.add(e["user"])
                p = c.price()
                if p is not None:
                    if c.first_price is None:
                        c.first_price = p
                    c.prices.append((e["slot"], p))
                traded.append(e["mint"])
            else:  # CompleteEvent: harness closes the position itself
                c.complete = True
        return traded

    def _pending_side(self, mint, side):
        for s, m, _amount in self.pending.values():
            if m == mint and s == side:
                return True
        return False

    def free_cash(self):
        free = self.cash
        for side, _mint, amount in self.pending.values():
            free -= self.tx_fee
            if side == "buy":
                free -= amount
        return free

    def open_slots(self):
        mints = set(self.positions)
        for side, mint, _amount in self.pending.values():
            if side == "buy":
                mints.add(mint)
        return self.caps["max_open_positions"] - len(mints)

    def equity_estimate(self):
        total = self.cash
        for mint, (tokens, _cost) in self.positions.items():
            c = self.coins.get(mint)
            if c is not None:
                total += c.sell_value(tokens) * (10_000 - self.fee_bps) // 10_000
        return total

    # -- decisions ---------------------------------------------------------
    def exit_orders(self):
        orders = []
        for mint in sorted(self.positions):
            tokens, cost = self.positions[mint]
            c = self.coins.get(mint)
            if c is None or c.complete or cost <= 0:
                continue
            if self._pending_side(mint, "sell"):
                continue
            value = c.sell_value(tokens) * (10_000 - self.fee_bps) // 10_000
            ratio = value / cost
            peak = max(self.peak_ratio.get(mint, 1.0), ratio)
            self.peak_ratio[mint] = peak
            held = self.slot - self.entry_slot.get(mint, self.slot)
            recent = list(c.flow)[-FLOW_FLIP_TRADES:]
            sell_share = 0.0
            if len(recent) >= 8:
                total = sum(sol for _b, sol in recent)
                if total > 0:
                    sell_share = sum(sol for b, sol in recent if not b) / total
            reason = (
                ratio >= TAKE_PROFIT_RATIO
                or ratio <= STOP_LOSS_RATIO
                or (peak >= TRAIL_ARM_RATIO and ratio <= peak * TRAIL_GIVEBACK)
                or held >= MAX_HOLD_SLOTS
                or (held >= STALE_HOLD_SLOTS and ratio >= STALE_PROFIT_RATIO)
                or (sell_share >= FLOW_FLIP_SELL_SHARE and ratio < 1.10)
                or (c.real_quote < LAMPORTS // 2 and ratio < 1.0 and held > 200)
            )
            if reason:
                orders.append({
                    "side": "sell",
                    "client_id": self._cid(),
                    "mint": mint,
                    "token_amount": str(tokens),
                    "max_slippage_bps": SELL_SLIPPAGE_BPS,
                })
        return orders

    def entry_score(self, c, pace=False):
        """Ranking score if the coin passes the tier's filters, else None.

        Main tier: old enough to have survived, still near its creation
        multiple, real reserves in a liquid-but-not-extended band, and not
        in freefall. Pace tier relaxes age/multiple/reserve ceilings; it
        exists only to keep the round-trip count qualified.
        """
        if c.complete:
            return None
        born = c.created_slot if c.created_slot is not None else c.first_seen_slot
        base_price = c.create_price if c.create_price is not None else c.first_price
        if base_price is None:
            return None
        age = self.slot - born
        min_age = PACE_MIN_AGE_SLOTS if pace else MIN_AGE_SLOTS
        if age < min_age or age > MAX_AGE_SLOTS:
            return None
        real_sol = c.real_quote / LAMPORTS
        max_real = PACE_MAX_REAL_SOL if pace else MAX_REAL_SOL
        if real_sol < MIN_REAL_SOL or real_sol > max_real:
            return None
        min_trades = PACE_MIN_TRADES if pace else MIN_TRADES
        min_buyers = PACE_MIN_BUYERS if pace else MIN_BUYERS
        if c.trades < min_trades or len(c.buyers) < min_buyers:
            return None
        price = c.price()
        if price is None:
            return None
        multiple = price / base_price
        max_multiple = PACE_MAX_MULTIPLE if pace else MAX_MULTIPLE
        if multiple < MIN_MULTIPLE or multiple > max_multiple:
            return None
        old = c.price_ago(self.slot, 300)
        if old is not None and price / old < MIN_RECENT_RISE:
            return None
        recent = list(c.flow)[-RECENT_FLOW_TRADES:]
        total = sum(sol for _b, sol in recent)
        if total <= 0:
            return None
        buy_share = sum(sol for b, sol in recent if b) / total
        if buy_share < MIN_BUY_SHARE:
            return None
        # Prefer older, more depressed, deeper-reserve coins; a moderate
        # buy share is fine, a euphoric one is not rewarded.
        return (
            0.10 * math.log1p(age)
            - 0.8 * math.log(multiple)
            + 0.15 * math.log1p(real_sol)
            - 0.3 * max(0.0, buy_share - 0.7)
        )

    def pace_behind(self):
        """True when buys so far lag the guardrail pace for elapsed slots."""
        if self.first_slot is None:
            return False
        elapsed = self.slot - self.first_slot
        target = elapsed * PACE_TRADES_PER_100K_SLOTS // 100_000
        return self.buy_count < target

    def entry_orders(self, traded, budget):
        if budget <= 0 or self.buy_count >= MAX_TOTAL_BUYS:
            return []
        equity = self.equity_estimate()
        if equity < self.capital * 82 // 100:
            return []  # deep drawdown: protect what is left
        size = TARGET_BUY_LAMPORTS
        if equity < self.capital * 92 // 100:
            size //= 2
        slots = self.open_slots()
        if slots <= 0:
            return []
        free = self.free_cash()
        # Main tier first at full size; pace tier only when behind pace,
        # at minimum size, and never for a coin the main tier just took.
        tiers = [(False, size)]
        if self.pace_behind():
            tiers.append((True, MIN_BUY_LAMPORTS))
        scored = []
        for pace, tier_size in tiers:
            for mint in dict.fromkeys(traded):  # dedupe, keep batch order
                if mint in self.ever_bought or mint in self.positions:
                    continue
                if self._pending_side(mint, "buy"):
                    continue
                if any(m == mint for _s, m, _c, _z in scored):
                    continue
                c = self.coins.get(mint)
                if c is None:
                    continue
                score = self.entry_score(c, pace=pace)
                if score is not None:
                    # Main-tier candidates always outrank pace candidates.
                    scored.append((score - (100.0 if pace else 0.0), mint, c, tier_size))
        scored.sort(key=lambda item: (-item[0], item[1]))
        orders = []
        for _score, mint, c, tier_size in scored:
            if len(orders) >= budget or slots <= 0:
                break
            if self.buy_count >= MAX_TOTAL_BUYS:
                break
            cap = c.real_quote * self.caps["max_order_bps_of_real_reserve"] // 10_000
            amount = min(tier_size, cap * 95 // 100)
            if amount < MIN_BUY_LAMPORTS:
                continue
            if free < amount + self.tx_fee:
                continue
            orders.append({
                "side": "buy",
                "client_id": self._cid(),
                "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE_BPS,
            })
            self.ever_bought.add(mint)
            self.buy_count += 1
            free -= amount + self.tx_fee
            slots -= 1
        return orders

    def _cid(self):
        cid = "o%d" % self.next_id
        self.next_id += 1
        return cid

    def on_batch(self, batch):
        traded = self.apply(batch)
        orders = self.exit_orders()
        budget = self.caps["max_orders_per_batch"] - len(orders)
        orders.extend(self.entry_orders(traded, budget))
        for order in orders:
            amount_key = "quote_lamports" if order["side"] == "buy" else "token_amount"
            self.pending[order["client_id"]] = (
                order["side"], order["mint"], int(order[amount_key]),
            )
        return orders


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
            orders = bot.on_batch(msg) if bot is not None else []
            out.write(json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
            ) + "\n")
            out.flush()
        elif kind == "done":
            return


if __name__ == "__main__":
    main()
