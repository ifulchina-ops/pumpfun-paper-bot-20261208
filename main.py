"""Pump.fun paper-trading bot for agent-fun/replay/v2 (hello / batch / orders / slot protocol).

Deterministic launch-momentum strategy:
- Watch every coin from its CreateEvent and read the opening tape per slot: creator
  buy size, distinct outside buyers, sell pressure, price run-up, recent net flow.
- Buy young launches that pass the rug filter; add a second tranche on strength.
- Exit on take-profit, stop-loss, trailing stop, creator sell, staleness, or time stop.
- A pacing fallback relaxes entry filters late in the window so the run always
  completes at least 20 round trips of 0.01 SOL or more.
No clock, no randomness, no I/O beyond the shim's stdin/stdout.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bot

BPS = 10_000
FEE_BPS = 125  # protocol 95 + creator 30, charged on each side by the curve
SOL = makefun_bot.LAMPORTS_PER_SOL

# --- entry filter: launch snipe mode ---
MIN_AGE = 3
MAX_AGE = 20
MIN_REAL_SOL = 3 * SOL
MAX_REAL_SOL = 40 * SOL
MIN_DEV_BUY = SOL * 3 // 10
MAX_DEV_BUY = 3 * SOL
MIN_BUYERS = 6
MAX_BUYERS = 40
MAX_SELL_RATIO_BPS = 3_500
MIN_RUNUP_BPS = 2_000
MAX_RUNUP_BPS = 15_000
FLOW_WINDOW = 12                 # slots
MIN_FLOW = SOL
MIN_RECENT_BUYERS = 3

# --- entry filter: runner mode (coins that survived the launch) ---
RUNNER_MIN_AGE = 10**9
RUNNER_MIN_REAL_SOL = 12 * SOL
RUNNER_TREND_SLOTS = 15
RUNNER_MIN_TREND_BPS = 1_500
RUNNER_MIN_FLOW = SOL * 7 // 10
RUNNER_STAKE = 300_000_000

# --- sizing ---
STAKE = 400_000_000
ADD_STAKE = 200_000_000
ADD_STEP_BPS = 2_000
ADD_DELAY = 3                    # slots after the first buy decision
MIN_BUY = 12_000_000             # 0.012 SOL: above the 0.01 SOL round-trip floor

# --- exits ---
TP_BPS = 8_000
TP1_BPS = 2_500                   # sell half at +25%
TP1_PART_BPS = 5_000
SL_BPS = 500
TRAIL_ARM_BPS = 1_000
TRAIL_BPS = 700
MAX_HOLD = 20
RUNNER_MAX_HOLD = 30
STALE_SLOTS = 8                  # no trade for this long while under water: leave
EXIT_FLOW = SOL // 4
SELL_SLIPPAGE_BPS = 10_000
BUY_SLIPPAGE_BPS = 3_000

# --- guardrail pacing fallback ---
ROUND_TRIP_TARGET = 24
WINDOW_SECONDS = 21_600          # 6h final window
FALLBACK_STAKE = 20_000_000      # 0.02 SOL


def sell_value(tokens, vq, vt):
    """Lamports selling `tokens` against (vq, vt) would pay after curve fees."""
    if tokens <= 0 or vt <= 0:
        return 0
    q = tokens * vq // (vt + tokens)
    return q - (q * FEE_BPS + BPS - 1) // BPS


class Coin:
    __slots__ = (
        "mint", "create_slot", "creator", "vq0", "vt0", "dev_buy", "dev_sold",
        "trades", "buyers", "bought", "sold_others", "recent", "last_trade_slot",
        "buys_sent", "spent_sent", "last_buy_vq", "last_buy_vt", "last_buy_slot",
        "done", "complete", "prices", "last_dev_sell_slot", "big_sell_bps",
    )

    def __init__(self, mint, slot, creator, vq, vt):
        self.mint = mint
        self.create_slot = slot
        self.creator = creator
        self.vq0 = vq
        self.vt0 = vt
        self.dev_buy = 0
        self.dev_sold = False
        self.trades = 0
        self.buyers = set()
        self.bought = 0
        self.sold_others = 0
        self.recent = []  # (slot, is_buy, sol, user)
        self.last_trade_slot = slot
        self.buys_sent = 0
        self.spent_sent = 0
        self.last_buy_vq = 0
        self.last_buy_vt = 1
        self.last_buy_slot = 0
        self.done = False
        self.complete = False
        self.prices = []  # (slot, vq, vt) sampled on trades, newest last
        self.last_dev_sell_slot = -10**9
        self.big_sell_bps = 0

    def trend_bps(self, slot, vq, vt):
        """Price change in bps versus the sample nearest RUNNER_TREND_SLOTS ago."""
        target = slot - RUNNER_TREND_SLOTS
        best = None
        for s, pvq, pvt in self.prices:
            if s <= target + 6 and (best is None or s > best[0]):
                best = (s, pvq, pvt)
        if best is None or vt <= 0 or best[1] <= 0 or best[2] <= 0:
            return None
        return vq * best[2] * BPS // (vt * best[1]) - BPS

    def flow(self, slot):
        """(net lamports, distinct outside buyers) over the last FLOW_WINDOW slots."""
        cutoff = slot - FLOW_WINDOW
        self.recent = [t for t in self.recent if t[0] > cutoff]
        net = 0
        buyers = set()
        for _, is_buy, sol, user in self.recent:
            if is_buy:
                net += sol
                if user != self.creator:
                    buyers.add(user)
            else:
                net -= sol
        return net, len(buyers)

    def short_trend_bps(self, slot, vq, vt):
        """Price change over roughly the last 3 slots, or None without a sample."""
        best = None
        for s, pvq, pvt in self.prices:
            if slot - 6 <= s <= slot - 2 and (best is None or s > best[0]):
                best = (s, pvq, pvt)
        if best is None or vt <= 0 or best[1] <= 0 or best[2] <= 0:
            return None
        return vq * best[2] * BPS // (vt * best[1]) - BPS

    def runup_bps(self, vq, vt):
        if vt <= 0 or self.vq0 <= 0:
            return 0
        return vq * self.vt0 * BPS // (vt * self.vq0) - BPS


class Held:
    __slots__ = ("opened_slot", "tx_paid", "best", "dev_sold_at_open", "runner", "took_tp1")

    def __init__(self, opened_slot, tx_paid, dev_sold_at_open, runner=False):
        self.opened_slot = opened_slot
        self.tx_paid = tx_paid
        self.best = 0
        self.dev_sold_at_open = dev_sold_at_open
        self.runner = runner
        self.took_tp1 = False


class Strategy:
    def __init__(self):
        self.coins = {}
        self.held = {}
        self.selling = set()
        self.first_time = None
        self.now_time = 0
        self.round_trips = 0
        self.bought_mints = set()

    # -- tape reading -----------------------------------------------------
    def read_events(self, batch):
        for e in batch["events"]:
            kind = e["event"]
            if kind == "CreateEvent":
                self.coins[e["mint"]] = Coin(
                    e["mint"], e["slot"], e["creator"],
                    int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"]),
                )
            elif kind == "TradeEvent":
                c = self.coins.get(e["mint"])
                if c is None:
                    continue
                sol = int(e["sol_amount"])
                c.trades += 1
                c.last_trade_slot = e["slot"]
                c.recent.append((e["slot"], bool(e["is_buy"]), sol, e["user"]))
                c.prices.append((e["slot"], int(e["virtual_quote_reserves"]), int(e["virtual_token_reserves"])))
                if len(c.prices) > 96:
                    del c.prices[:-96]
                is_dev = e["user"] == c.creator
                if e["is_buy"]:
                    c.bought += sol
                    if is_dev and e["slot"] == c.create_slot:
                        c.dev_buy += sol
                    elif not is_dev:
                        c.buyers.add(e["user"])
                elif is_dev:
                    c.dev_sold = True
                    c.last_dev_sell_slot = e["slot"]
                else:
                    c.sold_others += sol
                    rq_before = int(e["real_quote_reserves"]) + sol
                    if rq_before > 0:
                        bps = sol * BPS // rq_before
                        if bps > c.big_sell_bps:
                            c.big_sell_bps = bps
            else:  # CompleteEvent
                c = self.coins.get(e["mint"])
                if c is not None:
                    c.complete = True
                    c.done = True

    def pending_side(self, state, mint, side):
        for p in state.pending.values():
            if p.order["mint"] == mint and p.order["side"] == side:
                return True
        return False

    def behind_pace(self):
        """True only late in the window, when the round-trip guardrail is at risk."""
        if self.first_time is None:
            return False
        elapsed = self.now_time - self.first_time
        if elapsed < WINDOW_SECONDS * 3 // 5:
            return False
        return self.round_trips + len(self.held) < 20

    # -- main callback ----------------------------------------------------
    def on_batch(self, state, batch):
        self.read_events(batch)
        for e in batch["events"]:
            bt = e.get("block_time")
            if bt is None:
                continue
            if self.first_time is None:
                self.first_time = bt
            if bt > self.now_time:
                self.now_time = bt

        cap = state.hello["caps"]["max_orders_per_batch"]
        tx = state.tx_fee_lamports()
        marks = {
            m["mint"]: (int(m["virtual_quote_reserves"]), int(m["virtual_token_reserves"]))
            for m in batch["marks"]
        }

        for f in batch["fills"]:
            if f["client_id"].startswith("_"):
                self.held.pop(f["mint"], None)
                self.selling.discard(f["mint"])
                continue
            h = self.held.get(f["mint"])
            if f["status"] != "rejected" and h is not None:
                h.tx_paid += int(f["tx_fee_lamports"])
            if f["side"] == "buy" and f["status"] == "filled":
                self.bought_mints.add(f["mint"])
                if h is None:
                    c = self.coins.get(f["mint"])
                    runner = bool(c and f["slot"] - c.create_slot >= RUNNER_MIN_AGE)
                    self.held[f["mint"]] = Held(f["slot"], int(f["tx_fee_lamports"]), bool(c and c.dev_sold), runner)
            if f["side"] == "sell" and f["status"] == "filled" and f["mint"] not in state.positions:
                if f["mint"] in self.bought_mints:
                    self.round_trips += 1
                    self.bought_mints.discard(f["mint"])
        self.selling = {m for m in self.selling if self.pending_side(state, m, "sell")}
        for mint in list(self.held):
            if mint not in state.positions and mint not in self.selling and not self.pending_side(state, mint, "buy"):
                del self.held[mint]

        orders = []

        # Exits first: free the position slots before considering entries.
        for mint in sorted(state.positions):
            if len(orders) >= cap:
                break
            if mint in self.selling:
                continue
            pos = state.positions[mint]
            c = self.coins.get(mint)
            h = self.held.get(mint)
            if h is None:
                h = Held(state.slot, tx, bool(c and c.dev_sold))
                self.held[mint] = h
            mk = marks.get(mint)
            if mk is None:
                cv = state.curves.get(mint)
                if cv is None:
                    continue
                mk = (cv.virtual_quote_reserves, cv.virtual_token_reserves)
            value = sell_value(pos.token_amount, mk[0], mk[1]) - tx
            basis = pos.cost_lamports + h.tx_paid
            if value > h.best:
                h.best = value
            if basis > 0 and not h.took_tp1 and value * BPS >= basis * (BPS + TP1_BPS):
                part = pos.token_amount * TP1_PART_BPS // BPS
                if 0 < part < pos.token_amount:
                    orders.append({"side": "sell", "mint": mint, "token_amount": part,
                                   "max_slippage_bps": SELL_SLIPPAGE_BPS})
                    self.selling.add(mint)
                    h.took_tp1 = True
                    h.best = 0
                    continue
            exit_now = False
            if basis > 0:
                if value * BPS >= basis * (BPS + TP_BPS):
                    exit_now = True
                sl_bps = 0 if h.took_tp1 else SL_BPS
                if value * BPS <= basis * (BPS - sl_bps):
                    exit_now = True
                if h.best * BPS >= basis * (BPS + TRAIL_ARM_BPS) and value * BPS <= h.best * (BPS - TRAIL_BPS):
                    exit_now = True
            if state.slot - h.opened_slot >= (RUNNER_MAX_HOLD if h.runner else MAX_HOLD):
                exit_now = True
            if c is not None:
                if c.dev_sold and not h.dev_sold_at_open:
                    exit_now = True
                if state.slot - c.last_trade_slot >= STALE_SLOTS and value < basis:
                    exit_now = True
                net_flow, _ = c.flow(state.slot)
                if net_flow < -EXIT_FLOW:
                    exit_now = True
            if not exit_now:
                continue
            orders.append({"side": "sell", "mint": mint, "token_amount": pos.token_amount,
                           "max_slippage_bps": SELL_SLIPPAGE_BPS})
            self.selling.add(mint)
            if c is not None:
                c.done = True

        # Entries and adds.
        free = state.free_cash_lamports() - tx * len(orders)
        open_count = state.committed_position_count()
        max_positions = min(3, state.hello["caps"]["max_open_positions"])
        fallback = self.behind_pace()

        candidates = []
        for c in self.coins.values():
            if c.done or c.complete:
                continue
            age = state.slot - c.create_slot
            if c.buys_sent == 0 and age > MAX_AGE and state.slot - c.last_trade_slot > 200:
                c.done = True
                continue
            candidates.append(c)
        # Strongest recent flow first; mint breaks ties deterministically.
        scored = []
        for c in candidates:
            net, _ = c.flow(state.slot)
            scored.append((-net, c.mint, c))
        scored.sort(key=lambda t: (t[0], t[1]))

        for _, _, c in scored:
            if len(orders) >= cap:
                break
            curve = state.curves.get(c.mint)
            if curve is None or curve.complete:
                continue
            age = state.slot - c.create_slot
            is_add = c.buys_sent > 0
            if is_add:
                if c.buys_sent > 1 or c.mint not in state.positions:
                    continue
                if c.mint in self.selling or self.pending_side(state, c.mint, "buy"):
                    continue
                if state.slot - c.last_buy_slot < ADD_DELAY:
                    continue
                if c.dev_sold:
                    continue
                vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
                if vq * c.last_buy_vt * BPS < c.last_buy_vq * vt * (BPS + ADD_STEP_BPS):
                    continue
                net, _ = c.flow(state.slot)
                if net <= 0:
                    continue
                amount = min(ADD_STAKE, state.max_buy_lamports(c.mint))
                if amount < MIN_BUY or free < amount + tx * 4:
                    continue
                orders.append({"side": "buy", "mint": c.mint, "quote_lamports": amount,
                               "max_slippage_bps": BUY_SLIPPAGE_BPS})
                free -= amount + tx
                c.buys_sent += 1
                c.spent_sent += amount
                c.last_buy_vq, c.last_buy_vt, c.last_buy_slot = vq, vt, state.slot
                continue

            if open_count >= max_positions:
                continue
            rq = curve.real_quote_reserves
            vq, vt = curve.virtual_quote_reserves, curve.virtual_token_reserves
            if fallback:
                if rq < SOL // 3 or c.trades < 2:
                    continue
                amount = min(FALLBACK_STAKE, state.max_buy_lamports(c.mint))
            elif age >= RUNNER_MIN_AGE:
                # Runner mode: a coin that survived its launch and is trending up.
                if rq < RUNNER_MIN_REAL_SOL:
                    continue
                if state.slot - c.last_dev_sell_slot < 20:
                    continue
                trend = c.trend_bps(state.slot, vq, vt)
                if trend is None or trend < RUNNER_MIN_TREND_BPS:
                    continue
                net, recent_buyers = c.flow(state.slot)
                if net < RUNNER_MIN_FLOW or recent_buyers < 3:
                    continue
                amount = min(RUNNER_STAKE, state.max_buy_lamports(c.mint))
            elif age >= MIN_AGE and age <= MAX_AGE:
                if c.dev_sold:
                    c.done = True
                    continue
                if rq < MIN_REAL_SOL or rq > MAX_REAL_SOL:
                    continue
                if c.dev_buy < MIN_DEV_BUY or c.dev_buy > MAX_DEV_BUY:
                    continue
                if not (MIN_BUYERS <= len(c.buyers) <= MAX_BUYERS):
                    continue
                if c.bought > 0 and c.sold_others * BPS > c.bought * MAX_SELL_RATIO_BPS:
                    continue
                if c.big_sell_bps > 2_000:
                    continue
                st = c.short_trend_bps(state.slot, vq, vt)
                if st is None or st < 300:
                    continue
                runup = c.runup_bps(vq, vt)
                if runup < MIN_RUNUP_BPS or runup > MAX_RUNUP_BPS:
                    continue
                net, recent_buyers = c.flow(state.slot)
                if net < MIN_FLOW or recent_buyers < MIN_RECENT_BUYERS:
                    continue
                amount = min(STAKE, state.max_buy_lamports(c.mint))
            else:
                continue
            if amount < MIN_BUY or free < amount + tx * 4:
                continue
            orders.append({"side": "buy", "mint": c.mint, "quote_lamports": amount,
                           "max_slippage_bps": BUY_SLIPPAGE_BPS})
            free -= amount + tx
            c.buys_sent += 1
            c.spent_sent += amount
            c.last_buy_vq, c.last_buy_vt, c.last_buy_slot = vq, vt, state.slot
            open_count += 1
        return orders


def main():
    strategy = Strategy()
    makefun_bot.run(strategy.on_batch)


if __name__ == "__main__":
    main()
