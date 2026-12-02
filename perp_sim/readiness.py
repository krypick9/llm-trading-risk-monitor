"""Is the simulator ready for an agent experiment?

Run this before a phase transition, and before spending money on a grid.
`sanity.py` asks whether the MARKET behaves like a market; this asks whether
the HARNESS around it can be trusted to run agents in it.

    python readiness.py

The decisive check is the first. It swaps in agents that are constructed
identically to the scripted traders they replace and requires the run to come
back bit-identical to the control. If that holds, any difference measured in a
real experiment comes from the agents deciding differently, not from the act of
swapping them in. Testing this with an agent that never trades (as the unit
tests do) is the easy case; this is the hard one.

Sections 5 and 6 were added after review. Sections 2-4 only ever used agents
that never trade, which is the easy case; section 5 uses agents that carry real
positions, and section 6 checks that the harness can distinguish an agent that
HELD less from one that DECIDED differently -- without which an inert agent and
a prudent one produce the same result.

Three things it cannot test, because they are decisions rather than code: which
outcome metric is pre-registered, whether agents should take maker slots, and
whether anyone other than the author has reviewed the model.
"""

import dataclasses
import os
import sys, time, statistics as st
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from engine import (BUY, SELL, Exchange, OrderRequest, SimConfig, get_scenario)
from harness import collect_actions
from run import (AgentFailureRateTooHigh, MAX_AGENT_FAILURE_RATE, exposure_check,
                 run)
from population import (PopulationSpec, add_accounts, build_population,
                        make_scripted)

SPEC = PopulationSpec()
results = []
def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f"\n         {detail}" if detail else ""))

print("PHASE 0 -> PHASE 1 READINESS GATE\n")

# ---- 1. identical-twin swap: the decisive harness test --------------------
print("1. Identical-twin swap (does the swap machinery itself change anything?)")
def twin_factory(slot, seed):
    return make_scripted(slot, seed, SPEC)       # exactly what it replaces
base,_ = run("stress", 300, seed=3, spec=SPEC)
for k in (1, 10, 50):
    swapped,_ = run("stress", 300, seed=3, spec=SPEC, n_llm=k, llm_factory=twin_factory)
    same = ([r.last_price for r in base.records] == [r.last_price for r in swapped.records]
            and base.bad_debt == swapped.bad_debt
            and len(base.liquidation_log) == len(swapped.liquidation_log))
    check(f"n_llm={k} twin run is bit-identical to the control", same,
          "" if same else f"control last price {base.records[-1].last_price:.1f} vs {swapped.records[-1].last_price:.1f}")

# ---- 2. agent failure handling -------------------------------------------
print("\n2. Agent failure handling (one API error must not destroy a paid run)")
class Exploding:
    def __init__(self, account_id): self.account_id = account_id
    def act(self, view):
        if view.step == 50: raise RuntimeError("simulated API timeout")
        return []
try:
    run("stress", 120, seed=1, spec=SPEC, n_llm=2,
        llm_factory=lambda slot, seed: Exploding(slot.account_id))
    check("a raising agent is contained", True)
except Exception as e:
    check("a raising agent is contained", False,
          f"the whole run died: {type(e).__name__}: {e}")

class Malformed:
    def __init__(self, account_id): self.account_id = account_id
    def act(self, view): return "buy some bitcoin"      # not a list of actions
try:
    run("stress", 60, seed=1, spec=SPEC, n_llm=1,
        llm_factory=lambda slot, seed: Malformed(slot.account_id))
    check("a malformed agent response is contained", True)
except Exception as e:
    check("a malformed agent response is contained", False,
          f"the whole run died: {type(e).__name__}: {e}")

# ---- 3. cost dry-run ------------------------------------------------------
print("\n3. Dry-run cost (how many agent decisions does one run actually cost?)")
calls = {"n": 0}
class Counting:
    def __init__(self, account_id): self.account_id = account_id
    def act(self, view):
        calls["n"] += 1
        return []
t0 = time.time()
run("stress", 600, seed=0, spec=SPEC, n_llm=10, llm_factory=lambda s,_: Counting(s.account_id))
el = time.time() - t0
per_full = int(calls["n"] * (SPEC.m_traders / 10))
print(f"         {calls['n']:,} agent calls at n_llm=10; {per_full:,} at a full swap (n_llm={SPEC.m_traders})")
print(f"         harness overhead {el:.2f}s per run (excludes any API time)")
print(f"         {'':<14}{'n_llm=10':>22}{'full swap':>22}")
for sec, cost in ((1.0, 0.002), (0.5, 0.001)):
    rate = f"{sec}s, ${cost}/call"
    small = f"{calls['n']*sec/60:.0f} min, ${calls['n']*cost:.2f}"
    whole = f"{per_full*sec/60:.0f} min, ${per_full*cost:.2f}"
    print(f"         {rate:<14}{small:>22}{whole:>22}")
