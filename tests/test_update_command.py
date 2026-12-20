"""``/update`` checks and applies; explicit ``check`` stays read-only.

An updater that can rewrite the running checkout has to be boring: refuse
every uncertain precondition and fast-forward only. The original four refusals and two happy paths stay here, now through the
manager pipeline; the new tests pin the subcommand surface (status, history,
rollback) and the rule that a failed dependency install never restarts LEO.

Everything is mocked: git, subprocess spawning, restart targets. Snapshots go to
a per-test ``LEO_HOME``, never the operator's real one.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from leo.commands import builtins
from leo.commands.registry import CommandContext, CommandRegistry
from leo.config import Settings
from leo.update import ReceiptStore
from leo.update import manager as update_manager
from leo.update.install_source import UPDATE_HINTS, InstallSource


def _context(
    registry: CommandRegistry, argv: list[str] | None = None, app=None,
) -> CommandContext:
    return CommandContext(
        app=app,
        principal="owner",
        surface="telegram",
        channel="telegram",
        argv=argv or [],
        raw="/update",
        registry=registry,
    )


@pytest.fixture
def repo(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setenv("LEO_INSTALL_ROOT", str(tmp_path))
    monkeypatch.setenv("LEO_HOME", str(tmp_path / "home"))
    # Restart discovery shells out to systemctl when it is not mocked; pin it.
    monkeypatch.setenv("LEO_SERVICE_UNITS", "leo-brain.service")
    return tmp_path


def _git_map(overrides=None, calls=None):
    """A fake ``_git`` covering the commands the update pipeline issues."""
    mapping = {
        ("rev-parse", "--abbrev-ref", "HEAD"): (0, "main"),
        ("status", "--porcelain"): (0, ""),
        # Channel resolution (stable -> origin/main) verifies the ref first.
        ("rev-parse", "--verify", "origin/main"): (0, "b" * 40),
        ("rev-parse", "--verify", "origin/main^{commit}"): (0, "b" * 40),
        ("fetch", "--quiet", "origin", "main"): (0, ""),
        ("rev-parse", "origin/main"): (0, "b" * 40),
        ("rev-parse", "HEAD"): (0, "a" * 40),
        ("rev-list", "--count", "HEAD..origin/main"): (0, "0"),
        ("rev-list", "--count", "origin/main..HEAD"): (0, "0"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (0, ""),
        ("merge-base", "--is-ancestor", "origin/main", "HEAD"): (1, ""),
        ("rev-parse", "--short", "HEAD"): (0, "abc1234"),
        ("log", "--oneline", "-n", "20", "HEAD..origin/main"): (0, ""),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, ""),
        ("diff", "--name-only", "HEAD..origin/main"): (0, ""),
        ("merge", "--ff-only", "origin/main"): (0, "Fast-forward"),
    }
    mapping.update(overrides or {})

    def fake_git(*args, cwd):
        if calls is not None:
            calls.append(args)
        return mapping.get(args, (0, ""))

    return fake_git


class _Process:
    def __init__(self, pid: int) -> None:
        self.pid = pid


def _fake_popen(spawned: list[list[str]]):
    def popen(argv, **kwargs):
        spawned.append(list(argv))
        return _Process(1000 + len(spawned))

    return popen


def test_update_is_registered():
    registry = builtins.register_builtins(CommandRegistry())

    spec = registry.get("update")

    assert spec is not None
    assert spec.handler is builtins.update_command


@pytest.mark.parametrize(
    "argv, action",
    [
        ([], "apply"),
        (["apply"], "apply"),
        (["check"], "check"),
        (["check", "dev", "--offline"], "check"),
        (["check", "yes"], "apply"),
        (["status", "apply"], "apply"),
        (["channel", "apply"], "apply"),
        (["rollback", "yes"], "rollback"),
    ],
)
def test_parse_update_args_mirrors_the_dispatch_surface(argv, action):
    # The TUI's confirmation gate reads this parser, so the token order that
    # turns a read-only verb into an apply is part of the contract.
    assert builtins.parse_update_args(argv).action == action


async def test_explicit_check_reports_without_installing(repo, monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "2"),
        ("log", "--oneline", "-n", "20", "HEAD..origin/main"): (0, "aaa one fix\nbbb two fix"),
    }, calls))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["check"]))

    assert result.data["behind"] == 2
    assert result.data["updated"] is False
    assert "update(s) available" in result.message
    # read-only: no merge, no dependency install, no restart
    assert not any(args[0] == "merge" for args in calls)


async def test_dirty_tree_refuses_with_no_stash(repo, monkeypatch):
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("status", "--porcelain"): (0, " M leo/core/app.py\n?? notes.md"),
    }))
    registry = CommandRegistry()

    # Parking is the default; --no-stash is the explicit strict mode.
    result = await builtins.update_command(_context(registry, ["apply", "--no-stash"]))

    assert result.data["updated"] is False
    # Only tracked work blocks; the untracked note is reported but not the reason.
    assert result.data["tracked_files"] == 1
    assert "leo/core/app.py" in result.message
    assert "tracked file" in result.message


async def test_not_a_checkout_refuses(tmp_path, monkeypatch):
    monkeypatch.setenv("LEO_INSTALL_ROOT", str(tmp_path))  # no .git
    monkeypatch.setenv("LEO_HOME", str(tmp_path / "home"))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry))

    assert result.data["updated"] is False
    assert "Not a git checkout" in result.message


@pytest.mark.parametrize("argv", [[], ["apply"]])
async def test_already_up_to_date(repo, monkeypatch, argv):
    monkeypatch.setattr(builtins, "_git", _git_map())
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, argv))

    assert result.data["updated"] is False
    assert "Already up to date" in result.message


@pytest.mark.parametrize("argv", [[], ["apply"]])
async def test_apply_fast_forwards_and_restarts(repo, monkeypatch, argv):
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "ccc new feature"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/core/app.py"),
    }, git_calls))
    # Pin the supervisor so the spawned command is systemctl regardless of the
    # host running the tests (macOS would resolve to launchd).
    import shutil

    monkeypatch.setattr(shutil, "which", lambda _n: "/usr/bin/systemctl")
    monkeypatch.setattr(
        builtins.service_control, "resolve_target",
        lambda _platform=None: builtins.service_control.ServiceTarget(
            "systemd", "leo-agent.service", False,
        ),
    )
    spawned: list[list[str]] = []
    monkeypatch.setattr(builtins.subprocess, "Popen", _fake_popen(spawned))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, argv))

    assert result.data["updated"] is True
    assert result.data["head"] == "bbbbbbb"  # target commit, short
    assert result.data["restarted"] is True
    assert result.data["verified"] is False  # the supervisor has not reported yet
    assert ("merge", "--ff-only", "origin/main") in git_calls
    assert "Restarting LEO" in result.message
    # First child is the verifier, second is the delayed restart.
    assert len(spawned) == 2
    assert spawned[0][1].endswith(".py")
    assert "systemctl restart" in spawned[1][2]
    receipt = ReceiptStore(repo / "home").latest()
    assert receipt is not None
    assert receipt.outcome == "running"
    assert receipt.data["restarted"] is True
    assert receipt.data["supervisor_pid"] == 1001


async def test_diverged_branch_changes_nothing(repo, monkeypatch):
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "3"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "ddd away"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (1, ""),
    }, git_calls))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["apply"]))

    assert result.data["updated"] is False
    assert "diverged" in result.message
    assert "Nothing was changed" in result.message
    assert not any(args[0] == "merge" for args in git_calls)


async def test_downgrade_is_refused(repo, monkeypatch):
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "0"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (1, ""),
    }, git_calls))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["apply"]))

    assert result.data["updated"] is False
    assert "downgrade" in result.message
    assert not any(args[0] == "merge" for args in git_calls)


async def test_dependency_failure_never_restarts(repo, monkeypatch):
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "ccc new feature"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "pyproject.toml"),
    }))
    monkeypatch.setattr(
        update_manager, "_install_deps_default", lambda root: (False, "resolver exploded")
    )
    spawned: list[list[str]] = []
    monkeypatch.setattr(builtins.subprocess, "Popen", _fake_popen(spawned))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["apply"]))

    assert result.data["updated"] is True
    assert result.data["deps_ok"] is False
    assert result.data["restarted"] is False
    assert spawned == []
    assert "NOT restarted" in result.message
    assert "uv pip install" in result.message
    receipt = ReceiptStore(repo / "home").latest()
    assert receipt is not None
    assert receipt.outcome == "failed"


async def test_status_and_history_read_receipts(repo):
    store = ReceiptStore(repo / "home")
    receipt = store.create(branch="main", from_commit="a" * 40, to_commit="b" * 40)
    receipt.step("guard", "ok", "moved")
    receipt.finish("success", verified=True)
    registry = CommandRegistry()

    status = await builtins.update_command(_context(registry, ["status"]))
    history = await builtins.update_command(_context(registry, ["history"]))

    assert "success" in status.message
    assert receipt.id in status.message
    assert "verified yes" in status.message
    assert receipt.id in history.message
    assert "Recent updates" in history.message


async def test_rollback_requires_yes_and_clean_tree(repo, monkeypatch):
    store = ReceiptStore(repo / "home")
    receipt = store.create(branch="main", from_commit="a" * 40, to_commit="b" * 40)
    receipt.finish("success", verified=True)
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-parse", "HEAD"): (0, "c" * 40),
        ("cat-file", "-e", f"{'a' * 40}^{{commit}}"): (0, ""),
        ("diff", "--name-only", f"{'a' * 40}..{'c' * 40}"): (0, "leo/core/app.py"),
        ("reset", "--hard", "a" * 40): (0, "HEAD is now at aaaaaaa"),
    }, git_calls))
    registry = CommandRegistry()

    unconfirmed = await builtins.update_command(_context(registry, ["rollback"]))
    assert unconfirmed.data["updated"] is False
    assert "rollback yes" in unconfirmed.message
    assert not any(args[0] == "reset" for args in git_calls)

    confirmed = await builtins.update_command(_context(registry, ["rollback", "yes"]))
    assert confirmed.data["updated"] is True
    assert confirmed.data["to"] == "aaaaaaa"
    assert ("reset", "--hard", "a" * 40) in git_calls
    assert "Rolled back" in confirmed.message


async def test_rollback_refuses_dirty_tree(repo, monkeypatch):
    store = ReceiptStore(repo / "home")
    receipt = store.create(branch="main", from_commit="a" * 40, to_commit="b" * 40)
    receipt.finish("success", verified=True)
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("status", "--porcelain"): (0, " M leo/core/app.py"),
    }, git_calls))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["rollback", "yes"]))

    assert result.data["updated"] is False
    assert "uncommitted change" in result.message
    assert not any(args[0] == "reset" for args in git_calls)


# ---------------------------------------------------------------------------
# channel-routed check/apply


def _app_with_channel(channel: str = "stable"):
    """A minimal app whose live settings hold one update channel."""
    return SimpleNamespace(settings=Settings(updates={"channel": channel}))


async def test_check_uses_settings_channel_and_explicit_override(repo, monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        # ``dev`` resolves to the checked-out branch, a local ref: no fetch.
        ("rev-parse", "--verify", "main"): (0, "d" * 40),
        ("rev-parse", "--verify", "main^{commit}"): (0, "d" * 40),
        ("rev-list", "--count", "HEAD..main"): (0, "1"),
        ("rev-list", "--count", "main..HEAD"): (0, "0"),
        ("merge-base", "--is-ancestor", "main", "HEAD"): (1, ""),
        ("log", "--oneline", "-n", "20", "HEAD..main"): (0, "ddd channel work"),
    }, calls))
    registry = CommandRegistry()

    configured = await builtins.update_command(
        _context(registry, ["check"], app=_app_with_channel("dev"))
    )
    overridden = await builtins.update_command(
        _context(registry, ["check", "dev"], app=_app_with_channel("stable"))
    )

    for result in (configured, overridden):
        assert result.data["channel"] == "dev"
        assert result.data["ref"] == "main"
        assert result.data["behind"] == 1
    assert "ddd channel work" in overridden.message
    assert not any(args[0] == "fetch" for args in calls)


async def test_check_warns_when_channel_target_is_a_downgrade(repo, monkeypatch):
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "origin/main..HEAD"): (0, "3"),
        ("merge-base", "--is-ancestor", "origin/main", "HEAD"): (0, ""),
    }))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["check"]))

    assert result.data["is_downgrade"] is True
    assert "downgrade" in result.message
    assert "/update apply refuses" in result.message


async def test_offline_check_never_fetches(repo, monkeypatch):
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({}, calls))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["check", "--offline"]))

    assert result.data["updated"] is False
    assert not any(args[0] == "fetch" for args in calls)
    # The comparison still ran against the last fetched state.
    assert ("rev-parse", "--verify", "origin/main^{commit}") in calls


async def test_apply_offline_skips_fetch_but_still_fast_forwards(repo, monkeypatch):
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("log", "--oneline", "-n", "8", "HEAD..origin/main"): (0, "ccc new feature"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "leo/core/app.py"),
    }, git_calls))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["apply", "--offline"]))

    assert result.data["updated"] is True
    assert ("merge", "--ff-only", "origin/main") in git_calls
    assert not any(args[0] == "fetch" for args in git_calls)


async def test_apply_against_explicit_channel_ref_records_it(repo, monkeypatch):
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-parse", "--verify", "origin/release"): (0, "c" * 40),
        ("fetch", "--quiet", "origin", "release"): (0, ""),
        ("rev-parse", "origin/release"): (0, "c" * 40),
        ("rev-list", "--count", "HEAD..origin/release"): (0, "1"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/release"): (0, ""),
        ("log", "--oneline", "-n", "8", "HEAD..origin/release"): (0, "eee release fix"),
        ("diff", "--name-only", "HEAD..origin/release"): (0, "leo/core/app.py"),
        ("merge", "--ff-only", "origin/release"): (0, "Fast-forward"),
    }, git_calls))
    registry = CommandRegistry()

    result = await builtins.update_command(
        _context(registry, ["apply", "--no-snapshot", "origin/release"])
    )

    assert result.data["updated"] is True
    assert result.data["channel"] == "origin/release"
    assert result.data["ref"] == "origin/release"
    assert ("merge", "--ff-only", "origin/release") in git_calls
    receipt = ReceiptStore(repo / "home").latest()
    assert receipt.data["channel"] == "origin/release"
    assert receipt.data["target_ref"] == "origin/release"


async def test_apply_refuses_channel_downgrade_before_merging(repo, monkeypatch):
    git_calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "0"),
        ("merge-base", "--is-ancestor", "HEAD", "origin/main"): (1, ""),
    }, git_calls))
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["apply", "stable"]))

    assert result.data["updated"] is False
    assert "downgrade" in result.message
    assert not any(args[0] == "merge" for args in git_calls)


# ---------------------------------------------------------------------------
# non-git installs get their manager's exact hint


@pytest.mark.parametrize("kind", ["pip", "uv-tool", "brew", "standalone", "unknown"])
async def test_non_git_check_and_apply_return_the_install_hint(
    tmp_path, monkeypatch, kind,
):
    monkeypatch.setenv("LEO_INSTALL_ROOT", str(tmp_path))  # no .git
    monkeypatch.setenv("LEO_HOME", str(tmp_path / "home"))
    source = InstallSource(
        kind=kind, root=tmp_path, can_self_update=False,
        update_hint=UPDATE_HINTS[kind], detail="test layout",
    )
    monkeypatch.setattr(builtins, "detect_install_source", lambda **_kw: source)
    monkeypatch.setattr(
        builtins, "_git",
        lambda *args, cwd: pytest.fail("no git command may run for a non-git install"),
    )
    registry = CommandRegistry()

    checked = await builtins.update_command(_context(registry))
    applied = await builtins.update_command(_context(registry, ["apply"]))

    for result in (checked, applied):
        assert result.data["updated"] is False
        assert result.data["install_kind"] == kind
        assert result.data["update_hint"] == UPDATE_HINTS[kind]
        assert UPDATE_HINTS[kind] in result.message
        assert "Not a git checkout" in result.message
    assert "refused" in applied.message.lower()


# ---------------------------------------------------------------------------
# /update channel


async def test_channel_set_validates_and_updates_live_settings(repo, monkeypatch):
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-parse", "--verify", "main"): (0, "d" * 40),
    }))
    app = _app_with_channel("stable")
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["channel", "dev"], app=app))

    assert result.data["channel"] == "dev"
    assert result.data["ref"] == "main"
    assert app.settings.updates.channel == "dev"
    assert "leo.yaml is unchanged" in result.message


async def test_channel_set_rejects_an_unresolvable_name(repo, monkeypatch):
    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-parse", "--verify", "nope"): (1, "unknown revision"),
    }))
    app = _app_with_channel("stable")
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["channel", "nope"], app=app))

    assert "not accepted" in result.message
    assert app.settings.updates.channel == "stable"


async def test_channel_without_name_reports_current(repo):
    app = _app_with_channel("extended")
    registry = CommandRegistry()

    result = await builtins.update_command(_context(registry, ["channel"], app=app))

    assert result.data["channel"] == "extended"
    assert "Current channel: extended" in result.message


async def test_update_stages_are_live_and_failure_stops_progress(repo, monkeypatch):
    from leo.update.progress import follow

    seen = []

    async def publish(stage, elapsed):
        seen.append(stage)

    monkeypatch.setattr(builtins, "_git", _git_map({
        ("rev-list", "--count", "HEAD..origin/main"): (0, "1"),
        ("diff", "--name-only", "HEAD..origin/main"): (0, "uv.lock"),
    }))
    monkeypatch.setattr(update_manager, "_install_deps_default", lambda root: (False, "failed"))
    async with follow("/update apply", publish):
        result = await builtins.update_command(_context(CommandRegistry(), ["apply"]))
    assert seen == ["received", "guard", "fetch", "compare", "snapshot", "merge", "deps"]
    assert result.data["restarted"] is False


async def test_check_stream_reports_steps_and_no_network_stage_offline(repo, monkeypatch):
    from leo.update.progress import stream_command

    monkeypatch.setattr(builtins, "_git", _git_map())
    async def check():
        return await builtins.update_command(_context(CommandRegistry(), ["check", "--offline"]))

    events = [e async for e in stream_command("/update check --offline", check)]
    assert "received" in events[0]
    assert "Checking" in events[1] and "Comparing" in events[2]
    assert all("Fetching" not in e for e in events[:-1])
    assert not events[-1].data["updated"]


async def test_update_notice_waits_for_supervisor_and_answers_only_original_topic(repo):
    from unittest.mock import AsyncMock
    from leo.contracts import TurnContext, surface_capabilities, turn_context
    from leo.update.notices import deliver, remember

    receipt = ReceiptStore(repo / "home").create(branch="main", from_commit="a"*40, to_commit="b"*40)
    turn = TurnContext(channel="telegram", principal="17", target="42", thread_id="3",
                       source="gateway", capabilities=surface_capabilities("telegram"))
    with turn_context(turn):
        await remember(receipt.id)
    adapter = SimpleNamespace(send=AsyncMock(), supports_threaded_text=True)
    await deliver({"telegram": adapter})
    adapter.send.assert_not_awaited()
    receipt.finish("success", verified=True)
    await deliver({"telegram": adapter})
    await deliver({"telegram": adapter})
    adapter.send.assert_awaited_once()
    assert adapter.send.await_args.args[0] == "42"
    assert "passed the health check" in adapter.send.await_args.args[1]
    assert adapter.send.await_args.kwargs == {"thread_id": "3"}


async def test_slow_slash_heartbeat_and_no_cross_talk(monkeypatch):
    import asyncio
    from leo.update import progress

    monkeypatch.setattr(progress, "SLOW_COMMAND", 0.01)
    monkeypatch.setattr(progress, "HEARTBEAT", 0.01)

    async def run(command, step):
        seen = []
        twice = asyncio.Event()

        async def send(name, elapsed):
            seen.append(name)
            if seen.count(step) >= 2:
                twice.set()

        async with progress.follow(command, send):
            if step != "working":
                await asyncio.to_thread(progress.stage, step)
            await asyncio.wait_for(twice.wait(), timeout=1)
        return seen

    slow, checking = await asyncio.gather(run("/status", "working"), run("/update@LEObot", "compare"))
    assert set(slow) == {"working"}
    assert checking[0] == "received"
    assert set(checking) == {"received", "compare"}


async def test_non_edit_transport_and_progress_failure_are_best_effort():
    from unittest.mock import AsyncMock
    from leo.update.progress import ChannelCard, follow, stage

    adapter = SimpleNamespace(send=AsyncMock(return_value={"success": True}))
    card = ChannelCard(adapter, "owner")
    async with follow("/update", card.publish):
        stage("fetch")
        stage("compare")
    assert len(adapter.send.await_args_list) == 3
    assert all(call.args[0] == "owner" for call in adapter.send.await_args_list)
    adapter.send.side_effect = RuntimeError("offline")
    async with follow("/update apply", card.publish):
        stage("guard")


async def test_telegram_apply_without_a_card_shows_fallback_then_progress(monkeypatch):
    import asyncio
    from leo.update import progress

    seen = []

    async def send(name, elapsed):
        seen.append(name)

    monkeypatch.setattr(progress, "HEARTBEAT", 0.01)
    async with progress.follow("/update apply", send, channel="telegram"):
        await asyncio.sleep(0.04)
        assert not seen
        progress.stage("approval")
        progress.stage("approved")
        progress.stage("guard")
    assert seen == ["approval", "approved", "guard"]


async def test_stash_and_switch_main_flags_reach_the_manager(repo, monkeypatch):
    captured: dict = {}

    class FakeManager:
        def apply(self, **kwargs):
            captured.update(kwargs)
            from leo.update.manager import UpdateReport

            return UpdateReport(True, False, "noop", {"updated": False})

    monkeypatch.setattr(builtins, "_update_manager", lambda: FakeManager())
    monkeypatch.setattr(builtins, "_git", _git_map())
    registry = CommandRegistry()

    result = await builtins.update_command(
        _context(registry, ["apply", "--stash", "--switch-main"])
    )

    assert result.success is True
    assert captured["stash"] is True
    assert captured["switch_main"] is True


async def test_update_parks_local_work_by_default(repo, monkeypatch):
    captured: dict = {}

    class FakeManager:
        def apply(self, **kwargs):
            captured.update(kwargs)
            from leo.update.manager import UpdateReport

            return UpdateReport(True, False, "noop", {"updated": False})

    monkeypatch.setattr(builtins, "_update_manager", lambda: FakeManager())
    monkeypatch.setattr(builtins, "_git", _git_map())
    registry = CommandRegistry()

    await builtins.update_command(_context(registry, ["apply"]))
    assert captured["stash"] is True

    await builtins.update_command(_context(registry, ["apply", "--no-stash"]))
    assert captured["stash"] is False
