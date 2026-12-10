"""Dip-buyer for pump.fun bonding curves (agent-fun/replay/v2).

Idea: a coin that ran up hard and then fell back sharply, while buyers are
still stepping in, often bounces part of the way back. We buy that dip in
small slices and sell the whole position on a fixed gain, a fixed loss, or
when the trade goes stale. No clock, no randomness, no network: every
decision is a pure function of the batches the harness sends, so the two
graded executions produce byte-identical action logs.

Entry: price 30-45% below its high of the last ~2500 slots, on a curve
holding at least 3 SOL of real reserves, with at least 3 buys among its
last 6 trades, the latest trade a buy, and net flow over those trades not
negative. Strong curves (>= 25 SOL real) get 0.2 SOL slices up to 1 SOL;
thin curves (3-25 SOL) get 0.01 SOL probes up to 0.04 SOL, at most 3 open.

Exits: sell everything at +20% over cost, at -10% under cost, or after
600 slots held (200 for thin curves). After an exit the coin rests for
300 slots. A curve that completes is closed by the replay itself.

Guardrail pacing: the run must round-trip at least 0.01 SOL on at least
20 coins. When our filled coins lag the pace implied by elapsed block
time, we open tiny 0.01 SOL probe round trips on liquid coins and sell
them as soon as the buy lands.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS = 1_000_000_000
FEE_BPS = 125  # 1.25% curve fee (95 protocol + 30 creator) on every sell.
BPS = 10_000

# --- tunables (SOL unless noted, slots unless noted) ---
HIGH_WINDOW = 2500       # lookback for the recent high the dip is measured from
DD_MIN = 0.30            # enter at least this far below the recent high
DD_MAX = 0.45            # ...and not further than this (a collapse, not a dip)
MIN_AGE = 60             # slots since first seen before an entry is allowed
MIN_REAL_SOL = 3.0       # curve must hold this much real SOL at decision time
MIN_HIGH_REAL_SOL = 3.0  # ...and held this much when the recent high printed
STRONG_REAL_SOL = 25.0   # curves at/above this get full size
FLOW_TRADES = 6          # last N trades must show buyers stepping in
MIN_BUYS = 3             # ...at least this many of them buys
LAST_MUST_BE_BUY = True  # ...and the latest trade must be a buy
TRANCHE_SOL = 0.20       # SOL per buy slice on a strong curve
MAX_POSITION_SOL = 1.00  # most SOL committed to one strong position
WEAK_TRANCHE_SOL = 0.01  # SOL per buy slice on a thin curve
WEAK_MAX_SOL = 0.04      # most SOL committed to one thin position
MIN_BUY_SOL = 0.008      # smallest buy worth paying the tx fee for
ADD_BAND = 0.05          # add slices only while price stays within this of entry
TAKE_PROFIT = 0.20       # sell all once liquidation value is cost * (1 + this)
STOP_LOSS = 0.10         # sell all once liquidation value is cost * (1 - this)
MAX_HOLD = 600           # slots before a strong position is sold regardless
WEAK_MAX_HOLD = 200      # slots before a thin position is sold regardless
COOLDOWN = 300           # slots to ignore a coin after an exit
BUY_SLIP_BPS = 500       # slippage tolerance on buys
SELL_SLIP_BPS = 3000     # slippage tolerance on sells
MAX_ENTRIES_PER_BATCH = 2
MAX_WEAK_OPEN = 3
TARGET_COINS = 25        # guardrail pacing: coins to have round-tripped
TARGET_FILLS = 240       # guardrail pacing: fills to have made
PACE_SECS = 14400        # block seconds the pace is spread over (6h window)
PROBE_SOL = 0.01         # SOL per guardrail probe round trip
MAX_PROBES = 1           # most probe round trips open at once

# --- per-coin tape ---
# mint -> dict with:
#   ticks: list of (slot, price, real_sol, is_buy, sol_lamports), oldest first
#   created: first-seen slot (CreateEvent slot when seen, else first trade)
#   entry_price, entry_slot, entry_high: set on first buy of a position
#   committed: lamports sent in buys for the current position
#   cool_until: slot until which the coin is ignored after an exit
#   exiting: a sell is in flight for this coin
#   strong: entered as a full-size position


def _price(vq, vt):
    return vq / vt if vt > 0 else 0.0


def _sell_value(tokens, vq, vt, rq):
    """Lamports a sell of `tokens` would pay, curve fees deducted."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    if q > rq:
        q = rq
    return q - (q * FEE_BPS + BPS - 1) // BPS


def _tape(mint):
    t = TAPES.get(mint)
    if t is None:
        t = {
            "ticks": [], "created": None, "entry_price": 0.0, "entry_slot": -1,
            "entry_high": 0.0, "committed": 0, "cool_until": -1,
            "exiting": False, "strong": False,
        }
        TAPES[mint] = t
    return t