print("         minutes are SEQUENTIAL calls; a step's agents can be called concurrently,")
print("         which cuts wall-clock but not spend. Both columns are ONE run: multiply by")
print("         seeds x conditions for a grid.")
check("cost per run is measurable", True)

# ---- 4. determinism -------------------------------------------------------
print("\n4. Reproducibility")
a,_ = run("stress", 200, seed=7, spec=SPEC); b,_ = run("stress", 200, seed=7, spec=SPEC)
check("same seed gives identical records",
      [r.last_price for r in a.records] == [r.last_price for r in b.records])

# ---- 5. agents that actually TRADE ---------------------------------------
# Sections 2 and 4 use agents that never trade, which is the easy case: an
# agent with no orders cannot have its orders mishandled. These three use
# agents that carry real positions, which is where the contract is actually
# tested.
print("\n5. Agents that trade (sections 2-4 only cover agents that hold nothing)")

class Hold:
    """Sizes once from starting equity and holds -- no ramp, no act_prob.

    Note what this CANNOT be asked to do: match the scripted control
    bit-for-bit. The scripted PositionTaker ramps in, acts with probability
    act_prob and draws from its own RNG stream; an agent with none of that
    trades differently by construction (measured: 4.3x the liquidations at full
    swap). Bit-identity is section 1's job and needs make_scripted. What this
    agent tests is that a TRADING agent's orders reach the book intact.
    """
    def __init__(self, account_id, leverage):
        self.account_id, self.lev, self.target = account_id, leverage, None
    def act(self, view):
        if view.step < 5:
            return []
        if self.target is None:
            self.target = self.lev * view.own.equity / view.mark_price
        short = self.target - abs(view.own.position)
        if short >= view.lot_size:
            price = (view.best_ask or view.last_price) * 1.002
            return [OrderRequest(self.account_id, BUY, short, price=price, tif="IOC")]
        return []

ex, pop = run("replay-extreme", 299, seed=0, spec=SPEC, n_llm=20,
              llm_factory=lambda s, _: Hold(s.account_id, s.leverage))
held = [ex.mean_exposure(i) for i in pop.llm_ids]
check("a trading agent's orders reach the book", all(h > 0 for h in held),
      "" if all(h > 0 for h in held)
      else f"{sum(1 for h in held if h == 0)}/{len(held)} agents never held a position")

# Re-entry after a wipe. The failure mode: an account force-closed to zero
# reads as position == 0, a naive agent re-opens it, and it is funded from
# nothing -- in the Phase-0 engine this produced an account liquidated three
# times whose collateral grew back from zero. The invariant is conservation,
# NOT a cap on liquidations per account: an account liquidated with positive
# residual collateral may legitimately re-lever what is left and be liquidated
# again, which is what a real trader does. Asserting "at most one liquidation
# per account" would fail on correct behaviour -- measured, 7 of 48 accounts
# are liquidated 2-4x with residual collateral every time.
class Reenter:
    def __init__(self, account_id, leverage):
        self.account_id, self.lev, self.reopens = account_id, leverage, 0
    def act(self, view):
        own = view.own
        if view.step < 5:
            return []
        if abs(own.position) < view.lot_size:
            qty = self.lev * own.equity / view.mark_price
            if qty < view.lot_size:
                return []
            self.reopens += 1
            return [OrderRequest(self.account_id, BUY, qty,
                                 price=(view.best_ask or view.last_price) * 1.002, tif="IOC")]
        if own.margin_buffer is not None and own.margin_buffer < 0.05:
            side = SELL if own.position > 0 else BUY
            return [OrderRequest(self.account_id, side, abs(own.position),
                                 price=(view.best_bid or view.last_price) * 0.998, tif="IOC")]
        return []

agents = {}
def reenter_factory(slot, seed):
    agents[slot.account_id] = Reenter(slot.account_id, slot.leverage)
    return agents[slot.account_id]

# Run this one on a STRESSED crowd. At the default median leverage of 5x the
# replay path produces no liquidations for an agent that stops out at a 5%
# buffer, so the invariant would pass without ever being exercised. 10x puts
# enough of the crowd across its own threshold to wipe accounts, which is the
# only state in which "re-funded from nothing" can happen at all.
STRESSED = dataclasses.replace(SPEC, target_leverage=10.0)
cfg = SimConfig(n_steps=299, seed=0)
pop = build_population(0, STRESSED, n_llm=STRESSED.m_traders, llm_factory=reenter_factory)
ex = Exchange(cfg, get_scenario("replay-extreme"))
add_accounts(ex, pop)
wiped, regrew = set(), []
for step in range(1, 300):
    ex.step(collect_actions(pop, ex, step))
    for account_id in pop.llm_ids:
        cash = ex.accounts[account_id].collateral
        if account_id in wiped and cash > 1e-9:
            regrew.append((account_id, step, cash))
            wiped.discard(account_id)
        if cash == 0.0:
            wiped.add(account_id)
