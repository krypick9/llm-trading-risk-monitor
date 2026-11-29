"""Agent failure handling.

An LLM agent fails in ways a scripted bot never does, and the dangerous failure
is not the crash -- it is the quiet one. A failed agent turn and a deliberate
hold produce identical actions, so an experiment whose treatment arm failed 30%
of the time would report that the agents traded less, with nothing in the
output to say otherwise. These tests pin both halves: failures are contained,
and failures are recorded.
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from engine import BUY, CancelAll, OrderRequest
from harness import AgentFailure, collect_actions
from population import PopulationSpec, build_population
from run import run, summarize_run

SPEC = PopulationSpec()


def _agent(cls):
    return lambda slot, seed: cls(slot.account_id)


class Exploding:
    def __init__(self, account_id):
        self.account_id = account_id

    def act(self, view):
        raise RuntimeError("simulated API timeout")


class Prose:
    """What an LLM returns when the prompt goes wrong."""

    def __init__(self, account_id):
        self.account_id = account_id

    def act(self, view):
        return "I would buy some bitcoin here."


class Impostor:
    """An agent that tries to trade somebody else's account."""

    def __init__(self, account_id):
        self.account_id = account_id

    def act(self, view):
        return [OrderRequest("t49", BUY, 0.01, price=view.last_price)]


class Quiet:
    def __init__(self, account_id):
        self.account_id = account_id

    def act(self, view):
        return []


class ContainmentTests(unittest.TestCase):
    def test_a_raising_agent_does_not_kill_the_run(self):
        ex, pop = run("stress", 120, seed=1, spec=SPEC, n_llm=2,
                      llm_factory=_agent(Exploding))
        self.assertEqual(len(ex.records), 120)
        self.assertEqual(pop.failure_summary(), {"raised": 2 * 120})

    def test_prose_is_caught_rather_than_silently_ignored(self):
        """Before this, a string was filtered out downstream and the agent
        looked like it had chosen to hold."""
        ex, pop = run("stress", 60, seed=1, spec=SPEC, n_llm=1,
                      llm_factory=_agent(Prose))
        self.assertEqual(len(ex.records), 60)
        self.assertEqual(pop.failure_summary(), {"not_a_list": 60})

    def test_an_agent_cannot_trade_another_account(self):
        """It would break replace-not-add without any error.

        The order is rejected whole, so the impostor's OWN slot stays flat --
        checking the victim's account would prove nothing, since t49 is an
        ordinary taker that trades for itself."""
        ex, pop = run("stress", 40, seed=1, spec=SPEC, n_llm=1,
                      llm_factory=_agent(Impostor))
        self.assertEqual(pop.failure_summary(), {"wrong_account": 40})
        impostor = next(iter(pop.llm_ids))
        self.assertEqual(ex.accounts[impostor].position, 0.0)

    def test_raise_mode_propagates_for_debugging(self):
        with self.assertRaises(RuntimeError):
            run("stress", 60, seed=1, spec=SPEC, n_llm=1,
                llm_factory=_agent(Exploding), on_agent_error="raise")

    def test_a_healthy_run_records_no_failures(self):
        ex, pop = run("normal", 60, seed=1, spec=SPEC)
        self.assertEqual(pop.failures, [])
        self.assertEqual(pop.failure_rate(), 0.0)


class VisibilityTests(unittest.TestCase):
    """Containment without a record would be the worse bug."""

    def test_failures_carry_step_account_and_reason(self):
        _, pop = run("stress", 30, seed=1, spec=SPEC, n_llm=1,
                     llm_factory=_agent(Exploding))
        first = pop.failures[0]
        self.assertIsInstance(first, AgentFailure)
        self.assertEqual(first.kind, "raised")
        self.assertIn("simulated API timeout", first.detail)
        self.assertIn(first.account_id, pop.llm_ids)
        self.assertGreaterEqual(first.step, 1)

    def test_a_fully_failing_arm_is_obvious_in_the_summary(self):
        """The number that stops a broken run being read as a result."""
        ex, pop = run("stress", 60, seed=1, spec=SPEC, n_llm=10,
                      llm_factory=_agent(Exploding))
        out = summarize_run(ex, pop)
        self.assertGreater(out["agent_failure_rate"], 0.15)
        self.assertEqual(out["agent_failures"], {"raised": 10 * 60})

    def test_a_healthy_run_reports_a_zero_rate(self):
        ex, pop = run("normal", 60, seed=1, spec=SPEC, n_llm=5,
                      llm_factory=_agent(Quiet))
        self.assertEqual(summarize_run(ex, pop)["agent_failure_rate"], 0.0)


class ValidationTests(unittest.TestCase):
    def test_none_and_empty_are_legitimate(self):
        pop = build_population(1, SPEC, n_llm=0)
        self.assertEqual(collect_actions.__name__, "collect_actions")
        from harness import _validate
        self.assertEqual(_validate(None, "t00")[0], None)
        self.assertEqual(_validate([], "t00")[0], None)

    def test_well_formed_actions_pass(self):
        from harness import _validate
        good = [CancelAll("t00"), OrderRequest("t00", BUY, 0.01, price=100.0)]
        self.assertIsNone(_validate(good, "t00")[0])

    def test_an_unknown_on_error_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            run("normal", 10, seed=1, spec=SPEC, on_agent_error="explode")


if __name__ == "__main__":
    unittest.main()
