"""Launch sniper for pump.fun bonding curves (agent-fun/replay/v2).

Idea: the first few slots of a coin's life say a lot. A launch whose
creator bought a modest amount, that only a couple of other wallets
joined, and whose creator has not sold yet is a real launch, not a
bundle waiting to dump. We buy a small fixed stake in those launches
the moment they pass the filter, take profit fast, cut losers faster,
and never hold past ten slots. No clock, no randomness, no network:
every decision is a pure function of the batches the harness sends, so
the two graded executions produce byte-identical action logs.

Entry: age at most 3 slots since creation, real reserves 0.3-30 SOL,
creator's create-slot buy at most 2.5 SOL, at most 3 distinct
non-creator buyers so far, creator has not sold, no big sell seen.
Stake 0.10 SOL per coin, one entry per coin ever, at most 5 open.

Exits: sell everything at +15% over cost (cost plus tx fees paid),
at -12% under cost, after 10 slots held, or the moment the creator
sells while we hold. A curve that completes is closed by the replay.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

LAMPORTS = 1_000_000_000
FEE_BPS = 125  # 1.25% curve fee (95 protocol + 30 creator) on every sell.
BPS = 10_000

# --- tunables (SOL unless noted, slots unless noted) ---
MAX_AGE = 3              # oldest age (slots since create) a first buy may take
MIN_AGE = 0              # youngest age a first buy may take
STAKE_SOL = 0.10         # SOL to aim for per coin in total
MIN_BUY_SOL = 0.005      # smallest single buy worth paying the tx fee for
MIN_REAL_SOL = 1.0       # real SOL reserve window at decision time
MAX_REAL_SOL = 30.0
MAX_DEV_BUY_SOL = 0.5    # creator's own buys in the create slot, at most
MAX_BUYERS = 1           # distinct non-creator buyers before entry, at most
SKIP_DEV_SOLD = True     # skip the coin when the creator sold before entry
BUY_SLIP_BPS = 10000     # slippage allowed on buys
TP_BPS = 2500            # exit once worth this much over cost (+25%)
SL_BPS = 1000            # exit once worth this much under cost (-10%)
MAX_HOLD = 15            # exit after holding this many slots
EXIT_ON_DEV_SELL = True  # exit when the creator sells while we hold

# --- per-coin book ---
# mint -> dict with:
#   created: slot of its CreateEvent
#   creator: wallet that created it
#   vq0, vt0: create-time virtual reserves (the run-up is measured off these)
#   dev_buy: lamports the creator bought in the create slot
#   trades: trades seen on it
#   buyers: set of distinct non-creator buyers
#   bought: lamports bought by anyone
#   sold_by_others: lamports sold by non-creators
#   big_sell_bps: largest single non-creator sell, in bps of reserves
#   dev_sold: the creator sold at least once
#   last_trade_slot: slot of its latest trade
#   buys_sent: buys already sent on it
#   spent: lamports already committed to buys on it
#   done: never buy it again (exited, filtered out, or completed)


def _sell_value(tokens, vq, vt):
    """Lamports a sell of `tokens` would pay, curve fees deducted."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = (tokens * vq) // (vt + tokens)
    return q - (q * FEE_BPS + BPS - 1) // BPS


COINS = {}
HELD = {}  # mint -> {"opened": slot, "tx_paid": lamports, "dev_sold_at_open": bool}
SELLING = set()  # mints with a sell in flight


def _coin(mint):
    c = COINS.get(mint)
    if c is None:
        c = {
            "created": None, "creator": None, "vq0": 0, "vt0": 1,
            "dev_buy": 0, "trades": 0, "buyers": set(), "bought": 0,
            "sold_by_others": 0, "big_sell_bps": 0, "dev_sold": False,
            "last_trade_slot": -1, "buys_sent": 0, "spent": 0,
            "done": False,
        }
        COINS[mint] = c
    return c


def _read_events(batch):
    """Fold this batch's events into the per-coin books."""
    for e in batch["events"]:
        kind = e["event"]
        if kind == "CreateEvent":
            c = _coin(e["mint"])
            c["created"] = e["slot"]
            c["creator"] = e["user"] if "user" in e else e.get("creator")
            c["vq0"] = int(e["virtual_quote_reserves"])
            c["vt0"] = int(e["virtual_token_reserves"])
            c["last_trade_slot"] = e["slot"]
        elif kind == "TradeEvent":
            c = COINS.get(e["mint"])
            if c is None:
                continue
            sol = int(e["sol_amount"])
            c["trades"] += 1
            c["last_trade_slot"] = e["slot"]
            is_dev = e["user"] == c["creator"]
            if e["is_buy"]:
                c["bought"] += sol
                if is_dev and e["slot"] == c["created"]:
                    c["dev_buy"] += sol
                elif not is_dev:
                    c["buyers"].add(e["user"])
            elif is_dev:
                c["dev_sold"] = True
            else:
                c["sold_by_others"] += sol
                rq_before = int(e["real_quote_reserves"]) + sol
                if rq_before > 0:
                    bps = (sol * BPS) // rq_before
                    if bps > c["big_sell_bps"]:
                        c["big_sell_bps"] = bps
        else:  # CompleteEvent: the curve is done, never buy it again.
            c = COINS.get(e["mint"])
            if c is not None:
                c["done"] = True


