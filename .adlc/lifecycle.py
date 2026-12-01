"""Deterministic ASF V1 run state machine (specification section 8).

The machine is pure: it knows which edges exist and how suspension and resume
work. Whether a permitted edge may actually be taken is decided by the evidence
layer from executed facts.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

PIPELINE_STATES = (
    "intake",
    "awaiting-go",
    "planning",
    "sealing",
    "building",
    "reviewing",
    "evaluating",
    "hardening",
    "landing",
    "landed",
    "learning",
    "closed",
)
WAITING_USAGE = "waiting-usage"
ESCALATED = "escalated"
ABANDONED = "abandoned"
SUSPENDED_STATES = (WAITING_USAGE, ESCALATED)
TERMINAL_STATES = ("closed", ABANDONED)
STATES = (*PIPELINE_STATES, WAITING_USAGE, ESCALATED, ABANDONED)
INITIAL_STATE = "intake"

# Pipeline edges, including the required failure edges of section 8.
PIPELINE_TRANSITIONS: dict[str, tuple[str, ...]] = {
    "intake": ("awaiting-go",),
    "awaiting-go": ("planning", "intake"),
    "planning": ("sealing",),
    "sealing": ("building",),
    "building": ("reviewing",),
    "reviewing": ("evaluating", "building"),
    "evaluating": ("hardening", "building"),
    "hardening": ("landing", "building"),
    "landing": ("landed", "building"),
    "landed": ("learning",),
    "learning": ("closed",),
    "closed": (),
}
FAILURE_EDGES = frozenset(
    {
        ("reviewing", "building"),
        ("evaluating", "building"),
        ("hardening", "building"),
        ("landing", "building"),
        ("awaiting-go", "intake"),
    }
)


class LifecycleError(ValueError):
    """Raised when a lifecycle state or transition is invalid."""


@dataclass(frozen=True)
class LifecycleState:
    active_run_id: str
    current_state: str
    history: tuple[str, ...]
    suspended_from: tuple[str, ...]

    @property
    def open(self) -> bool:
        return self.current_state not in TERMINAL_STATES

    @property
    def next_permitted_states(self) -> tuple[str, ...]:
        return permitted_targets(self.current_state, self.suspended_from)

    @property
    def resume_target(self) -> str | None:
        if self.current_state in SUSPENDED_STATES and self.suspended_from:
            return self.suspended_from[-1]
        return None

    @property
    def visit(self) -> int:
        """Identify the current visit to the current state.

        A visit starts when the state is entered by a pipeline, failure or
        suspension edge. Resuming from waiting-usage or escalated continues the
        visit that was suspended, so decisions given before a suspension stay
        valid after it.
        """
        path = (*self.history, self.current_state)
        replay = new_lifecycle(self.active_run_id)
        entry = 0
        suspended_entries: list[int] = []
        for index, target in enumerate(path[1:], start=1):
            resuming = (
                replay.current_state in SUSPENDED_STATES
                and target == replay.resume_target
            )
            if resuming:
                entry = suspended_entries.pop()
            elif target in SUSPENDED_STATES:
                suspended_entries.append(entry)
                entry = index
            else:
                if target == ABANDONED:
                    suspended_entries.clear()
                entry = index
            replay = apply_transition(replay, target)
        return entry

    def as_dict(self) -> dict[str, Any]:
        return {
            "active_run_id": self.active_run_id,
            "current_state": self.current_state,
            "history": list(self.history),
            "suspended_from": list(self.suspended_from),
            "next_permitted_states": list(self.next_permitted_states),
            "open": self.open,
        }


def permitted_targets(
    current: str, suspended_from: tuple[str, ...] = ()
) -> tuple[str, ...]:
    if current not in STATES:
        raise LifecycleError(f"unknown lifecycle state: {current}")
    if current in TERMINAL_STATES:
        return ()
    if current in SUSPENDED_STATES:
        if not suspended_from:
            raise LifecycleError(f"{current} has no prior state to resume")
        targets = [suspended_from[-1]]
    else:
        targets = list(PIPELINE_TRANSITIONS[current])
    for side in SUSPENDED_STATES:
        if side != current:
            targets.append(side)
    targets.append(ABANDONED)
    return tuple(dict.fromkeys(targets))


def new_lifecycle(run_id: str) -> LifecycleState:
    return LifecycleState(run_id, INITIAL_STATE, (), ())


def apply_transition(state: LifecycleState, target: str) -> LifecycleState:
    """Return the state after taking one permitted edge."""
    permitted = state.next_permitted_states
    if target not in permitted:
        raise LifecycleError(
            f"cannot transition from {state.current_state} to {target}; "
            f"permitted: {', '.join(permitted) or 'none'}"
        )
    stack = state.suspended_from
    if state.current_state in SUSPENDED_STATES and target == state.resume_target:
        stack = stack[:-1]
    elif target in SUSPENDED_STATES:
        stack = (*stack, state.current_state)
    elif target == ABANDONED:
        stack = ()
    return LifecycleState(
        active_run_id=state.active_run_id,
        current_state=target,
        history=(*state.history, state.current_state),
        suspended_from=stack,
    )


def advance_lifecycle(state: LifecycleState, target: str) -> LifecycleState:
    validate_lifecycle(state)
    next_state = apply_transition(state, target)
    validate_lifecycle(next_state)
    return next_state


def lifecycle_from_dict(value: object) -> LifecycleState:
    if not isinstance(value, dict):
        raise LifecycleError("malformed lifecycle state")
    try:
        state = LifecycleState(
            active_run_id=value["active_run_id"],
            current_state=value["current_state"],
            history=tuple(value["history"]),
            suspended_from=tuple(value["suspended_from"]),
        )
        recorded_open = value["open"]
    except (KeyError, TypeError) as error:
        raise LifecycleError("malformed lifecycle state") from error
    validate_lifecycle(state, value.get("next_permitted_states"))
    if recorded_open is not state.open:
        raise LifecycleError("lifecycle open state does not match its current state")
    return state


def validate_lifecycle(
    state: LifecycleState, recorded_next: object | None = None
) -> None:
    """Replay the full history and require it to reproduce the recorded state."""
    if not isinstance(state.active_run_id, str) or not state.active_run_id:
        raise LifecycleError("active run ID is required")
    for label, values in (
        ("current state", (state.current_state,)),
        ("history", state.history),
        ("suspended_from", state.suspended_from),
    ):
        unknown = [item for item in values if item not in STATES]
        if unknown:
            raise LifecycleError(f"{label} contains an unknown state: {unknown[0]}")
    path = (*state.history, state.current_state)
    if path[0] != INITIAL_STATE:
        raise LifecycleError(f"lifecycle history must begin with {INITIAL_STATE}")
    replay = new_lifecycle(state.active_run_id)
    for target in path[1:]:
        try:
            replay = apply_transition(replay, target)
        except LifecycleError as error:
            raise LifecycleError(
                f"invalid lifecycle history transition: {replay.current_state} "
                f"to {target}"
            ) from error
    if replay != state:
        raise LifecycleError("lifecycle suspension stack does not match its history")
    if recorded_next is not None:
        if not isinstance(recorded_next, list):
            raise LifecycleError("recorded next states must be an array")
        if tuple(recorded_next) != state.next_permitted_states:
            raise LifecycleError("recorded next states do not match the state machine")
