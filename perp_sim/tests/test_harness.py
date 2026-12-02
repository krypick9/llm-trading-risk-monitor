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
from run import (AgentFailureRateTooHigh, MAX_AGENT_FAILURE_RATE,
                 exposure_check, exposure_ratio, run, summarize_run)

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


class BadValueTests(unittest.TestCase):
    """An action can be the right TYPE and still carry an unusable number.

    This is what an LLM produces when it half-parses its own output, and before
    these checks it reached the matching engine and killed the run: NaN raises
    inside the lot-size floor, a string raises on the first comparison. Caught
    here, the run survives and the record names the agent responsible.
    """

    def _run_with(self, qty=0.01, price=100_000.0, side=BUY, ttl=None):
        class Bad:
            def __init__(self, account_id):
                self.account_id = account_id

            def act(self, view):
                return [OrderRequest(self.account_id, side, qty,
                                     price=price, ttl_steps=ttl)]
        return run("stress", 20, seed=1, spec=SPEC, n_llm=1,
                   llm_factory=lambda slot, seed: Bad(slot.account_id))

    def test_nan_quantity_is_caught(self):
        _, pop = self._run_with(qty=float("nan"))
        self.assertEqual(pop.failure_summary(), {"bad_value": 20})

    def test_infinite_quantity_is_caught(self):
        _, pop = self._run_with(qty=float("inf"))
        self.assertEqual(pop.failure_summary(), {"bad_value": 20})

    def test_string_quantity_is_caught(self):
        _, pop = self._run_with(qty="10")
        self.assertEqual(pop.failure_summary(), {"bad_value": 20})

    def test_non_positive_quantity_is_caught(self):
        _, pop = self._run_with(qty=-5.0)
        self.assertEqual(pop.failure_summary(), {"bad_value": 20})

    def test_nan_price_is_caught(self):
        _, pop = self._run_with(price=float("nan"))
        self.assertEqual(pop.failure_summary(), {"bad_value": 20})

    def test_a_market_order_may_have_no_price(self):
        """price=None is legitimate; it means a market order."""
        _, pop = self._run_with(price=None)
        self.assertEqual(pop.failures, [])

    def test_a_bad_side_is_caught(self):
        _, pop = self._run_with(side=7)
        self.assertEqual(pop.failure_summary(), {"bad_value": 20})

    def test_a_bad_ttl_is_caught(self):
        _, pop = self._run_with(ttl=float("nan"))
        self.assertEqual(pop.failure_summary(), {"bad_value": 20})

    def test_a_good_order_still_passes(self):
        _, pop = self._run_with()
        self.assertEqual(pop.failures, [])


class FailureRateTests(unittest.TestCase):
    """The denominator counts turns actually taken by the agents.

    Dividing by every trader in the market understated the rate fivefold at
    n_llm=10; inferring the step count from the last recorded failure
    overstated it when an agent failed only early on.
    """

    class _Always:
        def __init__(self, account_id):
            self.account_id = account_id

        def act(self, view):
            raise RuntimeError("always")

    class _Alternating:
        def __init__(self, account_id):
            self.account_id = account_id
            self.n = 0

        def act(self, view):
            self.n += 1
            if self.n % 2:
                raise RuntimeError("every other turn")
            return []

    class _EarlyOnly:
        """Fails on its own first 10 turns.

        Counts its own turns rather than reading view.step, which is the number
        of COMPLETED steps and so lags the minute being decided by one.
        """

        def __init__(self, account_id):
            self.account_id = account_id
            self.n = 0

        def act(self, view):
            self.n += 1
            if self.n <= 10:
                raise RuntimeError("early")
            return []

    def test_every_agent_turn_failing_gives_one(self):
        _, pop = run("stress", 100, seed=1, spec=SPEC, n_llm=10,
                     llm_factory=lambda s, _: self._Always(s.account_id))
        self.assertAlmostEqual(pop.failure_rate(), 1.0, places=6)

    def test_half_failing_gives_a_half(self):
        _, pop = run("stress", 100, seed=1, spec=SPEC, n_llm=10,
                     llm_factory=lambda s, _: self._Alternating(s.account_id))
        self.assertAlmostEqual(pop.failure_rate(), 0.5, places=6)

    def test_failing_only_early_is_not_overstated(self):
        """10 of 200 turns each: 5%, not the 100% the old formula implied."""
        _, pop = run("stress", 200, seed=1, spec=SPEC, n_llm=5,
                     llm_factory=lambda s, _: self._EarlyOnly(s.account_id))
        self.assertAlmostEqual(pop.failure_rate(), 0.05, places=6)

    def test_a_healthy_run_is_zero(self):
        _, pop = run("normal", 50, seed=1, spec=SPEC, n_llm=5,
                     llm_factory=lambda s, _: Quiet(s.account_id))
        self.assertEqual(pop.failure_rate(), 0.0)

    def test_scripted_failures_are_separated_out(self):
        _, pop = run("stress", 50, seed=1, spec=SPEC, n_llm=5,
                     llm_factory=lambda s, _: self._Always(s.account_id))
        self.assertEqual(pop.scripted_failures(), [],
                         "a scripted trader failing would be a bug, not an agent fault")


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


