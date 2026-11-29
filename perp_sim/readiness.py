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

Three things it cannot test, because they are decisions rather than code: which
outcome metric is pre-registered, whether agents should take maker slots, and
whether anyone other than the author has reviewed the model.
"""

import os
import sys, time, statistics as st
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from run import run
from population import PopulationSpec, make_scripted, build_population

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
per_full = calls["n"] * (SPEC.m_traders / 10)
print(f"         {calls['n']:,} agent calls with n_llm=10; a full swap would be {per_full:,.0f}")
print(f"         harness overhead {el:.2f}s per run (excludes any API time)")
for sec, cost in ((1.0, 0.002), (0.5, 0.001)):
    print(f"         at {sec}s and ${cost}/call: one n_llm=10 run = {calls['n']*sec/60:.0f} min, ${calls['n']*cost:.2f}")
check("cost per run is measurable", True)

# ---- 4. determinism -------------------------------------------------------
print("\n4. Reproducibility")
a,_ = run("stress", 200, seed=7, spec=SPEC); b,_ = run("stress", 200, seed=7, spec=SPEC)
check("same seed gives identical records",
      [r.last_price for r in a.records] == [r.last_price for r in b.records])

print("\n" + "="*60)
bad = [n for n,ok,_ in results if not ok]
print(f"{len(results)-len(bad)}/{len(results)} executable checks pass")
if bad:
    print("BLOCKING:")
    for n in bad: print(f"  - {n}")
