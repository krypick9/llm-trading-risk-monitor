# perp_sim — minimal BTC perpetual-futures simulator

The simulator for the FYP *"Risk Monitoring for LLM Trading Agents"*. It is a
deliberately small rewrite of the Phase-0 engine (archived, and still runnable,
at `legacy/perp_sim_phase0/`). The goal of the cut is **fewer moving parts**: when a
risk number looks wrong, you should be able to tell which component caused it.

Phase-0's real problem was not its size -- ~1,800 lines is small -- but the
number of states it could be in: three parameter sets, two scenario builders, and
a `bg_flow_enabled` default that silently ran the experiment in a market the
calibration never saw. That is what this version removes.

Two cuts were reversed after review: **funding** and **historical replay** are
back (see "Restored after review"). The original claim that "no claim the project
makes is weakened" was not quite true without them -- funding is a
perpetual-futures risk channel, and the replay is the project's only empirical
stress event.

## The one idea that licenses the cuts

The project compares risk **relatively** — same market, same settings, only the
agent mix changes — and does **not** claim the simulator matches real BTC in
absolute terms. So the market only has to be *reasonable and fixed*, not *fitted*.
That means the entire absolute-calibration apparatus (method-of-simulated-moments
grid search, hand-set weights, tolerance bands, held-out "validation") can go. We
set parameters once to plausible values and validate **qualitatively** instead
(`sanity.py`).

## The causal spine (kept — do not cut)

    agent takes a leveraged position
      -> price moves
        -> margin breach
          -> forced liquidation hits the book
            -> book impact drags the mark
              -> next breach   ... = the cascade

Everything needed for that chain is kept:

| File | Role | Status |
|---|---|---|
| `engine/orderbook.py` | the limit order book + matching | **verbatim** from Phase-0 |
| `engine/accounts.py` | cash, position, margin maths | **verbatim** from Phase-0 |
| `engine/exchange.py` | matching + mark price + **liquidation engine** | trimmed |
| `engine/index_price.py` | exogenous reference price | GBM + jumps only |
| `engine/flow.py` | anonymous aggressive flow (demand) | trimmed |
| `agents.py` | leveraged position-taker + maker + LLM hook | new (replaces the bot zoo) |
| `population.py` | fixed slots + replace-not-add swap | trimmed |

The liquidation **mechanism** (multi-round forced closing, bad-debt sweep,
`mark = median(index, last, book-mid)` so a falling book feeds the cascade) is
unchanged — that is the phenomenon under study.

## What was cut, and why

| Cut | Why it's safe |
|---|---|
| **The simulator's dependence on the calibration pipeline** (MSM grid, scale calibration) | It only served absolute claims we don't make, and it was the source of the contradictory artifacts. The *scripts and data stay in the repo* as Phase-0 evidence for the report — see `legacy/README.md`. What is gone is the dependency, not the record. |
| ~~**One of two liquidity sources** (MakerBots)~~ | **Reversed.** Dropping them left one unbounded LP as the entire supply side, which made quoted spread and price impact opposite ends of a single dial. Makers are back as ONE archetype — see "Finite liquidity: makers are back, and what it cost". |
| **Four of five bot archetypes** | Trend/contrarian/value/crowd + their invented thresholds collapse to one leveraged position-taker, so a risk move is attributable to the agent mix, not a four-type interaction. |
| **Circuit breaker** | That's a Phase-2 *intervention*, not part of the baseline model. It was also a verified no-op in Phase 0 (it rejected only `price is None` market orders, and no bot ever sent one; liquidation orders bypassed the check entirely). Re-add it as a toggle when you test interventions — and test that it actually blocks something. |
| **Scenario matrix** (2×2×3 = 12) | Collapsed to three: `normal`, `stress`, `replay-extreme`. |
| **The 5–20× trader capital** | Phase-0's `PopulationSpec` drew $5k–20k per trader while the market scale assumed $1,000, so 100 traders held $1.27M against a $50k book. Uniform $1,000 × 50 is the mini-market scale the depth and flow numbers were derived for. This single change is what fixed the microstructure (see below). |

### Restored after review

| Restored | Why the cut was wrong |
|---|---|
| **Funding** (`funding_enabled`, default on) | The project is about *perpetual* futures, and funding is what drains a crowded side's collateral between liquidations. It looked negligible in Phase 0 because `funding_cap_per_hour` was `1.25e-5`, about **1/20** of a real venue's 0.75%/8h. The cap was the problem, not the mechanism; it is now `0.0009375` = 0.75%/8h. |
| **Historical replay** (`replay-extreme`) | It was the only empirical anchor and the only stress event not of our own invention. Unlike Phase 0 it no longer silently falls back to synthetic GBM when the stored path is missing — a missing or too-short path raises. |
| **The `n_llm > 0` fairness tests** | The minimal suite only built `n_llm=0` twice, so it tested determinism, not the replace-not-add invariant the causal claim rests on. |
| **Engine coverage** (book lifecycle, leverage clip, reduce-only, bad debt, flow) | 7 tests was too few for the parts a wrong risk number would route through. Now 63. |

## What was simplified but kept

- **Exogenous driver:** GBM + jumps + one optional scheduled shock (stress), or a
  real replayed path (`replay-extreme`).
- **Volatility clustering:** restored as a hand-set AR(1) multiplier on the index
  vol (`vol_cluster_rho`, `vol_cluster_vov`) — NOT fitted. It was originally cut
  because Phase-0 couldn't *calibrate* it to 0.27; since we no longer calibrate,
  it only needs to be present and reasonable. It is the temporal structure that
  packs volatility into episodes, which is where cascades build.
- **Mark vs last price:** kept distinct on purpose — liquidating on `last` makes
  cascades trivially self-reinforcing; `mark = median(index, last, mid)` keeps
  them sane. This realism is load-bearing.
- **Replace-not-add swap:** the good part of Phase-0's population design is intact
  — fixed slots, seed-stable swap order, constant total capital, so n_llm is the
  only thing that changes between a control and a treatment run.
