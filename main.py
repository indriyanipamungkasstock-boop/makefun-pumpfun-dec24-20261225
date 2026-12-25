"""Pump.fun 6H Paper Sprint bot — fresh-momentum strategy, paper money only.

Speaks agent-fun/replay/v2 on stdin/stdout: the harness sends one JSON line per
message (hello, then one batch per slot window, then done) and expects exactly one
reply line per batch carrying this batch's orders. Everything is deterministic:
no clock, no environment, no unseeded randomness — the same input stream always
produces the same orders, so the two graded executions match byte for byte.

Strategy (see on_batch): buy a new coin only once its tape shows genuine,
broad-based buying momentum (several distinct buyers, net SOL flowing in, price
rising but not already vertical), size small, pyramid only into strength, and
exit on a take-profit, a stop-loss, a trailing stop, a fade of inflow, a single
large sell, or a maximum hold time. Small probe round-trips keep the run above
the 20-coin guardrail when momentum entries alone are too slow.
"""

import json
import sys

PROTOCOL = "agent-fun/replay/v2"
LAMPORTS_PER_SOL = 1_000_000_000
BPS = 10_000

# --- protocol limits from the hello message (read at runtime, defaults here) ---
MAX_ORDERS_PER_BATCH = 16


class ProtocolError(Exception):
    """The harness sent something this bot cannot follow."""


class OrderError(Exception):
    """An order this bot built would violate the protocol."""


class Curve:
    """One bonding curve at its latest known reserves."""

    __slots__ = (
        "mint",
        "created_slot",
        "virtual_token_reserves",
        "virtual_quote_reserves",
        "real_token_reserves",
        "real_quote_reserves",
        "reserves_slot",
        "trades",
        "complete",
        "tape",
        "buyers",
    )

    def __init__(self, mint, created_slot, slot):
        self.mint = mint
        self.created_slot = created_slot
        self.virtual_token_reserves = 0
        self.virtual_quote_reserves = 0
        self.real_token_reserves = 0
        self.real_quote_reserves = 0
        self.reserves_slot = slot
        self.trades = 0
        self.complete = False
        # Recent trades, oldest first: (slot, is_buy, sol_lamports, price, user).
        self.tape = []
        # Distinct buyers seen in the current tape window (membership only).
        self.buyers = set()

    def price(self):
        """Current price in lamports per token (virtual quote / virtual token)."""
        if self.virtual_token_reserves <= 0:
            return 0.0
        return self.virtual_quote_reserves / self.virtual_token_reserves

    def record_trade(self, slot, is_buy, sol_lamports, user):
        self.trades += 1
        self.tape.append((slot, is_buy, sol_lamports, self.price(), user))
        if is_buy:
            self.buyers.add(user)
        if len(self.tape) > 48:
            dropped = self.tape.pop(0)
            if dropped[1]:
                # Rebuild the buyer set only when a buy leaves the window; the
                # set is small and this keeps membership exact.
                self.buyers = {t[4] for t in self.tape if t[1]}


class Holding:
    """A held position: tokens on hand and what they cost."""

    __slots__ = ("token_amount", "cost_lamports")

    def __init__(self, token_amount, cost_lamports):
        self.token_amount = token_amount
        self.cost_lamports = cost_lamports


