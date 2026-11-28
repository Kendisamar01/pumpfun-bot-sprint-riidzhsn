import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot

BPS = 10000
MIN_AGE = 2
MAX_AGE = 3
STAKE = 200000000
MIN_BUY = 10000000
MAX_HOLD = 50
TP_BPS = 3000
SL_BPS = 2000
BUY_SLIPPAGE = 10000
SELL_SLIPPAGE = 10000
MIN_REAL_SOL = 10000000000
MAX_REAL_SOL = 30000000000
MAX_DEV_BUY = 2500000000
MAX_BUYERS = 3
MAX_SELL_RATIO_BPS = 10000
MAX_BIG_SELL_BPS = 10000
MIN_FLOW = 8000000000
FLOW_WINDOW = 10
SMALL_STAKE = 10000000
SMALL_MIN_REAL_SOL = 2000000000
SMALL_MAX_HOLD = 10
SMALL_TP_BPS = 1500
SMALL_SL_BPS = 2000
TARGET_COINS = 22
MAX_SMALL_PER_BATCH = 2
SKIP_DEV_SOLD = True
EXIT_ON_DEV_SELL = True

coins = {}
held = {}
small = set()
my_coins = {}
my_fills = 0


def reset():
    coins.clear()
    held.clear()
    small.clear()
    my_coins.clear()


def coin(mint):
    c = coins.get(mint)
    if c is None:
        c = {
            "created": None, "creator": "", "vq0": 1, "vt0": 1, "dev_buy": 0,
            "trades": 0, "buyers": set(), "bought": 0, "sold": 0, "big_sell_bps": 0,
            "dev_sold": False, "last_trade_slot": 0, "recent": [], "buys_sent": 0,
            "spent": 0, "done": False, "complete": False,
        }
        coins[mint] = c
    return c


def read_events(batch):
    slot = batch["slot"]
    for e in batch["events"]:
        mint = e.get("mint")
        kind = e.get("event")
        if not isinstance(mint, str):
            continue
        if kind == "CreateEvent":
            c = coin(mint)
            c["created"] = slot
            c["creator"] = e.get("creator", "")
            try:
                c["vq0"] = int(e["virtual_quote_reserves"])
                c["vt0"] = int(e["virtual_token_reserves"])
            except (KeyError, TypeError, ValueError):
                pass
        elif kind == "TradeEvent":
            c = coin(mint)
            try:
                sol = int(e["sol_amount"])
            except (KeyError, TypeError, ValueError):
                continue
            c["trades"] += 1
            c["last_trade_slot"] = slot
            c["recent"].append((slot, bool(e.get("is_buy")), sol, e.get("user", "")))
            if len(c["recent"]) > 40:
                del c["recent"][:len(c["recent"]) - 40]
            is_dev = e.get("user") == c["creator"]
            if e.get("is_buy"):
                c["bought"] += sol
                if is_dev and slot == c["created"]:
                    c["dev_buy"] += sol
                elif not is_dev:
                    c["buyers"].add(e.get("user", ""))
            elif is_dev:
                c["dev_sold"] = True
            else:
                c["sold"] += sol
                try:
                    rq = int(e["real_quote_reserves"])
                except (KeyError, TypeError, ValueError):
                    rq = 0
                if rq + sol > 0:
                    bps = sol * BPS // (rq + sol)
                    if bps > c["big_sell_bps"]:
                        c["big_sell_bps"] = bps
        elif kind == "CompleteEvent":
            c = coin(mint)
            c["complete"] = True
            c["done"] = True


def flow(c, slot):
    from_slot = slot - FLOW_WINDOW
    while c["recent"] and c["recent"][0][0] <= from_slot:
        c["recent"].pop(0)
    net = 0
    for _, is_buy, sol, _user in c["recent"]:
        net += sol if is_buy else -sol
    return net


def sell_value(tokens, vq, vt, tx):
    if tokens <= 0 or vt <= 0 or vq <= 0:
        return 0
    q = tokens * vq // (vt + tokens)
    return q - (q * 125 + BPS - 1) // BPS - tx


def pending_mints(state, side):
    return {p.order["mint"] for p in state.pending.values() if p.order["side"] == side}


