"""Selective launch sniper: deterministic Pump.fun paper bot.

Paper money only. Buys only very young launches (age <= MAX_AGE slots)
that pass a rug filter: real reserve in a sane window, one to three distinct
non-creator buyers (no bundled launch), creator has not sold, sell
pressure from others is low, and price run-up since creation is bounded.
One small stake per coin, capped by the 1%-of-reserve order cap; exits
are take-profit, stop-loss, creator-sell, or a short time limit. No
clock, no randomness, no network: hello, batch, orders and slot only.
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot  # noqa: E402

SOL = 1_000_000_000
MAX_AGE = 1
STAKE = 100_000_000          # 0.10 SOL target per coin
MIN_BUY = 20_000_000         # 0.02 SOL minimum order
MIN_RESERVE = 300_000_000    # 0.3 SOL real reserve
MAX_RESERVE = 30 * SOL
MAX_DEV_BUY = 2_500_000_000
MAX_BUYERS = 3
MAX_SELL_RATIO = 0.50        # others sold / bought
MAX_RUNUP = 1.5 # price vs create price
TP = 0.18 
SL = 0.12
MAX_HOLD = 18 # slots
BUY_SLIP = 10_000
SELL_SLIP = 10_000
FEE_BPS = 125

coins = {}   # mint -> dict
held = {}    # mint -> opened slot
selling = set()


def sell_value(tokens, vq, vt):
    if tokens <= 0 or vt <= 0:
        return 0
    q = tokens * vq // (vt + tokens)
    return q - (q * FEE_BPS + 9999) // 10000


def on_batch(state, batch):
    now = batch["slot"]
    for e in batch["events"]:
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            coins[mint] = {
                "create": e["slot"], "creator": e.get("creator"),
                "vq0": int(e["virtual_quote_reserves"]),
                "vt0": int(e["virtual_token_reserves"]),
                "dev_buy": 0, "buyers": set(), "bought": 0,
                "sold_others": 0, "dev_sold": False, "done": False,
            }
        elif e["event"] == "TradeEvent":
            c = coins.get(mint)
            if c is None:
                continue
            sol = int(e.get("sol_amount") or e.get("quote_amount") or 0)
            is_dev = e.get("user") == c["creator"]
            if e["is_buy"]:
                c["bought"] += sol
                if is_dev and e["slot"] == c["create"]:
                    c["dev_buy"] += sol
                elif not is_dev:
                    c["buyers"].add(e.get("user"))
            elif is_dev:
                c["dev_sold"] = True
            else:
                c["sold_others"] += sol
        else:
            c = coins.get(mint)
            if c is not None:
                c["done"] = True
    for f in batch.get("fills", []):
        if str(f.get("client_id", "")).startswith("_"):
            held.pop(f["mint"], None)
            selling.discard(f["mint"])
        elif f.get("side") == "buy" and f.get("status") == "filled":
            held.setdefault(f["mint"], f["slot"])
    pending = {p.order["mint"] for p in state.pending.values()}
    selling.intersection_update(pending | set(state.positions))
    orders = []
    caps = state.hello["caps"]
    cap_orders = caps["max_orders_per_batch"]
    tx = state.tx_fee_lamports()
    # exits first
    for mint, pos in list(state.positions.items()):
        if len(orders) >= cap_orders:
            break
        if mint in selling or mint in pending:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.virtual_token_reserves <= 0:
            continue
        value = sell_value(pos.token_amount, curve.virtual_quote_reserves,
                           curve.virtual_token_reserves) - tx
        basis = pos.cost_lamports
        c = coins.get(mint)
        opened = held.get(mint, now)
        exit_now = (
            basis > 0 and (value >= basis * (1 + TP) or value <= basis * (1 - SL))
        ) or now - opened >= MAX_HOLD or (c is not None and c["dev_sold"])
        if exit_now and pos.token_amount > 0:
            orders.append({"side": "sell", "mint": mint,
                           "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIP})
            selling.add(mint)
            if c is not None:
                c["done"] = True
    # entries: only fresh launches passing the rug filter
    free = state.free_cash_lamports() - tx * len(orders)
    open_count = state.committed_position_count()
    for mint, c in list(coins.items()):
        if len(orders) >= cap_orders:
            break
        if c["done"]:
            continue
        age = now - c["create"]
        if age > MAX_AGE:
            c["done"] = True
            continue
        if open_count >= caps["max_open_positions"]:
            continue
        if c["dev_sold"]:
            c["done"] = True
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        rq = curve.real_quote_reserves
        if rq < MIN_RESERVE or rq > MAX_RESERVE:
            continue
        if c["dev_buy"] > MAX_DEV_BUY or not 1 <= len(c["buyers"]) <= MAX_BUYERS:
            continue
        if c["bought"] > 0 and c["sold_others"] > c["bought"] * MAX_SELL_RATIO:
            continue
        vt, vq = curve.virtual_token_reserves, curve.virtual_quote_reserves
        if vt <= 0 or c["vq0"] <= 0 or c["vt0"] <= 0:
            continue
        runup = (vq * c["vt0"]) / (vt * c["vq0"])
        if runup > MAX_RUNUP:
            continue
        amount = min(STAKE, state.max_buy_lamports(mint))
        if amount < MIN_BUY or free < amount + tx * 6:
            continue
        orders.append({"side": "buy", "mint": mint, "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIP})
        free -= amount + tx
        open_count += 1
        c["done"] = True
    # prune old coin records to bound memory
    if len(coins) > 20000:
        for mint in [m for m, c in coins.items()
                     if now - c["create"] > 100 and m not in state.positions]:
            del coins[mint]
    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
