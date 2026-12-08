"""Early-launch paper bot for the pump.fun 6h replay (agent-fun/replay/v2).

Idea: most pump.fun launches die, but about a quarter of them print a 2x+
at some point in their first minutes, while the typical coin's price ends
up back near where it started. So the bot only buys launches that pass a
strict opening-tape filter in their first few slots, and then gets out
fast either way: everything sells at +60% or at -15%, and nothing is held
past 300 slots. No runners, no pyramids -- on this tape the coins that do
not pay quickly almost never pay at all, and every extra slot held is a
slot spent bleeding back toward the create price.

Entry (decided on a batch while the coin is at most MAX_AGE slots old):
  - the creator's own buy in the create slot is at most MAX_DEV_BUY
    (a creator loading up is about to dump on everyone else);
  - at most MAX_EARLY_BUYERS distinct non-creator buyers so far (a launch
    bundled by many wallets in its first slots is a dump in waiting);
  - the creator has not sold anything yet;
  - no single sell so far is bigger than MAX_SELL_SHARE of the real SOL
    reserve it hit;
  - at least MIN_EARLY_BUYS non-creator buys have landed and net flow
    (buys minus sells, others only) is positive;
  - real SOL reserves sit inside [MIN_REAL_SOL, MAX_REAL_SOL] and the
    price has not already run more than MAX_RUNUP above the create price
    (buying a coin that already pumped in its first slots means buying
    its top: the fill lands two slots later, higher still).

Exits (checked every batch for each held position, whole position at once):
  - take profit: close value over cost * (1 + TAKE_PROFIT) -> sell all;
  - stop loss: close value under cost * (1 - STOP_LOSS) -> sell all;
  - creator sells while we hold -> sell all at once;
  - no trade on the coin for STALE slots -> sell all;
  - held longer than MAX_HOLD slots -> sell all.

Buys go out with tight slippage (BUY_SLIPPAGE_BPS): a buy whose price
jumped more than that in the two-slot latency is refused rather than
chasing the top. Sells go out wide open so the exit always lands.

Guardrails: the run must end with round trips of at least 0.01 SOL on at
least 20 coins, so when our own fills or coins lag a simple pace over the
window we open tiny probe round trips (buy PROBE_BUY of a liquid curve we
do not hold, sell it whole as soon as the buy lands).

Deterministic by construction: a pure function of the hello message and
the batches. No clock, no environment, no randomness; iteration only over
insertion-ordered dicts (never over a set of strings), so the two graded
executions produce byte-identical action logs.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402  (after the sys.path line: -P leaves the script dir off sys.path)

LAMPORTS = makefun_bot.LAMPORTS_PER_SOL
CURVE_FEE = 0.0125  # 95 bps protocol + 30 bps creator, charged on every fill
BUY_SLIPPAGE_BPS = 1500
SELL_SLIPPAGE_BPS = 10_000

# --- sizing (lamports: integers only -- the wire takes u64, never floats) -----
STAKE = 50_000_000      # 0.05 SOL per coin
MIN_BUY = 10_000_000    # 0.01 SOL
PROBE_BUY = 10_000_000  # 0.01 SOL

# --- entry filter -----------------------------------------------------------
MAX_AGE = 6            # slots since CreateEvent inside which a first buy may be decided
MIN_REAL_SOL = 5.0
MAX_REAL_SOL = 40.0
MAX_DEV_BUY = 2_000_000_000  # creator's own buy in the create slot, lamports
MAX_EARLY_BUYERS = 5
MIN_EARLY_BUYS = 3
MAX_RUNUP = 1.15       # price now / create price, at most
MAX_SELL_SHARE = 0.25  # biggest single sell so far, share of real reserves before it

# --- exits ------------------------------------------------------------------
STOP_LOSS = 0.15
TAKE_PROFIT = 0.60
MAX_HOLD = 300         # slots
STALE = 300            # slots without a trade

# --- guardrail pacing -------------------------------------------------------
PACE_COINS = 25
PACE_FILLS = 240
PACE_SECS = 21_600


class Coin:
    """Opening tape of one curve, kept only while it can still be entered."""

    __slots__ = (
        "mint", "created", "creator", "vq0", "vt0", "dev_buy", "dev_sold",
        "buys", "buyers", "net_flow", "big_sell", "last_trade", "decided",
    )

    def __init__(self, mint, created, creator, vq0, vt0):
        self.mint = mint
        self.created = created
        self.creator = creator
        self.vq0 = vq0
        self.vt0 = vt0
        self.dev_buy = 0
        self.dev_sold = False
        self.buys = 0                 # non-creator buys seen
        self.buyers = {}              # user -> buy lamports (insertion ordered)
        self.net_flow = 0             # buys minus sells, others only, lamports
        self.big_sell = 0.0           # biggest single sell, share of real reserves
        self.last_trade = created
        self.decided = False          # entry already decided (bought or passed)

    def price0(self):
        return self.vq0 / self.vt0 if self.vt0 else 0.0


class Position:
    """One open position and its exit state."""

    __slots__ = ("mint", "opened")

    def __init__(self, mint, opened):
        self.mint = mint
        self.opened = opened


# --- module state (reset per run: the grader imports this file fresh) --------
# NOTE: coins are kept for the whole run and never pruned. A pruned coin
# would be recreated by its next TradeEvent with a fresh create slot, which
# would reset its age and let the entry filter buy the same coin again.
coins = {}        # mint -> Coin, insertion ordered
held = {}         # mint -> Position, insertion ordered
probes = {}       # mint -> False (buying) / True (selling), insertion ordered
my_fills = 0
my_coins = {}     # mint -> True, insertion ordered
first_time = None
last_time = None


def close_value(state, mint, tokens):
    """SOL we would receive for selling `tokens` now (curve + tx fee out)."""
    curve = state.curves.get(mint)
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0
    vq = curve.virtual_quote_reserves
    vt = curve.virtual_token_reserves
    gross = tokens * vq // (vt + tokens)
    return int(gross * (1.0 - CURVE_FEE)) - state.tx_fee_lamports()


def on_batch(state, batch):
    global first_time, last_time, my_fills
    now = batch["slot"]
    orders = []
    cap = state.hello["caps"]["max_orders_per_batch"]
    tx = state.tx_fee_lamports()

    for f in batch["fills"]:
        if f["status"] == "filled" and not f["client_id"].startswith("_"):
            my_fills += 1
            my_coins[f["mint"]] = True

    # --- fold this batch's events into the tapes ----------------------------
    traded = []  # mints with a trade in this batch, first-seen order
    traded_seen = set()
    for e in batch["events"]:
        if e.get("block_time") is not None:
            if first_time is None:
                first_time = e["block_time"]
            if last_time is None or e["block_time"] > last_time:
                last_time = e["block_time"]
        mint = e["mint"]
        if e["event"] == "CreateEvent":
            coin = Coin(
                mint, e["slot"], e["creator"],
                int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
            )
            coins[mint] = coin
        elif e["event"] == "TradeEvent":
            coin = coins.get(mint)
            if coin is None:
                coin = Coin(mint, e["slot"], e.get("creator", ""), 0, 1)
                coins[mint] = coin
            sol = int(e["sol_amount"])
            is_buy = bool(e["is_buy"])
            user = e["user"]
            coin.last_trade = e["slot"]
            if mint not in traded_seen:
                traded_seen.add(mint)
                traded.append(mint)
            if user == coin.creator:
                if is_buy:
                    coin.dev_buy += sol
                else:
                    coin.dev_sold = True
            else:
                if is_buy:
                    coin.buys += 1
                    coin.buyers[user] = coin.buyers.get(user, 0) + sol
                    coin.net_flow += sol
                else:
                    coin.net_flow -= sol
                    rq_before = int(e["real_quote_reserves"]) + sol
                    if rq_before > 0:
                        share = sol / rq_before
                        if share > coin.big_sell:
                            coin.big_sell = share
        else:  # CompleteEvent
            coin = coins.get(mint)
            if coin is not None:
                coin.decided = True

    pending_mints = {}
    for po in state.pending.values():
        pending_mints[po.order["mint"]] = pending_mints.get(po.order["mint"], 0) + 1

    # --- exits: whole position at once, first trigger wins ------------------
    for mint, pos in list(held.items()):
        position = state.positions.get(mint)
        curve = state.curves.get(mint)
        if position is None:
            if mint not in pending_mints:
                del held[mint]
            continue
        if curve is None or curve.complete:
            continue
        tokens = int(position.token_amount)
        cost = int(position.cost_lamports)
        value = close_value(state, mint, tokens)
        coin = coins.get(mint)
        exit_all = False
        if value >= cost * (1 + TAKE_PROFIT):
            exit_all = True
        elif value < cost * (1 - STOP_LOSS):
            exit_all = True
        elif coin is not None and coin.dev_sold:
            exit_all = True
        elif coin is not None and now - coin.last_trade > STALE:
            exit_all = True
        elif now - pos.opened > MAX_HOLD:
            exit_all = True
        if not exit_all:
            continue
        if mint in pending_mints:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": tokens,
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})

    # --- probe round trips: sell the probe as soon as its buy lands ---------
    for mint, selling in list(probes.items()):
        position = state.positions.get(mint)
        curve = state.curves.get(mint)
        if position is None:
            if mint not in pending_mints:
                del probes[mint]
            continue
        if curve is None or curve.complete or mint in pending_mints:
            continue
        if len(orders) >= cap:
            break
        orders.append({"side": "sell", "mint": mint,
                       "token_amount": int(position.token_amount),
                       "max_slippage_bps": SELL_SLIPPAGE_BPS})
        probes[mint] = True

    # --- entries ------------------------------------------------------------
    free = state.free_cash_lamports()
    slots_left = state.hello["caps"]["max_open_positions"] - state.committed_position_count()
    for mint in traded:
        if len(orders) >= cap:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in pending_mints or mint in probes or mint in held:
            continue
        coin = coins.get(mint)
        if coin is None or coin.decided or slots_left <= 0:
            continue
        if now - coin.created > MAX_AGE:
            coin.decided = True
            continue
        if coin.dev_sold or coin.dev_buy > MAX_DEV_BUY:
            coin.decided = True
            continue
        if len(coin.buyers) > MAX_EARLY_BUYERS or coin.buys < MIN_EARLY_BUYS:
            continue
        if coin.net_flow <= 0 or coin.big_sell > MAX_SELL_SHARE:
            continue
        rq_sol = curve.real_quote_reserves / LAMPORTS
        if rq_sol < MIN_REAL_SOL or rq_sol > MAX_REAL_SOL:
            continue
        price = (curve.virtual_quote_reserves / curve.virtual_token_reserves
                 if curve.virtual_token_reserves else 0.0)
        if coin.price0() > 0 and price > coin.price0() * MAX_RUNUP:
            continue
        amount = min(state.max_buy_lamports(mint), STAKE)
        if amount < MIN_BUY or amount + tx > free:
            continue
        orders.append({"side": "buy", "mint": mint,
                       "quote_lamports": amount,
                       "max_slippage_bps": BUY_SLIPPAGE_BPS})
        held[mint] = Position(mint, now)
        coin.decided = True
        free -= amount + tx
        slots_left -= 1

    # --- guardrail pacing: open a probe when fills/coins lag ----------------
    if (len(probes) == 0 and slots_left > 0 and first_time is not None
            and last_time is not None):
        pace = min(1.0, (last_time - first_time) / PACE_SECS)
        need_coins = len(my_coins) < int(PACE_COINS * pace)
        need_fills = my_fills < int(PACE_FILLS * pace)
        if need_coins or need_fills:
            for mint in traded:
                if len(orders) >= cap:
                    break
                if mint in held or mint in probes or mint in pending_mints:
                    continue
                if mint in state.positions:
                    continue
                if need_coins and not need_fills and mint in my_coins:
                    continue
                curve = state.curves.get(mint)
                if curve is None or curve.complete:
                    continue
                if curve.real_quote_reserves / LAMPORTS < 1.5:
                    continue
                if state.max_buy_lamports(mint) < PROBE_BUY:
                    continue
                if free < PROBE_BUY + 2 * tx:
                    break
                orders.append({"side": "buy", "mint": mint,
                               "quote_lamports": PROBE_BUY,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                probes[mint] = False
                free -= PROBE_BUY + tx
                break

    return orders


if __name__ == "__main__":
    makefun_bot.run(on_batch)