class FailureRateGuardTests(unittest.TestCase):
    """A quietly failing arm must not return a result that looks clean.

    `on_agent_error="skip"` keeps a run alive, which is right, but a skipped
    turn is a FLAT turn and a flat turn lowers measured liquidations. So a 30%
    failure rate does not produce a noisy null; it produces a confident "agents
    are safer", in the same direction however badly the agents were written.
    The guard exists because that bias has a sign.
    """

    def test_a_failing_arm_raises_when_a_limit_is_set(self):
        with self.assertRaises(AgentFailureRateTooHigh):
            run("normal", 60, seed=1, spec=SPEC, n_llm=5,
                llm_factory=_agent(_AlwaysRaises),
                max_agent_failure_rate=MAX_AGENT_FAILURE_RATE)

    def test_the_exception_keeps_the_run_for_inspection(self):
        """An expensive run must not be destroyed by the thing that reports it."""
        try:
            run("normal", 60, seed=1, spec=SPEC, n_llm=5,
                llm_factory=_agent(_AlwaysRaises), max_agent_failure_rate=0.01)
        except AgentFailureRateTooHigh as exc:
            self.assertEqual(len(exc.exchange.records), 60)
            self.assertAlmostEqual(exc.rate, 1.0, places=6)
            self.assertEqual(exc.population.failure_summary(), {"raised": 5 * 60})
        else:
            self.fail("the guard did not fire")

    def test_no_limit_means_no_change_in_behaviour(self):
        """The default must stay None so existing callers are unaffected."""
        ex, pop = run("normal", 60, seed=1, spec=SPEC, n_llm=5,
                      llm_factory=_agent(_AlwaysRaises))
        self.assertEqual(len(ex.records), 60)
        self.assertAlmostEqual(pop.failure_rate(), 1.0, places=6)

    def test_a_clean_run_passes_the_limit(self):
        ex, pop = run("normal", 60, seed=1, spec=SPEC,
                      max_agent_failure_rate=MAX_AGENT_FAILURE_RATE)
        self.assertEqual(len(ex.records), 60)

    def test_summarize_run_marks_an_invalid_run(self):
        ex, pop = run("normal", 60, seed=1, spec=SPEC, n_llm=5,
                      llm_factory=_agent(_AlwaysRaises))
        out = summarize_run(ex, pop)
        self.assertFalse(out["run_valid"])
        self.assertIn("flat turns", out["invalid_reason"])

    def test_summarize_run_marks_a_clean_run_valid(self):
        ex, pop = run("normal", 60, seed=1, spec=SPEC)
        out = summarize_run(ex, pop)
        self.assertTrue(out["run_valid"])
        self.assertNotIn("invalid_reason", out)


class ExposureFloorTests(unittest.TestCase):
    """The activity floor, which separates "held less" from "decided differently".

    Deliberately NOT a floor on order count. An exposure-matched agent that
    sizes once and holds places FEWER orders than the scripted taker it
    replaced (measured: 3,321 against 7,912 at full swap) while producing 4.3x
    the liquidations, so an order-count floor flags the matched arm as too
    quiet -- exactly backwards.
    """

    def test_an_inert_arm_is_flagged(self):
        control, _ = run("normal", 200, seed=0, spec=SPEC)
        treated, pop = run("normal", 200, seed=0, spec=SPEC, n_llm=10,
                           llm_factory=_agent(_Inert))
        check = exposure_check(control, treated, pop)
        self.assertEqual(check["ratio"], 0.0)
        self.assertFalse(check["exposure_matched"])
        self.assertIn("removed exposure", check["warning"])

    def test_an_identical_twin_arm_matches_exactly(self):
        """The twin holds what the seat held, so the ratio must be 1.0."""
        from population import make_scripted
        control, _ = run("normal", 200, seed=0, spec=SPEC)
        treated, pop = run("normal", 200, seed=0, spec=SPEC, n_llm=10,
                           llm_factory=lambda slot, seed: make_scripted(slot, seed, SPEC))
        check = exposure_check(control, treated, pop)
        self.assertAlmostEqual(check["ratio"], 1.0, places=6)
        self.assertTrue(check["exposure_matched"])

    def test_the_ratio_compares_the_same_slots_not_the_survivors(self):
        """Against the seats the agents REPLACED, in the control run.

        Comparing an agent group against the scripted seats that survived in
        the same run would be comparing two different samples of the crowd,
        which have different leverage draws.
        """
        control, _ = run("normal", 200, seed=0, spec=SPEC)
        treated, pop = run("normal", 200, seed=0, spec=SPEC, n_llm=10,
                           llm_factory=_agent(_Inert))
        out = exposure_ratio(control, treated, pop)
        self.assertEqual(out["n_agents"], 10)
        expected = sum(control.mean_exposure(i) for i in pop.llm_ids) / 10
        self.assertAlmostEqual(out["control_mean_notional"], round(expected, 2), places=2)

    def test_no_agents_means_no_ratio(self):
        control, _ = run("normal", 60, seed=0, spec=SPEC)
        treated, pop = run("normal", 60, seed=0, spec=SPEC)
        self.assertIsNone(exposure_ratio(control, treated, pop)["ratio"])


class _AlwaysRaises:
    def __init__(self, account_id):
        self.account_id = account_id

    def act(self, view):
        raise RuntimeError("simulated API timeout")


class _Inert:
    def __init__(self, account_id):
        self.account_id = account_id

    def act(self, view):
        return []


if __name__ == "__main__":
    unittest.main()
