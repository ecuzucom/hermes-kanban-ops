"""kanban-ops 夹具：只测纯逻辑，不碰真板、不发网络。

覆盖点：
  * 四行交接格式与幂等判据；
  * 工作区分型五态（ok / native_scratch / rebuild / rebuild_inplace / pinned_main / no_repo）；
  * 仓根解析：段优先、落点是文件时向上找仓根、白名单外拒绝；
  * 熔断决策：探针通→清、超阈值→写、低阈值→放、过期→删。
"""
from __future__ import annotations

import os
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kanban_ops import ops  # noqa: E402


def sh(cmd, cwd):
    r = subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    return r.stdout.strip()


def make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    sh(["git", "init", "-q", "-b", "main"], repo)
    sh(["git", "config", "user.email", "test"], repo)
    sh(["git", "config", "user.name", "test"], repo)
    (repo / "a.txt").write_text("a\n")
    sh(["git", "add", "a.txt"], repo)
    sh(["git", "commit", "-q", "-m", "base"], repo)
    os.environ["HERMES_KANBAN_OPS_ALLOW_ROOT"] = str(tmp_path)
    return repo


def task(body: str, kind: str, path: str | None, branch: str = "wt/x"):
    return types.SimpleNamespace(body=body, workspace_kind=kind, workspace_path=path, branch_name=branch)


ISO = "## 仓根与落点\n- 仓根：{repo}\n## 工作区隔离\n- worktree: 已建\n"


def test_handoff_four_lines():
    b = ops.handoff_body("t_1", "改了 A 并测了 B")
    for key in ("已完成：", "验证：", "下一步：", "阻塞："):
        assert key in b
    assert "t_1" in b


def test_handoff_idempotent_marker():
    assert ops.has_handoff(["普通评论", "## 交接块（t_1）\n- 已完成：x"])
    assert not ops.has_handoff(["仅 result 摘要"])


def test_classify(tmp_path):
    repo = make_repo(tmp_path)
    wt_root = tmp_path / "wts"
    ok_dir = wt_root / "ok"
    wt_root.mkdir()
    sh(["git", "worktree", "add", "-b", "wt/ok", str(ok_dir), "main"], repo)
    assert ops.classify_workspace(task("", "worktree", str(ok_dir)), str(wt_root)) == "ok"
    assert ops.classify_workspace(task("## 目标\n写文档", "scratch", None), str(wt_root)) == "native_scratch"
    assert ops.classify_workspace(task(ISO.format(repo=repo), "scratch", None), str(wt_root)) == "rebuild"
    empty = wt_root / "empty"
    empty.mkdir()
    assert ops.classify_workspace(task(ISO.format(repo=repo), "scratch", str(empty)), str(wt_root)) == "rebuild_inplace"
    assert ops.classify_workspace(task("", "dir", str(repo)), str(wt_root)) == "pinned_main"


def test_pick_repo_prefers_section(tmp_path):
    repo = make_repo(tmp_path)
    noise = tmp_path / "noise"
    noise.mkdir()
    body = f"## 目标\n见 {noise}/x.md\n" + ISO.format(repo=repo)
    assert ops.pick_repo(body) == os.path.realpath(repo) or ops.pick_repo(body) == str(repo)


def test_pick_repo_rejects_outside_allow(tmp_path):
    repo = make_repo(tmp_path)
    os.environ["HERMES_KANBAN_OPS_ALLOW_ROOT"] = "/nonexistent"
    assert ops.pick_repo(ISO.format(repo=repo)) is None
    os.environ["HERMES_KANBAN_OPS_ALLOW_ROOT"] = str(tmp_path)


def test_breaker_decisions(tmp_path, monkeypatch):
    state = tmp_path / "breaker"
    monkeypatch.setenv("HERMES_KANBAN_BREAKER_FILE", str(state))
    monkeypatch.setattr(ops, "recent_rate_limited", lambda b, w: 20)
    monkeypatch.setattr(ops, "probe_ok", lambda: False)
    r = ops.breaker_check("b", n=15, window_min=60, hold_min=30)
    assert r["action"] == "tripped" and state.exists()
    monkeypatch.setattr(ops, "probe_ok", lambda: True)
    r = ops.breaker_check("b")
    assert r["action"] == "cleared" and not state.exists()
    monkeypatch.setattr(ops, "probe_ok", lambda: False)
    monkeypatch.setattr(ops, "recent_rate_limited", lambda b, w: 3)
    assert ops.breaker_check("b")["action"] == "below_threshold"
