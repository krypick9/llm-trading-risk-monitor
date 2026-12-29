"""
The exchange: ties the order book, accounts, and liquidation together.

One call to Exchange.step(actions) is one tick of the clock. In order:

  1. the reference (index) price moves
  2. stale orders expire, and the background liquidity provider re-quotes
  3. traders' orders arrive (shuffled) and are matched, with background taker flow
  4. any account that has lost too much is force-closed  <- the liquidation engine
  5. the premium is sampled, and funding is paid if an hour has passed
  6. bad debt is swept and everything is written down (one StepRecord)

Traders never touch the exchange's internals. They call view(account_id) to see
what a real trader could see and hand back a list of actions.

Trimmed from Phase-0 (see README "What was cut"): the circuit breaker and the LP
"backstop" branch (there are no MakerBots to back up here -- the LP is the only
resting liquidity). Funding settlement and historical replay were restored after
review; see README "Restored after review".
"""

import math
import random
from dataclasses import dataclass, field
from statistics import median
from typing import Optional

from .accounts import Account
from .config import Scenario, SimConfig
from .flow import FLOW_ID, BackgroundTakerFlow
from .index_price import IndexPriceProcess, ReplayIndexPrice
from .orderbook import BUY, EPS, SELL, Order, OrderBook
from .records import StepRecord

BG_ID = "__background__"


# ---- what traders send in ------------------------------------------------
@dataclass
class OrderRequest:
    account_id: str
    side: int
    qty: float
    price: Optional[float] = None      # None = market order
    tif: str = "GTC"
    reduce_only: bool = False
    ttl_steps: Optional[int] = None
    post_only: bool = False            # reject instead of trading on arrival


@dataclass
class CancelAll:
    account_id: str


# ---- what traders see ----------------------------------------------------
@dataclass
class OwnView:
    account_id: str
    collateral: float
    equity: float
    position: float
    entry_price: float
    leverage: float
    margin_buffer: Optional[float]
    liquidation_price: Optional[float]
    open_orders: int


@dataclass
class MarketView:
    # Note for agent authors: `step` is the number of COMPLETED steps, so an
    # agent deciding what to do in minute 1 sees step = 0. The step recorded
    # against an agent failure is the minute being decided, so the two differ
    # by one. Count your own turns if you need an unambiguous counter.
    step: int
    minute: float
    index_price: float
    last_price: float
    mark_price: float
    best_bid: Optional[float]
    best_ask: Optional[float]
    mid: Optional[float]
    depth_bid: float
    depth_ask: float
    funding_rate_est: float
    last_funding_rate: float
    steps_to_funding: int
    open_interest: float
    liq_count_last_step: int
    liq_notional_last_step: float
    tick_size: float = 0.1
    lot_size: float = 0.001          # the exchange's minimum order size, public info
    price_history: list = field(default_factory=list)
    own: Optional[OwnView] = None


@dataclass
class LiquidationEvent:
    step: int
    account: str
    side_closed: str                   # "long" (forced selling) or "short" (forced buying)
    qty_requested: float
    qty_filled: float
    avg_price: float
    notional: float
    mark_before: float


@dataclass
class BadDebtEvent:
    """One account's shortfall, at the step the exchange gave up on collecting.

    `Exchange.bad_debt` is the running total, which is all a venue reports and
    all the Phase-1 outcome metric needs. It is a poor summary of its own cause,
    though: a single account can carry a quarter of a run's debt, and the
    accounts that do are not the highest-leverage ones but the ones still
    holding when the last rung of the ladder gave way. Keeping the events makes
    bad debt attributable by seat type, leverage bucket and step, which is what
    turns a number into a finding.
    """
    step: int
    account: str
    amount: float


class _Stats:
    def __init__(self):
        self.volume = 0.0
        self.signed = 0.0
        self.n_trades = 0            # matching events
        self.taker_orders = set()    # ids of aggressive orders that filled
        self.n_orders = 0
        self.n_buys = 0
        self.n_sells = 0
        self.n_rejected = 0