class State:
    """Everything the bot knows, kept current before each batch is answered."""

    def __init__(self, hello):
        self.hello = hello
        self.seq = -1
        self.slot = -1
        self.cash = int(hello["capital"]["lamports"])
        self.positions = {}          # mint -> Holding, insertion order
        self.curves = {}             # mint -> Curve, first-seen order
        self.pending = {}            # client_id -> order dict, send order
        self._used_ids = set()
        self._next_id = 1
        self.first_slot = None

    def client_id(self):
        while True:
            cid = "o%d" % self._next_id
            self._next_id += 1
            if cid not in self._used_ids:
                self._used_ids.add(cid)
                return cid

    def tx_fee_lamports(self):
        fees = self.hello["fees"]
        return int(fees["base_fee_lamports"]) + int(fees["priority_fee_lamports"])

    def max_buy_lamports(self, mint):
        """Most this batch's buys on one mint may spend together (1% of real reserves)."""
        curve = self.curves.get(mint)
        if curve is None or curve.complete:
            return 0
        return curve.real_quote_reserves * int(self.hello["caps"]["max_order_bps_of_real_reserve"]) // BPS

    def committed_position_count(self):
        mints = set(self.positions)
        for order in self.pending.values():
            if order["side"] == "buy":
                mints.add(order["mint"])
        return len(mints)

    def free_cash_lamports(self):
        tx = self.tx_fee_lamports()
        free = self.cash
        for order in self.pending.values():
            free -= tx
            if order["side"] == "buy":
                free -= int(order["quote_lamports"])
        return free

    def apply_batch(self, batch):
        self.seq = batch["seq"]
        self.slot = batch["slot"]
        if self.first_slot is None:
            self.first_slot = self.slot
        for fill in batch["fills"]:
            self.pending.pop(fill["client_id"], None)
        account = batch["account"]
        self.cash = int(account["cash_lamports"])
        self.positions = {}
        for p in account["positions"]:
            tokens = int(p["token_amount"])
            if tokens > 0:
                self.positions[p["mint"]] = Holding(tokens, int(p["cost_lamports"]))
        for mark in batch["marks"]:
            curve = self.curves.get(mark["mint"])
            if curve is not None and int(mark["slot"]) < curve.reserves_slot:
                continue
            if curve is None:
                curve = self._new_curve(mark["mint"], None, int(mark["slot"]))
            curve.virtual_token_reserves = int(mark["virtual_token_reserves"])
            curve.virtual_quote_reserves = int(mark["virtual_quote_reserves"])
            curve.real_token_reserves = int(mark["real_token_reserves"])
            curve.real_quote_reserves = int(mark["real_quote_reserves"])
            curve.reserves_slot = int(mark["slot"])
        for event in batch["events"]:
            kind = event["event"]
            slot = int(event["slot"])
            if kind == "CreateEvent":
                curve = self._new_curve(event["mint"], slot, slot)
                curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                curve.real_token_reserves = int(event["real_token_reserves"])
                curve.real_quote_reserves = 0
            elif kind == "TradeEvent":
                curve = self.curves.get(event["mint"])
                if curve is None:
                    curve = self._new_curve(event["mint"], None, slot)
                curve.virtual_token_reserves = int(event["virtual_token_reserves"])
                curve.virtual_quote_reserves = int(event["virtual_quote_reserves"])
                curve.real_token_reserves = int(event["real_token_reserves"])
                curve.real_quote_reserves = int(event["real_quote_reserves"])
                curve.reserves_slot = slot
                curve.record_trade(
                    slot,
                    bool(event["is_buy"]),
                    int(event["sol_amount"]),
                    event["user"],
                )
            else:  # CompleteEvent: the curve is done, no more orders on it.
                curve = self.curves.get(event["mint"])
                if curve is None:
                    curve = self._new_curve(event["mint"], None, slot)
                curve.complete = True

    def _new_curve(self, mint, created_slot, slot):
        curve = Curve(mint, created_slot, slot)
        self.curves[mint] = curve
        return curve

    def validate_orders(self, orders):
        """Turn on_batch's orders into wire orders, rejecting protocol violations."""
        if orders is None:
            return []
        if not isinstance(orders, list):
            raise OrderError("on_batch must return a list of orders")
        cap = int(self.hello["caps"]["max_orders_per_batch"])
        if len(orders) > cap:
            raise OrderError("too many orders for one batch: %d > %d" % (len(orders), cap))
        wire = []
        taken = set()
        for order in orders:
            if not isinstance(order, dict):
                raise OrderError("order is not a dict: %r" % (order,))
            side = order.get("side")
            if side not in ("buy", "sell"):
                raise OrderError("bad side: %r" % (side,))
            mint = order.get("mint")
            if not isinstance(mint, str) or not (32 <= len(mint) <= 44):
                raise OrderError("bad mint: %r" % (mint,))
            if side == "buy":
                amount_key = "quote_lamports"
            else:
                amount_key = "token_amount"
            amount = order.get(amount_key)
            if type(amount) is not int or amount <= 0:
                raise OrderError("bad %s: %r" % (amount_key, amount))
            bps = order.get("max_slippage_bps")
            if type(bps) is not int or not 0 <= bps <= BPS:
                raise OrderError("bad max_slippage_bps: %r" % (bps,))
            cid = order.get("client_id") or self.client_id()
            if cid in taken:
                raise OrderError("duplicate client_id in one batch: %s" % cid)
            if cid.startswith("_"):
                raise OrderError("client_id may not start with _: %s" % cid)
            taken.add(cid)
            self._used_ids.add(cid)
            wire.append({
                "side": side,
                "client_id": cid,
                "mint": mint,
                amount_key: str(amount),
                "max_slippage_bps": bps,
            })
        return wire

    def record_orders(self, orders):
        for order in orders:
            self.pending[order["client_id"]] = order


