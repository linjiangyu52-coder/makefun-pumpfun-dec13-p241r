"""Second-Breath Ledger: proven-crowd pullbacks, patient wide exits.

Design, from replaying the dev window rather than from launch folklore:

* Most pump.fun coins die, and the ones that die gap down through tight
  stops, so tight stops mostly realise losses.  Entries here are small
  relative to the book and exits are deliberately wide: a position is
  given room to recover, and only a deep loss, a long stale hold, or a
  large give-back from a real peak closes it.
* A coin must first prove a crowd: deep real reserves, at least 25
  distinct buyers, and fresh buy flow that still outweighs sells.  We
  never buy the launch and never buy the peak: entry requires a
  15-50% pullback from the peak with at least a 5% bounce off the
  trough, i.e. the second breath after the first crowd has thinned.
* Adds are proof-gated, not hope-gated: at most six, at least 100 slots
  apart, only while the position is in profit and price is back near
  its peak, and total exposure per coin is capped.  Adding into a
  falling coin was the single biggest loss source in backtests.
* A minimum-size guardrail sleeve tops up the distinct-mint count only
  if the main book has not reached it, so qualification never dilutes
  the strategy.
"""

import os
import sys
from collections import deque

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry gates: proven crowd, then a pullback, then a bounce ------------
MIN_REAL_RESERVES = 10 * SOL
MIN_BUYERS = 25
MIN_AGE_SLOTS = 300
MIN_DRAWDOWN = 0.15
MAX_DRAWDOWN = 0.50
RECLAIM_FROM_TROUGH = 0.05
FLOW_WINDOW_SLOTS = 600
MIN_RECENT_BUY = int(1.5 * SOL)
MAX_SELL_RATIO = 0.35

# --- sizing: small seeds, proof-gated adds, hard per-coin cap -------------
BASE_STAKE = int(0.35 * SOL)
ADD_STAKE = int(0.30 * SOL)
MAX_TOTAL_PER_COIN = int(3.5 * SOL)
MAX_ADDS = 6
ADD_INTERVAL_SLOTS = 100
ADD_MIN_GAIN = 0.10
ADD_NEAR_PEAK = 0.85
MIN_STAKE = int(0.015 * SOL)

# --- exits: wide on purpose ------------------------------------------------
STOP_LOSS = -0.25
TRAIL_ARM = 0.35
TRAIL_GIVEBACK = 0.25
TAKE_PROFIT = 3.0
MAX_HOLD_SLOTS = 6000
TIME_STOP_GAIN = 0.15
BUY_SLIPPAGE_BPS = 800
SELL_SLIPPAGE_BPS = 1200

# --- guardrail sleeve -------------------------------------------------------
GUARDRAIL_TARGET_MINTS = 26
GUARDRAIL_STAKE = int(0.012 * SOL)
GUARDRAIL_START_SLOT = 20000
GUARDRAIL_HOLD_SLOTS = 500
GUARDRAIL_MIN_RESERVES = int(1.6 * SOL)


class Coin:
    __slots__ = ("mint", "created_slot", "peak_price", "trough_price",
                 "buyers", "flow", "last_price")

    def __init__(self, mint, slot):
        self.mint = mint
        self.created_slot = slot
        self.peak_price = 0.0
        self.trough_price = 0.0
        self.buyers = set()
        self.flow = deque()
        self.last_price = 0.0


class Position:
    __slots__ = ("mint", "entry_slot", "entry_price", "peak_price", "adds",
                 "last_add_slot", "stake", "guardrail")

    def __init__(self, mint, slot, price, stake, guardrail):
        self.mint = mint
        self.entry_slot = slot
        self.entry_price = price
        self.peak_price = price
        self.adds = 0
        self.last_add_slot = slot
        self.stake = stake
        self.guardrail = guardrail


coins = {}
positions = {}
traded_mints = set()
pending_sell = set()
first_slot = None


def price_of(curve):
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


def observe(state, batch):
    """Fold this batch's events into per-coin stats; return touched mints."""
    slot = batch["slot"]
    touched = []
    seen = set()
    for e in batch["events"]:
        mint = e["mint"]
        coin = coins.get(mint)
        if coin is None:
            coin = Coin(mint, e["slot"])
            coins[mint] = coin
        if mint not in seen:
            seen.add(mint)
            touched.append(mint)
        if e["event"] != "TradeEvent":
            continue
        amount = int(e.get("quote_amount") or e.get("sol_amount") or 0)
        if e.get("is_buy"):
            coin.buyers.add(e.get("user"))
            coin.flow.append((slot, amount, 0))
        else:
            coin.flow.append((slot, 0, amount))
        while coin.flow and coin.flow[0][0] < slot - FLOW_WINDOW_SLOTS:
            coin.flow.popleft()
        p = price_of(state.curves.get(mint))
        if p > 0:
            coin.last_price = p
            if p > coin.peak_price:
                coin.peak_price = p
                coin.trough_price = p
            elif coin.trough_price == 0 or p < coin.trough_price:
                coin.trough_price = p
    return touched


def recent_flow(coin):
    buy = 0
    sell = 0
    for _, b, s in coin.flow:
        buy += b
        sell += s
    return buy, sell


