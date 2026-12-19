"""Contract tests for the pure TUI approval panel.

The panel takes plain payloads and returns plain decisions/rows, so these tests
run without a tty, a database or a model. They pin the parts that are painful
to debug interactively: the deny/tell flow, batched-job include semantics,
deadline ticking, pagination and row width.
"""

from __future__ import annotations

from datetime import datetime, timezone

from rich.text import Text

from leo.tui.approval import ApprovalPanel, Choice, Decision, PAGE_LINES
from leo.tui.strings import t
from leo.tui.theme import theme_for


THEME = theme_for(None)


def payload(**overrides: object) -> dict:
    data = {
        "approval_id": "ap-1",
        "title": "Approval needed",
        "body": "LEO wants to run a shell command.\n\nCommand:\necho hello",
        "choices": ["once", "deny"],
        "choice_labels": ["Allow", "Deny"],
    }
    data.update(overrides)
    return data


def rendered(panel: ApprovalPanel, width: int = 80, *, now: float | None = None) -> str:
    return "\n".join(row.plain for row in panel.render(width, THEME, now=now))


def has_cursor_span(panel: ApprovalPanel, width: int = 70) -> bool:
    cursor = THEME.style("cursor")
    return any(
        span.style == cursor
        for row in panel.render(width, THEME)
        for span in row.spans
    )


# --------------------------------------------------------------------------- #
# construction
# --------------------------------------------------------------------------- #
def test_from_payload_reads_string_choices_and_labels() -> None:
    panel = ApprovalPanel.from_payload(payload())
    assert panel.approval_id == "ap-1"
    assert [(choice.value, choice.label) for choice in panel.choices] == [
        ("once", "Allow"),
        ("deny", "Deny"),
    ]
    # The safe default highlight is the deny choice, so a stray Enter denies.
    assert panel.selected == 1
    assert panel.mode == "choice"


def test_from_payload_reads_dict_choices_and_labels() -> None:
    panel = ApprovalPanel.from_payload(
        payload(
            choices=[
                {"value": "session", "label": "Allow for this chat"},
                {"value": "deny"},
            ],
            choice_labels=["ignored", "Deny"],
            kind="schedule_create",
        )
    )
    assert panel.choices == [
        Choice("session", "Allow for this chat"),
        Choice("deny", "Deny"),
    ]


def test_from_payload_canonicalises_allow_and_reject_aliases() -> None:
    panel = ApprovalPanel.from_payload(
        payload(choices=["allow", "reject"], choice_labels=[], kind="command")
    )
    assert [choice.value for choice in panel.choices] == ["once", "deny"]


def test_from_payload_parses_epoch_and_iso_deadlines() -> None:
    epoch = ApprovalPanel.from_payload(payload(deadline=1042.5))
    assert epoch.deadline == 1042.5
    iso = ApprovalPanel.from_payload(payload(deadline="2026-12-11T10:00:00Z"))
    assert iso.deadline == datetime(
        2026, 12, 11, 10, 0, tzinfo=timezone.utc
    ).timestamp()
    offset = ApprovalPanel.from_payload(payload(deadline="2026-12-11T10:00:00+00:00"))
    assert offset.deadline == iso.deadline


def test_from_payload_tolerates_missing_or_bad_deadline() -> None:
    assert ApprovalPanel.from_payload(payload()).deadline is None
    assert ApprovalPanel.from_payload(payload(deadline="not a date")).deadline is None
    assert ApprovalPanel.from_payload(payload(deadline=True)).deadline is None


def test_from_payload_normalises_jobs_and_defaults_title() -> None:
    class Job:
        def model_dump(self, mode: str = "python") -> dict:
            return {"index": 2, "name": "digest", "status": "pending"}

    panel = ApprovalPanel.from_payload(
        {
            "approval_id": "ap-batch",
            "body": "two jobs",
            "choices": ["once", "deny"],
            "jobs": [{"index": 1, "name": "backup", "status": "pending"}, Job()],
        }
    )
    assert panel.title == t("approval.title")
    assert [job["name"] for job in panel.jobs] == ["backup", "digest"]


