"""Release channels and update checks, tested offline.

Git is a fake callable here: no test touches the network or a real repository,
and every refusal is asserted to happen before anything is fetched or claimed.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from leo.config import Settings, UpdatesConfig
from leo.update.channels import is_stable_tag, resolve_channel
from leo.update.check import compare_ref, check_for_update

HEAD = "1" * 40
TARGET = "2" * 40
FIXED_NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class FakeGit:
    """Exact-argv fake: an unexpected call fails loudly instead of guessing."""

    def __init__(self, responses: dict[tuple[str, ...], tuple[int, str]] | None = None):
        self.responses = dict(responses or {})
        self.calls: list[tuple[str, ...]] = []

    def __call__(self, *args: str) -> tuple[int, str]:
        self.calls.append(args)
        return self.responses.get(args, (1, f"unexpected git call: {' '.join(args)}"))

    def called(self, *args: str) -> bool:
        return args in self.calls


def _resolves(ref: str, sha: str = TARGET) -> dict[tuple[str, ...], tuple[int, str]]:
    return {("rev-parse", "--verify", ref): (0, sha)}


def _repo_responses(
    *,
    ref: str = "origin/main",
    head: str = HEAD,
    target: str = TARGET,
    behind: str = "2",
    ahead: str = "0",
    ancestor: int = 1,
    log: str = "bbb newer\nccc older",
    limit: int = 20,
    fetch: tuple[int, str] = (0, ""),
) -> dict[tuple[str, ...], tuple[int, str]]:
    responses = {
        ("rev-parse", "HEAD"): (0, head),
        ("rev-parse", "--verify", f"{ref}^{{commit}}"): (0, target),
        ("rev-list", "--count", f"HEAD..{ref}"): (0, behind),
        ("rev-list", "--count", f"{ref}..HEAD"): (0, ahead),
        ("merge-base", "--is-ancestor", ref, "HEAD"): (ancestor, ""),
        ("log", "--oneline", "-n", str(limit), f"HEAD..{ref}"): (0, log),
    }
    if ref.startswith("origin/"):
        responses[("fetch", "--quiet", "origin", ref.split("/", 1)[1])] = fetch
    return responses


# --------------------------------------------------------------- channel names
def test_stable_tracks_origin_main():
    git = FakeGit(_resolves("origin/main"))

    resolved = resolve_channel("stable", git=git)

    assert resolved.ok is True
    assert resolved.ref == "origin/main"
    assert resolved.kind == "stable"
    assert resolved.reason is None


def test_stable_fails_closed_without_origin_main():
    resolved = resolve_channel("stable", git=FakeGit())

    assert resolved.ok is False
    assert resolved.ref is None
    assert "origin/main" in resolved.reason


def test_dev_tracks_the_checked_out_branch():
    git = FakeGit({
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "feat/update-channels"),
        ("rev-parse", "--verify", "feat/update-channels"): (0, HEAD),
    })

    resolved = resolve_channel("dev", git=git)

    assert resolved.ok is True
    assert resolved.ref == "feat/update-channels"
    assert resolved.kind == "branch"


def test_dev_refuses_detached_head():
    git = FakeGit({("rev-parse", "--abbrev-ref", "HEAD"): (0, "HEAD")})

    resolved = resolve_channel("dev", git=git)

    assert resolved.ok is False
    assert resolved.ref is None
    assert "detached" in resolved.reason.lower()


def test_dev_refuses_a_branch_that_no_longer_resolves():
    git = FakeGit({("rev-parse", "--abbrev-ref", "HEAD"): (0, "deleted-branch")})

    resolved = resolve_channel("dev", git=git)

    assert resolved.ok is False
    assert resolved.ref is None
    assert "deleted-branch" in resolved.reason


def test_extended_picks_newest_stable_tag():
    git = FakeGit({
        # What git would print: pre-releases sort above the last stable tag.
        ("tag", "--sort=-v:refname"): (0, "v2.0.0-canary.1\nv1.4.0-rc2\nv1.3.1\nv1.3.0"),
        ("rev-parse", "--verify", "v1.3.1"): (0, TARGET),
    })

    resolved = resolve_channel("extended", git=git)

    assert resolved.ok is True
    assert resolved.ref == "v1.3.1"
    assert resolved.kind == "tag"


def test_extended_fails_when_only_prerelease_tags_exist():
    git = FakeGit({
        ("tag", "--sort=-v:refname"): (0, "v2.0.0-rc1\nv2.0.0-canary\nv1.9.9-beta"),
    })

    resolved = resolve_channel("extended", git=git)

    assert resolved.ok is False
    assert resolved.ref is None
    assert "no stable release tag" in resolved.reason


@pytest.mark.parametrize(
    "tag,expected",
    [
        ("v1.2.3", True),
        ("v0.0.1", True),
        ("v10.20.30", True),
        ("v1.2.3-rc1", False),
        ("v1.2.3-canary.4", False),
        ("v1.2.3-beta", False),
        ("v1.2", False),
        ("1.2.3", False),
        ("release-v1.2.3", False),
        ("v1.2.3.4", False),
    ],
)
def test_stable_tag_shape(tag, expected):
    assert is_stable_tag(tag) is expected


def test_explicit_tag_passes_through_only_when_it_resolves():
    git = FakeGit(_resolves("v1.2.3"))

    resolved = resolve_channel("v1.2.3", git=git)

    assert resolved.ok is True
    assert resolved.ref == "v1.2.3"
    assert resolved.kind == "explicit"


def test_explicit_remote_ref_passes_through():
    git = FakeGit(_resolves("origin/feat-x"))

    resolved = resolve_channel("origin/feat-x", git=git)

    assert resolved.ok is True
    assert resolved.ref == "origin/feat-x"


def test_unknown_ref_fails_closed():
    resolved = resolve_channel("does-not-exist", git=FakeGit())

    assert resolved.ok is False
    assert resolved.ref is None
    assert "does not resolve" in resolved.reason


@pytest.mark.parametrize("name", ["", "   ", "-x", "two words", "a:b", "x..y"])
def test_non_ref_shapes_never_reach_git(name):
    git = FakeGit()

    resolved = resolve_channel(name, git=git)

    assert resolved.ok is False
    assert resolved.ref is None
    assert git.calls == []


def test_channel_defaults_to_stable():
    git = FakeGit(_resolves("origin/main"))

    assert resolve_channel(git=git).ref == "origin/main"


def test_channel_comes_from_settings():
    git = FakeGit({
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "work"),
        ("rev-parse", "--verify", "work"): (0, HEAD),
    })

    resolved = resolve_channel(settings=Settings(updates={"channel": "dev"}), git=git)

    assert resolved.ok is True
    assert resolved.ref == "work"


def test_argument_overrides_settings():
    git = FakeGit(_resolves("origin/main"))

    resolved = resolve_channel(
        "stable", settings=Settings(updates={"channel": "dev"}), git=git
    )

    assert resolved.ref == "origin/main"


# --------------------------------------------------------------- update checks
def test_check_reports_behind_commits_newest_first():
    git = FakeGit(_repo_responses(behind="2", log="bbb newer\nccc older"))

    result = compare_ref("origin/main", git=git, now=lambda: FIXED_NOW)

    assert result.error is None
    assert (result.behind, result.ahead) == (2, 0)
    assert result.commits == ["bbb newer", "ccc older"]
    assert result.is_downgrade is False
    assert result.ref == "origin/main"
    assert result.head == HEAD
    assert result.target == TARGET
    assert result.checked_at == "2026-01-02T03:04:05+00:00"


def test_check_reports_diverged_history():
    git = FakeGit(_repo_responses(behind="2", ahead="3", ancestor=1))

    result = compare_ref("origin/main", git=git)

    assert result.error is None
    assert (result.behind, result.ahead) == (2, 3)
    assert result.is_downgrade is False


def test_check_detects_downgrade():
    git = FakeGit(_repo_responses(behind="0", ahead="2", ancestor=0, log=""))

    result = compare_ref("origin/main", git=git)

    assert result.error is None
    assert result.is_downgrade is True
    assert result.behind == 0


def test_check_equal_commits_is_up_to_date_not_a_downgrade():
    git = FakeGit(
        _repo_responses(behind="0", ahead="0", ancestor=0, head=HEAD, target=HEAD, log="")
    )

    result = compare_ref("origin/main", git=git)

    assert result.error is None
    assert result.is_downgrade is False
    assert (result.behind, result.ahead) == (0, 0)


def test_offline_never_fetches():
    responses = _repo_responses()
    del responses[("fetch", "--quiet", "origin", "main")]
    git = FakeGit(responses)

    result = compare_ref("origin/main", git=git, offline=True)

    assert result.error is None
    assert not git.called("fetch", "--quiet", "origin", "main")


def test_remote_ref_is_fetched_before_it_is_compared():
    git = FakeGit(_repo_responses(ref="origin/feat-x"))

    result = compare_ref("origin/feat-x", git=git)

    assert result.error is None
    assert git.called("fetch", "--quiet", "origin", "feat-x")
    # A fetch after resolution would compare against the stale ref it replaced.
    assert git.calls.index(("fetch", "--quiet", "origin", "feat-x")) < git.calls.index(
        ("rev-parse", "--verify", "origin/feat-x^{commit}")
    )


def test_tag_target_is_never_fetched():
    git = FakeGit(_repo_responses(ref="v1.2.3"))

    result = compare_ref("v1.2.3", git=git)

    assert result.error is None
    assert not any(call[0] == "fetch" for call in git.calls)


def test_fetch_failure_is_reported_without_counts():
    git = FakeGit(_repo_responses(fetch=(128, "fatal: could not read from remote")))

    result = compare_ref("origin/main", git=git)

    assert result.error is not None
    assert "cannot fetch origin/main" in result.error
    assert (result.behind, result.ahead) == (0, 0)


def test_unresolvable_target_is_reported():
    git = FakeGit({
        ("rev-parse", "HEAD"): (0, HEAD),
        ("rev-parse", "--verify", "origin/main^{commit}"): (1, ""),
    })

    result = compare_ref("origin/main", git=git, offline=True)

    assert result.error is not None
    assert "does not resolve" in result.error
    assert result.head == HEAD


def test_rev_list_failure_is_reported():
    responses = _repo_responses()
    responses[("rev-list", "--count", "HEAD..origin/main")] = (128, "fatal: bad object")
    git = FakeGit(responses)

    result = compare_ref("origin/main", git=git)

    assert result.error is not None
    assert "cannot count commits behind" in result.error


def test_commits_are_capped():
    log = "\n".join(f"commit {i}" for i in range(10))
    git = FakeGit(_repo_responses(behind="10", log=log, limit=3))

    result = compare_ref("origin/main", git=git, max_commits=3)

    assert result.error is None
    assert len(result.commits) == 3
    assert result.commits[0] == "commit 0"


def test_check_for_update_resolves_the_channel_then_compares():
    responses = _repo_responses()
    responses.update(_resolves("origin/main"))
    git = FakeGit(responses)

    result = check_for_update("stable", git=git, now=lambda: FIXED_NOW)

    assert result.error is None
    assert result.ref == "origin/main"
    assert result.behind == 2


def test_check_for_update_reports_an_unknown_channel_without_comparing_head():
    git = FakeGit()

    result = check_for_update("nope", git=git)

    assert result.ref is None
    assert result.error is not None
    assert "does not resolve" in result.error
    assert not git.called("rev-parse", "HEAD")


# --------------------------------------------------------------- updates config
def test_updates_defaults():
    updates = Settings().updates

    assert updates.channel == "stable"
    assert updates.auto_check is False
    assert updates.check_interval_hours == 24


@pytest.mark.parametrize("hours", [1, 24, 168])
def test_updates_interval_accepts_bounds(hours):
    assert UpdatesConfig(check_interval_hours=hours).check_interval_hours == hours


@pytest.mark.parametrize("hours", [0, -1, 169, 10_000])
def test_updates_interval_rejects_out_of_bounds(hours):
    with pytest.raises(ValidationError):
        UpdatesConfig(check_interval_hours=hours)


@pytest.mark.parametrize("channel", ["", "   ", "-origin/main", "two words", "a:b"])
def test_updates_channel_rejects_bad_values(channel):
    with pytest.raises(ValidationError):
        UpdatesConfig(channel=channel)


def test_updates_channel_is_stripped():
    assert UpdatesConfig(channel="  dev  ").channel == "dev"


def test_updates_env_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_UPDATES_CHANNEL", "dev")
    monkeypatch.setenv("LEO_UPDATES_AUTO_CHECK", "true")
    monkeypatch.setenv("LEO_UPDATES_CHECK_INTERVAL_HOURS", "12")

    loaded = Settings.load(tmp_path / "absent.yaml")

    assert loaded.updates.channel == "dev"
    assert loaded.updates.auto_check is True
    assert loaded.updates.check_interval_hours == 12


def test_updates_env_interval_out_of_bounds_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_UPDATES_CHECK_INTERVAL_HOURS", "0")

    with pytest.raises(ValidationError):
        Settings.load(tmp_path / "absent.yaml")


def test_updates_env_bool_is_strict(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_UPDATES_AUTO_CHECK", "truthy")

    with pytest.raises(ValueError, match="LEO_UPDATES_AUTO_CHECK"):
        Settings.load(tmp_path / "absent.yaml")