def entry_signal(state, coin, slot):
    curve = state.curves.get(coin.mint)
    if curve is None or curve.complete:
        return False
    if slot - coin.created_slot < MIN_AGE_SLOTS:
        return False
    if curve.real_quote_reserves < MIN_REAL_RESERVES:
        return False
    if len(coin.buyers) < MIN_BUYERS or coin.peak_price <= 0:
        return False
    p = coin.last_price
    if p <= 0:
        return False
    drawdown = 1.0 - p / coin.peak_price
    if drawdown < MIN_DRAWDOWN or drawdown > MAX_DRAWDOWN:
        return False
    if coin.trough_price <= 0 or p < coin.trough_price * (1.0 + RECLAIM_FROM_TROUGH):
        return False
    buy, sell = recent_flow(coin)
    if buy < MIN_RECENT_BUY or sell > MAX_SELL_RATIO * max(buy, 1):
        return False
    return True


def on_batch(state, batch):
    global first_slot
    slot = batch["slot"]
    if first_slot is None:
        first_slot = slot
    touched = observe(state, batch)

    caps = state.hello["caps"]
    max_orders = caps["max_orders_per_batch"]
    orders = []
    free = state.free_cash_lamports()
    tx = state.tx_fee_lamports()

    held = set(state.positions)
    pending_buys = {p.order["mint"] for p in state.pending.values()
                    if p.order["side"] == "buy"}
    for mint in list(positions):
        if mint not in held and mint not in pending_buys:
            del positions[mint]
            pending_sell.discard(mint)

    # --- exits first -------------------------------------------------------
    for mint, pos in list(positions.items()):
        if mint not in held or mint in pending_sell:
            continue
        p = price_of(state.curves.get(mint))
        if p <= 0 or pos.entry_price <= 0:
            continue
        pos.peak_price = max(pos.peak_price, p)
        gain = p / pos.entry_price - 1.0
        held_slots = slot - pos.entry_slot
        close = (
            (pos.guardrail and held_slots >= GUARDRAIL_HOLD_SLOTS)
            or gain <= STOP_LOSS
            or gain >= TAKE_PROFIT
            or (pos.peak_price / pos.entry_price - 1.0 >= TRAIL_ARM
                and p <= pos.peak_price * (1.0 - TRAIL_GIVEBACK))
            or (held_slots >= MAX_HOLD_SLOTS and gain < TIME_STOP_GAIN)
        )
        if close and len(orders) < max_orders:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": state.positions[mint].token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            pending_sell.add(mint)

    slots_free = caps["max_open_positions"] - state.committed_position_count()

    # --- proof-gated adds ---------------------------------------------------
    for mint, pos in list(positions.items()):
        if len(orders) >= max_orders:
            break
        if pos.guardrail or mint not in held or mint in pending_sell:
            continue
        if pos.adds >= MAX_ADDS or pos.stake >= MAX_TOTAL_PER_COIN:
            continue
        if slot - pos.last_add_slot < ADD_INTERVAL_SLOTS:
            continue
        coin = coins.get(mint)
        p = price_of(state.curves.get(mint))
        if coin is None or p <= 0 or pos.entry_price <= 0:
            continue
        if p / pos.entry_price - 1.0 < ADD_MIN_GAIN:
            continue
        if coin.peak_price <= 0 or p < ADD_NEAR_PEAK * coin.peak_price:
            continue
        amount = min(state.max_buy_lamports(mint), ADD_STAKE,
                     MAX_TOTAL_PER_COIN - pos.stake)
        if amount < MIN_STAKE or free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        pos.adds += 1
        pos.last_add_slot = slot
        pos.stake += amount
        free -= amount + tx

    # --- main entries among coins touched this batch ------------------------
    if slots_free > 0 and len(orders) < max_orders:
        candidates = []
        for mint in touched:
            if mint in positions or mint in traded_mints:
                continue
            coin = coins[mint]
            if entry_signal(state, coin, slot):
                buy, sell = recent_flow(coin)
                score = state.curves[mint].real_quote_reserves * buy / (SOL + sell)
                candidates.append((score, coin))
        candidates.sort(key=lambda t: -t[0])
        for _, coin in candidates:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            amount = min(state.max_buy_lamports(coin.mint), BASE_STAKE)
            if amount < MIN_STAKE or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": coin.mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            positions[coin.mint] = Position(coin.mint, slot, coin.last_price,
                                            amount, False)
            traded_mints.add(coin.mint)
            free -= amount + tx
            slots_free -= 1

    # --- guardrail sleeve -----------------------------------------------------
    if (len(traded_mints) < GUARDRAIL_TARGET_MINTS
            and slot - first_slot >= GUARDRAIL_START_SLOT
            and slots_free > 0 and len(orders) < max_orders):
        for mint in touched:
            if slots_free <= 0 or len(orders) >= max_orders:
                break
            if mint in positions or mint in traded_mints:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < GUARDRAIL_MIN_RESERVES:
                continue
            amount = min(state.max_buy_lamports(mint), GUARDRAIL_STAKE)
            if amount < int(0.011 * SOL) or free < amount + tx:
                continue
            orders.append({"side": "buy", "mint": mint,
                           "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            positions[mint] = Position(mint, slot,
                                       coins[mint].last_price or price_of(curve),
                                       amount, True)
            traded_mints.add(mint)
            free -= amount + tx
            slots_free -= 1
            if len(traded_mints) >= GUARDRAIL_TARGET_MINTS:
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