# --------------------------------------------------------------------------- #
# selection
# --------------------------------------------------------------------------- #
def test_move_wraps_in_both_directions() -> None:
    panel = ApprovalPanel.from_payload(
        payload(choices=["once", "session", "deny"], choice_labels=[], selected=0)
    )
    panel.move(-1)
    assert panel.selected == 2
    panel.move(1)
    assert panel.selected == 0
    panel.move(1)
    assert panel.selected == 1


def test_move_is_ignored_outside_choice_mode() -> None:
    panel = ApprovalPanel.from_payload(payload(selected=0))
    panel.start_tell()
    panel.move(1)
    assert panel.selected == 0
    assert panel.mode == "tell"


def test_select_number_selects_and_returns_decision() -> None:
    panel = ApprovalPanel.from_payload(
        payload(choices=["once", "session", "deny"], choice_labels=[])
    )
    decision = panel.select_number(2)
    assert panel.selected == 1
    assert decision == Decision(approved=True, choice="session")


def test_select_number_rejects_out_of_range_and_non_numbers() -> None:
    panel = ApprovalPanel.from_payload(payload())
    assert panel.select_number(9) is None
    assert panel.select_number(0) is None
    assert panel.select_number("x") is None
    assert panel.mode == "choice"


def test_select_number_on_the_deny_row_denies() -> None:
    panel = ApprovalPanel.from_payload(payload())
    decision = panel.select_number(2)
    assert decision is not None
    assert decision.approved is False
    assert decision.choice == "deny"


def test_select_number_i_opens_the_tell_flow() -> None:
    panel = ApprovalPanel.from_payload(payload())
    assert panel.select_number("i") is None
    assert panel.mode == "tell"
    # A number outside the choice rows is still out of range.
    other = ApprovalPanel.from_payload(payload())
    assert other.select_number(len(other.choices) + 1) is None
    assert other.mode == "choice"


# --------------------------------------------------------------------------- #
# deny flows
# --------------------------------------------------------------------------- #
def test_tell_flow_captures_instruction_and_backspace() -> None:
    panel = ApprovalPanel.from_payload(payload())
    panel.start_tell()
    panel.append("use the staging key")
    panel.append("!")
    panel.backspace()
    decision = panel.submit()
    assert decision.approved is False
    assert decision.choice == "deny"
    assert decision.tell == "use the staging key"
    assert decision.deny_reason is None


def test_tell_without_text_denies_without_steering() -> None:
    panel = ApprovalPanel.from_payload(payload())
    panel.start_tell()
    decision = panel.submit()
    assert decision.approved is False
    assert decision.tell is None


def test_deny_reason_flow_captures_reason() -> None:
    panel = ApprovalPanel.from_payload(payload())
    panel.start_deny_reason()
    panel.append("not on this branch")
    decision = panel.submit()
    assert decision.approved is False
    assert decision.choice == "deny"
    assert decision.deny_reason == "not on this branch"
    assert decision.tell is None


def test_append_backspace_are_noops_in_choice_mode() -> None:
    panel = ApprovalPanel.from_payload(payload())
    panel.append("ignored")
    panel.backspace()
    assert panel.tell_text == ""
    assert panel.deny_reason == ""
    assert panel.mode == "choice"


def test_cancel_on_a_fresh_panel_is_a_cancelled_deny() -> None:
    panel = ApprovalPanel.from_payload(payload())
    decision = panel.cancel()
    assert decision.approved is False
    assert decision.choice == "deny"
    assert decision.cancelled is True


def test_cancel_after_choosing_or_typing_is_a_deliberate_deny() -> None:
    moved = ApprovalPanel.from_payload(payload())
    moved.move(1)
    assert moved.cancel().cancelled is False

    typed = ApprovalPanel.from_payload(payload())
    typed.start_tell()
    typed.append("stop")
    assert typed.cancel().cancelled is False