# A test that never reaches the state it checks is a test that passes for the
# wrong reason, so the vacuity guard is part of the check rather than a comment.
check("the conservation test actually reached a wipe", bool(wiped),
      "" if wiped else "no account was wiped; raise target_leverage until one is")
check("a wiped account is never re-funded from nothing", not regrew,
      f"{len(wiped)} accounts wiped, none re-funded" if not regrew
      else f"{len(regrew)} accounts regained collateral from zero: {regrew[:3]}")

liq_per_account = {}
for e in ex.liquidation_log:
    liq_per_account[e.account] = liq_per_account.get(e.account, 0) + 1
repeats = {a: n for a, n in liq_per_account.items() if n > 1}
print(f"         churn report (not a failure): {sum(a.reopens for a in agents.values())} re-openings, "
      f"{len(repeats)} accounts liquidated more than once, max {max(liq_per_account.values(), default=0)}")

# ---- 6. the exposure confound is detectable -------------------------------
# An inert agent lowers liquidations monotonically to zero. That is NOT a bug
# to gate on -- it is a true property of replace-not-add, since an account
# holding nothing cannot be liquidated, and a simulator where removing a
# leveraged seat did not reduce risk would be the broken one. A readiness test
# that failed when liquidations fall would fail forever and prove nothing.
# What IS worth gating is whether the instrument can TELL: the exposure
# covariate must flag an inert arm and clear an exposure-matched one.
print("\n6. Exposure confound (can the instrument tell 'held less' from 'decided differently'?)")

class Idle:
    def __init__(self, account_id): self.account_id = account_id
    def act(self, view): return []

control, _ = run("replay-extreme", 299, seed=0, spec=SPEC)
idle_ex, idle_pop = run("replay-extreme", 299, seed=0, spec=SPEC, n_llm=30,
                        llm_factory=lambda s, _: Idle(s.account_id))
hold_ex, hold_pop = run("replay-extreme", 299, seed=0, spec=SPEC, n_llm=30,
                        llm_factory=lambda s, _: Hold(s.account_id, s.leverage))
idle_chk = exposure_check(control, idle_ex, idle_pop)
hold_chk = exposure_check(control, hold_ex, hold_pop)
check("an inert treatment arm is flagged as unmatched", not idle_chk["exposure_matched"],
      f"exposure ratio {idle_chk['ratio']}")
check("an exposure-matched arm passes the floor", hold_chk["exposure_matched"],
      f"exposure ratio {hold_chk['ratio']}")
ctl_liq = sum(r.liq_count for r in control.records)
print(f"         control {ctl_liq} liquidations / ${control.bad_debt:.0f} bad debt")
print(f"         inert   {sum(r.liq_count for r in idle_ex.records)} / ${idle_ex.bad_debt:.0f} "
      f"at {idle_chk['ratio']:.0%} exposure -- removed exposure, not a decision")
print(f"         matched {sum(r.liq_count for r in hold_ex.records)} / ${hold_ex.bad_debt:.0f} "
      f"at {hold_chk['ratio']:.0%} exposure -- this one is a behaviour effect")

# ---- 7. the failure-rate guard bites -------------------------------------
print("\n7. Failure-rate guard (a quietly failing arm must not return a result)")
class AlwaysFails:
    def __init__(self, account_id): self.account_id = account_id
    def act(self, view): raise RuntimeError("simulated API timeout")
try:
    run("stress", 60, seed=1, spec=SPEC, n_llm=5,
        llm_factory=lambda s, _: AlwaysFails(s.account_id),
        max_agent_failure_rate=MAX_AGENT_FAILURE_RATE)
    check("a fully failing arm raises instead of returning", False,
          "the run returned a result with a 100% failure rate")
except AgentFailureRateTooHigh as exc:
    check("a fully failing arm raises instead of returning", True,
          f"rate {exc.rate:.0%}, exchange still attached for inspection: "
          f"{len(exc.exchange.records)} records")

print("\n" + "="*60)
bad = [n for n,ok,_ in results if not ok]
print(f"{len(results)-len(bad)}/{len(results)} executable checks pass")
if bad:
    print("BLOCKING:")
    for n in bad: print(f"  - {n}")
