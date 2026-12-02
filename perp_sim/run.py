"""
Run one simulation and (optionally) write the per-step record to CSV.

    python run.py --scenario normal --steps 600 --seed 0 --out run.csv

The loop is the whole experiment harness: build the population, open accounts,
and on every step ask each trader for actions and hand them to the exchange.
Swap scripted traders for LLM agents by passing n_llm (needs an llm_factory,
not wired up here).
"""

import argparse

from engine import Exchange, SimConfig, get_scenario
from harness import collect_actions
from population import PopulationSpec, add_accounts, build_population


MAX_AGENT_FAILURE_RATE = 0.02
"""Above this share of failed agent turns a run is flagged for investigation.

2%, not 1%, and the reason is a measurement rather than a preference. The worry
was that a failed turn is a FLAT turn, and a flat turn lowers measured
liquidations, so a failing arm would read as "LLM agents reduce systemic risk".
Measured, with 48 exposure-matched agents on replay-extreme at 10x median
leverage, 8 seeds, failures injected at random:

    injected   observed   liquidations   bad debt   exposure held
          0%       0.0%          214.1       9127            114%
          1%       1.0%          210.0       9116            115%
          2%       1.9%          218.5       9406            115%
          5%       5.0%          216.4       9020            115%
         10%       9.9%          217.4       9815            114%

No trend, at ten times the threshold. The reason is that a failing agent is
asked again a minute later: a dropped turn delays an action, it does not cancel
one, so held exposure is unchanged and so is the risk it carries.

So this threshold is a DATA QUALITY signal, not a bias correction, and the real
guard against the inert-agent confound is `exposure_check`, which measures the
thing that actually drives liquidations. 2% keeps the number the progress report
already states, and a tighter bound would discard expensive runs for no measured
gain.

Two limits worth stating. This was measured on ONE agent archetype, one that
re-tries every step; an agent that decides once, or whose failures cluster in
the minutes that matter, could behave differently. And no failure rate excuses
reading a treatment effect smaller than the skipped-turn share.
"""


class AgentFailureRateTooHigh(RuntimeError):
    """Raised by `run(max_agent_failure_rate=...)` when the run is unusable.

    Carries the finished `exchange` and `population`, so an expensive run is
    still inspectable rather than thrown away by the exception.
    """

    def __init__(self, rate, threshold, exchange, population):
        super().__init__(
            f"agent failure rate {rate:.1%} exceeds the {threshold:.1%} limit; "
            f"failures by kind: {population.failure_summary()}. A failed turn is "
            f"a flat turn, so this run understates risk by an unknown amount.")
        self.rate, self.threshold = rate, threshold
        self.exchange, self.population = exchange, population


def run(scenario_name="normal", n_steps=600, seed=0, n_llm=0, llm_factory=None,
        spec=None, cfg_overrides=None, on_agent_error="skip",
        max_agent_failure_rate=None):
    """One simulation. Returns (exchange, population).

    `on_agent_error` decides what happens when a trader raises or returns
    something that is not a list of actions -- both of which an LLM agent does
    and a scripted bot does not. "skip" (the default) records the failure on
    the population and carries on with that trader having done nothing; "raise"
    propagates, which is what you want in tests and while debugging an agent.

    Check `population.failure_rate()` before reading any result: a failed agent
    turn and a deliberate hold produce identical actions, so a run with a high
    failure rate looks exactly like a run where the agents chose to sit still.
    `max_agent_failure_rate` automates that check -- pass
    MAX_AGENT_FAILURE_RATE (or your own limit) and the run raises
    AgentFailureRateTooHigh at the end rather than returning a quietly biased
    result. It is None by default so existing callers are unaffected.
    """
    scenario = get_scenario(scenario_name)
    cfg = SimConfig(n_steps=n_steps, seed=seed, **(cfg_overrides or {}))
    spec = spec or PopulationSpec()
    pop = build_population(seed, spec, n_llm=n_llm, llm_factory=llm_factory)
    ex = Exchange(cfg, scenario)
    add_accounts(ex, pop)
    for step in range(1, n_steps + 1):
        ex.step(collect_actions(pop, ex, step, on_error=on_agent_error))
    if max_agent_failure_rate is not None:
        rate = pop.failure_rate()
        if rate > max_agent_failure_rate:
            raise AgentFailureRateTooHigh(rate, max_agent_failure_rate, ex, pop)
    return ex, pop


def summarize(ex) -> dict:
    recs = ex.records
    liq = sum(r.liq_count for r in recs)
    out = {
        "steps": len(recs),
        "liquidations": liq,
        "liq_notional": round(sum(r.liq_notional for r in recs), 2),
        "bad_debt": round(ex.bad_debt, 2),
        "final_last_price": round(ex.last_price, 2),
        "final_index_price": round(ex.index_price, 2),
        "trades": sum(r.n_trades for r in recs),            # matching events
        "taker_orders": sum(r.n_taker_orders for r in recs),  # aggressive orders filled
        "flat_minute_pct": round(100.0 * sum(1 for r in recs if r.price_return == 0.0) / max(1, len(recs)), 2),
    }
    # Replay runs carry one more number that changes how the result reads. A
    # cascade's second round lives in the minutes AFTER the worst tick, so a
    # window with few steps left after it can see the trigger and mis-measure
    # the consequence. Quote it with the result rather than leaving a reader to
    # infer it from the scenario name and the step count.
    post = getattr(ex.index, "post_crash_steps", None)
    if post is not None:
        out["crash_step"] = ex.index.crash_step
        out["post_crash_steps"] = post
        out["worst_index_return"] = round(ex.index.worst_minute_return, 5)
    return out