def run(on_batch):
    """Speak the protocol on stdin/stdout until done."""
    state = None
    batches = 0
    for raw in sys.stdin.buffer:
        line = raw.decode("utf-8").strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            raise ProtocolError("input line is not JSON")
        kind = msg.get("type") if isinstance(msg, dict) else None
        if kind == "hello":
            if state is not None:
                raise ProtocolError("a second hello")
            if msg.get("protocol") != PROTOCOL:
                raise ProtocolError("the harness speaks %r" % (msg.get("protocol"),))
            state = State(msg)
        elif kind == "batch":
            if state is None:
                raise ProtocolError("a batch before hello")
            state.apply_batch(msg)
            orders = state.validate_orders(on_batch(state, msg))
            reply = json.dumps(
                {"type": "reply", "seq": msg["seq"], "orders": orders},
                separators=(",", ":"),
                ensure_ascii=False,
            )
            state.record_orders(orders)
            sys.stdout.write(reply + "\n")
            sys.stdout.flush()
            batches += 1
        elif kind == "done":
            if state is None:
                raise ProtocolError("done before hello")
            return batches
        else:
            raise ProtocolError("unknown message type %r" % (kind,))
    raise ProtocolError("input ended before done")


# ---------------------------------------------------------------------------
# Strategy: fresh momentum, small size, disciplined exits.
#
# Why this shape: most new pump.fun coins are dumped within seconds of their
# CreateEvent (bundled launches), so a blind "buy every new coin" entry pays
# the 1.25% fee on both sides and bleeds. A coin is only worth a stake once
# its own tape proves broad, real demand: several distinct buyers, net SOL
# flowing in, and a price that has risen and is holding near its window high
# — strength, not a bounce. And because the tape can turn in one batch, every
# position carries a hard stop, a trailing stop once it is up, a take-profit,
# a fade exit and a maximum hold time, so no single coin can eat the run.
# ---------------------------------------------------------------------------

WINDOW_TRADES = 20        # trades in the entry lookback window
MIN_AGE_SLOTS = 60        # slots after CreateEvent before an entry is allowed
MIN_BUYS = 15              # buy trades in the window
MIN_BUYERS = 12            # distinct buying wallets in the window
MIN_NET_SOL = 3.00        # net SOL in (buys minus sells) over the window
MIN_PRICE_UP = 0.20       # price now vs window start, at least +4%
MAX_PRICE_UP = 0.40       # ... and at most +120% (do not chase a vertical)
NEAR_HIGH = 0.88          # price now at least 88% of the window high
MIN_REAL_SOL = 1.0        # real quote reserves at entry (cap then >= 0.01 SOL)
ACCEL_MIN = 1.0           # newer-half net inflow at least this multiple of the older half

FIRST_BUY_SOL = 0.05      # first buy of a position
ADD_BUY_SOL = 0.05        # each pyramid add
MAX_STAKE_SOL = 0.05      # most SOL at cost in one coin
ADD_PRICE_STEP = 0.03     # add only when price is 3% above the last buy
MAX_MAIN_POSITIONS = 4    # momentum positions open at once (1 slot kept free)
BUY_SLIPPAGE_BPS = 500
SELL_SLIPPAGE_BPS = 10_000

