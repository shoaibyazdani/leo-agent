"""The model-driven shell tool must not inherit credential variables.

LEO keeps provider keys in the process environment (including a key pasted
into the terminal model picker). A prompt-injected `printenv <NAME>` would
otherwise copy that key into the transcript and every remote channel. The
same derived denylist the process tools use is applied to the shell child.
"""

from __future__ import annotations

import pytest

from leo.config import Settings
from leo.tools.builtins import shell
from leo.tools.process_tools import credential_env_names


@pytest.mark.asyncio
async def test_shell_tool_strips_credential_env(monkeypatch) -> None:
    names = sorted(credential_env_names())
    assert names, "the derived credential list must not be empty"
    secret_name = names[0]
    monkeypatch.setenv(secret_name, "totally-a-secret")
    monkeypatch.setenv("LEO_TEST_VISIBLE_VALUE", "visible")

    settings = Settings()
    ctx = {"settings": settings, "workdir": str(settings.root)}

    hidden = await shell({"command": f'printf %s "${secret_name}"'}, ctx)
    assert hidden["exit_code"] == 0
    assert hidden["stdout"] == ""
    assert "totally-a-secret" not in hidden["stderr"]

    visible = await shell({"command": 'printf %s "$LEO_TEST_VISIBLE_VALUE"'}, ctx)
    assert visible["stdout"] == "visible"
