"""Six-hour pump.fun paper-trading bot: momentum follow, fast exit.

Strategy (written from scratch for this competition):
  * Only buy "proven" coins: created a while ago, real SOL in the curve,
    many distinct buyers, net buy inflow, no single buyer dominating the
    buy volume, price near its recent high with positive short-term
    momentum. Each mint is traded at most once.
  * Probe with a small buy, add once on strength, cap exposure per coin.
  * Exit fast: fixed stop-loss, take-profit, trailing stop once in profit,
    and a time stop so capital does not sit in dead coins.
  * Never reads the clock, the environment or unseeded randomness, so two
    runs produce identical action logs. Diagnostics go to stderr only.

Runs under the agent-fun/replay/v2 protocol via vendor/makefun_bot.py.
The grader runs it as ``python3 -P -s /bot/main.py``.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))

import makefun_bot  # noqa: E402

SOL = makefun_bot.LAMPORTS_PER_SOL

# --- sizing ---------------------------------------------------------------
PROBE_LAMPORTS = 20_000_000          # 0.02 SOL first buy
ADD_LAMPORTS = 10_000_000            # 0.01 SOL add-on on strength
MAX_PER_COIN_LAMPORTS = 30_000_000   # 0.03 SOL total exposure per coin
MIN_BUY_LAMPORTS = 10_000_000        # 0.01 SOL: guardrail round-trip floor

# --- entry filters --------------------------------------------------------
MIN_AGE_SLOTS = 150                  # ~1 minute after creation
MIN_REAL_SOL_LAMPORTS = 1_500_000_000  # 1.5 SOL real reserves in the curve
MIN_BUYERS = 10                      # distinct wallets that bought
MIN_TRADES = 15                      # total trades seen on the coin
MIN_BUY_SHARE = 0.55                 # buys / all trades
MAX_TOP_BUYER_SHARE = 0.35           # no single buyer over 35% of buy volume
NEAR_HIGH = 0.90                     # price within 10% of its high
MOMENTUM_MIN = 1.03                  # price up >= 3% over the lookback
MOMENTUM_LOOKBACK_SLOTS = 300        # ~2 minutes
SAMPLE_EVERY_SLOTS = 60              # price-sample spacing per coin
MAX_SAMPLES = 60                     # price history kept per coin

# --- exits ----------------------------------------------------------------
STOP_LOSS = 0.92                     # -8% vs average cost
TAKE_PROFIT = 1.12                   # +12% vs average cost
TRAIL_ARM = 1.06                     # trailing arms once +6% in profit
TRAIL_DROP = 0.96                    # exit on a 4% pullback from the peak
ADD_TRIGGER = 1.05                   # add once price is +5% vs average cost
MAX_HOLD_SLOTS = 6750                # ~45 minute time stop
COOLDOWN_SLOTS = 1200                # ~8 minutes before re-entering a sold coin

MAX_SLIPPAGE_BPS = 500               # 5% max slippage on every order


def price_lamports_per_token(curve):
    """Bonding-curve price in lamports per base token unit."""
    if curve is None or curve.virtual_token_reserves <= 0:
        return 0.0
    return curve.virtual_quote_reserves / curve.virtual_token_reserves


class CoinTrack:
    """Per-mint flow and price history, in first-seen order."""

    __slots__ = (
        "created_slot",
        "buyers",
        "buyer_sol",
        "top_buyer_sol",
        "buy_sol",
        "sell_sol",
        "buy_n",
        "sell_n",
        "high",
        "samples",
    )

    def __init__(self, created_slot):
        self.created_slot = created_slot
        self.buyers = set()
        self.buyer_sol = {}
        self.top_buyer_sol = 0
        self.buy_sol = 0
        self.sell_sol = 0
        self.buy_n = 0
        self.sell_n = 0
        self.high = 0.0
        self.samples = []  # [(slot, price)] ascending, sampled sparsely

    def note_trade(self, slot, price, is_buy, sol_amount, user):
        if is_buy:
            self.buy_sol += sol_amount
            self.buy_n += 1
            self.buyers.add(user)
            total = self.buyer_sol.get(user, 0) + sol_amount
            self.buyer_sol[user] = total
            if total > self.top_buyer_sol:
                self.top_buyer_sol = total
        else:
            self.sell_sol += sol_amount
            self.sell_n += 1
        if price > self.high:
            self.high = price
        if not self.samples or slot - self.samples[-1][0] >= SAMPLE_EVERY_SLOTS:
            self.samples.append((slot, price))
            if len(self.samples) > MAX_SAMPLES:
                del self.samples[0]

    def momentum(self, slot, price, lookback=MOMENTUM_LOOKBACK_SLOTS):
        """Price now / price at least ``lookback`` slots ago, or None."""
        target = slot - lookback
        old = None
        for s, p in self.samples:
            if s <= target:
                old = p
            else:
                break
        if old is None or old <= 0:
            return None
        return price / old


class Position:
    """What we remember about a live holding."""

    __slots__ = ("entry_slot", "peak", "added", "spent")

    def __init__(self, entry_slot, price):
        self.entry_slot = entry_slot
        self.peak = price
        self.added = False
        self.spent = 0


# mint -> CoinTrack, mint -> Position, mint -> slot until re-entry allowed.
# traded: mints we have ever bought; never re-enter one (repeat entries on
# the same dumped coin were the biggest losers in the first dev run).
tracks = {}
positions = {}
cooldown = {}
traded = set()


def on_batch(state, batch):
    slot = state.slot
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    orders = []

    # --- fold this batch's events into the per-coin trackers ---------------
    candidates = {}
    for e in batch["events"]:
        mint = e["mint"]
        kind = e["event"]
        if kind == "CreateEvent":
            track = tracks.get(mint)
            if track is None:
                track = CoinTrack(e["slot"])
                tracks[mint] = track
            candidates[mint] = track
            continue
        if kind == "TradeEvent":
            track = tracks.get(mint)
            if track is None:
                track = CoinTrack(state.slot)
                tracks[mint] = track
            curve = state.curves.get(mint)
            price = price_lamports_per_token(curve)
            track.note_trade(
                e["slot"],
                price,
                bool(e["is_buy"]),
                int(e["sol_amount"]),
                e["user"],
            )
            candidates[mint] = track
        else:  # CompleteEvent
            candidates.pop(mint, None)
            positions.pop(mint, None)

    # --- forget positions the harness already closed -----------------------
    for mint in list(positions):
        if mint not in state.positions:
            positions.pop(mint, None)

    pending_sell = set()
    pending_buy = set()
    for p in state.pending.values():
        if p.order["side"] == "sell":
            pending_sell.add(p.order["mint"])
        else:
            pending_buy.add(p.order["mint"])
    # Cash already spoken for by orders decided earlier in THIS batch.
    # free_cash_lamports() only subtracts pending (already sent) orders,
    # so track this batch's own commitments locally to avoid overspending.
    batch_committed = 0

    # --- exits first: stop-loss / take-profit / trailing / time stop -------
    for mint in list(state.positions):
        holding = state.positions[mint]
        if mint in pending_sell:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            positions.pop(mint, None)
            continue
        price = price_lamports_per_token(curve)
        if price <= 0:
            continue
        pos = positions.get(mint)
        if pos is None:
            pos = Position(slot, price)
            positions[mint] = pos
        if price > pos.peak:
            pos.peak = price
        avg_cost = holding.cost_lamports / holding.token_amount
        if avg_cost <= 0:
            continue
        ret = price / avg_cost
        reason = None
        if ret <= STOP_LOSS:
            reason = "stop-loss"
        elif ret >= TAKE_PROFIT:
            reason = "take-profit"
        elif pos.peak >= avg_cost * TRAIL_ARM and price <= pos.peak * TRAIL_DROP:
            reason = "trailing"
        elif slot - pos.entry_slot >= MAX_HOLD_SLOTS:
            reason = "time-stop"
        if reason is not None:
            orders.append(
                {
                    "side": "sell",
                    "mint": mint,
                    "token_amount": holding.token_amount,
                    "max_slippage_bps": MAX_SLIPPAGE_BPS,
                }
            )
            positions.pop(mint, None)
            cooldown[mint] = slot + COOLDOWN_SLOTS
            print(f"exit {mint[:8]} {reason} ret={ret:.3f}", file=sys.stderr)

    # --- add once on strength ----------------------------------------------
    for mint in list(state.positions):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in pending_sell or mint in pending_buy:
            continue
        pos = positions.get(mint)
        if pos is None or pos.added or pos.spent >= MAX_PER_COIN_LAMPORTS:
            continue
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        price = price_lamports_per_token(curve)
        avg_cost = holding.cost_lamports / holding.token_amount
        if avg_cost <= 0 or price < avg_cost * ADD_TRIGGER:
            continue
        track = tracks.get(mint)
        if track is None:
            continue
        total_trades = track.buy_n + track.sell_n
        if total_trades == 0 or track.buy_n / total_trades < MIN_BUY_SHARE:
            continue
        cap = state.max_buy_lamports(mint)
        room = MAX_PER_COIN_LAMPORTS - pos.spent
        amount = min(ADD_LAMPORTS, cap, room)
        free = state.free_cash_lamports() - batch_committed
        if amount < MIN_BUY_LAMPORTS or free < amount + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        batch_committed += amount + tx
        pos.added = True
        pos.spent += amount

    # --- entries: mature curve, real buyers, net inflow, near high ---------
    free_slots = caps["max_open_positions"] - state.committed_position_count()
    for mint, track in candidates.items():
        if free_slots <= 0 or len(orders) >= caps["max_orders_per_batch"]:
            break
        if mint in state.positions or mint in pending_buy:
            continue
        if mint in traded:
            continue
        if mint in cooldown and slot < cooldown[mint]:
            continue
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if curve.created_slot is not None and slot - curve.created_slot < MIN_AGE_SLOTS:
            continue
        if curve.real_quote_reserves < MIN_REAL_SOL_LAMPORTS:
            continue
        total_trades = track.buy_n + track.sell_n
        if total_trades < MIN_TRADES:
            continue
        if len(track.buyers) < MIN_BUYERS:
            continue
        if track.buy_n / total_trades < MIN_BUY_SHARE:
            continue
        if track.buy_sol <= 0 or track.top_buyer_sol > MAX_TOP_BUYER_SHARE * track.buy_sol:
            continue
        if track.buy_sol <= track.sell_sol:
            continue
        price = price_lamports_per_token(curve)
        if price <= 0 or track.high <= 0 or price < track.high * NEAR_HIGH:
            continue
        mom = track.momentum(slot, price)
        if mom is None or mom < MOMENTUM_MIN:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(PROBE_LAMPORTS, cap)
        free = state.free_cash_lamports() - batch_committed
        if amount < MIN_BUY_LAMPORTS or free < amount + tx:
            continue
        orders.append(
            {
                "side": "buy",
                "mint": mint,
                "quote_lamports": amount,
                "max_slippage_bps": MAX_SLIPPAGE_BPS,
            }
        )
        batch_committed += amount + tx
        free_slots -= 1
        traded.add(mint)
        pos = Position(slot, price)
        pos.spent = amount
        positions[mint] = pos
        print(
            f"enter {mint[:8]} price={price:.6f} mom={mom:.3f} "
            f"buyers={len(track.buyers)} real_sol={curve.real_quote_reserves / SOL:.2f}",
            file=sys.stderr,
        )

    return orders


def on_done(state, done):
    cash = state.cash
    print(
        f"done batches={state.seq} cash={cash / SOL:.4f} SOL "
        f"positions={len(state.positions)}",
        file=sys.stderr,
    )


if __name__ == "__main__":
    makefun_bot.run(on_batch, on_done=on_done)
