"""Capability tiers for one schedule job: T1 asked, T2 suggested, T3 outward.

The tier is computed from the validated record - never from model text - and
is advisory metadata for the card and audit row, not a second authority.
"""

from __future__ import annotations

import pytest

from leo.contracts import TurnContext
from leo.schedules.delivery import DeliveryPlan, DeliveryRoute
from leo.schedules.domain import (
    DeliveryTarget,
    ExecutionSpec,
    ScheduleExpression,
    ScheduleSpec,
)
from leo.schedules.tiers import T1, T2, T3, job_tier, user_asked_for_job


def _spec(**overrides) -> ScheduleSpec:
    values = {
        "name": "water-plants",
        "expression": ScheduleExpression(kind="interval", expression="60", timezone="UTC"),
        "prompt": "Water the plants.",
        "execution": ExecutionSpec(enabled_toolsets=[]),
    }
    values.update(overrides)
    return ScheduleSpec(**values)


def _origin_turn(
    *,
    request: str = "Please water the plants in the study.",
    thread_id: str | None = "7",
    source: str = "chat",
    principal: str = "chat:web",
) -> TurnContext:
    return TurnContext(
        principal=principal,
        channel="telegram",
        conversation_id="123",
        thread_id=thread_id,
        surface="telegram",
        origin="telegram",
        source=source,
        user_request=request,
    )


def _plan(
    *targets: DeliveryTarget, resolved_from: str = "origin", local_only: bool = False
) -> DeliveryPlan:
    return DeliveryPlan(
        raw="test",
        lane="result",
        routes=tuple(
            DeliveryRoute(
                target=target, token="", audience=target.platform,
                resolved_from=resolved_from,
            )
            for target in targets
        ),
        local_only=local_only,
    )


def _telegram(chat: str = "123", thread: str | None = "7") -> DeliveryTarget:
    return DeliveryTarget(
        kind="external", platform="telegram", chat_id=chat, thread_id=thread
    )


def test_a_grounded_notify_only_read_job_the_user_asked_for_is_t1() -> None:
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T1
    assert tier.reason == "the user asked for it in this turn"


def test_the_same_job_with_nobody_asking_is_t2() -> None:
    # A generated (agent) turn still has an origin to compare delivery with,
    # but its prompt is not the user's request.
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(source="agent", principal="agent:automation"),
    )
    assert tier.tier == T2
    assert tier.reason == "nobody asked for it in this turn"


def test_no_turn_at_all_cannot_prove_same_chat_so_fails_closed() -> None:
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=None,
    )
    assert tier.tier == T3
    assert tier.reason == "delivers outside this chat"


def test_local_history_delivery_is_still_this_chat() -> None:
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(
            DeliveryTarget(kind="local", platform="local", chat_id="cli"),
            resolved_from="configured",
            local_only=True,
        ),
        failure_delivery_plan=_plan(
            DeliveryTarget(kind="local", platform="local", chat_id="cli"),
            resolved_from="configured",
            local_only=True,
        ),
        turn=_origin_turn(),
    )
    assert tier.tier == T1


def test_the_owner_home_channel_is_still_the_owner() -> None:
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram(chat="999", thread=None), resolved_from="home"),
        failure_delivery_plan=_plan(_telegram(chat="999", thread=None), resolved_from="home"),
        turn=_origin_turn(),
    )
    assert tier.tier == T1


def test_another_telegram_thread_is_another_destination() -> None:
    """Thread-aware same-chat: chat 123 thread 7 is not chat 123 thread 8."""
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram(thread="8")),
        failure_delivery_plan=_plan(_telegram(thread="8")),
        turn=_origin_turn(thread_id="7"),
    )
    assert tier.tier == T3
    assert tier.reason == "delivers outside this chat"


def test_another_chat_is_t3() -> None:
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram(chat="456")),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T3
    assert tier.reason == "delivers outside this chat"


def test_failure_delivery_outside_this_chat_is_t3() -> None:
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram(chat="ops")),
        turn=_origin_turn(),
    )
    assert tier.tier == T3
    assert tier.reason == "reports failures outside this chat"


