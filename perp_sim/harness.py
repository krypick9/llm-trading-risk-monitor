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

from dataclasses import dataclass

from engine import CancelAll, OrderRequest


@dataclass(frozen=True)
class AgentFailure:
    step: int
    account_id: str
    kind: str          # "raised" | "not_a_list" | "bad_action" | "wrong_account"
    detail: str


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
    return None, ""


def collect_actions(population, exchange, step: int, on_error: str = "skip") -> list:
    """Ask every trader for its actions, containing and recording failures."""
    if on_error not in ("skip", "raise"):
        raise ValueError(f"on_error must be 'skip' or 'raise', got {on_error!r}")

    actions = []
    for trader in population.traders:
        account_id = trader.account_id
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