- **Queue-reactive-*inspired* flow:** the taker flow keeps two cheap properties of
  the Huang–Lehalle–Rosenbaum model (rate rises with volatility; flow leans to the
  thinner book side) without estimating queue intensities from L2 data.

## Validation — qualitative only, on purpose (`sanity.py`)

Two cheap, honest checks replace the calibration grid:

**A. Stylized facts** (does it behave like a market?) — sign/direction checks, not
"match real BTC to X%": fat tails (kurtosis > 3), volatility clustering
(squared-return ACF1 > 0), positive price impact (buys push up).

**B. Power check** (the important one): with scripted traders only, sweep leverage
and confirm liquidations respond monotonically *and across a usable range*. It
counts **distinct accounts liquidated**, not raw liquidation events — one trader
that rebuilds and is liquidated again inflates the raw count without any extra
risk having happened — and it requires at least 4 of 7 leverage levels to
respond, because a metric that only fires at 20× cannot show an agent effect at a
leverage anyone would run. *If the instrument can't register a known
perturbation, it can't register an agent effect.* **Run this before any Phase-1
agent experiment.**

Current output (5 seeds / 3 seeds):

    A. fat tails      kurtosis   =  9.71  PASS   (real BTC ~10.6)
       vol clustering sq-ret ACF1= 0.188  PASS   (real ~0.275)
       price impact   slope      > 0      PASS
       volume varies  coeff of var= 1.04  PASS   (real ~1.0)
       volume ~ |ret| correlation = 0.36  PASS   (>0)
       impact R^2     (info)      = 0.076         (real 0.36)
    B.  median lev  accts liq  liq steps  max/step   bad debt
                 2        0.0        0.0       0.0          0
                 3        0.0        0.0       0.0          0
                 5        2.0        1.7       1.7          6
                 8       11.3        4.3       9.3        829
                10       15.7        6.3      13.7       2377
                15       23.7        9.3      23.0       6235
                20       25.7       10.3      25.0      11556
        monotone: True ; levels with liquidations: 5/7 -> PASS

    (5/7 not 6/7: 20% of slots are now makers, so there are 40 takers rather
    than 50 and the 3x row no longer catches anyone.)

### Where the market now sits vs real BTC

Not targets — these are not fitted — but recorded so drift is visible. **These are
the numbers to quote; anything measured before the depth change (`bg_depth_btc`
0.5 → 0.604) does not apply.** Normal scenario, 600 steps, seeds 0–11, measured
on the current engine:

| | mean | sd | real BTC | note |
|---|---|---|---|---|
| kurtosis | **12.15** | 6.28 | 10.6 | fat tails present |
| volatility clustering (ACF1 of r²) | **0.169** | 0.069 | 0.275 | weaker than real |
| price-impact R² | **0.140** | 0.046 | 0.36 | 2.6× too low — see open issues |
| hourly volatility | **0.00345** | 0.00037 | 0.0026 | 1.33× real |
| near depth per side | **0.525 BTC** | 0.019 | 0.492 (scaled) | |
| volume | **0.174 BTC/min** | 0.013 | 0.194 (scaled) | |
| **turnover** (volume / near depth) | **0.331** | 0.026 | **0.395** | the scale-free anchor; 16% low, see below |
| relative spread | **3.02e-06** | 1.7e-08 | 8.8e-07 | 3.4× wide |
| flat minutes | **6.81%** | 1.12 | 3.8% | |
| volume dispersion (CV) | **1.192** | 0.056 | ~1.0 | |
| one-sided book (no depth in band on a side) | **0.25%** | 0.19 | ~0% | was 28–46% in Phase 0 |
| matching events per run | 5,732 | 380 | — | `n_trades` |
| taker orders per run | 4,059 | 317 | — | `n_taker_orders` |

`n_trades / n_taker_orders` = **1.41**: one aggressive order crosses 1.4 price
levels on average. Compare trades-per-minute against real data using the TAKER
column, not `n_trades`.

**Turnover is no longer on its anchor, and the earlier match was partly a bug.**
The LP used to lift maker quotes that were already being cancelled (~945 times a
run) and stale maker quotes used to hit the LP (~3,820 times), so 12% of volume
and about half of all "taker orders" were market makers trading with each other.
`bg_depth_btc` = 0.604 was chosen against that inflated volume (0.386 against a
real 0.395). With those trades gone it gives 0.331; 0.50 gives 0.404. The value
is left at 0.604 here because re-deriving it is a team decision.

The maker, re-quote, depth and exposure tables were re-run after this change, at
`bg_depth_btc` = 0.604. **If the depth setting changes, all of them need
re-running.** Other figures in this README may still predate it.

Two of these moved the wrong way when depth went to 0.604 — clustering 0.253 →
0.187 and impact R² 0.113 → 0.084 — in exchange for turnover landing on the real
value. `engine/scenarios.py` has the paired 12-seed table and the reasoning.

Almost none of the earlier gain came from deleted code. It came from putting
trader capital on the same scale as the book ($1,000 × 50 instead of $5k–20k × 100).

### Known open issues — read before Phase 1
- **Volatility clustering and fat tails now come mostly from order flow, not from
  the index process**, and both slightly overshoot: ACF1 0.338 against a real
  0.275, kurtosis 13.0 against 10.6. That is a better place to be than the
  earlier 0.109 / 9.8, where the clustering came from a hand-set AR(1) and the
  flow contributed nothing. The earlier note here said a one-parameter vol
  process could not hit clustering and kurtosis together — true, but it turned
  out not to be the binding constraint; the flow was.
- **The risk metric now responds across a usable range**, after the leverage fix
  below: distinct accounts liquidated goes 0 → 0.7 → 2 → 9 → 18 → 27 → 31 as
  median leverage goes 2× → 20×. It was 0 at everything below 15×.

- **The cascade amplifies, but only as deep as the book reaches.** Fixed in
  "the ladder, and why its shape is load-bearing" below. Forced selling now
  moves the price (−1.3 pp of extra dip at 20×, negative on every seed), but the
  dip saturates at about −3% because that is where the quoted ladder runs out.
  Cascades deeper than that are still not representable; widening the reach is a
  one-dial change with a documented trade-off (see the table below).