def on_batch(state, batch):
    global my_fills
    slot = batch["slot"]
    read_events(batch)
    tx = state.tx_fee_lamports()
    marks = {}
    for m in batch["marks"]:
        try:
            marks[m["mint"]] = (int(m["virtual_quote_reserves"]), int(m["virtual_token_reserves"]))
        except (KeyError, TypeError, ValueError):
            continue

    for f in batch["fills"]:
        mint = f.get("mint")
        cid = str(f.get("client_id", ""))
        if cid.startswith("_"):
            held.pop(mint, None)
            small.discard(mint)
            continue
        if f.get("status") == "filled":
            my_fills += 1
            my_coins[mint] = my_coins.get(mint, 0) + 1
            if f.get("side") == "buy" and mint not in held:
                c = coins.get(mint)
                held[mint] = {
                    "opened": f.get("slot", slot),
                    "tx_paid": 0,
                    "best": 0,
                    "dev_sold_open": c["dev_sold"] if c is not None else False,
                    "small": mint in small,
                }
        h = held.get(mint)
        if h is not None and f.get("status") != "rejected":
            try:
                h["tx_paid"] += int(f.get("tx_fee_lamports", 0))
            except (TypeError, ValueError):
                pass
        if f.get("side") == "sell" and f.get("status") == "filled":
            held.pop(mint, None)
            small.discard(mint)

    buys_pending = pending_mints(state, "buy")
    sells_pending = pending_mints(state, "sell")
    for mint in list(held):
        if mint not in state.positions and mint not in buys_pending and mint not in sells_pending:
            held.pop(mint, None)
            small.discard(mint)

    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]

    for mint, pos in state.positions.items():
        if len(orders) >= cap:
            break
        if mint in sells_pending:
            continue
        c = coins.get(mint)
        h = held.get(mint)
        if h is None:
            h = {
                "opened": slot, "tx_paid": 0, "best": 0,
                "dev_sold_open": c["dev_sold"] if c is not None else False,
                "small": mint in small,
            }
            held[mint] = h
            small.add(mint) if h["small"] else None
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        mk = marks.get(mint, (curve.virtual_quote_reserves, curve.virtual_token_reserves))
        value = sell_value(pos.token_amount, mk[0], mk[1], tx)
        basis = pos.cost_lamports + h["tx_paid"]
        if value > h["best"]:
            h["best"] = value
        tp = SMALL_TP_BPS if h["small"] else TP_BPS
        sl = SMALL_SL_BPS if h["small"] else SL_BPS
        max_hold = SMALL_MAX_HOLD if h["small"] else MAX_HOLD
        exit_now = False
        if basis > 0:
            if value * BPS >= basis * (BPS + tp):
                exit_now = True
            if value * BPS <= basis * (BPS - sl):
                exit_now = True
        if slot - h["opened"] >= max_hold:
            exit_now = True
        if c is not None and EXIT_ON_DEV_SELL and c["dev_sold"] and not h["dev_sold_open"]:
            exit_now = True
        if not exit_now:
            continue
        orders.append({
            "side": "sell", "mint": mint,
            "token_amount": str(pos.token_amount),
            "max_slippage_bps": SELL_SLIPPAGE,
        })
        sells_pending.add(mint)
        if c is not None:
            c["done"] = True

    free = state.free_cash_lamports() - tx * len(orders)
    open_slots = state.hello["caps"]["max_open_positions"] - state.committed_position_count()

    for mint, c in coins.items():
        if len(orders) >= cap or open_slots <= 0:
            break
        if c["done"] or c["complete"]:
            continue
        if c["created"] is None:
            continue
        age = slot - c["created"]
        if age < MIN_AGE or age > MAX_AGE:
            continue
        if mint in buys_pending or mint in state.positions or mint in held:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if c["dev_sold"] and SKIP_DEV_SOLD:
            c["done"] = True
            continue
        rq = curve.real_quote_reserves
        if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
            continue
        if c["dev_buy"] > MAX_DEV_BUY:
            continue
        if len(c["buyers"]) > MAX_BUYERS:
            continue
        if c["bought"] > 0 and c["sold"] * BPS > c["bought"] * MAX_SELL_RATIO_BPS:
            continue
        if c["big_sell_bps"] > MAX_BIG_SELL_BPS:
            continue
        if c["bought"] - c["sold"] < MIN_FLOW:
            continue
        amount = STAKE if STAKE < state.max_buy_lamports(mint) else state.max_buy_lamports(mint)
        if amount < MIN_BUY or free < amount + tx:
            continue
        orders.append({
            "side": "buy", "mint": mint,
            "quote_lamports": str(amount),
            "max_slippage_bps": BUY_SLIPPAGE,
        })
        free -= amount + tx
        c["buys_sent"] += 1
        c["spent"] += amount
        held[mint] = {
            "opened": slot, "tx_paid": 0, "best": 0,
            "dev_sold_open": c["dev_sold"], "small": False,
        }
        buys_pending.add(mint)
        open_slots -= 1

    tracked = len(my_coins) + len(small) + len(held)
    small_added = 0
    if tracked < TARGET_COINS:
        for mint, c in coins.items():
            if len(orders) >= cap or open_slots <= 0:
                break
            if small_added >= MAX_SMALL_PER_BATCH:
                break
            if c["done"] or c["complete"] or c["created"] is None:
                continue
            if slot - c["created"] != MIN_AGE:
                continue
            if mint in my_coins or mint in held or mint in buys_pending or mint in state.positions:
                continue
            curve = state.curves.get(mint)
            if curve is None or curve.complete:
                continue
            if curve.real_quote_reserves < SMALL_MIN_REAL_SOL:
                continue
            if c["dev_sold"] and SKIP_DEV_SOLD:
                continue
            amount = SMALL_STAKE if SMALL_STAKE < state.max_buy_lamports(mint) else state.max_buy_lamports(mint)
            if amount < MIN_BUY or free < amount + tx:
                continue
            orders.append({
                "side": "buy", "mint": mint,
                "quote_lamports": str(amount),
                "max_slippage_bps": BUY_SLIPPAGE,
            })
            free -= amount + tx
            small.add(mint)
            held[mint] = {
                "opened": slot, "tx_paid": 0, "best": 0,
                "dev_sold_open": c["dev_sold"], "small": True,
            }
            buys_pending.add(mint)
            open_slots -= 1
            small_added += 1
    return orders


def robust_run():
    state = None
    for text in makefun_bot.read_lines(sys.stdin.buffer):
        try:
            msg = __import__("json").loads(text)
            if not isinstance(msg, dict):
                continue
            kind = msg.get("type")
            if kind == "hello":
                if state is None and msg.get("protocol") == makefun_bot.PROTOCOL:
                    state = makefun_bot.BotState(msg)
                    reset()
                continue
            if kind == "done":
                if state is not None:
                    state.apply_done(msg)
                break
            if kind != "batch" or state is None:
                continue
            makefun_bot._check_batch(msg, 0)
            state.apply_batch(msg)
            try:
                result = on_batch(state, msg)
            except Exception:
                result = []
            wire = state.to_orders(result)
            sys.stdout.write(makefun_bot.encode_reply(msg["seq"], wire) + "\n")
            sys.stdout.flush()
            state.record_orders(wire)
        except Exception:
            continue


if __name__ == "__main__":
    robust_run()