def test_a_pinned_model_is_never_t1() -> None:
    tier = job_tier(
        _spec(execution=ExecutionSpec(enabled_toolsets=[], pinned=True, model="big")),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T2
    assert tier.reason == "pinned to a model"


def test_a_script_job_is_t3() -> None:
    tier = job_tier(
        _spec(execution=ExecutionSpec(enabled_toolsets=[], script="check.py")),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T3
    assert tier.reason == "runs a script"


def test_a_no_agent_script_job_is_t3() -> None:
    tier = job_tier(
        _spec(execution=ExecutionSpec(no_agent=True, script="check.py")),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T3
    assert tier.reason == "runs a script"


def test_a_script_monitor_is_t3() -> None:
    """A monitor may be a script path; Monitor.check runs it before every
    occurrence through the ScriptRunner, so it is script execution."""
    tier = job_tier(
        _spec(execution=ExecutionSpec(enabled_toolsets=[], monitor="check.py")),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T3
    assert tier.reason == "runs a monitor script"


def test_a_url_monitor_is_t3() -> None:
    """A URL monitor is network egress even when the tool scope is read-only."""
    tier = job_tier(
        _spec(
            execution=ExecutionSpec(
                enabled_toolsets=[], monitor="https://example.com/feed"
            )
        ),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T3
    assert tier.reason == "monitors a URL (network egress)"


@pytest.mark.parametrize("name", ["search", "web", "vision"])
def test_an_mcp_server_named_like_a_read_only_toolset_still_forces_t3(name) -> None:
    """The name is not the capability: server "web" is MCP, not web access."""
    tier = job_tier(
        _spec(execution=ExecutionSpec(enabled_toolsets=[name])),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
        mcp_servers=[name],
    )
    assert tier.tier == T3
    assert tier.reason == "uses MCP tools"


def test_an_mcp_registry_entry_forces_t3() -> None:
    tier = job_tier(
        _spec(execution=ExecutionSpec(enabled_toolsets=["mcp_web_search"])),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
        mcp_tools=["mcp_web_search"],
    )
    assert tier.tier == T3
    assert tier.reason == "uses MCP tools"


def test_inherited_scope_is_not_read_only_and_mcp_makes_the_reason_explicit() -> None:
    inherited = _spec(execution=ExecutionSpec())
    without_mcp = job_tier(
        inherited,
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert without_mcp.tier == T3
    assert without_mcp.reason == "inherits the agent's full tool scope"
    with_mcp = job_tier(
        inherited,
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
        mcp_tools=["mcp_web_search"],
    )
    assert with_mcp.tier == T3
    assert "MCP" in with_mcp.reason


def test_a_write_capable_toolset_is_t3() -> None:
    tier = job_tier(
        _spec(execution=ExecutionSpec(enabled_toolsets=["filesystem"])),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T3
    assert tier.reason == "uses tools beyond the read-only allowlist"


def test_a_read_only_toolset_keeps_t1() -> None:
    tier = job_tier(
        _spec(execution=ExecutionSpec(enabled_toolsets=["search", "vision"])),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T1


def test_http_fetch_tools_are_not_read_only() -> None:
    """A fetch is egress, exactly like a monitor URL."""
    for tool in ("http_get", "http_json", "http_json_paths"):
        tier = job_tier(
            _spec(execution=ExecutionSpec(enabled_toolsets=[tool])),
            delivery_plan=_plan(_telegram()),
            failure_delivery_plan=_plan(_telegram()),
            turn=_origin_turn(),
        )
        assert tier.tier == T3, tool


def test_capability_fingerprint_tracks_each_dimension() -> None:
    from leo.schedules.tiers import capability_fingerprint, fingerprint_raises

    base = capability_fingerprint(_spec())
    monitored = capability_fingerprint(
        _spec(execution=ExecutionSpec(
            enabled_toolsets=[], monitor="https://example.com/feed",
        ))
    )
    assert fingerprint_raises(base, monitored) is True
    assert fingerprint_raises(monitored, monitored) is False

    here = DeliveryTarget(kind="external", platform="telegram", chat_id="1")
    there = DeliveryTarget(kind="external", platform="telegram", chat_id="2")
    one = capability_fingerprint(_spec(delivery=[here]))
    both = capability_fingerprint(_spec(delivery=[here, there]))
    assert fingerprint_raises(one, both) is True
    assert fingerprint_raises(both, one) is False


def test_any_tool_scope_substitution_asks_again() -> None:
    from leo.schedules.tiers import capability_fingerprint, fingerprint_raises

    mcp = capability_fingerprint(
        _spec(execution=ExecutionSpec(enabled_toolsets=["mcp_late_tool"]))
    )
    inherited = capability_fingerprint(
        _spec(execution=ExecutionSpec(enabled_toolsets=None))
    )
    write = capability_fingerprint(
        _spec(execution=ExecutionSpec(enabled_toolsets=["filesystem"]))
    )
    read_only = capability_fingerprint(
        _spec(execution=ExecutionSpec(enabled_toolsets=["search"]))
    )
    assert mcp["tools"] == "mcp"
    assert inherited["tools"] == "inherited"
    assert write["tools"] == "write"
    assert read_only["tools"] == "read_only"
    # Inheriting is the whole agent scope, MCP included.
    assert fingerprint_raises(mcp, inherited) is True
    # Both directions of an MCP/write swap, and even a narrowing, ask again:
    # the scopes are different capabilities, not an ordered quantity.
    assert fingerprint_raises(mcp, write) is True
    assert fingerprint_raises(write, mcp) is True
    assert fingerprint_raises(mcp, read_only) is True
    assert fingerprint_raises(read_only, mcp) is True
    # An unchanged scope does not.
    assert fingerprint_raises(mcp, mcp) is False


def test_monitor_retargets_and_script_path_case_are_visible() -> None:
    from leo.schedules.tiers import capability_fingerprint, fingerprint_raises

    url_a = capability_fingerprint(
        _spec(execution=ExecutionSpec(
            enabled_toolsets=[], monitor="https://a.example/feed",
        ))
    )
    url_b = capability_fingerprint(
        _spec(execution=ExecutionSpec(
            enabled_toolsets=[], monitor="https://b.example/feed",
        ))
    )
    assert url_a["monitor"].startswith("url:")
    assert fingerprint_raises(url_a, url_b) is True

    upper = capability_fingerprint(
        _spec(execution=ExecutionSpec(enabled_toolsets=[], script="/opt/Mon.sh"))
    )
    lower = capability_fingerprint(
        _spec(execution=ExecutionSpec(enabled_toolsets=[], script="/opt/mon.sh"))
    )
    assert upper["script"] != lower["script"]


def test_internal_principal_matches_a_namespace_not_a_bare_prefix() -> None:
    from leo.contracts import is_internal_principal

    assert is_internal_principal("agent:automation") is True
    assert is_internal_principal("scheduled") is True
    assert is_internal_principal("agentic") is False
    assert is_internal_principal("chat:web") is False


def test_a_review_that_did_not_approve_keeps_t2() -> None:
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
        review_approved=False,
    )
    assert tier.tier == T2
    assert tier.reason == "a review did not approve it"


def test_a_job_the_user_did_not_ask_for_is_t2_not_t1() -> None:
    tier = job_tier(
        _spec(prompt="Email the quarterly report."),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=_origin_turn(),
    )
    assert tier.tier == T2
    assert tier.reason == "nobody asked for it in this turn"


def test_a_negated_request_never_grounds_the_job() -> None:
    """"Don't water the plants" is the opposite of asking for the job."""
    turn = _origin_turn(request="Don't water the plants.")
    assert user_asked_for_job(turn, _spec()) is False
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=turn,
    )
    assert tier.tier == T2


def test_a_bare_question_never_grounds_an_imperative() -> None:
    assert user_asked_for_job(
        _origin_turn(request="Should I water the plants?"), _spec()
    ) is False
    # A requestive question is still a request.
    assert user_asked_for_job(
        _origin_turn(request="Can you water the plants every day?"), _spec()
    ) is True


def test_a_statement_without_a_scheduling_cue_never_grounds_the_job() -> None:
    assert user_asked_for_job(
        _origin_turn(request="The plants need water."), _spec()
    ) is False


def test_a_bare_at_or_in_is_not_a_scheduling_cue() -> None:
    """Prepositions alone are not intent: only a real time expression counts."""
    assert user_asked_for_job(
        _origin_turn(request="Water the plants at your desk."), _spec()
    ) is False
    assert user_asked_for_job(
        _origin_turn(request="Water the plants in the study."), _spec()
    ) is False
    # A concrete time expression is a cue.
    assert user_asked_for_job(
        _origin_turn(request="Water the plants at 5pm."), _spec()
    ) is True
    assert user_asked_for_job(
        _origin_turn(request="Water the plants in 10 minutes."), _spec()
    ) is True


def test_the_model_chosen_name_never_grounds_the_job() -> None:
    """Only the prompt is the job's content; a name is the model's label."""
    assert user_asked_for_job(
        _origin_turn(request="Please water the plants."),
        _spec(prompt=""),
    ) is False


def test_a_reordered_bag_of_words_never_grounds_the_job() -> None:
    """Contiguous phrasing: words picked from different sentences are not a
    request for this job."""
    assert user_asked_for_job(
        _origin_turn(request="Every day: plants first, then water."), _spec()
    ) is False


def test_generated_turns_never_count_as_the_user_asking() -> None:
    """Scheduled, agent and goal turns carry generated prompts, not requests."""
    for source, principal in (
        ("scheduled", "scheduled"),
        ("agent", "agent:automation"),
        ("unattended", "worker"),
        ("chat", "goal"),
    ):
        turn = _origin_turn(source=source, principal=principal)
        assert user_asked_for_job(turn, _spec()) is False


def test_tool_result_text_is_not_a_user_request() -> None:
    """Only the entry point's own user message is recorded; a turn with no
    user_request can never be T1, however tool-looking text elsewhere."""
    turn = _origin_turn(request="")
    assert user_asked_for_job(turn, _spec()) is False
    tier = job_tier(
        _spec(),
        delivery_plan=_plan(_telegram()),
        failure_delivery_plan=_plan(_telegram()),
        turn=turn,
    )
    assert tier.tier == T2


def test_only_a_live_user_turn_records_its_text_as_a_user_request() -> None:
    """The provenance prerequisite: generated prompts are never recorded."""
    from leo.core.app import LeoApp

    live = TurnContext(
        principal="chat:web", channel="cli", surface="cli", source="chat"
    )
    recorded = LeoApp._record_user_request(live, "water the plants")
    assert recorded.user_request == "water the plants"
    for source in ("scheduled", "agent", "unattended"):
        generated = TurnContext(
            principal=source, channel=source, surface=source, source=source
        )
        assert LeoApp._record_user_request(generated, "objective").user_request is None
    # A goal continuation re-enters through the ordinary chat machinery with
    # source="chat"; its generated prompt must still never be recorded.
    goal = TurnContext(
        principal="goal", channel="cli", surface="cli", source="chat",
        origin="goal",
    )
    assert LeoApp._record_user_request(goal, "keep working on the goal").user_request is None