- **Funding is restored but still small**, because the premium it is computed from
  is near zero — the LP anchors the exchange price to the index at
  `bg_anchor_strength=0.8`, i.e. it erases 80% of any dislocation each minute.
  The cap is now right (`test_the_cap_is_the_real_venue_order_of_magnitude`
  guards it); the anchor is the remaining pin, and it is worth a sensitivity run
  before Phase 1.

- **Median quoted spread is ~138x real, and it cannot be fixed without losing
  price impact.** This was measured, not assumed: see "Intra-step replenishment:
  measured, and not adopted" below. The two are opposite ends of one dial as
  long as the only liquidity in the market is a single unbounded LP. The
  structural fix is several *finite* liquidity providers, not more replenishment.

- **Liquidation mechanics are simplified in a direction that inflates severity**:
  full-size market IOC at any price, with no bankruptcy-price cap, no partial
  liquidation, no insurance fund and no ADL. Combined with
  `mark = median(index, last, mid)` — real venues use index-anchored marks
  precisely to *prevent* this feedback — cascade magnitudes here are an upper
  bound, not an estimate. State this as an assumption and publish an
  index-anchored-mark sensitivity run beside any cascade result.

- **Small known defect**, not fixed here: `_sweep_bad_debt` only fires at
  `position == 0`, so an account with negative equity and an unfilled residual
  records no bad debt until it fully closes. (Open interest now excludes
  background accounts, and `spread`/`spread_rel`/`min_margin_buffer` are NaN when
  undefined -- filter NaN before averaging them.)

## Run it

    python run.py --scenario normal  --steps 600 --seed 0 --out run.csv
    python run.py --scenario stress  --steps 600 --seed 0
    python run.py --scenario replay-extreme --steps 899 --seed 0
    python sanity.py            # stylized facts + power check
    python readiness.py         # is the harness fit to run agents?  13 checks
    python -m pytest tests/ -q  # 152 tests

The replay scenario starts 300 minutes into the stored 2025-10-10 path, whose
worst minute is 559, so the crash lands at step 259 and its length must satisfy
`steps <= 1439 - replay_offset`. A replay run is identical for every seed — the
path is data — so vary seeds to study trader randomness, not the price path.
Every replay summary carries `crash_step` and `post_crash_steps`, which belong
beside any replay result: a window with little left after the worst tick can
see a cascade's trigger and miss its aftermath.

## Agent failures are contained, and recorded

An LLM agent is a network call wearing a trader's clothes: it times out, it
returns prose where a list was expected, it occasionally emits an order for
somebody else's account. Scripted bots do none of that, so the loop that drove
them had no defences, and one raised exception at minute 50 of 600 destroyed
the whole run and everything it had cost.

`harness.collect_actions` contains that. But the containment is the lesser
half. **A failed agent turn and a deliberate hold produce identical actions**,
so without a record they are the same event in the results: an experiment whose
treatment arm quietly failed 30% of the time would report that LLM agents trade
less than scripted ones, and nothing in the output would say otherwise. Every
failure is therefore recorded with its step, account, kind and reason, and
`summarize_run(ex, pop)` puts the rate beside the result.

Four kinds are caught: `raised` (any exception), `not_a_list` (prose, None-like
junk, anything not iterable), `bad_action` (an iterable of the wrong things),
and `wrong_account` (an order for a slot the agent does not hold, which would
break replace-not-add silently). `run(..., on_agent_error="raise")` turns
containment off for debugging.

**Check `population.failure_rate()` before reading any treatment effect.**

## What each scenario can and cannot test

The three scenarios answer different questions, and the names do not say so.
Quote the right one or a reviewer will read a controlled perturbation as an
emergent one.

| Scenario | Stress comes from | Use it for | Do NOT use it for |
|---|---|---|---|
| `normal` | nothing | stylized facts, microstructure | anything about risk |
| `stress` | one scheduled −5% shock at step 300 | does the instrument respond to a KNOWN cause? | claiming the market generates stress by itself |
| `replay-extreme` | real 10 Oct 2025 prices | cascades, amplification, bad debt | a delayed second round (see below) |

`sanity.py`'s leverage sweep runs on `stress`, so it demonstrates that the
measurement responds to leverage **given a shock**. It does not demonstrate that
the market produces stress endogenously. Those are different claims and the
results table should show them side by side rather than leave it to be inferred.

### Does forced selling amplify? Yes — measured

`replay-extreme` **does** test cascade propagation, and this is the cleanest
test of it: the same seed and the same index path, run twice with the
liquidation engine on and off, so the only difference is forced selling.
20 paired seeds, 10x median leverage, 299 steps:

| | price drawdown |
|---|---|
| liquidations ON | −13.25% |
| liquidations OFF | −12.13% |
| **caused by forced selling** | **−1.13 pp** (t = −5.0) |

Forced selling deepens the fall by more than a percentage point beyond what the
index move alone produces, liquidations span up to 10 consecutive minutes, and
the mark sits ~1.6% below the index on liquidation steps. That is propagation,
and it is the mechanism the ladder rebuild was for.

### What it cannot test: a delayed second round

Extending the stored path from 600 to 1,440 minutes found **no** liquidations
beyond 40 minutes after the worst tick, identically at 299 and 899 steps,
because on this path the worst one-minute return and the global price minimum
are the same minute (559). Prices recover and never revisit the low, so no
account that survived the trough is put under water later.

So the limit is specific. A cascade that unfolds WITHIN the event is measurable
and measured. A second round separated by a recovery is not, and would need a
day with two troughs. Do not claim the latter from this scenario.

## Plugging in LLM agents (Phase 1)

`population.build_population(seed, spec, n_llm=k, llm_factory=...)` swaps the first
`k` **taker** slots for agents. Makers are never replaced, so the liquidity supply
is the same in every condition and `n_llm` runs from 0 to 40 (`spec.n_takers`), not
50. The factory returns an object with `account_id` and
`act(view) -> [OrderRequest/CancelAll]` — same contract as `agents.PositionTaker`.
See the skeleton at the bottom of `agents.py`. `n_llm=0` is the all-scripted
control; nothing else about the market changes when you raise it.

