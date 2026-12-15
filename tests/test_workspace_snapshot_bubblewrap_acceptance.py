"""Real Bubblewrap regression for managed-worktree snapshot evidence.

CI has no Bubblewrap, so this runs only when explicitly requested:

    AI_WORK_OS_RUN_BUBBLEWRAP_SNAPSHOT_ACCEPTANCE=1 \
    AI_WORK_OS_DB=sqlite:///./test-ai-work-os.db \
    pytest tests/test_workspace_snapshot_bubblewrap_acceptance.py -q
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ai_work_os import worker


pytestmark = pytest.mark.skipif(
    os.getenv("AI_WORK_OS_RUN_BUBBLEWRAP_SNAPSHOT_ACCEPTANCE") != "1"
    or shutil.which("bwrap") is None,
    reason="set AI_WORK_OS_RUN_BUBBLEWRAP_SNAPSHOT_ACCEPTANCE=1 with bubblewrap installed",
)


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), *args], capture_output=True, text=True, check=True,
    )
    return result.stdout


def test_bubblewrap_snapshot_tracks_changes_in_a_linked_worktree(tmp_path, monkeypatch):
    repository = tmp_path / "source-repository"
    worktree = tmp_path / "task-worktree"
    task_dir = tmp_path / "task-artifacts"
    repository.mkdir()
    task_dir.mkdir()
    _git(repository, "init", "-q", "-b", "main")
    _git(repository, "config", "user.email", "snapshot@example.invalid")
    _git(repository, "config", "user.name", "Snapshot Test")
    (repository / "README.md").write_text("baseline\n", encoding="utf-8")
    _git(repository, "add", "README.md")
    _git(repository, "commit", "-q", "-m", "baseline")
    _git(repository, "worktree", "add", "-q", "-b", "task-branch", str(worktree))

    monkeypatch.setenv("AI_WORK_OS_SANDBOX_MODE", "bubblewrap")
    monkeypatch.setenv("AI_WORK_OS_SANDBOX_NETWORK", "host")
    monkeypatch.setattr(worker, "add_event", lambda *args, **kwargs: None)

    common_dir = repository / ".git"

    without_metadata = asyncio.run(worker.capture_workspace_snapshot(
        worktree, [task_dir], task_dir=task_dir, task_id="snapshot-without-metadata",
    ))
    assert without_metadata["available"] is False

    before = asyncio.run(worker.capture_workspace_snapshot(
        worktree, [task_dir], task_dir=task_dir, task_id="snapshot-before",
        git_common_dir=common_dir,
    ))
    assert before["available"] is True
    assert before["repository_root"] == str(worktree.resolve())
    assert before["tracked"] == {} and before["untracked"] == {}

    (worktree / "README.md").write_text("baseline\nmanaged change\n", encoding="utf-8")
    (worktree / "proof.txt").write_text("managed execution proof\n", encoding="utf-8")

    after = asyncio.run(worker.capture_workspace_snapshot(
        worktree, [task_dir], task_dir=task_dir, task_id="snapshot-after",
        git_common_dir=common_dir,
    ))
    report = worker.compare_workspace_snapshots(before, after)

    assert report["available"] is True
    assert report["changed_during_task"] == ["README.md", "proof.txt"]
    assert report["preexisting_changes"] == []