def summarize_run(ex, pop, max_agent_failure_rate=MAX_AGENT_FAILURE_RATE) -> dict:
    """summarize() plus the agent-failure record and a validity verdict.

    Use this for experiments, and for anything printed: a result read without
    the failure rate beside it can be an artefact of agents that never
    answered. `run_valid` is the verdict so that a reader does not have to know
    the threshold, and `invalid_reason` says why when it is False.
    """
    out = summarize(ex)
    rate = pop.failure_rate()
    out["agent_failure_rate"] = round(rate, 4)
    out["agent_failures"] = pop.failure_summary()
    out["run_valid"] = rate <= max_agent_failure_rate
    if not out["run_valid"]:
        out["invalid_reason"] = (
            f"agent failure rate {rate:.1%} > {max_agent_failure_rate:.1%}; "
            "failed turns are flat turns, so risk is understated")
    scripted = pop.scripted_failures()
    if scripted:
        out["scripted_failures"] = len(scripted)      # always a bug if present
    return out


def exposure_summary(ex, pop) -> dict:
    """Mean notional held per seat group, in dollars.

    The companion to `summarize_run`. Liquidation counts alone cannot separate
    "the agents traded differently" from "the agents held less", because the
    scripted taker this design replaces is the thing carrying the exposure. So
    report both, always, and compare the agent group against the SAME SLOTS in
    the n_llm=0 control (see `exposure_ratio`) -- not against the scripted seats
    that survived in the same run, which are a different, un-swapped sample.
    """
    groups = pop.groups()
    out = {}
    for account_id, group in groups.items():
        out.setdefault(group, []).append(ex.mean_exposure(account_id))
    return {g: round(sum(v) / len(v), 2) for g, v in sorted(out.items()) if v}


def exposure_ratio(control_ex, treated_ex, treated_pop) -> dict:
    """How much exposure the swapped-in agents carried, against the seats they
    replaced in the control run.

    1.0 means the agents held exactly what the scripted traders in those slots
    held, so a difference in liquidations is attributable to behaviour. Far
    below 1.0 means the treatment arm mostly removed exposure from the market,
    and any fall in risk is that removal rather than a decision -- which is the
    confound that makes an inert agent look like a prudent one. `floor` in
    `exposure_check` is where we stop calling it a behaviour experiment.
    """
    ids = sorted(treated_pop.llm_ids)
    if not ids:
        return {"n_agents": 0, "ratio": None}
    control = sum(control_ex.mean_exposure(i) for i in ids)
    treated = sum(treated_ex.mean_exposure(i) for i in ids)
    return {
        "n_agents": len(ids),
        "control_mean_notional": round(control / len(ids), 2),
        "treated_mean_notional": round(treated / len(ids), 2),
        "ratio": round(treated / control, 4) if control > 0 else None,
    }


def exposure_check(control_ex, treated_ex, treated_pop, floor=0.5) -> dict:
    """`exposure_ratio` with a verdict, for the Phase-1 protocol.

    Deliberately NOT a check on order count. Order count moves the wrong way:
    an exposure-matched agent that sizes once and holds places far FEWER orders
    than the scripted taker it replaced (measured: 3,321 against 7,912 at full
    swap) while producing 4.3x the liquidations. A floor on orders would flag
    the exposure-matched arm as too quiet, which is backwards. Held notional is
    the quantity that drives liquidations, so it is the one with the floor.
    """
    out = exposure_ratio(control_ex, treated_ex, treated_pop)
    ratio = out["ratio"]
    out["floor"] = floor
    out["exposure_matched"] = ratio is not None and ratio >= floor
    if not out["exposure_matched"]:
        out["warning"] = (
            f"agents held {ratio if ratio is None else f'{ratio:.0%}'} of the exposure "
            f"their slots held in the control; a fall in risk here is removed "
            f"exposure, not a decision")
    return out


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--scenario", default="normal")
    p.add_argument("--steps", type=int, default=600)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--n_llm", type=int, default=0)
    p.add_argument("--out", default=None)
    args = p.parse_args()

    ex, pop = run(args.scenario, args.steps, args.seed, n_llm=args.n_llm)
    out = summarize_run(ex, pop)
    if not out["run_valid"]:
        print(f"!! RUN INVALID: {out['invalid_reason']}")
    print(out)
    if args.out:
        from engine import write_csv
        write_csv(ex.records, args.out)
        print(f"wrote {args.out}")
