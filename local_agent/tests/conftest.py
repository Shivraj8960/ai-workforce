"""Keep Local Agent tests isolated from user state and live credentials."""

import os

import pytest


os.environ["PYTHON_DOTENV_DISABLED"] = "1"
for _setting in (
    "NEX_AGENT_API_URL", "NEX_AGENT_WS_URL", "NEX_AGENT_DEVICE_TOKEN",
    "NEX_AGENT_EXECUTION_ENABLED", "NEX_AGENT_WORKSPACE",
):
    os.environ.pop(_setting, None)


@pytest.fixture(autouse=True)
def isolated_agent_state(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