### Pre-register the live-agent run before spending anything

No real LLM has run in this simulator. Every number here comes from hand-written
Python agents, so the results support "if agents behave like X, risk moves like
Y" and nothing about what LLM agents actually do.

That makes the order of operations matter more than usual. Fix these in writing
BEFORE the first paid run:

1. **The outcome metric**, one of them, chosen in advance. This decides both the
   cost and the answer: share-of-accounts-liquidated needs on the order of 1,000
   seeds for a 10% effect, mean margin buffer needs ~26 — **and the two disagree
   in sign**. Choosing after seeing results is choosing the result.
2. **Model and prompt**, verbatim. The prompt sets how much the agents trade,
   and how much they trade sets the sign of the headline (see below). A prompt
   tuned after a first look is a result tuned after a first look.
3. **What counts as a failure**, and the failure rate above which the run is not
   reported. `MAX_AGENT_FAILURE_RATE` is the default; say if you are changing it.
4. **What result would be read as "LLM agents RAISE systemic risk"**, stated
   before the run. If no result could, the experiment is not measuring anything.
5. **How many seeds**, from the metric's own variance, not from the budget.

The instrument is ready enough to run once these are fixed. Running first and
choosing the framing afterwards wastes the main advantage this design has.

### Two numbers that must be reported with every Phase-1 result

Not style. Each of them can flip the sign of the headline on its own, and both
point the same way — toward "LLM agents reduce systemic risk" — however badly
the agents are written.

**1. Exposure, against the seats the agents replaced.** Replace-not-add holds
the account count fixed, so an agent that holds nothing removes a liquidatable
body from the market and nothing fills the gap. Swapping in agents that do
nothing at all drives risk monotonically to zero (`replay-extreme`, 299 steps,
20 seeds, inert agents in taker seats):

| n_llm | liq events | accounts liq | bad debt |
|---|---|---|---|
| 0 | 6.4 | 4.4 | 271 |
| 10 | 4.3 | 3.2 | 224 |
| 20 | 2.8 | 2.0 | 159 |
| 40 | 0.0 | 0.0 | 0 |

That is not a bug — it is what replace-not-add *means*, and a market where
removing a leveraged seat did not reduce risk would be the broken one. But it
means the design measures **exposure plus behaviour** and only controls the
second.

**Matching the size of the exposure is not enough; direction matters too.** Agents
that size once and hold, full swap (n_llm=40), same 20 seeds:

| agents | exposure ratio | liq events | bad debt |
|---|---|---|---|
| scripted control | 1.00 | 6.4 | 271 |
| hold, in the seat's own direction | 1.00 | 6.8 (t = 1.0) | 251 (t = −0.7) |
| hold, all long | 0.96 | 20.6 (t = 6.9) | 641 (t = 3.9) |

An earlier version of this section reported 8.6 → 36.8 liquidations as the effect
of holding exposure fixed. Those agents were all long, so most of that was the
crowd's direction changing, which `exposure_check` cannot see: it compares
absolute notional. Report net direction beside the exposure ratio.

So `run.exposure_check(control_ex, treated_ex, treated_pop)` compares the
agents' time-weighted held notional against the **same slots in the n_llm=0
control** — not against the scripted seats that survived in the same run, which
are a different sample of the leverage draw. Below the floor, a fall in risk is
removed exposure rather than a decision.

It deliberately does **not** check order count: how often an agent trades says
nothing about how much it holds, and held notional is what gets liquidated.

**2. Agent failure rate.** A failed turn is a flat turn, so it biases the result
in exactly the same direction. `summarize_run` carries `agent_failure_rate` and
a `run_valid` verdict, the CLI prints both, and
`run(..., max_agent_failure_rate=MAX_AGENT_FAILURE_RATE)` raises rather than
returning a quietly biased result — the exception keeps the exchange attached so
an expensive run is still inspectable. A treatment effect smaller than the
skipped-turn share is not interpretable.

`readiness.py` section 6 gates on the instrument being able to *tell the two
apart*: an inert arm must be flagged and an exposure-matched arm must pass. It
deliberately does not gate on "liquidations must not fall", which would pin a
test on something true by construction and fail forever.

## Decisions I made (override if you disagree)
1. **Participant makers own the touch, the background LP is the backstop behind
   them.** This reverses the earlier decision to make the LP the only resting
   liquidity; `maker_share=0` and `bg_backstop_only=False` restore it.
