"""Turn GitHub (and audit) deltas into ledger signals.

The watcher keeps no cursor of its own. Every observation carries a signal id
built from the facts that matter (head SHA, comment count, state, update time),
and the ledger deduplicates by that id. A restart, a double poll or two watcher
processes therefore cannot enqueue the same work twice - the durable ledger is
the cursor.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .ledger import TeamLedger
from .models import ItemKind, ItemSource, Priority, TeamSignal

_LOG = logging.getLogger("leo.team.watcher")

DEFAULT_REPO = "shoaibyazdani/leo-agent"

IssuesFetcher = Callable[..., Awaitable[list[dict[str, Any]]]]
PullsFetcher = Callable[..., Awaitable[list[dict[str, Any]]]]

_REPO_NAME = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_GITHUB_API = "https://api.github.com/repos/{repo}/{path}"


async def _github_get(
    repo: str,
    path: str,
    params: dict[str, Any],
    token_env: str,
) -> list[dict[str, Any]]:
    """Read one GitHub list endpoint; host pinned, redirects refused.

    The token is read from an environment variable *name* and never logged or
    stored in a signal.
    """
    if not _REPO_NAME.fullmatch(repo):
        raise ValueError("invalid GitHub repository name")
    import httpx

    from ..integrations.secrets import credential

    headers = {"Accept": "application/vnd.github+json", "User-Agent": "leo-team-watcher"}
    token = credential(token_env) if token_env else None
    if token:
        headers["Authorization"] = f"Bearer {token}"
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False, trust_env=False) as client:
        response = await client.get(
            _GITHUB_API.format(repo=repo, path=path), params=params, headers=headers
        )
        response.raise_for_status()
        payload = response.json()
    if not isinstance(payload, list):
        raise ValueError("unexpected GitHub response")
    return [item for item in payload if isinstance(item, dict)]


async def default_issues_fetcher(repo: str, *, token_env: str = "") -> list[dict[str, Any]]:
    return await _github_get(
        repo, "issues", {"state": "all", "sort": "updated", "per_page": 50}, token_env
    )


async def default_pulls_fetcher(repo: str, *, token_env: str = "") -> list[dict[str, Any]]:
    return await _github_get(
        repo,
        "pulls",
        {"state": "open", "sort": "updated", "direction": "desc", "per_page": 50},
        token_env,
    )


@dataclass
class WatchResult:
    seen: int = 0
    created: int = 0
    advanced: int = 0
    errors: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "seen": self.seen,
            "created": self.created,
            "advanced": self.advanced,
            "errors": list(self.errors),
        }


def _labels(raw: dict[str, Any]) -> list[str]:
    names: list[str] = []
    for label in raw.get("labels") or []:
        name = str(label.get("name") if isinstance(label, dict) else label or "").strip()
        if name:
            names.append(name)
    return names


def priority_for(labels: list[str], *, is_pull_request: bool) -> Priority:
    """Conservative severity from labels; unknown stays P2."""
    lowered = {label.lower() for label in labels}
    if lowered & {"p0", "security", "crash", "data-loss"}:
        return Priority.P0
    if lowered & {"p1", "bug", "regression"}:
        return Priority.P1
    if lowered & {"p3", "docs", "chore"}:
        return Priority.P3
    return Priority.P2


def signals_from_issues(
    repo: str,
    issues: list[dict[str, Any]],
    pulls: dict[int, dict[str, Any]] | None = None,
) -> list[TeamSignal]:
    """Normalize GitHub issues/PRs into deduplicable team signals."""
    signals: list[TeamSignal] = []
    for raw in issues:
        if not isinstance(raw, dict) or raw.get("number") is None:
            continue
        number = int(raw["number"])
        if str(raw.get("state") or "open").lower() != "open":
            continue
        title = str(raw.get("title") or "")
        url = str(raw.get("html_url") or "")
        comments = int(raw.get("comments") or 0)
        updated = str(raw.get("updated_at") or "")
        labels = _labels(raw)
        is_pr = isinstance(raw.get("pull_request"), dict)
        if is_pr:
            pull = (pulls or {}).get(number) or {}
            head = pull.get("head") or {}
            head_sha = str(head.get("sha") or raw.get("head_sha") or "")
            signal_id = f"head:{head_sha}:comments:{comments}:updated:{updated}"
            kind = ItemKind.PR_REVIEW
        else:
            head_sha = None
            signal_id = f"state:open:comments:{comments}:updated:{updated}"
            kind = ItemKind.ISSUE_FIX
        signals.append(
            TeamSignal(
                source=ItemSource.GITHUB,
                external_key=f"{repo}#{number}",
                kind=kind,
                signal_id=signal_id,
                title=title,
                url=url,
                priority=priority_for(labels, is_pull_request=is_pr),
                head_sha=head_sha or None,
                comments=comments,
                payload={
                    "number": number,
                    "labels": labels,
                    "updated_at": updated,
                    "state": "open",
                },
            )
        )
    return signals


def signals_from_findings(
    findings: list[dict[str, Any]],
    *,
    source: ItemSource = ItemSource.AUDIT,
    prefix: str = "audit",
) -> list[TeamSignal]:
    """Normalize audit findings (VPS, logs, sessions) into team signals.

    A finding is a mapping with at least ``id`` and ``summary``; ``severity``
    (P0..P3) and ``evidence`` are carried through. The finding id is the stable
    identity, so a nightly audit that re-reports the same problem does not
    create a second item.
    """
    signals: list[TeamSignal] = []
    for finding in findings:
        if not isinstance(finding, dict):
            continue
        key = str(finding.get("id") or "").strip()
        if not key:
            continue
        try:
            priority = Priority(str(finding.get("severity") or "P2").upper())
        except ValueError:
            priority = Priority.P2
        signals.append(
            TeamSignal(
                source=source,
                external_key=f"{prefix}:{key}",
                kind=ItemKind.AUDIT_FINDING,
                signal_id=f"{key}:{finding.get('fingerprint') or finding.get('updated_at') or ''}",
                title=str(finding.get("summary") or key)[:500],
                url=str(finding.get("url") or ""),
                priority=priority,
                payload={
                    "finding_id": key,
                    "evidence": finding.get("evidence"),
                    "detail": finding.get("detail"),
                    "fingerprint": finding.get("fingerprint"),
                },
            )
        )
    return signals


class TeamWatcher:
    """Poll one repository and feed its deltas into the team ledger."""

    def __init__(
        self,
        ledger: TeamLedger,
        *,
        repo: str = DEFAULT_REPO,
        issues_fetcher: IssuesFetcher,
        pulls_fetcher: PullsFetcher | None = None,
    ) -> None:
        self.ledger = ledger
        self.repo = repo
        self.issues_fetcher = issues_fetcher
        self.pulls_fetcher = pulls_fetcher

    async def scan(self) -> WatchResult:
        result = WatchResult()
        try:
            issues = await self.issues_fetcher(self.repo)
        except Exception as exc:  # noqa: BLE001 - a failed poll is retried next tick
            result.errors.append(f"issues: {exc}"[:300])
            _LOG.warning("team watcher issue poll failed", extra={"error": str(exc)[:200]})
            return result
        pulls: dict[int, dict[str, Any]] = {}
        if self.pulls_fetcher is not None:
            try:
                for pull in await self.pulls_fetcher(self.repo):
                    if isinstance(pull, dict) and pull.get("number") is not None:
                        pulls[int(pull["number"])] = pull
            except Exception as exc:  # noqa: BLE001 - fall back to issue metadata
                result.errors.append(f"pulls: {exc}"[:300])
                _LOG.warning("team watcher pull poll failed", extra={"error": str(exc)[:200]})
        for signal in signals_from_issues(self.repo, issues, pulls):
            result.seen += 1
            _item, created = await self.ledger.record_signal(signal)
            if created:
                result.created += 1
            else:
                result.advanced += 1
        return result


__all__ = [
    "DEFAULT_REPO",
    "TeamWatcher",
    "WatchResult",
    "default_issues_fetcher",
    "default_pulls_fetcher",
    "priority_for",
    "signals_from_findings",
    "signals_from_issues",
]