# --------------------------------------------------------------------------- #
# batched jobs / include
# --------------------------------------------------------------------------- #
def _batched(**overrides: object) -> ApprovalPanel:
    data = {
        "jobs": [
            {"index": 1, "name": "backup", "status": "pending"},
            {"index": 2, "name": "digest", "status": "pending"},
        ]
    }
    data.setdefault("selected", 0)  # these cases exercise the approve path
    data.update(overrides)
    return ApprovalPanel.from_payload(payload(**data))


def test_batched_approve_never_defaults_include_to_all_jobs() -> None:
    panel = _batched()
    decision = panel.submit()
    assert decision.approved is True
    assert decision.include is None


def test_explicit_include_is_passed_through() -> None:
    panel = _batched()
    panel.include = [2]
    decision = panel.submit()
    assert decision.approved is True
    assert decision.include == [2]


def test_deny_never_carries_an_include() -> None:
    panel = _batched(choices=["deny"], choice_labels=[])
    panel.include = [1]
    decision = panel.submit()
    assert decision.approved is False
    assert decision.include is None


def test_a_card_without_choices_never_auto_approves() -> None:
    panel = ApprovalPanel.from_payload(payload(choices=[], choice_labels=[]))
    decision = panel.submit()
    assert decision.approved is False
    assert decision.choice == "deny"


# --------------------------------------------------------------------------- #
# deadline
# --------------------------------------------------------------------------- #
def test_countdown_ticks_and_expires_at_the_boundary() -> None:
    panel = ApprovalPanel.from_payload(payload(deadline=1042.0))
    assert panel.countdown(1000.0) == t("approval.expires", seconds=42)
    assert panel.countdown(1041.2) == t("approval.expires", seconds=1)
    assert panel.countdown(1042.0) == t("approval.expired")
    assert panel.countdown(2000.0) == t("approval.expired")
    assert panel.expired(1041.9) is False
    assert panel.expired(1042.0) is True


def test_countdown_is_none_without_a_deadline() -> None:
    panel = ApprovalPanel.from_payload(payload())
    assert panel.countdown(0.0) is None
    assert panel.expired(0.0) is False


# --------------------------------------------------------------------------- #
# pagination
# --------------------------------------------------------------------------- #
def test_body_pages_ten_lines_each_and_navigation_clamps() -> None:
    body = "\n".join(f"line {index:02d}" for index in range(15))
    panel = ApprovalPanel.from_payload(payload(body=body, choices=["deny"]))
    assert PAGE_LINES == 10
    assert panel.page_count == 2

    first = rendered(panel)
    assert "line 00" in first and "line 09" in first
    assert "line 10" not in first
    assert t("approval.page", page=1, total=2) in first

    panel.next_page()
    second = rendered(panel)
    assert panel.page == 1
    assert "line 10" in second and "line 14" in second
    panel.next_page()
    assert panel.page == 1
    panel.previous_page()
    panel.previous_page()
    assert panel.page == 0


# --------------------------------------------------------------------------- #
# rendering
# --------------------------------------------------------------------------- #
def test_render_box_title_marker_tell_row_and_hint() -> None:
    panel = ApprovalPanel.from_payload(
        payload(
            choices=["once", "deny"], choice_labels=["Allow", "Deny"], selected=0
        )
    )
    rows = panel.render(60, THEME)
    text = "\n".join(row.plain for row in rows)

    assert rows[0].plain.startswith("╭") and rows[0].plain.endswith("╮")
    assert rows[-1].plain.startswith("╰") and rows[-1].plain.endswith("╯")
    assert all(row.plain.startswith("│") and row.plain.endswith("│") for row in rows[1:-1])
    assert "Approval needed" in text
    assert "❯ [1] Allow" in text
    assert "[2] Deny" in text
    assert t("approval.tell_label") in text
    assert t("approval.hint") in text
    assert "echo hello" in text

    # The title is painted with the approval-title token, not a literal colour.
    title = THEME.style("approvalTitle", bold=True)
    assert any(span.style == title for span in rows[1].spans)