TAKE_PROFIT = 0.40        # sell when value reaches cost * 1.35
STOP_LOSS = 0.10          # sell when value falls to cost * 0.85
TRAIL_ARM = 0.20          # trailing stop arms once value is up 20%
TRAIL_GIVEBACK = 0.10     # ... then sell if value falls 10% from its peak
MAX_HOLD_SLOTS = 2400     # about 16 minutes of slots; then sell
FADE_WINDOW = 12          # trades in the fade lookback
FADE_NET_SOL = -0.50      # sell when net SOL over the fade window is <= this
BIG_SELL_SOL = 0.75       # one single sell of this size on the coin -> exit
COOLDOWN_SLOTS = 600      # wait after an exit before re-entering the same coin
MAX_ENTRIES_PER_COIN = 2

# Guardrail pacing: the run must end with round trips of >= 0.01 SOL on at
# least 20 distinct coins. When momentum entries lag that pace, tiny probe
# round-trips (buy, sell as soon as the buy lands) close the gap. A probe
# costs about 3% of its size in fees, so it is kept small and rare.
TARGET_COINS = 20
WINDOW_SLOTS = 54_000     # ~6 hours of slots (0.4 s each)
PROBE_BUY_SOL = 0.02
MAX_PROBES = 30


class Book:
    """Per-run bookkeeping the wire state does not carry."""

    def __init__(self):
        self.entries = {}       # mint -> number of entries taken
        self.last_exit_slot = {}  # mint -> slot of the last exit
        self.peak_value = {}    # mint -> best mark value seen (lamports)
        self.last_buy_price = {}  # mint -> price of the last buy decision
        self.probe = {}         # mint -> True while a probe buy is in flight
        self.probes_done = 0
        self.coins_traded = set()  # mints with at least one filled buy
        self.first_slot = None
        self.hold_since = {}    # mint -> slot the current position opened

    def position_value(self, state, mint):
        holding = state.positions.get(mint)
        if holding is None:
            return 0
        curve = state.curves.get(mint)
        if curve is None:
            return 0
        return int(holding.token_amount * curve.price())

    def note_buy(self, state, mint):
        self.entries[mint] = self.entries.get(mint, 0) + 1
        self.coins_traded.add(mint)
        curve = state.curves.get(mint)
        if curve is not None:
            self.last_buy_price[mint] = curve.price()


BOOK = Book()


def window_stats(curve, n):
    """Net SOL, buys, distinct buyers, start price, high, and acceleration over the last n trades."""
    tape = curve.tape[-n:]
    if not tape:
        return None
    net_lamports = 0
    buys = 0
    buyers = set()
    high = 0.0
    half = len(tape) // 2
    net_first = 0
    net_second = 0
    for i, (_slot, is_buy, sol, price, user) in enumerate(tape):
        signed = sol if is_buy else -sol
        net_lamports += signed
        if i < half:
            net_first += signed
        else:
            net_second += signed
        if is_buy:
            buys += 1
            buyers.add(user)
        if price > high:
            high = price
    if net_first > 0:
        accel = net_second / net_first
    elif net_second > 0:
        accel = 99.0
    else:
        accel = 0.0
    return {
        "net_sol": net_lamports / LAMPORTS_PER_SOL,
        "buys": buys,
        "buyers": len(buyers),
        "start_price": tape[0][3],
        "high": high,
        "accel": accel,
    }


def entry_signal(state, curve):
    """True when the coin's tape shows broad, rising, not-yet-vertical demand."""
    if curve.complete or curve.created_slot is None:
        return False
    if state.slot - curve.created_slot < MIN_AGE_SLOTS:
        return False
    if curve.real_quote_reserves < MIN_REAL_SOL * LAMPORTS_PER_SOL:
        return False
    stats = window_stats(curve, WINDOW_TRADES)
    if stats is None or stats["buys"] < MIN_BUYS:
        return False
    if stats["buyers"] < MIN_BUYERS:
        return False
    if stats["net_sol"] < MIN_NET_SOL:
        return False
    start = stats["start_price"]
    if start <= 0:
        return False
    now = curve.price()
    up = now / start - 1.0
    if up < MIN_PRICE_UP or up > MAX_PRICE_UP:
        return False
    if stats["high"] > 0 and now < NEAR_HIGH * stats["high"]:
        return False
    if stats["accel"] < ACCEL_MIN:
        return False
    return True