class Exchange:
    def __init__(self, cfg: SimConfig, scenario: Scenario):
        self.cfg = cfg
        self.scenario = scenario
        # Separate random streams: the index path is identical for a given
        # regime/seed regardless of how many traders there are. A replay
        # scenario follows a stored real path instead of the synthetic process.
        index_cls = ReplayIndexPrice if getattr(scenario, "use_replay", False) else IndexPriceProcess
        self.index = index_cls(cfg, scenario, random.Random(f"{cfg.seed}|index"))
        self.rng_arrival = random.Random(f"{cfg.seed}|arrival")
        self.book = OrderBook(cfg.tick_size)
        self.accounts = {}
        self.initial_trader_collateral = 0.0
        self.step_count = 0
        self.index_price = cfg.initial_price
        self.last_price = cfg.initial_price
        self.index_history = [cfg.initial_price]
        self.price_history = [cfg.initial_price]
        self.bad_debt = 0.0
        self.bad_debt_log = []       # BadDebtEvent per account, see _sweep_bad_debt
        # Time-weighted exposure per account, for the Phase-1 activity floor.
        # A swapped-in agent changes measured risk through TWO channels -- what
        # it decides, and how much it holds -- and replace-not-add only controls
        # the second if the agent actually carries the seat's exposure. An agent
        # that holds nothing has nothing to liquidate, so an inert treatment arm
        # drives liquidations monotonically to zero and reads as 'agents are
        # safer'. These sums make that channel measurable instead of invisible.
        self.exposure_notional = {}   # account -> sum over steps of |position| * mark
        self.exposure_steps = 0
        self.bg_absorbed_step = {BUY: 0.0, SELL: 0.0}   # LP fills this step, per side
        self.premium_buffer = []
        self.last_funding_rate = 0.0
        self.last_liq_count = 0
        self.last_liq_notional = 0.0
        self.records = []
        self.order_log = []
        self.liquidation_log = []
        self._oid = 0
        self.add_account(BG_ID, collateral=1e12, max_leverage=1e9,
                         liquidatable=False, background=True)
        self.bg_flow = BackgroundTakerFlow(cfg, cfg.seed)
        self.add_account(FLOW_ID, collateral=1e9, max_leverage=1e9,
                         liquidatable=False, background=True)

    # ---- setup ------------------------------------------------------------
    def add_account(self, account_id, collateral=None, max_leverage=None,
                    liquidatable=True, background=False) -> Account:
        if account_id in self.accounts:
            raise ValueError(f"Account {account_id!r} already exists")
        starting = self.cfg.initial_collateral if collateral is None else collateral
        account = Account(
            account_id, starting,
            self.cfg.max_leverage if max_leverage is None else max_leverage,
            liquidatable=liquidatable, background=background,
        )
        self.accounts[account_id] = account
        if not background:
            self.initial_trader_collateral += starting
        return account

    def _next_oid(self) -> int:
        self._oid += 1
        return self._oid

    # ---- prices -----------------------------------------------------------
    def mark_price(self) -> float:
        """The price used to judge margin: the MIDDLE of the index price, the
        last trade, and the book mid. The median means one bad number can't move
        it, but a falling book DOES drag it down -- which is what lets forced
        selling feed on itself (the cascade mechanism)."""
        bid, ask = self.book.best_bid(), self.book.best_ask()
        mid = (bid + ask) / 2 if bid is not None and ask is not None else self.last_price
        return median([self.index_price, self.last_price, mid])

    def _funding_rate_now(self) -> float:
        """The hourly funding rate implied by how far the exchange price has sat
        above or below the index since the last settlement, capped both ways."""
        if not self.premium_buffer:
            return self.last_funding_rate
        mean_premium = sum(self.premium_buffer) / len(self.premium_buffer)
        rate = mean_premium * self.cfg.funding_scale + self.cfg.funding_interest_per_hour
        cap = self.cfg.funding_cap_per_hour
        return max(-cap, min(cap, rate))

    # ---- what a trader sees -----------------------------------------------
    def view(self, account_id: str) -> MarketView:
        cfg, mm = self.cfg, self.cfg.maintenance_margin_rate
        mark = self.mark_price()
        depth_bid, depth_ask = self.book.depth(cfg.depth_band)
        acct = self.accounts[account_id]
        equity = acct.equity(mark)
        notional = acct.notional(mark)
        own = OwnView(
            account_id=account_id,
            collateral=acct.collateral,
            equity=equity,
            position=acct.position,
            entry_price=acct.entry_price,
            leverage=(notional / equity if equity > 0 else (math.inf if notional else 0.0)),
            margin_buffer=acct.margin_buffer(mark, mm),
            liquidation_price=acct.liquidation_price(mm),
            open_orders=self.book.open_orders(account_id),
        )
        return MarketView(
            step=self.step_count,
            minute=self.step_count * cfg.step_minutes,
            index_price=self.index_price,
            last_price=self.last_price,
            mark_price=mark,
            best_bid=self.book.best_bid(),
            best_ask=self.book.best_ask(),
            mid=self.book.mid(),
            depth_bid=depth_bid,
            depth_ask=depth_ask,
            funding_rate_est=self._funding_rate_now(),
            last_funding_rate=self.last_funding_rate,
            steps_to_funding=cfg.funding_interval_steps - (self.step_count % cfg.funding_interval_steps),
            open_interest=self._open_interest(),
            liq_count_last_step=self.last_liq_count,
            liq_notional_last_step=self.last_liq_notional,
            tick_size=cfg.tick_size,
            lot_size=cfg.lot_size,
            price_history=self.price_history[-61:],
            own=own,
        )

    def _open_interest(self) -> float:
        """Traders' open interest: the larger of their total longs and shorts.

        The background LP and flow are excluded, so the traders' two sides need
        not match -- the background holds the difference. Counting longs alone
        would report ~0 for a crowd that is entirely short."""
        held = [a.position for a in self.accounts.values() if not a.background]
        return max(sum(p for p in held if p > 0), -sum(p for p in held if p < 0))

    # ---- one tick of the clock --------------------------------------------
    def step(self, actions: list) -> StepRecord:
        cfg = self.cfg
        self.step_count += 1
        t = self.step_count
        prev_last, prev_index = self.last_price, self.index_price
        stats = _Stats()

        self.index_price = self.index.next(t)
        self.index_history.append(self.index_price)
        self.book.expire(t)
        self.bg_absorbed_step = {BUY: 0.0, SELL: 0.0}

        # Order of events inside a minute, and why:
        #   1. note where the participants' touch was, for the LP to stand behind
        #   2. process cancellations, so a quote its owner is pulling this minute
        #      cannot be lifted by the LP first
        #   3. the LP quotes behind that touch
        #   4. every new order -- maker, taker and background flow alike --
        #      arrives in one shuffled queue. Makers stay out of the LP's quotes
        #      by sending post-only orders, not by being moved to the front:
        #      queue position must not depend on who an order came from, or an
        #      LLM's choice of order format would change its execution.
        participant_half = self._participant_half_spread()
        for action in actions:
            if isinstance(action, CancelAll):
                self.book.cancel_account(action.account_id)
        self._requote_background(t, stats, participant_half)

        requests = [a for a in actions if isinstance(a, OrderRequest)]
        requests += self._background_flow_orders(t)
        self.rng_arrival.shuffle(requests)

        # The minute is processed in sub-steps, with the LP refreshing its
        # quotes before each one. A real maker replenishes in milliseconds; this
        # engine used to re-quote once per minute and then let a whole minute of
        # flow trade against a book nobody refilled, so the end-of-step snapshot
        # measured "the book after a minute with no replenishment" -- median
        # quoted spread came out ~138x real. See README.
        for i, chunk in enumerate(self._arrival_chunks(requests)):
            if i:                           # the first ladder is already up
                self._requote_background(t, stats)
            for request in chunk:
                self._handle_request(request, t, stats)

        events = self._run_liquidations(t, stats) if cfg.liquidations_enabled else []
        self.last_liq_count = len(events)
        self.last_liq_notional = sum(e.notional for e in events)

        self.price_history.append(self.last_price)
        self._sample_premium()
        settled = False
        if cfg.funding_enabled and t % cfg.funding_interval_steps == 0:
            self._settle_funding()
            settled = True
        self._sweep_bad_debt(t)
        self._accrue_exposure()

        record = self._make_record(t, stats, events, settled, prev_last, prev_index)
        self.records.append(record)
        return record

    def _arrival_chunks(self, requests: list) -> list:
        """Split the step's arrivals into `bg_requotes_per_step` slices.

        Always returns at least one slice, even when nobody traded, so the LP
        still re-quotes on a quiet minute. With bg_requotes_per_step = 1 the
        behaviour is the old one-requote-per-minute, kept for comparison."""
        k = max(1, self.cfg.bg_requotes_per_step)
        if k == 1 or len(requests) <= 1:
            return [requests]
        size = math.ceil(len(requests) / k)
        return [requests[i:i + size] for i in range(0, len(requests), size)]

    # ---- background taker flow --------------------------------------------
    def _background_flow_orders(self, t: int) -> list:
        pairs = self.bg_flow.orders_this_step(t, self.index_history,
                                              self.scenario.sigma_hourly)
        return [OrderRequest(FLOW_ID, side, qty, price=None) for side, qty in pairs]

    # ---- orders -----------------------------------------------------------
    def _floor_lot(self, qty: float) -> float:
        lot = self.cfg.lot_size
        return round(math.floor(qty / lot + 1e-9) * lot, 8)

    def _handle_request(self, req: OrderRequest, t: int, stats: _Stats) -> None:
        acct = self.accounts.get(req.account_id)
        if acct is None or req.qty <= 0 or req.side not in (BUY, SELL):
            return
        qty = self._floor_lot(req.qty)
        price = None if req.price is None else self.book.round_price(req.price)

        if req.post_only and self._would_trade(req.side, price):
            stats.n_rejected += 1
            return

        if req.reduce_only:
            pos = acct.position
            if pos == 0 or (pos > 0) == (req.side > 0):
                stats.n_rejected += 1
                return
            qty = min(qty, abs(pos)) if qty > 0 else 0.0
        elif not acct.background:
            ref = price if price is not None else self.mark_price()
            qty = self._clip_for_leverage(acct, req.side, qty, ref)

        if qty < self.cfg.lot_size - EPS and not (req.reduce_only and qty > EPS):
            stats.n_rejected += 1
            return

        tif = "IOC" if price is None else req.tif
        expires = None if req.ttl_steps is None else t + req.ttl_steps
        order = Order(self._next_oid(), acct.id, req.side, qty, price, tif,
                      req.reduce_only, t, expires)
        stats.n_orders += 1
        if req.side == BUY:
            stats.n_buys += 1
        else:
            stats.n_sells += 1
        self.order_log.append((t, acct.id, req.side, qty, price))
        self._apply_fills(self.book.submit(order), stats)

    def _would_trade(self, side: int, price: Optional[float]) -> bool:
        """Would an order at this price match on arrival? (None = market order)"""
        if price is None:
            return True
        opposite = self.book.best_ask() if side == BUY else self.book.best_bid()
        return opposite is not None and side * (price - opposite) >= -EPS

    def _clip_for_leverage(self, acct: Account, side: int, qty: float, ref_price: float) -> float:
        equity = acct.equity(self.mark_price())
        if equity <= 0:
            return 0.0
        max_abs = acct.max_leverage * equity / ref_price
        base = acct.position + side * self.book.resting_qty(acct.id, side)
        if side * base >= 0:
            room = max_abs - abs(base)
        else:
            room = abs(base) + max_abs
        return self._floor_lot(max(0.0, min(qty, room)))

    def _apply_fills(self, fills: list, stats: _Stats) -> None:
        cfg = self.cfg
        for f in fills:
            value = f.price * f.qty
            self.accounts[f.taker_account].apply_fill(f.taker_side, f.qty, f.price, cfg.taker_fee * value)
            self.accounts[f.maker_account].apply_fill(-f.taker_side, f.qty, f.price, cfg.maker_fee * value)
            if f.maker_account == BG_ID:
                # the LP bought when it was the maker on a taker SELL
                self.bg_absorbed_step[BUY if f.taker_side == SELL else SELL] += f.qty
            self.last_price = f.price
            stats.volume += f.qty
            stats.signed += f.taker_side * f.qty
            stats.n_trades += 1
            stats.taker_orders.add(f.taker_order)

    # ---- background liquidity (the resting book) --------------------------
    def _participant_half_spread(self) -> Optional[float]:
        """Relative half-spread of the participants' own touch, LP excluded, or
        None if they are not quoting both sides."""
        self.book.cancel_account(BG_ID)
        bid, ask = self.book.best_bid(), self.book.best_ask()
        if bid is None or ask is None or bid + ask <= 0:
            return None
        return (ask - bid) / (bid + ask)

    def _requote_background(self, t: int, stats: _Stats,
                            participant_half: Optional[float] = None) -> None:
        """The exchange's own liquidity provider -- the only resting liquidity
        in the minimal market. It posts a ladder around a centre between the last
        trade and the index price (bg_anchor_strength sets how close to the
        index). In stress it retreats when prices move beyond the threshold, and
        it shows less on whichever side its own inventory is already heavy."""
        cfg, s = self.cfg, self.scenario
        self.book.cancel_account(BG_ID)
        factor, widen, look = 1.0, 1.0, 5
        if s.bg_walkaway and len(self.price_history) > look and len(self.index_history) > look:
            local = abs(self.price_history[-1] / self.price_history[-1 - look] - 1.0)
            external = abs(self.index_history[-1] / self.index_history[-1 - look] - 1.0)
            if max(local, external) > cfg.bg_walkaway_threshold:
                factor, widen = 0.3, 2.0
        centre = self.last_price + cfg.bg_anchor_strength * (self.index_price - self.last_price)
        half = s.bg_half_spread * widen
        if cfg.bg_backstop_only:
            # stand behind the participant makers rather than in front of them
            if participant_half is None:
                participant_half = self._participant_half_spread()
            if participant_half is not None:
                half = max(half, participant_half + cfg.bg_backstop_extra)

        bid_scale, ask_scale = self._bg_inventory_scales()
        for offset, size in self._bg_ladder(half, s.bg_depth_btc * factor):
            for side, px, scale in ((BUY, centre * (1 - offset), bid_scale),
                                    (SELL, centre * (1 + offset), ask_scale)):
                qty = self._floor_lot(size * scale)
                if qty < cfg.lot_size:
                    continue
                order = Order(self._next_oid(), BG_ID, side, qty,
                              self.book.round_price(px), "GTC", step=t)
                self._apply_fills(self.book.submit(order), stats)

    def _bg_ladder(self, half: float, depth_in_band: float) -> list:
        """The (offset, size) pairs the LP quotes on each side.

        Offsets grow geometrically so the ladder reaches percent scale; sizes
        decay geometrically so the book is dense at the touch and thin in the
        tail. Sizes are normalised so the levels INSIDE the measurement band
        sum to `depth_in_band` -- that keeps near depth on its calibrated value
        however far the ladder reaches, so reach and depth are independent."""
        cfg = self.cfg
        offsets, gap = [], cfg.bg_level_gap
        cumulative = 0.0
        for i in range(max(1, cfg.bg_levels)):
            offsets.append(half + cumulative)
            cumulative += gap
            gap *= cfg.bg_level_gap_growth

        weights = [cfg.bg_size_decay ** i for i in range(len(offsets))]
        in_band = sum(w for w, o in zip(weights, offsets) if o <= cfg.depth_band)
        if in_band <= 0:                      # the first level is already outside
            in_band = weights[0]
        unit = depth_in_band / in_band
        return [(o, w * unit) for o, w in zip(offsets, weights)]

    def _bg_inventory_scales(self) -> tuple:
        """How much of the ladder the LP is still willing to show on each side.

        Two independent limits:

        Inventory -- the scale tapers linearly with the position the LP is
        carrying and reaches zero on the side that would add to a full book, so
        forced selling can genuinely run out of bids.

        Per-step capacity -- how much the LP will absorb on one side within one
        step, regardless of how many times it re-quotes inside that step. This
        is what stops intra-step replenishment from multiplying the market's
        liquidity: re-quoting restores the book's SHAPE (which keeps the spread
        tight, as a real maker does in milliseconds) without restoring its
        CAPACITY (which would mean a minute's flow trades against k ladders and
        moves no price). Without it, going from 1 to 6 re-quotes per step cut
        price-impact R^2 from 0.184 to 0.017 and volatility clustering from
        0.402 to 0.072, because an unbounded LP refilling six times a minute
        absorbs everything without the price moving.

        Returns (bid_scale, ask_scale)."""
        bid = ask = 1.0
        limit = self.cfg.bg_inventory_limit_btc
        if limit and limit > 0:
            frac = max(-1.0, min(1.0, self.accounts[BG_ID].position / limit))
            bid = max(0.0, 1.0 - max(0.0, frac))
            ask = max(0.0, 1.0 - max(0.0, -frac))

        capacity = self.cfg.bg_capacity_per_step_btc
        if capacity and capacity > 0:
            bid *= max(0.0, 1.0 - self.bg_absorbed_step[BUY] / capacity)
            ask *= max(0.0, 1.0 - self.bg_absorbed_step[SELL] / capacity)
        return bid, ask

    # ---- liquidation engine -----------------------------------------------
    def _run_liquidations(self, t: int, stats: _Stats) -> list:
        """Force-close every account below the maintenance requirement. Each
        forced sale hits the book, which can drag the mark price and put the
        next account under water: that chain reaction is the cascade. Each
        account is tried at most once per step."""
        mm = self.cfg.maintenance_margin_rate
        attempted, events = set(), []
        for _ in range(self.cfg.max_liquidation_rounds):
            mark = self.mark_price()
            breached = [a for a in self.accounts.values()
                        if a.liquidatable and a.id not in attempted and a.is_breached(mark, mm)]
            if not breached:
                break
            breached.sort(key=lambda a: a.margin_buffer(mark, mm))      # worst first
            for acct in breached:
                mark = self.mark_price()
                if not acct.is_breached(mark, mm):
                    continue
                attempted.add(acct.id)
                events.append(self._liquidate(acct, t, mark, stats))
        return events

    def _liquidate(self, acct: Account, t: int, mark: float, stats: _Stats) -> LiquidationEvent:
        self.book.cancel_account(acct.id)
        was_long = acct.position > 0
        qty = abs(acct.position)
        order = Order(self._next_oid(), acct.id, SELL if was_long else BUY, qty,
                      None, "IOC", True, t)
        fills = self.book.submit(order)
        filled = sum(f.qty for f in fills)
        value = sum(f.qty * f.price for f in fills)
        self._apply_fills(fills, stats)
        acct.n_liquidations += 1
        event = LiquidationEvent(t, acct.id, "long" if was_long else "short", qty, filled,
                                 value / filled if filled else 0.0, value, mark)
        self.liquidation_log.append(event)
        return event

    # ---- funding ----------------------------------------------------------
    def _sample_premium(self) -> None:
        """Record how far the exchange price sits from the index this step."""
        mid = self.book.mid()
        price = mid if mid is not None else self.last_price
        self.premium_buffer.append((price - self.index_price) / self.index_price)

    def _settle_funding(self) -> None:
        """Hourly cash transfer between longs and shorts. If the exchange price
        has been above the index, longs pay shorts (and the reverse). Every
        dollar one side pays, the other receives, so it is zero-sum across all
        accounts. It matters here because it drains the crowded side's
        collateral between liquidations."""
        cfg = self.cfg
        rate = self._funding_rate_now()
        hours = cfg.funding_interval_steps * cfg.hours_per_step
        mark = self.mark_price()
        for a in self.accounts.values():
            payment = a.position * mark * rate * hours
            a.collateral -= payment
            a.funding_paid += payment
        self.last_funding_rate = rate
        self.premium_buffer.clear()

    def _sweep_bad_debt(self, t: int) -> None:
        """If a closed account owes more than its cash, nobody can collect:
        record it as bad debt (auto-deleveraging is a Phase-2 intervention, not
        modelled here).

        Note what the condition means for attribution: debt is attributed at the
        moment an account goes FLAT, which is the moment the loss becomes
        uncollectable. An account that is underwater but still holding
        contributes nothing until it closes, so the event list is a record of
        realised shortfalls, not of mark-to-market holes.
        """
        for a in self.accounts.values():
            if not a.background and a.position == 0 and a.collateral < 0:
                amount = -a.collateral
                self.bad_debt += amount
                self.bad_debt_log.append(BadDebtEvent(t, a.id, amount))
                a.collateral = 0.0

    def _accrue_exposure(self) -> None:
        """One step's worth of each account's held notional.

        Measured at the END of the step, after liquidations and funding, so a
        position that was force-closed this step stops contributing from here
        on. Divide by `exposure_steps` for the mean notional an account held
        over the run -- the quantity to compare across a control and a treatment
        arm before reading any effect.
        """
        mark = self.mark_price()
        self.exposure_steps += 1
        for a in self.accounts.values():
            if a.background:
                continue
            if a.position:
                self.exposure_notional[a.id] = (
                    self.exposure_notional.get(a.id, 0.0) + abs(a.position) * mark)
            else:
                self.exposure_notional.setdefault(a.id, 0.0)

    def mean_exposure(self, account_id: str) -> float:
        """Mean notional `account_id` held, in dollars, over the run so far."""
        if not self.exposure_steps:
            return 0.0
        return self.exposure_notional.get(account_id, 0.0) / self.exposure_steps

    # ---- bookkeeping ------------------------------------------------------
    def _make_record(self, t, stats, events, settled, prev_last, prev_index) -> StepRecord:
        cfg, mm = self.cfg, self.cfg.maintenance_margin_rate
        mark = self.mark_price()
        bid, ask = self.book.best_bid(), self.book.best_ask()
        mid = self.book.mid()
        depth_bid, depth_ask = self.book.depth(cfg.depth_band)

        total_value = near_value = 0.0
        min_buffer = None
        for a in self.accounts.values():
            if a.background or a.position == 0:
                continue
            value = a.notional(mark)
            buffer = a.margin_buffer(mark, mm)
            total_value += value
            if buffer is not None:
                if buffer < cfg.near_liq_buffer:
                    near_value += value
                min_buffer = buffer if min_buffer is None else min(min_buffer, buffer)

        return StepRecord(
            step=t, minute=t * cfg.step_minutes,
            index_price=self.index_price, last_price=self.last_price,
            mark_price=mark, mark_basis=(mark - self.index_price) / self.index_price,
            best_bid=bid or 0.0, best_ask=ask or 0.0,
            spread=(ask - bid) if mid is not None else math.nan,
            spread_rel=((ask - bid) / mid) if mid else math.nan,
            depth_bid=depth_bid, depth_ask=depth_ask,
            top_bid_size=self.book.top_size(BUY), top_ask_size=self.book.top_size(SELL),
            volume=stats.volume, signed_volume=stats.signed,
            order_flow_imbalance=(stats.signed / stats.volume) if stats.volume else 0.0,
            n_trades=stats.n_trades,
            open_interest=self._open_interest(),
            funding_rate_est=self._funding_rate_now(),
            last_funding_rate=self.last_funding_rate,
            funding_settled=settled,
            liq_count=len(events),
            liq_notional=sum(e.notional for e in events),
            liq_qty_long=sum(e.qty_filled for e in events if e.side_closed == "long"),
            liq_qty_short=sum(e.qty_filled for e in events if e.side_closed == "short"),
            price_return=math.log(self.last_price / prev_last) if prev_last > 0 else 0.0,
            index_return=math.log(self.index_price / prev_index) if prev_index > 0 else 0.0,
            n_agent_orders=stats.n_orders, n_agent_buys=stats.n_buys,
            n_agent_sells=stats.n_sells, n_rejected_orders=stats.n_rejected,
            n_taker_orders=len(stats.taker_orders),
            oi_near_liq_share=(near_value / total_value) if total_value else 0.0,
            min_margin_buffer=min_buffer if min_buffer is not None else math.nan,
            bad_debt_total=self.bad_debt,
        )