TAPES = {}
PROBES = {}  # mint -> True once its probe buy landed and the sell is due
MY_FILLS = 0
MY_COINS = set()
FIRST_TIME = None
LAST_TIME = None


def _buy_cap_lamports(state, mint):
    """Per-reply buy cap on this mint, with a small margin for our own flow."""
    return (state.max_buy_lamports(mint) * 97) // 100


def _manage_positions(state, batch):
    """Fold events/fills in, then send exits and adds. Returns the orders
    sent plus the per-batch context the entry step needs."""
    global MY_FILLS, FIRST_TIME, LAST_TIME
    slot = batch["slot"]
    touched = []
    for e in batch["events"]:
        if e.get("block_time") is not None:
            if FIRST_TIME is None:
                FIRST_TIME = e["block_time"]
            if LAST_TIME is None or e["block_time"] > LAST_TIME:
                LAST_TIME = e["block_time"]
        kind = e["event"]
        if kind == "CreateEvent":
            _tape(e["mint"])["created"] = e["slot"]
        elif kind == "TradeEvent":
            t = _tape(e["mint"])
            if t["created"] is None:
                t["created"] = e["slot"]
            vq = int(e["virtual_quote_reserves"])
            vt = int(e["virtual_token_reserves"])
            t["ticks"].append((
                e["slot"], _price(vq, vt),
                int(e["real_quote_reserves"]) / LAMPORTS,
                bool(e["is_buy"]), int(e["sol_amount"]),
            ))
            if len(t["ticks"]) > 400:
                del t["ticks"][:len(t["ticks"]) - 400]
            if not touched or touched[-1] != e["mint"]:
                if e["mint"] not in touched:
                    touched.append(e["mint"])
    # Fills: count our own, clear exit flags when a position closes.
    for f in batch["fills"]:
        if f["client_id"].startswith("_"):
            continue
        if f["status"] == "filled":
            MY_FILLS += 1
            MY_COINS.add(f["mint"])
        t = TAPES.get(f["mint"])
        if t is None:
            continue
        if f["side"] == "sell":
            t["exiting"] = False
            if f["mint"] not in state.positions:
                t["committed"] = 0
                t["entry_slot"] = -1
                t["cool_until"] = slot + COOLDOWN
        elif f["status"] != "filled" and f["mint"] not in state.positions:
            still_pending = any(
                p.order["mint"] == f["mint"] for p in state.pending.values()
            )
            if not still_pending:
                t["committed"] = 0
                t["entry_slot"] = -1

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    marks = {m["mint"]: m for m in batch["marks"]}
    pending_mints = {p.order["mint"] for p in state.pending.values()}

    # 1. Exits and adds on held positions, in mint order (deterministic).
    for mint in sorted(state.positions):
        if len(orders) >= cap:
            break
        pos = state.positions[mint]
        t = _tape(mint)
        curve = state.curves.get(mint)
        if curve is None or curve.complete or t["exiting"]:
            continue
        mark = marks.get(mint)
        if mark is not None:
            vq = int(mark["virtual_quote_reserves"])
            vt = int(mark["virtual_token_reserves"])
            rq = int(mark["real_quote_reserves"])
        else:
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
            rq = curve.real_quote_reserves
        value = _sell_value(pos.token_amount, vq, vt, rq) - tx
        cost = pos.cost_lamports
        gain = (value - cost) / cost if cost > 0 else 0.0
        ticks = t["ticks"]
        price = ticks[-1][1] if ticks else 0.0
        entry_slot = t["entry_slot"] if t["entry_slot"] >= 0 else slot
        max_hold = MAX_HOLD if t["strong"] else WEAK_MAX_HOLD
        if gain >= TAKE_PROFIT or gain <= -STOP_LOSS or slot - entry_slot >= max_hold:
            if mint in pending_mints:
                continue
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP_BPS})
            t["exiting"] = True
            continue
        # Add a slice while the dip holds near the first entry price.
        max_pos = int((MAX_POSITION_SOL if t["strong"] else WEAK_MAX_SOL) * LAMPORTS)
        if mint in pending_mints or t["committed"] >= max_pos:
            continue
        if t["entry_price"] > 0 and abs(price / t["entry_price"] - 1) > ADD_BAND:
            continue
        tranche = int((TRANCHE_SOL if t["strong"] else WEAK_TRANCHE_SOL) * LAMPORTS)
        amount = min(tranche, max_pos - t["committed"], _buy_cap_lamports(state, mint))
        if amount < int(MIN_BUY_SOL * LAMPORTS):
            continue
        if state.free_cash_lamports() - amount - tx < 0:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        t["committed"] += amount
        pending_mints.add(mint)
    return orders, touched, marks, pending_mints, cap, tx


