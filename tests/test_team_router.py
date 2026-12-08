"""Routing policy for engineering-team work items, with no I/O."""

from __future__ import annotations

from leo.team.models import ItemKind, ItemSource, ItemState, Priority, TeamItem
from leo.team.router import RouteAction, decide, next_round


def _item(**overrides) -> TeamItem:
    values = {
        "id": "team_1",
        "source": ItemSource.GITHUB,
        "external_key": "shoaibyazdani/leo-agent#212",
        "kind": ItemKind.PR_REVIEW,
        "state": ItemState.NEW,
    }
    values.update(overrides)
    return TeamItem(**values)


def test_new_pull_request_goes_to_review():
    route = decide(_item())
    assert route.action is RouteAction.REVIEW
    assert route.role == "reviewer"


def test_new_issue_goes_to_triage():
    route = decide(_item(kind=ItemKind.ISSUE_FIX))
    assert route.action is RouteAction.TRIAGE
    assert route.role == "triage"


def test_triaged_issue_goes_to_a_fixer():
    route = decide(_item(kind=ItemKind.ISSUE_FIX, state=ItemState.TRIAGED))
    assert route.action is RouteAction.FIX
    assert route.role == "fixer"
    assert route.reuse_fixer is False


def test_changes_requested_reuses_the_same_fixer():
    route = decide(
        _item(
            state=ItemState.CHANGES_REQUESTED,
            fixer_agent_id="agent_7f",
            round=1,
        )
    )
    assert route.action is RouteAction.FIX
    assert route.reuse_fixer is True
    assert route.round == 1


def test_a_gone_fixer_is_not_reused():
    route = decide(
        _item(state=ItemState.CHANGES_REQUESTED, fixer_agent_id="agent_7f"),
        fixer_available=False,
    )
    assert route.action is RouteAction.FIX
    assert route.reuse_fixer is False


def test_review_verdicts_drive_the_next_step():
    reviewing = _item(state=ItemState.REVIEWING, fixer_agent_id="agent_7f")
    assert decide(reviewing, review_verdict="changes_requested").action is RouteAction.FIX
    assert decide(reviewing, review_verdict="approved").action is RouteAction.VERIFY
    assert decide(reviewing).action is RouteAction.IGNORE


def test_new_comment_on_reviewed_pr_routes_back_to_the_fixer():
    route = decide(
        _item(state=ItemState.REVIEWING, fixer_agent_id="agent_7f", head_sha="aaa"),
        new_signal=True,
    )
    assert route.action is RouteAction.FIX
    assert route.reuse_fixer is True


def test_fixer_push_triggers_re_review():
    route = decide(
        _item(
            state=ItemState.FIXING,
            fixer_agent_id="agent_7f",
            head_sha="new",
            reviewed_sha="old",
        )
    )
    assert route.action is RouteAction.REVIEW


def test_fixer_still_working_is_left_alone():
    route = decide(
        _item(state=ItemState.FIXING, fixer_agent_id="agent_7f", head_sha="same", reviewed_sha="same")
    )
    assert route.action is RouteAction.IGNORE


def test_approved_items_move_to_verify_then_merge():
    assert decide(_item(state=ItemState.VERIFYING)).action is RouteAction.VERIFY
    assert decide(_item(state=ItemState.APPROVED)).action is RouteAction.MERGE
    assert decide(_item(state=ItemState.MERGE_READY)).action is RouteAction.MERGE


def test_round_cap_escalates_instead_of_looping():
    route = decide(_item(state=ItemState.CHANGES_REQUESTED, round=3), max_rounds=3)
    assert route.action is RouteAction.ESCALATE
    assert "cap" in route.reason


def test_high_priority_blocked_item_escalates():
    assert decide(_item(state=ItemState.BLOCKED, priority=Priority.P0)).action is RouteAction.ESCALATE
    assert decide(_item(state=ItemState.BLOCKED, priority=Priority.P3)).action is RouteAction.IGNORE


def test_terminal_items_never_route():
    assert decide(_item(state=ItemState.MERGED)).action is RouteAction.IGNORE
    assert decide(_item(state=ItemState.CLOSED)).action is RouteAction.IGNORE


def test_next_round_counts_refixes():
    assert next_round(_item(state=ItemState.NEW)) == 1
    assert next_round(_item(state=ItemState.CHANGES_REQUESTED, round=1)) == 2