def test_render_box_rows_never_exceed_width() -> None:
    panel = ApprovalPanel.from_payload(
        payload(
            title="A long title that has to wrap " * 4,
            body=("x" * 300) + " tail line",
            choices=["once", "deny"],
            choice_labels=["Allow this very long operation " * 3, "Deny"],
            jobs=[
                {"index": 1, "name": "very-long-job-name-" * 5, "status": "pending"}
            ],
            deadline=1042.0,
        )
    )
    for width in (20, 24, 40, 80):
        rows = panel.render(width, THEME, now=1000.0)
        assert rows
        for row in rows:
            assert row.cell_len <= width, (width, row.plain, row.cell_len)


def test_render_keeps_the_literal_command_body() -> None:
    command = "rm -rf ./build && echo done"
    body = (
        "LEO wants to run a shell command in workspace.\n"
        "Why: high risk.\n\n"
        f"Command:\n{command}"
    )
    panel = ApprovalPanel.from_payload(payload(body=body))
    assert command in rendered(panel, width=100)


def test_render_lists_every_page_of_a_long_body() -> None:
    body = "\n".join(f"step {index}" for index in range(25))
    panel = ApprovalPanel.from_payload(payload(body=body, choices=["deny"]))
    assert panel.page_count == 3
    seen: list[str] = []
    for _ in range(panel.page_count):
        seen.append(rendered(panel, width=70))
        panel.next_page()
    joined = "\n".join(seen)
    assert "step 0" in joined and "step 24" in joined
    assert t("approval.page", page=3, total=3) in seen[2]


def test_render_tell_mode_prompt_text_cursor_and_steer_hint() -> None:
    panel = ApprovalPanel.from_payload(payload())
    panel.start_tell()
    panel.append("use the staging key")
    text = rendered(panel, width=70)
    assert t("approval.tell_prompt") in text
    assert "use the staging key" in text
    assert has_cursor_span(panel)
    assert "steering" in text
    # The choice rows are replaced by the focused freetext row.
    assert "❯ [1]" not in text
    for width in (20, 40, 70):
        assert all(row.cell_len <= width for row in panel.render(width, THEME))


def test_render_deny_reason_mode_prompt_and_text() -> None:
    panel = ApprovalPanel.from_payload(payload())
    panel.start_deny_reason()
    panel.append("not on this branch")
    text = rendered(panel, width=70)
    assert t("approval.deny_reason_prompt") in text
    assert "not on this branch" in text
    assert has_cursor_span(panel)
    for width in (20, 40, 70):
        assert all(row.cell_len <= width for row in panel.render(width, THEME))


def test_render_jobs_checkboxes_and_include_hint() -> None:
    panel = _batched()
    text = rendered(panel, width=80)
    assert t("approval.jobs", index=1, name="backup", status="pending") in text
    assert t("approval.jobs", index=2, name="digest", status="pending") in text
    assert t("approval.jobs_hint") in text


def test_render_countdown_and_expiry() -> None:
    panel = ApprovalPanel.from_payload(payload(deadline=1042.0))
    assert t("approval.expires", seconds=42) in rendered(panel, now=1000.0)
    assert t("approval.expired") in rendered(panel, now=1042.0)
    no_deadline = rendered(ApprovalPanel.from_payload(payload()), now=1042.0)
    assert t("approval.expired") not in no_deadline
    assert "expires in" not in no_deadline


# Keep a direct import of Text meaningful for future style assertions.
def test_render_returns_rich_text_rows() -> None:
    rows = ApprovalPanel.from_payload(payload()).render(40, THEME)
    assert rows and all(isinstance(row, Text) for row in rows)