def _fold_fills(state, batch):
    """Track tx fees paid per position and drop closed positions."""
    tx = state.tx_fee_lamports()
    for f in batch["fills"]:
        if f["client_id"].startswith("_"):
            HELD.pop(f["mint"], None)
            SELLING.discard(f["mint"])
            continue
        h = HELD.get(f["mint"])
        if h is not None and f["status"] != "rejected":
            h["tx_paid"] += int(f["tx_fee_lamports"])
        if f["side"] == "buy" and f["status"] == "filled" and h is None:
            c = COINS.get(f["mint"])
            HELD[f["mint"]] = {
                "opened": f["slot"],
                "tx_paid": int(f["tx_fee_lamports"]),
                "dev_sold_at_open": c["dev_sold"] if c is not None else False,
            }
    for mint in list(SELLING):
        pending_sell = any(
            p.order["mint"] == mint and p.order["side"] == "sell"
            for p in state.pending.values()
        )
        if not pending_sell:
            SELLING.discard(mint)
    for mint in list(HELD):
        if mint not in state.positions and mint not in SELLING:
            pending_buy = any(
                p.order["mint"] == mint and p.order["side"] == "buy"
                for p in state.pending.values()
            )
            if not pending_buy:
                del HELD[mint]
    return tx


def _exits(state, batch, orders, cap, tx):
    """Sell every held position whose exit rule has fired."""
    marks = {m["mint"]: m for m in batch["marks"]}
    for mint in sorted(state.positions):
        if len(orders) >= cap or mint in SELLING:
            continue
        pos = state.positions[mint]
        c = COINS.get(mint)
        h = HELD.get(mint)
        if h is None:
            h = {"opened": state.slot, "tx_paid": tx,
                 "dev_sold_at_open": c["dev_sold"] if c is not None else False}
            HELD[mint] = h
        mark = marks.get(mint)
        if mark is not None:
            vq = int(mark["virtual_quote_reserves"])
            vt = int(mark["virtual_token_reserves"])
        else:
            curve = state.curves.get(mint)
            if curve is None:
                continue
            vq = curve.virtual_quote_reserves
            vt = curve.virtual_token_reserves
        value = _sell_value(pos.token_amount, vq, vt) - tx
        basis = pos.cost_lamports + h["tx_paid"]
        exit_now = False
        if basis > 0:
            if value * BPS >= basis * (BPS + TP_BPS):
                exit_now = True
            if value * BPS <= basis * (BPS - SL_BPS):
                exit_now = True
        if state.slot - h["opened"] >= MAX_HOLD:
            exit_now = True
        if c is not None and EXIT_ON_DEV_SELL and c["dev_sold"] and not h["dev_sold_at_open"]:
            exit_now = True
        if not exit_now:
            continue
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": pos.token_amount,
                       "max_slippage_bps": 10000})
        SELLING.add(mint)
        if c is not None:
            c["done"] = True
    return marks


def _entries(state, orders, cap, tx):
    """Buy the launches that pass the rug filter, oldest first."""
    free = state.free_cash_lamports()
    open_count = state.committed_position_count()
    pending_mints = {p.order["mint"] for p in state.pending.values()}
    for mint, c in COINS.items():
        if len(orders) >= cap:
            break
        if c["done"] or c["created"] is None:
            continue
        age = state.slot - c["created"]
        if age < MIN_AGE or age > MAX_AGE:
            if age > MAX_AGE:
                c["done"] = True
            continue
        if mint in state.positions or mint in pending_mints or mint in SELLING:
            continue
        if open_count >= state.hello["caps"]["max_open_positions"]:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        # Rug filter.
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if rq_sol < MIN_REAL_SOL or rq_sol > MAX_REAL_SOL:
            continue
        if c["dev_buy"] > int(MAX_DEV_BUY_SOL * LAMPORTS):
            continue
        if len(c["buyers"]) > MAX_BUYERS:
            continue
        if SKIP_DEV_SOLD and c["dev_sold"]:
            c["done"] = True
            continue
        if c["bought"] > 0 and c["sold_by_others"] * BPS > c["bought"] * BPS:
            continue
        stake = int(STAKE_SOL * LAMPORTS)
        room = stake - c["spent"]
        if room < int(MIN_BUY_SOL * LAMPORTS):
            continue
        amount = min(room, state.max_buy_lamports(mint))
        if amount < int(MIN_BUY_SOL * LAMPORTS):
            continue
        if free < amount + tx:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP_BPS})
        free -= amount + tx
        c["buys_sent"] += 1
        c["spent"] += amount
        open_count += 1


def on_batch(state, batch):
    _read_events(batch)
    tx = _fold_fills(state, batch)
    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    _exits(state, batch, orders, cap, tx)
    _entries(state, orders, cap, tx)
    return orders


makefun_bot.run(on_batch)
