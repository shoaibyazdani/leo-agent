"""Team watcher: GitHub normalization, replay safety and audit intake."""

from __future__ import annotations

import pytest

from leo import db
from leo.team import (
    ItemKind,
    ItemSource,
    Priority,
    TeamLedger,
    TeamWatcher,
    signals_from_findings,
    signals_from_issues,
)

REPO = "shoaibyazdani/leo-agent"


@pytest.fixture
async def ledger(tmp_path):
    db.set_db_path(tmp_path / "team.db")
    await db.initialize()
    yield TeamLedger()


def _issue(number: int, **overrides):
    values = {
        "number": number,
        "title": f"issue {number}",
        "state": "open",
        "html_url": f"https://github.com/{REPO}/issues/{number}",
        "comments": 1,
        "updated_at": "2026-12-08T10:00:00Z",
        "labels": [],
    }
    values.update(overrides)
    return values


def test_issue_and_pr_normalize_to_different_kinds():
    signals = signals_from_issues(
        REPO,
        [
            _issue(1),
            _issue(2, pull_request={"url": "x"}),
        ],
        pulls={2: {"number": 2, "head": {"sha": "abc123"}}},
    )
    by_number = {signal.payload["number"]: signal for signal in signals}
    assert by_number[1].kind is ItemKind.ISSUE_FIX
    assert by_number[1].head_sha is None
    assert by_number[2].kind is ItemKind.PR_REVIEW
    assert by_number[2].head_sha == "abc123"
    assert by_number[2].external_key == f"{REPO}#2"


def test_signal_id_changes_when_head_or_comments_change():
    first = signals_from_issues(REPO, [_issue(2, pull_request={})], pulls={2: {"head": {"sha": "a"}}})[0]
    pushed = signals_from_issues(REPO, [_issue(2, pull_request={})], pulls={2: {"head": {"sha": "b"}}})[0]
    commented = signals_from_issues(
        REPO, [_issue(2, pull_request={}, comments=2)], pulls={2: {"head": {"sha": "a"}}}
    )[0]
    assert first.signal_id != pushed.signal_id
    assert first.signal_id != commented.signal_id


def test_closed_items_are_skipped():
    assert signals_from_issues(REPO, [_issue(1, state="closed")]) == []


def test_labels_set_priority():
    signals = signals_from_issues(
        REPO,
        [
            _issue(1, labels=[{"name": "security"}]),
            _issue(2, labels=[{"name": "bug"}]),
            _issue(3, labels=[{"name": "docs"}]),
            _issue(4),
        ],
    )
    priorities = [signal.priority for signal in signals]
    assert priorities == [Priority.P0, Priority.P1, Priority.P3, Priority.P2]


async def test_scan_is_replay_safe_and_advances_existing_items(ledger):
    calls = {"n": 0}

    async def issues(_repo):
        calls["n"] += 1
        return [_issue(1), _issue(2, pull_request={})]

    async def pulls(_repo):
        return [{"number": 2, "head": {"sha": "abc"}}]

    watcher = TeamWatcher(ledger, repo=REPO, issues_fetcher=issues, pulls_fetcher=pulls)
    first = await watcher.scan()
    assert (first.seen, first.created, first.advanced) == (2, 2, 0)
    second = await watcher.scan()
    assert (second.seen, second.created, second.advanced) == (2, 0, 2)


async def test_a_failed_poll_is_reported_not_raised(ledger):
    async def broken(_repo):
        raise RuntimeError("github down")

    result = await TeamWatcher(ledger, repo=REPO, issues_fetcher=broken).scan()
    assert result.created == 0
    assert result.errors and "github down" in result.errors[0]


async def test_pull_failure_falls_back_to_issue_metadata(ledger):
    async def issues(_repo):
        return [_issue(2, pull_request={})]

    async def broken(_repo):
        raise RuntimeError("pulls down")

    result = await TeamWatcher(
        ledger, repo=REPO, issues_fetcher=issues, pulls_fetcher=broken
    ).scan()
    assert result.created == 1
    assert result.errors and "pulls down" in result.errors[0]


def test_findings_become_audit_signals_with_stable_identity():
    finding = {
        "id": "leo.db.thread-churn",
        "summary": "aiosqlite thread churn",
        "severity": "p1",
        "fingerprint": "abc",
        "evidence": "/root/.leo/audit/x",
    }
    first = signals_from_findings([finding])[0]
    again = signals_from_findings([finding])[0]
    assert first.source is ItemSource.AUDIT
    assert first.external_key == "audit:leo.db.thread-churn"
    assert first.kind is ItemKind.AUDIT_FINDING
    assert first.priority is Priority.P1
    assert first.signal_id == again.signal_id
    assert first.payload["evidence"] == "/root/.leo/audit/x"


def test_finding_without_id_or_with_bad_severity_is_handled():
    assert signals_from_findings([{"summary": "no id"}]) == []
    signal = signals_from_findings([{"id": "x", "severity": "urgent"}])[0]
    assert signal.priority is Priority.P2