def decide_exits(state):
    """Sell orders for every held position whose exit rule has fired."""
    orders = []
    for mint in list(state.positions):
        holding = state.positions[mint]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in BOOK.probe:
            continue  # probes are sold whole by on_batch as soon as they land
        value = BOOK.position_value(state, mint)
        cost = holding.cost_lamports
        if cost <= 0 or value <= 0:
            continue
        peak = BOOK.peak_value.get(mint, value)
        if value > peak:
            peak = value
            BOOK.peak_value[mint] = peak
        reason = None
        if value >= cost * (1.0 + TAKE_PROFIT):
            reason = "take-profit"
        elif value <= cost * (1.0 - STOP_LOSS):
            reason = "stop-loss"
        elif value >= cost * (1.0 + TRAIL_ARM) and value <= peak * (1.0 - TRAIL_GIVEBACK):
            reason = "trailing-stop"
        elif state.slot - BOOK.hold_since.get(mint, state.slot) >= MAX_HOLD_SLOTS:
            reason = "max-hold"
        else:
            stats = window_stats(curve, FADE_WINDOW)
            if stats is not None and stats["net_sol"] <= FADE_NET_SOL:
                reason = "fade"
            else:
                big_sell = any(
                    (not is_buy) and sol >= BIG_SELL_SOL * LAMPORTS_PER_SOL
                    for _slot, is_buy, sol, _price, _user in curve.tape[-6:]
                )
                if big_sell:
                    reason = "big-sell"
        if reason is None:
            continue
        orders.append({
            "side": "sell",
            "mint": mint,
            "token_amount": holding.token_amount,
            "max_slippage_bps": SELL_SLIPPAGE_BPS,
        })
        BOOK.last_exit_slot[mint] = state.slot
        BOOK.peak_value.pop(mint, None)
        BOOK.probe.pop(mint, None)
        print("exit %s %s value=%.4f cost=%.4f" % (
            reason, mint[:8], value / LAMPORTS_PER_SOL, cost / LAMPORTS_PER_SOL,
        ), file=sys.stderr)
    return orders


def decide_entries(state, batch, orders):
    """First buys on fresh momentum coins, plus pyramid adds into strength."""
    caps = state.hello["caps"]
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports() - int(0.5 * LAMPORTS_PER_SOL)  # keep a cash reserve
    slots = caps["max_open_positions"] - state.committed_position_count()
    # Sells decided this batch free their slots once filled; count only buys
    # already sent in this batch against the remaining budget.
    sent_buys = sum(1 for o in orders if o["side"] == "buy")
    for event in batch["events"]:
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        mint = event["mint"]
        curve = state.curves.get(mint)
        if curve is None or curve.complete:
            continue
        if mint in state.positions:
            continue  # pyramid adds are handled below, once per batch
        if BOOK.entries.get(mint, 0) >= MAX_ENTRIES_PER_COIN:
            continue
        last_exit = BOOK.last_exit_slot.get(mint)
        if last_exit is not None and state.slot - last_exit < COOLDOWN_SLOTS:
            continue
        if any(p["mint"] == mint for p in state.pending.values()):
            continue
        if not entry_signal(state, curve):
            continue
        if slots - sent_buys <= 0:
            continue
        cap = state.max_buy_lamports(mint)
        amount = min(cap, int(FIRST_BUY_SOL * LAMPORTS_PER_SOL))
        if amount < int(0.01 * LAMPORTS_PER_SOL) or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        BOOK.note_buy(state, mint)
        free -= amount + tx
        sent_buys += 1
    # Pyramid: add to a held position only while its tape still shows the
    # entry signal and the price has moved up since the last buy.
    for mint, holding in list(state.positions.items()):
        if len(orders) >= caps["max_orders_per_batch"]:
            break
        curve = state.curves.get(mint)
        if curve is None or curve.complete or mint in BOOK.probe:
            continue
        if holding.cost_lamports >= int(MAX_STAKE_SOL * LAMPORTS_PER_SOL):
            continue
        if not entry_signal(state, curve):
            continue
        last_price = BOOK.last_buy_price.get(mint, 0.0)
        if last_price > 0 and curve.price() < last_price * (1.0 + ADD_PRICE_STEP):
            continue
        cap = state.max_buy_lamports(mint)
        headroom = int(MAX_STAKE_SOL * LAMPORTS_PER_SOL) - holding.cost_lamports
        amount = min(cap, int(ADD_BUY_SOL * LAMPORTS_PER_SOL), headroom)
        if amount < int(0.01 * LAMPORTS_PER_SOL) or free < amount + tx:
            continue
        orders.append({
            "side": "buy",
            "mint": mint,
            "quote_lamports": amount,
            "max_slippage_bps": BUY_SLIPPAGE_BPS,
        })
        BOOK.note_buy(state, mint)
        free -= amount + tx
    return orders


