"""Untrusted-data boundaries in the terminal session.

The two places where program output can enter the composer — ``{!cmd}``
interpolation and shell mode — must never be mistaken for operator input.
"""

from __future__ import annotations

import asyncio

import pytest

from leo.tui.keys import Key
from tests.test_tui_interactive import (
    _FakeApp,
    _settings,
    _until,
    _text,
    _tui,
)


@pytest.mark.asyncio
async def test_interpolation_output_cannot_become_a_slash_command(tmp_path) -> None:
    """A command's output is data: a leading slash must not invoke /quit."""
    app = _FakeApp(_settings(tmp_path))
    tui, terminal, driver = _tui(tmp_path, app)
    task = asyncio.create_task(tui.run())
    driver.send(*_text("{!printf /quit}"), Key(name="enter"))
    await _until(lambda: bool(app.asked) and not tui._turning)
    assert app.asked == ["/quit"]
    assert not task.done()
    driver.done()
    await asyncio.wait_for(task, timeout=10)
