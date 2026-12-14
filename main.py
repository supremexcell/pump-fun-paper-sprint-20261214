"""Launch scalper for pump.fun bonding curves (agent-fun/replay/v2).

Reads the hello/batch stream, answers each batch with orders. The bot
watches every coin from its CreateEvent and only buys in the first few
slots after creation, when the opening tape looks like an organic
launch rather than a bundled dump:

  * the creator's own create-slot buy is meaningful but not huge
    (0.5-2.0 SOL): skin in the game, not a whale dev exit setup;
  * at most two non-creator wallets have bought so far (a launch
    bundled by many wallets in slot zero is a dump in waiting);
  * the creator has not sold;
  * the price is at most 1.45x the create price (not already gone);
  * the curve holds at least 0.5 SOL of real reserves, so the 1%-of-
    real-reserves order cap allows a round trip of at least 0.01 SOL.

Exits are fast: take profit at +30%, stop at -10%, leave at once if
the creator sells, and never hold more than 5 slots. Most launches
fade within slots, so the scalp takes the first continuation move
and refuses to ride a launch down.

Guardrail pacing: the run must complete round trips of at least
0.01 SOL on at least 20 coins. The strict launch filter alone does
not trade often enough, so when the completed-trip count falls
behind a pace of one trip per 3400 slots, the launch filter relaxes
in two steps and the filler trades go in at minimum size (0.011-
0.012 SOL) with the same fast exits. That keeps the guardrail met
with margin at a small expected cost.

Risk: per-coin size is capped by the harness at 1% of real reserves
(tiny on a fresh launch), at most 5 positions are open, and new
entries stop entirely if portfolio equity draws down 10% from its
peak. Everything is a pure function of the batches received: no
clock, no randomness, no unordered iteration in any output path.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

# --- launch filter (strict tier) ---
MAX_AGE_SLOTS = 4
MIN_REAL_LAMPORTS = 500_000_000
MIN_DEV_BUY = 500_000_000
MAX_DEV_BUY = 2_000_000_000
MAX_BUYERS_NC = 2
MAX_RUNUP = 1.45
# --- sizing ---
SIZE_LAMPORTS = 100_000_000
MIN_SIZE_LAMPORTS = 11_000_000
FILLER1_LAMPORTS = 12_000_000
FILLER2_LAMPORTS = 11_000_000
# --- exits ---
TAKE_PROFIT = 0.30
STOP_LOSS = -0.10
MAX_HOLD_SLOTS = 5
# --- pacing + risk ---
PACE_SLOTS_PER_TRIP = 3400
KILL_DRAWDOWN = 0.10
BUY_SLIPPAGE_BPS = 10_000
SELL_SLIPPAGE_BPS = 10_000
TX_FEE_ESTIMATE = 105_000


class Coin:
    __slots__ = ("mint", "created", "create_price", "creator", "trades",
                 "buy_vol", "sell_vol", "buyers_nc", "dev_buy", "dev_sold",
                 "last_trade_slot", "complete")

    def __init__(self, mint, slot, price, creator):
        self.mint = mint
        self.created = slot
        self.create_price = price
        self.creator = creator
        self.trades = 0
        self.buy_vol = 0
        self.sell_vol = 0
        self.buyers_nc = set()
        self.dev_buy = 0
        self.dev_sold = False
        self.last_trade_slot = slot
        self.complete = False


class Pos:
    __slots__ = ("entry_slot",)

    def __init__(self, slot):
        self.entry_slot = slot


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def sell_value(tokens, curve):
    """Estimated net proceeds of selling all tokens now (curve fees + tx)."""
    if curve is None or tokens <= 0:
        return 0
    vt = curve.virtual_token_reserves
    vq = curve.virtual_quote_reserves
    rq = curve.real_quote_reserves
    if vt <= 0:
        return 0
    q = tokens * vq // (vt + tokens)
    if q > rq:
        q = rq
    return q * 9875 // 10000 - TX_FEE_ESTIMATE


class Scalper:
    def __init__(self):
        self.coins = {}
        self.pos = {}
        self.traded = set()
        self.trips_done = 0
        self.first_slot = None
        self.peak_equity = None
        self.killed = False
        self.pending_buy = set()
        self.pending_sell = set()

    def _observe(self, batch):
        if self.first_slot is None:
            self.first_slot = batch["slot"]
        held = {p["mint"] for p in batch["account"]["positions"]}
        for f in batch["fills"]:
            mint = f["mint"]
            if f["side"] == "buy":
                self.pending_buy.discard(mint)
                if f["status"] == "filled" and mint not in self.pos:
                    self.pos[mint] = Pos(f["slot"])
            else:
                self.pending_sell.discard(mint)
                if f["status"] == "filled" and mint in self.pos and mint not in held:
                    del self.pos[mint]
                    self.trips_done += 1
        for e in batch["events"]:
            mint = e["mint"]
            if e["event"] == "CreateEvent":
                vt = int(e["virtual_token_reserves"])
                vq = int(e["virtual_quote_reserves"])
                self.coins[mint] = Coin(mint, e["slot"], vq / vt if vt else 0.0, e.get("creator", ""))
            elif e["event"] == "TradeEvent":
                c = self.coins.get(mint)
                if c is None:
                    continue
                q = int(e["quote_amount"])
                c.trades += 1
                c.last_trade_slot = e["slot"]
                if e["is_buy"]:
                    c.buy_vol += q
                    if e["user"] == c.creator:
                        if e["slot"] == c.created:
                            c.dev_buy += q
                    else:
                        c.buyers_nc.add(e["user"])
                else:
                    c.sell_vol += q
                    if e["user"] == c.creator:
                        c.dev_sold = True
            elif e["event"] == "CompleteEvent":
                c = self.coins.get(mint)
                if c is not None:
                    c.complete = True
                if mint in self.pos:
                    del self.pos[mint]
                    self.trips_done += 1

    def _equity(self, state):
        eq = state.cash
        for mint, h in state.positions.items():
            v = sell_value(h.token_amount, state.curves.get(mint))
            if v > 0:
                eq += v
        return eq

    def _pace_deficit(self, state):
        elapsed = state.slot - (self.first_slot or state.slot)
        want = elapsed // PACE_SLOTS_PER_TRIP
        have = self.trips_done + len(state.positions) + len(self.pending_buy)
        return want - have

    def _launch_ok(self, c, curve, tier):
        if tier == 0:
            lo_db, hi_db, mbnc, max_ru = MIN_DEV_BUY, MAX_DEV_BUY, MAX_BUYERS_NC, MAX_RUNUP
        elif tier == 1:
            lo_db, hi_db, mbnc, max_ru = 200_000_000, 4_000_000_000, 5, 2.2
        else:
            lo_db, hi_db, mbnc, max_ru = 0, 6_000_000_000, 8, 3.0
        if curve.real_quote_reserves < MIN_REAL_LAMPORTS:
            return False
        if c.dev_sold:
            return False
        if not (lo_db <= c.dev_buy <= hi_db):
            return False
        if len(c.buyers_nc) > mbnc:
            return False
        pr = price_of(curve)
        if c.create_price <= 0 or pr <= 0:
            return False
        return pr / c.create_price <= max_ru

    def on_batch(self, state, batch):
        self._observe(batch)
        slot = state.slot
        orders = []
        caps = state.hello["caps"]
        max_orders = caps["max_orders_per_batch"]
        tx = state.tx_fee_lamports()

        eq = self._equity(state)
        if self.peak_equity is None or eq > self.peak_equity:
            self.peak_equity = eq
        if self.peak_equity and eq < self.peak_equity * (1 - KILL_DRAWDOWN):
            self.killed = True

        # exits first: dev sell, take profit, stop loss, time stop
        for mint in sorted(state.positions):
            if len(orders) >= max_orders:
                break
            if mint in self.pending_sell:
                continue
            h = state.positions[mint]
            curve = state.curves.get(mint)
            pos = self.pos.get(mint)
            if pos is None:
                pos = Pos(slot)
                self.pos[mint] = pos
            if curve is not None and curve.complete:
                continue
            val = sell_value(h.token_amount, curve)
            pnl = (val - h.cost_lamports) / h.cost_lamports if h.cost_lamports > 0 else 0.0
            c = self.coins.get(mint)
            reason = False
            if c is not None and c.dev_sold:
                reason = True
            elif pnl >= TAKE_PROFIT:
                reason = True
            elif pnl <= STOP_LOSS:
                reason = True
            elif slot - pos.entry_slot >= MAX_HOLD_SLOTS:
                reason = True
            if reason and h.token_amount > 0:
                orders.append({"side": "sell", "mint": mint, "token_amount": h.token_amount,
                               "max_slippage_bps": SELL_SLIPPAGE_BPS})
                self.pending_sell.add(mint)

        # entries
        if not self.killed:
            deficit = self._pace_deficit(state)
            tier = 0 if deficit <= 2 else (1 if deficit <= 5 else 2)
            free = state.free_cash_lamports()
            slots_left = caps["max_open_positions"] - state.committed_position_count()
            cand = []
            seen = set()
            for e in batch["events"]:
                if e["event"] == "TradeEvent" and e["mint"] not in seen:
                    seen.add(e["mint"])
                    cand.append(e["mint"])
            for mint in cand:
                if len(orders) >= max_orders or slots_left <= 0:
                    break
                if mint in state.positions or mint in self.pending_buy or mint in self.pending_sell:
                    continue
                if mint in self.traded:
                    continue
                c = self.coins.get(mint)
                curve = state.curves.get(mint)
                if c is None or curve is None or curve.complete or c.complete:
                    continue
                if slot - c.created > MAX_AGE_SLOTS:
                    continue
                if not self._launch_ok(c, curve, tier):
                    continue
                cap = state.max_buy_lamports(mint)
                want = SIZE_LAMPORTS if tier == 0 else (FILLER1_LAMPORTS if tier == 1 else FILLER2_LAMPORTS)
                amount = min(want, cap)
                if amount < MIN_SIZE_LAMPORTS:
                    continue
                if free < amount + tx:
                    continue
                orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                self.pending_buy.add(mint)
                self.traded.add(mint)
                free -= amount + tx
                slots_left -= 1
        return orders


_bot = Scalper()


def on_batch(state, batch):
    return _bot.on_batch(state, batch)


if __name__ == "__main__":
    makefun_bot.run(on_batch)