def decide_probes(state, batch, orders):
    """Tiny probe round-trips that keep the run on pace for 20 distinct coins."""
    if BOOK.probes_done >= MAX_PROBES:
        return orders
    if len(BOOK.coins_traded) >= TARGET_COINS:
        return orders
    if BOOK.first_slot is None or state.slot - BOOK.first_slot < WINDOW_SLOTS // 6:
        return orders
    elapsed = state.slot - BOOK.first_slot
    expected = TARGET_COINS * elapsed / WINDOW_SLOTS
    if len(BOOK.coins_traded) >= expected:
        return orders
    if BOOK.probe:
        return orders  # one probe open at a time
    caps = state.hello["caps"]
    if len(orders) >= caps["max_orders_per_batch"]:
        return orders
    if state.committed_position_count() >= caps["max_open_positions"]:
        return orders
    tx = state.tx_fee_lamports()
    free = state.free_cash_lamports() - int(0.5 * LAMPORTS_PER_SOL)
    amount = int(PROBE_BUY_SOL * LAMPORTS_PER_SOL)
    if free < amount + tx:
        return orders
    # Most liquid coin with a trade in the last 50 slots, not held, not done.
    best = None
    best_reserves = 0
    for mint, curve in state.curves.items():
        if curve.complete or mint in state.positions or mint in BOOK.probe:
            continue
        if not curve.tape or state.slot - curve.tape[-1][0] > 50:
            continue
        if curve.real_quote_reserves > best_reserves:
            best = mint
            best_reserves = curve.real_quote_reserves
    if best is None:
        return orders
    cap = state.max_buy_lamports(best)
    if cap < amount:
        return orders
    orders.append({
        "side": "buy",
        "mint": best,
        "quote_lamports": amount,
        "max_slippage_bps": BUY_SLIPPAGE_BPS,
    })
    BOOK.probe[best] = True
    BOOK.note_buy(state, best)
    print("probe buy %s" % best[:8], file=sys.stderr)
    return orders


def on_batch(state, batch):
    """Answer one batch: exits first, then entries, then guardrail probes."""
    if BOOK.first_slot is None:
        BOOK.first_slot = state.slot
    for mint in list(state.positions):
        if mint not in BOOK.hold_since:
            BOOK.hold_since[mint] = state.slot
    for mint in list(BOOK.hold_since):
        if mint not in state.positions:
            BOOK.hold_since.pop(mint, None)
    orders = []
    # Probes are sold whole as soon as their buy lands.
    for mint in list(BOOK.probe):
        holding = state.positions.get(mint)
        if holding is not None:
            orders.append({
                "side": "sell",
                "mint": mint,
                "token_amount": holding.token_amount,
                "max_slippage_bps": SELL_SLIPPAGE_BPS,
            })
            BOOK.probe.pop(mint, None)
            BOOK.probes_done += 1
    orders = decide_exits(state) + orders
    orders = decide_entries(state, batch, orders)
    orders = decide_probes(state, batch, orders)
    return orders


if __name__ == "__main__":
    run(on_batch)


