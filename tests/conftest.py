"""Suite-wide test settings."""

import pytest


@pytest.fixture(autouse=True)
def _no_git_background_maintenance(monkeypatch):
    """Stop git detaching auto-maintenance after commits/fetches in tests.

    Detached children outlive the git that spawned them; in a container whose
    PID 1 doesn't reap (like an agent sandbox), each becomes a zombie, and a
    few hundred test runs exhaust the pids limit.
    """
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "maintenance.auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "false")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "gc.auto")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "0")
