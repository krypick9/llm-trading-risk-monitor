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


def run(scenario_name="normal", n_steps=600, seed=0, n_llm=0, llm_factory=None,
        spec=None, cfg_overrides=None, on_agent_error="skip"):
    """One simulation. Returns (exchange, population).

    `on_agent_error` decides what happens when a trader raises or returns
    something that is not a list of actions -- both of which an LLM agent does
    and a scripted bot does not. "skip" (the default) records the failure on
    the population and carries on with that trader having done nothing; "raise"
    propagates, which is what you want in tests and while debugging an agent.

    Check `population.failure_rate()` before reading any result: a failed agent
    turn and a deliberate hold produce identical actions, so a run with a high
    failure rate looks exactly like a run where the agents chose to sit still.
    """
    scenario = get_scenario(scenario_name)
    cfg = SimConfig(n_steps=n_steps, seed=seed, **(cfg_overrides or {}))
    spec = spec or PopulationSpec()
    pop = build_population(seed, spec, n_llm=n_llm, llm_factory=llm_factory)
    ex = Exchange(cfg, scenario)
    add_accounts(ex, pop)
    for step in range(1, n_steps + 1):
        ex.step(collect_actions(pop, ex, step, on_error=on_agent_error))
    return ex, pop


def summarize(ex) -> dict:
    recs = ex.records
    liq = sum(r.liq_count for r in recs)
    return {
        "steps": len(recs),
        "liquidations": liq,
        "liq_notional": round(sum(r.liq_notional for r in recs), 2),
        "bad_debt": round(ex.bad_debt, 2),
        "final_last_price": round(ex.last_price, 2),
        "final_index_price": round(ex.index_price, 2),
        "trades": sum(r.n_trades for r in recs),
        "flat_minute_pct": round(100.0 * sum(1 for r in recs if r.price_return == 0.0) / max(1, len(recs)), 2),
    }


def summarize_run(ex, pop) -> dict:
    """summarize() plus the agent-failure record. Use this for experiments:
    a result read without the failure rate beside it can be an artefact of
    agents that never answered."""
    out = summarize(ex)
    out["agent_failure_rate"] = round(pop.failure_rate(), 4)
    out["agent_failures"] = pop.failure_summary()
    scripted = pop.scripted_failures()
    if scripted:
        out["scripted_failures"] = len(scripted)      # always a bug if present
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
    print(summarize(ex))
    if args.out:
        from engine import write_csv
        write_csv(ex.records, args.out)
        print(f"wrote {args.out}")