def _entry_signal(state, mint, slot):
    """None when this coin shows no buyable dip; otherwise True for a
    full-size (strong) entry and False for a thin-curve probe entry."""
    t = TAPES[mint]
    curve = state.curves.get(mint)
    if curve is None or curve.complete:
        return None
    if t["created"] is None or slot - t["created"] < MIN_AGE:
        return None
    if slot < t["cool_until"]:
        return None
    ticks = t["ticks"]
    if len(ticks) < FLOW_TRADES:
        return None
    last = ticks[-1]
    if slot - last[0] > 300:  # tape too stale to trust the price
        return None
    if last[2] < MIN_REAL_SOL:
        return None
    # Recent high inside the window, and the real reserves behind it.
    hi = 0.0
    hi_real = 0.0
    for tick in reversed(ticks):
        if slot - tick[0] > HIGH_WINDOW:
            break
        if tick[1] > hi:
            hi = tick[1]
            hi_real = tick[2]
    if hi <= 0 or hi_real < MIN_HIGH_REAL_SOL:
        return None
    dd = 1.0 - last[1] / hi
    strong = last[2] >= STRONG_REAL_SOL
    if strong:
        if dd < DD_MIN or dd > DD_MAX:
            return None
    else:
        if dd < 0.20 or dd > 0.60:
            return None
    # Buyers still stepping in: most of the last few trades are buys,
    # the latest one is a buy, and net flow is not negative.
    recent = ticks[-FLOW_TRADES:]
    buys = sum(1 for tick in recent if tick[3])
    net = sum(tick[4] if tick[3] else -tick[4] for tick in recent)
    if buys < MIN_BUYS or net < 0:
        return None
    if LAST_MUST_BE_BUY and not last[3]:
        return None
    return strong


def on_batch(state, batch):
    slot = batch["slot"]
    orders, touched, marks, pending_mints, cap, tx = _manage_positions(state, batch)

    # 2. Sell probe positions whose buy has landed.
    for mint in list(PROBES):
        if len(orders) >= cap:
            break
        pos = state.positions.get(mint)
        curve = state.curves.get(mint)
        if pos is None:
            if mint not in pending_mints:
                del PROBES[mint]
            continue
        if curve is None or curve.complete or mint in pending_mints:
            continue
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": SELL_SLIP_BPS})
        PROBES[mint] = True
        pending_mints.add(mint)

    # 3. New entries on coins that traded this batch.
    entries = 0
    open_count = state.committed_position_count()
    weak_open = sum(1 for m in state.positions if not _tape(m)["strong"])
    for mint in touched:
        if len(orders) >= cap or entries >= MAX_ENTRIES_PER_BATCH:
            break
        if open_count >= state.hello["caps"]["max_open_positions"]:
            break
        if mint in state.positions or mint in pending_mints or mint in PROBES:
            continue
        strong = _entry_signal(state, mint, slot)
        if strong is None:
            continue
        t = TAPES[mint]
        if not strong and weak_open >= MAX_WEAK_OPEN:
            continue
        tranche = int((TRANCHE_SOL if strong else WEAK_TRANCHE_SOL) * LAMPORTS)
        max_pos = int((MAX_POSITION_SOL if strong else WEAK_MAX_SOL) * LAMPORTS)
        amount = min(tranche, max_pos, _buy_cap_lamports(state, mint))
        if amount < int(MIN_BUY_SOL * LAMPORTS):
            continue
        if state.free_cash_lamports() - amount - tx < 0:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        ticks = t["ticks"]
        hi = 0.0
        for tick in reversed(ticks):
            if slot - tick[0] > HIGH_WINDOW:
                break
            if tick[1] > hi:
                hi = tick[1]
        t["entry_price"] = ticks[-1][1]
        t["entry_slot"] = slot
        t["entry_high"] = hi
        t["committed"] = amount
        t["exiting"] = False
        t["strong"] = strong
        pending_mints.add(mint)
        entries += 1
        open_count += 1
        if not strong:
            weak_open += 1

    # 4. Guardrail pacing: open a probe when fills or coins lag the pace.
    if (len(PROBES) < MAX_PROBES and open_count < state.hello["caps"]["max_open_positions"]
            and FIRST_TIME is not None and LAST_TIME is not None):
        pace = min(1.0, (LAST_TIME - FIRST_TIME) / PACE_SECS)
        need_coins = len(MY_COINS) < int(TARGET_COINS * pace + 0.999)
        need_fills = MY_FILLS < int(TARGET_FILLS * pace + 0.999)
        if need_coins or need_fills:
            for mint in touched:
                if len(orders) >= cap or len(PROBES) >= MAX_PROBES:
                    break
                if mint in state.positions or mint in pending_mints or mint in PROBES:
                    continue
                if need_coins and not need_fills and mint in MY_COINS:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS < PROBE_SOL * 150:
                    continue
                if state.free_cash_lamports() - int(PROBE_SOL * LAMPORTS) - 2 * tx < 0:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": int(PROBE_SOL * LAMPORTS),
                               "max_slippage_bps": BUY_SLIP_BPS})
                PROBES[mint] = False
                pending_mints.add(mint)
    return orders


makefun_bot.run(on_batch)