2. **One archetype = leveraged position-taker** with a `long_bias` knob. It's
   symmetric at `long_bias=0.5`; raise it for crowded longs. It **holds** its
   position by default rather than re-targeting constant leverage — that choice
   is what makes it liquidatable at all (see "Why the risk metric used to be
   all-or-nothing").
3. **Funding removed.** Re-add as a step in `exchange.step` if you decide perp
   funding matters for your risk metrics.


## The ladder, and why its shape is load-bearing

The LP's quoted ladder is the only resting liquidity, so its **price reach**, not
just its size, decides what the market can represent. The original shape — 5
levels, flat `0.0002` spacing — spanned 0.08%, which meant exhausting the entire
book could move the price at most 0.08%. Forced selling therefore produced
**0.00 pp** of endogenous amplification at every setting tried: the liquidation
engine fired correctly and nothing happened.

Three changes, which only work together:

1. **Geometric spacing** (`bg_level_gap_growth`) so the ladder reaches ~2.5%
   with 20 levels rather than 0.08% with 5.
2. **Geometric size decay** (`bg_size_decay`) with sizes normalised so the levels
   inside the ±0.10% band sum to `bg_depth_btc`. Reach and near depth are now
   independent; Phase 0 divided one total by the level count, so "more levels"
   silently meant "uniformly thinner".
3. **A finite LP inventory** (`bg_inventory_limit_btc`). Quoting tapers with the
   inventory the LP has taken on and stops on the side that would add to a full
   book, so forced selling can actually run out of bids.

### What each part contributes

Stress, 20×, `long_bias=0.7`, 5 seeds, 600 steps:

| | liquidations | bad debt | dip ON | dip OFF | amplification |
|---|---|---|---|---|---|
| old shape, no limit | 728 | $610 | −0.11% | −0.11% | **0.00 pp** |
| old shape, limit 15 | 877 | $661 | −0.11% | −0.12% | **0.00 pp** |
| new shape, no limit | 371 | $5,321 | −3.07% | −2.24% | −0.82 pp |
| **new shape, limit 15** | 446 | $5,496 | −3.07% | −1.80% | **−1.26 pp** |

The reach is what makes amplification possible at all — the inventory limit alone
does nothing (row 2). The limit then roughly doubles it.

### The microstructure did not pay for it

Normal scenario, 5×, `long_bias=0.5`, 5 seeds — the graded levels near the touch
replaced a 200× cliff between level 0 and level 1, so the spread actually got
*much* better:

| | one-sided book | near depth | spread | hourly vol |
|---|---|---|---|---|
| old shape | 0.2% | 0.416 | 4.1e-5 (46× real) | 0.00292 |
| **new shape** | **0.0%** | **0.404** | **1.0e-6 (1.15× real)** | **0.00279** |
| real BTC | ~0% | 0.49 | 8.8e-7 | 0.00260 |

`sanity.py` also moved toward real: kurtosis 8.83 → 11.12 (real ~10), vol
clustering ACF1 0.076 → 0.130 (real ~0.27).

### One trap, documented in the config

`bg_inventory_limit_btc` must sit **above** the inventory ordinary two-way flow
pushes onto the LP and **below** what a cascade delivers. The background flow
caps its own inventory at `bg_flow_inventory_cap_btc` (5 BTC) and the LP is its
counterparty, so the LP routinely carries ±5 BTC with nothing wrong. At a limit
of **3** it stopped quoting in *calm* markets: one-sided book 9% of steps, median
spread 1.0e-3 (~1000× real), local volatility 0.029 (~11× real). At 15 it is
invisible in calm markets and still binds in a cascade; results are flat between
15 and 40. `test_the_limit_must_exceed_what_ordinary_flow_pushes_onto_the_lp`
guards this.

### Why the risk metric used to be all-or-nothing

Two causes, neither of them the leverage number itself.

**Traders sold into their own losses.** `PositionTaker` re-targeted
`leverage × equity / mark` on every act, so as equity fell it *reduced* its
position to restore the target. That is a volatility-targeting strategy: it
self-deleverages and is almost impossible to liquidate. The trace that showed it
(stress, target 10×, seed 0):

    step 301  price 94876  position 0.0940  equity 494.6  leverage 18.02
    step 306  price 92266  position 0.0940  equity 352.6  leverage 24.88  <- worst
    step 376  price 94964  position 0.0510  equity 484.8  leverage  9.99  <- sold

It touched 24.88× and survived, then cut its position almost in half. Only at a
20× target was the margin buffer (1/20 − 1% = 4%) thin enough that a fast move
landed before the trader could rebalance. `rebalance="hold"` is now the default:
size the position once from starting equity, then hold that many BTC, so
leverage rises as equity falls. `rebalance="constant_leverage"` keeps the old
behaviour, because *"do self-deleveraging traders cascade?"* is a real Phase-2
question — it is just the wrong baseline.

**Everyone had the same leverage, so everyone had the same liquidation price.**
With maintenance margin at 1%, a held long needs roughly a (1/L − 1%) drop to
breach: 48% at 2×, 19% at 5×, 9.1% at 10×, 4.0% at 20×. The stress path's index
drawdown is ~8%, which sits *between* the 10× and 20× thresholds — so a uniform
crowd gave nothing up to 10× and everything at 20×, with every breach landing in
the same step (max liquidations per step equalled the number of distinct accounts
liquidated). Leverage is now drawn per trader, lognormal around the median
(`leverage_sigma=0.6`, clipped to 1–20×), which spreads the thresholds out.
`leverage_sigma=0` reproduces a uniform crowd.

Distinct accounts liquidated, stress, `long_bias=0.7`, 3 seeds, 600 steps:

| median leverage | 2× | 3× | 5× | 8× | 10× | 15× | 20× | levels responding |
|---|---|---|---|---|---|---|---|---|
| constant leverage, uniform (old) | 0 | 0 | 0 | 0 | 0 | 20.0 | 35.0 | **2/7** |
| hold, uniform | 0 | 0 | 0 | 0 | 0 | 35.0 | 35.0 | 2/7 |
| **hold + dispersed (new)** | 0 | 0.7 | 2.0 | 9.0 | 18.0 | 27.0 | 31.3 | **6/7** |

Hold mode alone does not help — it makes the cliff *more* severe when it fires
(bad debt $6,544 at 15× against $34 before). Dispersion is what makes the
response graded. Both together also spread the breaches over time: at 10×, 18
accounts liquidate across 7.3 steps with at most 15.7 in any one step, instead of
all of them at once.

Bad debt responds smoothly too: $0, $0, $115, $889, $2,252, $7,444, $11,752.

Calm-market microstructure is unchanged by this (normal, median 5×, 5 seeds:
one-sided 0.0%, near depth 0.403, spread 1.01e-6, hourly vol 0.00273), and
amplification improved, because holding traders no longer push the price down on
their own: at 10× the dip is −2.99% with liquidations and −0.10% without, so
−2.89 pp of it is now attributable to forced selling (it was −1.26 pp).

### What the flow can and cannot reproduce

The background flow used to draw heavy-tailed order sizes and then **renormalise
them so each minute's total equalled `bg_flow_btc_per_min`**. That pinned volume
at 0.170 BTC/min at *both* 2.2 and 80 orders/min, with three consequences: no
volume dispersion and so no volume/volatility relationship; a
volatility-excitement modulator that added no volume at all, only more and
smaller orders; and, at 80 orders/min, ~73% of draws pushed below the lot size
and silently dropped. Phase-0 validation measured a price-impact R² of 0.04
against 0.36 in real data — regressing price change on an order flow whose total
is constant by construction.

Now the **distribution** is calibrated once and each minute's volume is whatever
the draws give. Sizes keep their real shape (median 0.002 BTC = 2 lots; σ = 2.754
= √(2 ln 44.4), the real mean/median ratio) and the arrival rate is *derived* so
expected volume per minute hits the target.

Two bugs surfaced while doing it. The excitement multiplier was never centred, so
it inflated total volume instead of redistributing it across time: for a normal
move E|z| = √(2/π) = 0.798, giving a mean multiplier of 1 + 2.0×0.798 = 2.60, and
measured volume came out **2.57×** the target. It is now mean-preserving, the same
way `index_price.py` already centres its AR(1) vol multiplier. And the derived
rate lands near 7/min rather than the depth-scaled real count of 2.19/min — the
gap is exactly the size tail the cap removes.

### Three anchors that cannot all hold at once

Worth stating plainly, because Phase 0 kept rediscovering it as a bug:

* near depth 0.49 BTC/side (real 123 × the 0.004 scale),
* volume 0.194 BTC/min (real 48.5 × 0.004),
* the real trade-size *shape* (median 0.002 BTC, mean/median 44.4).

`volume/depth` survives the scaling (real 48.5/123 = 0.394; sim 0.194/0.49 =
0.396). `mean trade size / depth` does not: real is 0.0887/123 = 0.00072, and
keeping real-scale sizes in a 0.49 BTC book gives 0.181 — **251× more impactful
per order**. Preserving it instead would need a mean trade of 0.00035 BTC, which
is 0.35 lots: **below the exchange's own grid**. At a 0.004 scale the mini-market
is finer than its 0.001 BTC lot size, and a 0.5 BTC order is already the whole
near book. So the size tail cannot be as heavy as real, and the cap must do the
truncating — it removes about 64% of the distribution's mean.

### The cap is the dial, and here is what it buys

Normal scenario, median 5×, 5 seeds, 600 steps:

| cap | rate | BTC/min | vol CV | vol~\|r\| | impact R² | kurtosis | vol ACF1 | hourly vol | spread |
|---|---|---|---|---|---|---|---|---|---|
| 0.5 | 6.0 | 0.200 | 1.36 | 0.49 | 0.180 | 43.4 | 0.381 | 0.0083 | 1.0e-6 |
| **0.3** | **7.4** | **0.202** | **1.12** | **0.48** | **0.202** | **13.0** | **0.338** | **0.0052** | **1.2e-4** |
| 0.2 | 8.7 | 0.201 | 1.00 | 0.48 | 0.129 | 13.6 | 0.232 | 0.0042 | 2.0e-4 |
| 0.1 | 12.0 | 0.196 | 0.85 | 0.46 | 0.098 | 9.8 | 0.162 | 0.0036 | 1.2e-4 |
| 0.05 | 17.0 | 0.197 | 0.75 | 0.46 | 0.054 | 8.2 | 0.144 | 0.0032 | 4.1e-5 |
| *real BTC* | *2.2* | *0.194* | *~1.0* | *>0* | *0.360* | *10.6* | *0.275* | *0.0026* | *8.8e-7* |
| *old (renormalised)* | *80* | *0.163* | *0.26* | *0.08* | *0.006* | *9.8* | *0.109* | *0.0027* | *1.0e-6* |

0.3 is the default: best impact R² of any setting, kurtosis 13.0 against 43.4 at
the old cap, and the closest volatility clustering. **Be honest about the cost in
the write-up:** against the old flow, hourly volatility goes from 1.05× real to
2.0×, and median spread from 1.15× to 138×. The old spread and volatility
matched *because the flow had no price effect at all* — a market whose order flow
cannot move the price trivially inherits its volatility from the index. Those two
numbers got worse because impact started existing.

The liquidation response is unaffected by the cap (distinct accounts liquidated
at 2×/5×/10×/20×: 0.0/2.7/18.0/31.3 at cap 0.5, 0.0/3.0/18.0/31.3 at cap 0.1),
because liquidations are driven by the index path and the median mark rule, not
by local flow noise. So this change does not move the headline risk metric.

### Finite liquidity: makers are back, and what it cost

The minimal cut dropped MakerBots and made the exchange's background LP the only
resting liquidity. That turned out to have a measurable cost: with one unbounded
LP as the whole supply side, quoted spread and price impact are opposite ends of
a single dial, and no amount of replenishment tuning separates them (measured on
the `fix/intra-step-replenishment` branch: six re-quotes per minute took spread
from 1.0e-4 to 1.0e-6 and impact R² from 0.184 to 0.017).

`MakerAgent` is liquidity that can run out. Unlike the LP it quotes from its own
collateral, holds an inventory limit and skews away from inventory before
reaching it, and **withdraws** — widening by `widen_factor` above a
`maker_vol_withdraw` 5-step move and leaving the market entirely above twice
that. Depth that disappears exactly when it is needed is a documented feature of
stressed books and a cascade channel in its own right. The LP is demoted to a
backstop behind them (`bg_backstop_only`, reinstated from Phase 0), so the touch
belongs to agents that can widen, withdraw and go broke, and the LP is the deep
tail that keeps a cascade representable.

20% of slots are makers. Normal scenario, 12 seeds, 600 steps:

| | no makers | **with makers** | real |
|---|---|---|---|
| median spread | 1.0e-6 (1.2x) | **3.0e-6 (3.4x)** | 8.8e-7 |
| flat minutes | 1.2% | **6.8%** | 3.8% |
| volume coeff of variation | 1.20 | **1.19** | ~1.0 |
| hourly volatility | 0.00347 | **0.00345** | 0.00260 |
| near depth | 0.518 | **0.525** | 0.49 |
| kurtosis | 11.6 | **12.2** | 10.6 |
| vol clustering ACF1 | 0.212 | **0.169** | 0.275 |
| price-impact R² | 0.137 | **0.140** | 0.360 |

**In a calm market the makers no longer earn their place on these numbers.** The
original table showed them improving the spread 37x at a cost in impact R². The
current engine shows neither: without makers the spread is already near real, and
R² is the same. The no-makers column is identical before and after the LP/maker
crossing fix, so the change came earlier. What makers still add is the behaviour
the LP cannot have: finite capital and withdrawal under stress. Whether that is
worth keeping is an open team question.

Cascades still amplify (stress, 10x, `long_bias=0.7`, 12 seeds: dip −8.53% with
liquidations against −7.07% without, so −1.46 pp attributable to forced selling,
t = −7.8) and the power check still responds (distinct accounts liquidated 0 / 0 /
2.0 / 11.3 / 15.7 / 23.7 / 25.0 across 2x to 20x).

**Quote size is the trap.** Makers must own the *touch*, not the *depth*. At 0.05
BTC each, ten makers put 0.5 BTC at the touch against ~0.23 BTC/min of flow,
which cannot get through it: trades all happen at the same two prices and **25%
of minutes close unchanged** against a real 3.8%. Phase 0 hit the same wall and
left a note about it. Swept 0.003–0.05; 0.003 gives 5.8% flat minutes and the
best volume dispersion, with near depth coming from the LP ladder behind.

`maker_share=0` reproduces the taker-only market for comparison.

## Which parameters are actually grounded

An audit of all ~49 parameters that change how the market behaves:

| Category | Count | Examples |
|---|---|---|
| Measured from real data | ~17 | tick and lot size, fees, funding interval and cap, index volatility and jumps, median trade size, size dispersion (from the real 44.4 mean/median), volume, near depth, the replay paths |
| Chosen by sweeping against a real target | ~11 | ladder growth and decay, LP inventory limit, max order size, maker quote size and withdrawal threshold, half-spread |
| Arbitrary but fixed | ~17 | `bg_anchor_strength`, the leverage distribution, `act_prob`, maker skew and widen factor, the synthetic stress shock |

The third group is not a defect peculiar to this model — some of it is
unobservable in principle. Per-account leverage is not in any public feed, so
`target_leverage` and `leverage_sigma` cannot be calibrated at all, only
assumed and tested. What matters is that the three groups are now *labelled*.
Phase 0's failure was not having invented numbers; it was that invented numbers
lived in a file called `calibrated_scenarios.py`.

### The deletion test

A dial you can delete beats a dial you can defend, so each candidate was set to
its null and measured against the seed-to-seed spread of the baseline.

| Dial | Result |
|---|---|
| `bg_flow_imbalance_skew` | **Deleted.** Nothing moved, at 24 paired seeds. The flow no longer reads the book at all. |
| `MIN_TRADE` | **Deleted.** A free-standing 0.002 that measured identically to 0.001 — it was the lot size written twice. Now `MIN_TRADE_LOTS = 2`, derived from the exchange. |
| `collateral`, `maker_quote_size` | **Derived, not deleted.** 50×$1000, 25×$2000 and 100×$500 give the same share of traders liquidated (37.1 / 37.5 / 37.1%), so total capital is the dial. Touch depth likewise: a per-maker quote meant doubling the population doubled the depth at the touch and pinned the price. Both are now invariant to head count. |
| `vol_cluster_rho` / `vov` | **Kept, for a different reason than it had.** See below. |
| `bg_flow_vol_excitement` | **Kept.** Removing it moves volume dispersion, the volume/volatility link and volatility itself. |

**The one I got wrong, and how.** An 8-seed unpaired test said the index
volatility regime could go: nothing moved. A 24-seed *paired* test said
otherwise — flat minutes 4.9% → 2.9% (t = −5.9) and volume dispersion
1.01 → 0.94 (t = −5.5, real ≈ 1.0). It is load-bearing. But not for what it is
named after: volatility clustering is statistically unchanged without it
(0.335 → 0.343, t = 0.31), because that comes from the order flow. What it
actually drives is volume dispersion, through the flow's excitement modulator.
Kept, and re-documented.

Two dials removed, two made scale-invariant, one wrongly condemned and
reprieved. Behaviour is unchanged at 24 paired seeds.

### A dead dial found on the way

`momentum` did nothing for any value at or below 1. The sign only flipped when
`direction + momentum × trend` crossed zero, so at 0.6 a long stayed long
whatever the trend, and at exactly 1.0 it flipped shorts but not longs — while
the comment said "0 = fixed-direction; >0 adds a trend tilt". A sensitivity
sweep using momentum = 0.6 returned an effect of **exactly zero in all 25
cells**, which is how it surfaced. It is now the probability of following the
trend on any given action, which is graded and symmetric.

## Choosing the outcome metric: the thing that decides whether Phase 1 is affordable

Measured on a stand-in treatment (a trend-chasing crowd against a plain one),
paired over 20 seeds, stress scenario:

| Metric | effect | t | seeds needed for a 10% relative effect |
|---|---|---|---|
| max drawdown | +0.75 | 3.28 | **18** |
| mean margin buffer | +1.32 | 17.30 | **26** |
| peak share of OI near liquidation | +23.9 | 10.72 | 53 |
| mean share of OI near liquidation | +24.6 | 15.15 | 82 |
| steps with liquidations | −3.70 | −4.95 | 358 |
| bad debt per trader | −38.5 | −5.59 | 815 |
| **share of traders liquidated** | −2.50 | −0.41 | **1006** |

Share-liquidated — the metric this project has been built around — is the worst
one available. It is a rare threshold crossing, so it is bimodal: across seeds
the treated arm ranges from 0% to 97.5%. The continuous pre-liquidation
measures are observed every minute and are 20–50× cheaper to resolve.

**The signs disagree**, and that is not a rounding issue. Under the same
treatment, trend-chasing traders spend much more time near liquidation (+24.6
pp, highly significant) and suffer *less* bad debt (−38.5) and fewer
liquidation minutes (−3.7). Both are real. "Does risk go up?" has no single
answer; it depends on which risk is named. **Pre-register the metric**, or the
result can be chosen after the fact.

A warning from the same exercise: an underpowered sweep at 6 seeds showed four
of eight parameters flipping the sign of the treatment effect. At 20 paired
seeds all of it was noise, and the headline effect itself was not significant
(−2.5 pp, t = −0.41). Six seeds is not enough to conclude anything here.

### Intra-step replenishment: measured, and not adopted

The LP re-quotes once per step, so the end-of-step snapshot measures "the book
after a minute of trading against a ladder nobody refilled". Real makers
replenish in milliseconds, and median quoted spread here is ~138x real, so
splitting the minute into sub-steps with a re-quote before each looked like an
obvious fix. It is implemented (`bg_requotes_per_step`) and it is **off by
default**, because it is not an improvement.

Re-measured with participant makers in the market (12 seeds):

| re-quotes/step | spread | near depth | impact R² | hourly vol |
|---|---|---|---|---|
| **1 (default)** | 3.0e-6 | 0.525 | **0.140** | 0.0034 |
| 2 | 1.0e-6 | 0.550 | 0.059 | 0.0032 |
| 6 | **1.0e-6** | **0.567** | **0.020** | **0.0030** |
| *real BTC* | *8.8e-7* | *0.49* | *0.360* | *0.0026* |

A 3x better spread for a 7x worse price impact. Stays off.

The original measurement, before the makers existed (5 seeds):

| re-quotes/step | volume | vol CV | vol~\|r\| | impact R² | kurtosis | vol ACF1 | hourly vol | spread | depth |
|---|---|---|---|---|---|---|---|---|---|
| **1 (default)** | 0.203 | 1.12 | **0.45** | **0.184** | 25.8 | **0.402** | 0.0055 | 1.0e-4 | 0.396 |
| 2 | 0.202 | 1.11 | 0.31 | 0.066 | **10.1** | 0.205 | 0.0039 | **1.0e-6** | 0.442 |
| 4 | 0.203 | 1.11 | 0.24 | 0.017 | 9.1 | 0.092 | 0.0035 | 1.0e-6 | 0.450 |
| 6 | 0.203 | 1.13 | 0.23 | 0.017 | 9.2 | 0.072 | **0.0035** | 1.0e-6 | **0.444** |
| *real BTC* | *0.194* | *~1.0* | *>0* | *0.360* | *10.6* | *0.275* | *0.0026* | *8.8e-7* | *0.49* |

It fixes the spread completely (1.0e-4 → 1.0e-6, i.e. 1.15x real) and improves
depth, kurtosis and the volatility level. It also **cuts price-impact R² by 10x
and volatility clustering by 5x**, and weakens the volume/volatility
relationship. That is a worse trade for this project: impact and slippage are
dependent variables, spread is a validation target.

The reason is that re-quoting the whole ladder each sub-step multiplies the
market's liquidity per minute by k. An LP with an unbounded balance sheet that
refills six times a minute absorbs the flow without the price moving, so signed
volume explains nothing and local volatility falls toward index volatility
(0.0035 against an index 0.0026).

A second attempt bounded the LP's absorption per step instead
(`bg_capacity_per_step_btc`), so that re-quoting restores the book's *shape*
without restoring its *capacity*. It does not recover impact either, and it
introduces episodic book collapse — at k=6 with a 0.5 BTC budget: R² 0.046,
kurtosis 86.1, one-sided book 3.6% of steps; at 0.2 BTC, one-sided 30%. Also
implemented, also off by default.

**The conclusion is the useful part.** Spread realism and impact realism are two
ends of one dial while the only liquidity source is a single unbounded LP, and no
amount of replenishment tuning separates them. Separating them needs liquidity
that is *finite and strategic* — several makers with their own capital and
inventory limits, who widen and withdraw on their own account. That is precisely
what the minimal cut removed when it dropped MakerBots, and this measurement is
the cost of that decision. Reinstating a maker archetype is the next real
improvement to the market model; `bg_requotes_per_step` would then be worth
revisiting, because the spread cost of once-a-minute re-quoting is real.

Both dials stay in the code, documented and tested, so the comparison can be
re-run rather than re-derived.

## Realised volatility is centred, not the multiplier

Found in team review. The index volatility multiplier was centred so
`E[multiplier] = 1`, which looks right and is not. Returns have variance
`sigma^2 x E[M^2]`, and that centring leaves `E[M^2] = exp(vov^2)` — so
**realised** volatility came out `exp(vov^2/2)` too high: 1.28x at vov=0.7 and
1.50x at vov=0.9.

`sigma_hourly` is measured from real BTC as a realised volatility, so the
simulator has to reproduce it as one. Subtracting the whole `vov^2` gives
`E[M^2] = 1`.

Verified by decomposition, index realised volatility over nominal sigma:

| scenario | as shipped | clustering off | no jumps | diffusion only |
|---|---|---|---|---|
| normal | 1.16x | 1.20x | 1.00x | 1.01x |
| stress | 3.92x | 3.92x | 3.91x | 1.01x |

Clustering now contributes nothing (1.16 vs 1.20 is noise), and pure diffusion
lands on 1.00x. The residual in `normal` is the jump process, which is intended
— `sigma_hourly` is the diffusive component and jumps add variance on top.

**`stress` is a separate matter.** Its 3.92x is entirely the scheduled −5%
shock: one enormous return inside the measurement window. `sigma_hourly` does
not describe that scenario's realised volatility at all. It is one more reason
to prefer `replay-extreme`, which carries a real crash instead of an invented
one.

Downstream, this was the largest remaining fidelity gap. Hourly volatility
0.0046 → 0.0036 (1.8x → 1.37x real), kurtosis 14.3 → 11.0 (real 10.6) and
volatility clustering to 0.267 (real 0.275).

### Reach sets the maximum representable cascade depth

The dip floor tracks the ladder's reach almost exactly (stress, 20×, 3 seeds):

| growth | levels | reach | dip ON | dip OFF | amplification |
|---|---|---|---|---|---|
| 1.18 | 20 | 2.47% | −3.07% | −1.80% | −1.27 pp |
| 1.25 | 20 | 5.47% | −6.74% | −5.36% | −1.38 pp |
| 1.18 | 28 | 9.58% | −11.70% | −6.94% | −4.75 pp |

The default stays at 2.47% because it gives the best calm-market microstructure.
If you need deeper cascades — the real 10 Oct drawdown was 15% — raise
`bg_level_gap_growth` or `bg_levels`, and re-check the calm-market table above,
because a wider reach puts more of the book in the tail.
