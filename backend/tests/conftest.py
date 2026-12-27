"""Global pytest fixtures isolating live checkpoints and session files."""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_live_runtime_dirs(tmp_path_factory, monkeypatch):
    """Redirect singleton checkpoint_manager and session_manager away from live backend/data/."""
    from app.agent.checkpoint_manager import checkpoint_manager
    from app.services.session_service import session_manager

    cp_dir = tmp_path_factory.mktemp("pytest_checkpoints")
    sess_dir = tmp_path_factory.mktemp("pytest_sessions")

    monkeypatch.setattr(checkpoint_manager, "data_dir", cp_dir)
    monkeypatch.setattr(checkpoint_manager, "checkpoint_file", cp_dir / "in_flight_checkpoint.json")
    monkeypatch.setattr(session_manager, "data_dir", str(sess_dir))
    monkeypatch.setattr(session_manager, "sessions", {})
