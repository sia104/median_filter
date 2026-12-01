from __future__ import annotations

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT / ".adlc"))

from lifecycle import (  # noqa: E402
    ABANDONED,
    ESCALATED,
    PIPELINE_STATES,
    STATES,
    WAITING_USAGE,
    LifecycleError,
    LifecycleState,
    advance_lifecycle,
    lifecycle_from_dict,
    new_lifecycle,
    permitted_targets,
)

HAPPY_PATH = PIPELINE_STATES[1:]
NON_TERMINAL = tuple(state for state in PIPELINE_STATES if state != "closed")


def walk(*targets: str) -> LifecycleState:
    state = new_lifecycle("run")
    for target in targets:
        state = advance_lifecycle(state, target)
    return state


def reach(state_name: str) -> LifecycleState:
    """Reach a pipeline state along the happy path."""
    index = PIPELINE_STATES.index(state_name)
    return walk(*PIPELINE_STATES[1 : index + 1])


def test_section_8_state_set_is_complete() -> None:
    assert set(STATES) == {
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
        "waiting-usage",
        "escalated",
        "abandoned",
    }


def test_happy_path_reaches_closed() -> None:
    state = walk(*HAPPY_PATH)
    assert state.current_state == "closed"
    assert state.open is False
    assert state.next_permitted_states == ()


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("reviewing", "building"),
        ("evaluating", "building"),
        ("hardening", "building"),
        ("landing", "building"),
        ("awaiting-go", "intake"),
    ],
)
def test_required_failure_edges(source: str, target: str) -> None:
    state = advance_lifecycle(reach(source), target)
    assert state.current_state == target
    assert state.open is True


@pytest.mark.parametrize("source", NON_TERMINAL)
@pytest.mark.parametrize("side", [WAITING_USAGE, ESCALATED])
def test_any_state_suspends_and_resumes_to_its_prior_state(
    source: str, side: str
) -> None:
    suspended = advance_lifecycle(reach(source), side)
    assert suspended.current_state == side
    assert suspended.resume_target == source
    assert suspended.next_permitted_states[0] == source

    resumed = advance_lifecycle(suspended, source)
    assert resumed.current_state == source
    assert resumed.suspended_from == ()


@pytest.mark.parametrize("source", [*NON_TERMINAL, WAITING_USAGE, ESCALATED])
def test_any_state_can_be_abandoned(source: str) -> None:
    if source in (WAITING_USAGE, ESCALATED):
        start = advance_lifecycle(reach("building"), source)
    else:
        start = reach(source)
    abandoned = advance_lifecycle(start, ABANDONED)
    assert abandoned.current_state == ABANDONED
    assert abandoned.open is False
    assert abandoned.suspended_from == ()
    assert abandoned.next_permitted_states == ()


@pytest.mark.parametrize("terminal", ["closed", ABANDONED])
@pytest.mark.parametrize("target", [WAITING_USAGE, ESCALATED, ABANDONED, "building"])
def test_terminal_states_have_no_exits(terminal: str, target: str) -> None:
    state = walk(*HAPPY_PATH) if terminal == "closed" else walk(ABANDONED)
    with pytest.raises(LifecycleError, match="cannot transition"):
        advance_lifecycle(state, target)


def test_suspensions_nest_and_unwind_in_order() -> None:
    building = reach("building")
    waiting = advance_lifecycle(building, WAITING_USAGE)
    escalated = advance_lifecycle(waiting, ESCALATED)
    assert escalated.suspended_from == ("building", WAITING_USAGE)
    assert escalated.resume_target == WAITING_USAGE

    back_to_waiting = advance_lifecycle(escalated, WAITING_USAGE)
    assert back_to_waiting.current_state == WAITING_USAGE
    assert back_to_waiting.suspended_from == ("building",)
    back_to_building = advance_lifecycle(back_to_waiting, "building")
    assert back_to_building.current_state == "building"
    assert back_to_building.suspended_from == ()


@pytest.mark.parametrize("side", [WAITING_USAGE, ESCALATED])
def test_suspended_state_resumes_only_to_prior_state(side: str) -> None:
    suspended = advance_lifecycle(reach("reviewing"), side)
    for target in ("evaluating", "intake", "landed", "closed"):
        with pytest.raises(LifecycleError, match="cannot transition"):
            advance_lifecycle(suspended, target)


@pytest.mark.parametrize(
    ("source", "target"),
    [
        ("intake", "planning"),
        ("planning", "building"),
        ("building", "landing"),
        ("ci", "human-review"),
        ("reviewing", "landed"),
        ("landing", "closed"),
        ("landed", "building"),
        ("building", "intake"),
    ],
)
def test_invalid_edges_are_rejected(source: str, target: str) -> None:
    if source not in STATES:
        with pytest.raises(LifecycleError, match="unknown lifecycle state"):
            permitted_targets(source)
        return
    with pytest.raises(LifecycleError, match="cannot transition"):
        advance_lifecycle(reach(source), target)


def test_round_trip_and_replay_validation() -> None:
    state = walk("awaiting-go", WAITING_USAGE)
    assert lifecycle_from_dict(state.as_dict()) == state

    skipped = state.as_dict() | {"history": ["intake", "planning"]}
    with pytest.raises(LifecycleError, match="invalid lifecycle history"):
        lifecycle_from_dict(skipped)

    wrong_stack = state.as_dict() | {"suspended_from": ["building"]}
    with pytest.raises(LifecycleError, match="suspension stack"):
        lifecycle_from_dict(wrong_stack)

    wrong_next = state.as_dict() | {"next_permitted_states": ["planning"]}
    with pytest.raises(LifecycleError, match="next states"):
        lifecycle_from_dict(wrong_next)

    wrong_open = walk(ABANDONED).as_dict() | {"open": True}
    with pytest.raises(LifecycleError, match="open state"):
        lifecycle_from_dict(wrong_open)

    unknown = state.as_dict() | {"current_state": "merge"}
    with pytest.raises(LifecycleError, match="unknown state"):
        lifecycle_from_dict(unknown)


def test_resume_never_skips_ahead() -> None:
    suspended = advance_lifecycle(reach("awaiting-go"), ESCALATED)
    assert suspended.next_permitted_states == ("awaiting-go", WAITING_USAGE, ABANDONED)


def test_suspension_preserves_the_visit_and_fresh_entry_starts_a_new_one() -> None:
    awaiting = reach("awaiting-go")
    after_pause = walk(
        "awaiting-go", WAITING_USAGE, "awaiting-go", ESCALATED, "awaiting-go"
    )
    assert after_pause.visit == awaiting.visit
    re_entered = walk("awaiting-go", "intake", "awaiting-go")
    assert re_entered.visit != awaiting.visit
    nested = walk("awaiting-go", ESCALATED, WAITING_USAGE, ESCALATED)
    assert nested.visit == walk("awaiting-go", ESCALATED).visit
