"""Collecting actions from traders, safely.

An LLM agent is a network call wearing a trader's clothes. It times out, it
returns prose where a list was expected, it occasionally hallucinates an order
for somebody else's account. The scripted bots never do any of that, so the
loop that drives them had no reason to defend against it -- and before this
module, one raised exception at minute 50 of 600 destroyed the whole run and
everything it had cost.

Two rules here, and the second matters more than the first:

  1. A failing agent must not take the run down with it. It is treated as
     having done nothing this step.

  2. A failing agent must not be SILENT. "Returned garbage" and "chose to hold"
     produce the same actions, so without a record they are the same event in
     the results. An experiment whose treatment arm quietly failed 30% of the
     time would report that LLM agents trade less than scripted ones, and
     nothing in the output would say otherwise. Every failure is recorded with
     its step, account, kind and detail, and `Population.failure_rate()` makes
     it awkward to ignore.

`on_error="raise"` turns rule 1 off, for tests and for debugging an agent.
"""

import math
from dataclasses import dataclass
from numbers import Real

from engine import CancelAll, OrderRequest


@dataclass(frozen=True)
class AgentFailure:
    step: int
    account_id: str
    kind: str          # see _validate for the list
    detail: str


def _bad_number(value, name, *, allow_none=False, positive=True):
    """Why `value` is not a usable number, or None if it is.

    An action can be the right TYPE and still carry a quantity of NaN, a
    string, or infinity -- which is exactly what an LLM produces when it
    half-parses its own output. Those reach the matching engine and kill the
    run: NaN raises inside the lot-size floor, a string raises on the first
    comparison. Checking them here means the run survives AND the record says
    which agent did it, which a try/except around the engine would not.
    """
    if value is None:
        return None if allow_none else f"{name} is None"
    if isinstance(value, bool) or not isinstance(value, Real):
        return f"{name} is {type(value).__name__}, expected a number"
    if not math.isfinite(float(value)):
        return f"{name} is {value}"
    if positive and float(value) <= 0:
        return f"{name} is {value}, expected a positive number"
    return None


def _validate(actions, account_id):
    """Return (kind, detail) for the first problem found, or (None, '')."""
    if actions is None:
        return None, ""
    if isinstance(actions, (str, bytes)) or not hasattr(actions, "__iter__"):
        return "not_a_list", f"act() returned {type(actions).__name__}, expected a list of actions"
    for action in actions:
        if not isinstance(action, (OrderRequest, CancelAll)):
            return "bad_action", f"act() returned a {type(action).__name__} among its actions"
        if action.account_id != account_id:
            # an agent may only trade its own slot; anything else would break
            # the replace-not-add design silently
            return "wrong_account", (f"act() returned an action for {action.account_id!r}, "
                                     f"but this agent holds {account_id!r}")
        if isinstance(action, OrderRequest):
            if action.side not in (1, -1):
                return "bad_value", f"side is {action.side!r}, expected 1 or -1"
            for detail in (_bad_number(action.qty, "qty"),
                           _bad_number(action.price, "price", allow_none=True),
                           _bad_number(action.ttl_steps, "ttl_steps", allow_none=True)):
                if detail:
                    return "bad_value", detail
    return None, ""


def collect_actions(population, exchange, step: int, on_error: str = "skip") -> list:
    """Ask every trader for its actions, containing and recording failures."""
    if on_error not in ("skip", "raise"):
        raise ValueError(f"on_error must be 'skip' or 'raise', got {on_error!r}")

    actions = []
    for trader in population.traders:
        account_id = trader.account_id
        population.turns[account_id] = population.turns.get(account_id, 0) + 1
        try:
            got = trader.act(exchange.view(account_id))
        except Exception as exc:                      # noqa: BLE001 - any agent fault
            population.failures.append(
                AgentFailure(step, account_id, "raised", f"{type(exc).__name__}: {exc}"))
            if on_error == "raise":
                raise
            continue

        kind, detail = _validate(got, account_id)
        if kind is not None:
            population.failures.append(AgentFailure(step, account_id, kind, detail))
            if on_error == "raise":
                raise TypeError(f"{account_id}: {detail}")
            continue

        if got:
            actions.extend(got)
    return actions
