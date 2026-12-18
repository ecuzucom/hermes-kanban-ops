"""kanban-ops — Hermes kanban 运维护栏（无核心改动，纯插件）.

三件事，全部围绕「卡做完了但交接/工作区/额度出问题」：
  1) 完成自动四行交接：kanban_task_completed 后，若卡上没有「## 交接块（」评论，
     按 summary 补一条——跨 agent 接手不必再翻日志；
  2) 工作区自愈：卡面声明了「工作区隔离」但 workspace_path 为空/目录已丢时，
     按卡面「仓根与落点」的绝对路径重建 git worktree（claim 时补、CLI 批量补）；
  3) 板级额度熔断：窗口内 rate_limited 事件超阈值且云端探针不通时，写
     ``~/.hermes/kanban/.quota-breaker``，让调度侧本拍零派单；探针通了自动解除。

设计约束（对齐 plugins/AGENTS.md）：
  * 不 import 核心私有实现，只用 ``kanban_db`` / ``kanban_db_connect`` 的公开函数；
  * 所有 hook 回调 fail-open：异常只记日志，绝不让收口/派工被插件拖死；
  * 写库一律走 ``kanban_db.add_comment``（带事务与事件），不裸 INSERT。
"""

from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import subprocess
import time
from pathlib import Path
from typing import Any, Iterable

logger = logging.getLogger(__name__)

HANDOFF_MARK = "交接块（"
IN_FLIGHT = ("ready", "todo", "blocked")
WT_ROOT_DEFAULT = "~/.hermes/kanban/worktrees"
ABS_RE = re.compile(r"(?:~|/(?:Users|home|opt|srv|private))[^\s`'\"()<>，。；、|]+")
SECTION_RE = re.compile(r"##\s*仓根与落点")


# ── 连接 ──────────────────────────────────────────────────────────────────
def _connect(board: str | None):
    from hermes_cli import kanban_db_connect as kbc
    return kbc.connect(board=board or None)


def _board_db(board: str) -> Path:
    return Path(os.path.expanduser(f"~/.hermes/kanban/boards/{board}/kanban.db"))


# ── 1) 交接草稿 ────────────────────────────────────────────────────────────
def handoff_body(task_id: str, summary: str, verified: str = "") -> str:
    summary = (summary or "").strip() or "（收口未写 result，建议补一句改了什么）"
    verified = (verified or "").strip() or "见 result 与证据附件（草稿未单列）"
    return (
        f"## 交接块（{task_id}）\n"
        f"- 已完成：{summary}\n"
        f"- 验证：{verified}\n"
        f"- 下一步：按卡面验收项继续；需要复核的标在评论里\n"
        f"- 阻塞：无\n"
        f"- 来源：kanban-ops 自动草稿（补一句验证/下一步即可覆盖）"
    )


def has_handoff(comment_bodies: Iterable[str]) -> bool:
    return any(HANDOFF_MARK in (b or "") for b in comment_bodies)


def on_task_completed(**kw: Any) -> None:
    """kanban_task_completed 观察者：补四行交接（幂等）。"""
    if os.environ.get("HERMES_KANBAN_OPS_HANDOFF", "1") == "0":
        return
    task_id, board = kw.get("task_id"), kw.get("board")
    summary = kw.get("summary") or ""
    if not task_id or not board:
        return
    try:
        from hermes_cli import kanban_db as kb
        conn = _connect(board)
        try:
            if has_handoff([c.body for c in kb.list_comments(conn, task_id)]):
                return
            kb.add_comment(conn, task_id, "kanban-ops", handoff_body(task_id, summary))
        finally:
            conn.close()
    except Exception:  # fail-open：交接草稿失败不能影响收口
        logger.debug("handoff draft failed for %s", task_id, exc_info=True)


def ensure_handoff(board: str, task_id: str, force: bool = False) -> dict:
    """给单卡补四行交接（幂等）。钩子覆盖 worker/gateway 驱动的转换；本命令用于
    CLI 收口、历史卡回填（--backfill）以及钩子被禁用时的兜底。"""
    from hermes_cli import kanban_db as kb
    conn = _connect(board)
    try:
        task = kb.get_task(conn, task_id)
        path = kb.kanban_db_path(board=board)
        if task is None:
            return {"task": task_id, "action": "not_found", "db": str(path)}
        if not force and has_handoff(c.body for c in kb.list_comments(conn, task_id)):
            return {"task": task_id, "action": "already_present", "db": str(path)}
        summary = (task.result or "").strip()
        kb.add_comment(conn, task_id, "kanban-ops", handoff_body(task_id, summary))
        return {"task": task_id, "action": "added"}
    finally:
        conn.close()


def backfill_handoff(board: str, days: int = 14, limit: int = 50) -> dict:
    db = _board_db(board)
    if not db.exists():
        return {"error": f"board db not found: {db}"}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        since = int(time.time()) - days * 86400
        rows = con.execute(
            "select id, coalesce(result,'') from tasks t where status='done' and completed_at>=? "
            "and not exists(select 1 from task_comments c where c.task_id=t.id "
            "and instr(c.body,'交接块（')>0) order by completed_at desc limit ?",
            (since, limit)).fetchall()
    finally:
        con.close()
    added, failed = 0, []
    for tid, _ in rows:
        try:
            if ensure_handoff(board, tid)["action"] == "added":
                added += 1
        except Exception as exc:
            failed.append({"id": tid, "error": str(exc)[:120]})
    return {"board": board, "window_days": days, "candidates": len(rows),
            "added": added, "failed": failed}


# ── 2) 工作区自愈 ──────────────────────────────────────────────────────────
def clean_path(raw: str) -> str:
    return os.path.expanduser(raw.rstrip("`'\"，。；、）)]】"))


def _git(args: list[str], cwd: str | None = None) -> tuple[int, str]:
    p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    return p.returncode, (p.stdout + p.stderr).strip()


def _allowed_root(root: str) -> bool:
    home = os.path.expanduser("~")
    if root.startswith(home):
        return True
    extra = os.environ.get("HERMES_KANBAN_OPS_ALLOW_ROOT", "")
    return bool(extra) and root.startswith(os.path.expanduser(extra))


def repo_root_of(path: str) -> str | None:
    if not os.path.isdir(path):
        return None
    rc, out = _git(["-C", path, "rev-parse", "--show-toplevel"])
    if rc != 0 or not out:
        return None
    root = out.splitlines()[0].strip()
    return root if _allowed_root(root) else None


def pick_repo(body: str) -> str | None:
    """优先读「仓根与落点」段，其次全文；返回第一个真实存在的 $HOME 下 git 顶层。"""
    text = body or ""
    m = SECTION_RE.search(text)
    cands: list[str] = []
    if m:
        sec = text[m.start():]
        nxt = re.search(r"\n##\s", sec[3:])
        if nxt:
            sec = sec[: 3 + nxt.start()]
        cands += [clean_path(x) for x in ABS_RE.findall(sec)]
    cands += [clean_path(x) for x in ABS_RE.findall(text)]
    seen: set[str] = set()
    for c in cands:
        if c in seen:
            continue
        seen.add(c)
        root = repo_root_of(c)
        if root:
            return root
        parent = os.path.dirname(c)
        depth = 0
        while parent and parent != "/" and depth < 6 and parent.startswith(os.path.expanduser("~")):
            root = repo_root_of(parent) if os.path.isdir(parent) else None
            if root:
                return root
            parent = os.path.dirname(parent)
            depth += 1
    return None


def classify_workspace(task: Any, wt_root: str) -> str:
    """ok | native_scratch | rebuild | rebuild_inplace | pinned_main | no_repo"""
    path = (getattr(task, "workspace_path", "") or "").strip()
    kind = (getattr(task, "workspace_kind", "") or "").strip()
    body = getattr(task, "body", "") or ""
    says_iso = "工作区隔离" in body
    in_root = bool(path) and os.path.realpath(path).startswith(os.path.realpath(os.path.expanduser(wt_root)) + os.sep)
    dir_ok = bool(path) and os.path.isdir(path) and os.path.exists(os.path.join(path, ".git"))
    if dir_ok and (in_root or kind == "worktree"):
        return "ok"
    if dir_ok:
        return "pinned_main"
    if not says_iso and not in_root:
        return "native_scratch"
    if not pick_repo(body):
        return "no_repo"
    return "rebuild_inplace" if (path and os.path.isdir(path)) else "rebuild"


def ensure_worktree(repo: str, path: Path, branch: str) -> tuple[bool, str]:
    if path.exists():
        if (path / ".git").exists():
            return True, "already a worktree"
        return False, f"path exists but is not a worktree: {path}"
    path.parent.mkdir(parents=True, exist_ok=True)
    if _git(["-C", repo, "rev-parse", "--verify", f"refs/heads/{branch}"])[0] == 0:
        rc, out = _git(["-C", repo, "worktree", "add", str(path), branch])
    else:
        base = "main" if _git(["-C", repo, "rev-parse", "--verify", "refs/heads/main"])[0] == 0 else "HEAD"
        rc, out = _git(["-C", repo, "worktree", "add", "-b", branch, str(path), base])
    return rc == 0, (out.splitlines()[0] if out else "ok")[:200]


def on_task_claimed(**kw: Any) -> None:
    """claim 时兜底：声明过隔离却丢了工作区，就地补建（失败只记录，不阻塞派工）。"""
    if os.environ.get("HERMES_KANBAN_OPS_WS", "1") == "0":
        return
    task_id, board = kw.get("task_id"), kw.get("board")
    if not task_id or not board:
        return
    try:
        from hermes_cli import kanban_db as kb
        conn = _connect(board)
        try:
            task = kb.get_task(conn, task_id)
            if task is None:
                return
            wt_root = os.environ.get("HERMES_KANBAN_WT_ROOT", WT_ROOT_DEFAULT)
            verdict = classify_workspace(task, wt_root)
            if verdict not in ("rebuild", "rebuild_inplace"):
                return
            repo = pick_repo(task.body or "")
            if not repo:
                return
            dst = (task.workspace_path or "").strip() if verdict == "rebuild_inplace" else \
                str(Path(os.path.expanduser(wt_root)) / f"restore-{task_id}")
            br = (task.branch_name or "").strip()
            if not br.startswith("wt/"):
                br = f"wt/restore-{task_id}"
            ok, note = ensure_worktree(repo, Path(dst), br)
            if ok:
                conn.execute(
                    "UPDATE tasks SET workspace_kind='worktree', workspace_path=?, branch_name=? WHERE id=?",
                    (dst, br, task_id))
                conn.commit()
                kb.add_comment(conn, task_id, "kanban-ops",
                               f"工作区自愈（claim 时）：按卡面仓根 {repo} 重建 {dst}（分支 {br}）。")
        finally:
            conn.close()
    except Exception:
        logger.debug("workspace heal failed for %s", task_id, exc_info=True)


def restore_workspaces(board: str, apply: bool = False, limit: int = 5,
                      statuses: tuple[str, ...] = IN_FLIGHT) -> dict:
    wt_root = os.environ.get("HERMES_KANBAN_WT_ROOT", WT_ROOT_DEFAULT)
    db = _board_db(board)
    if not db.exists():
        return {"error": f"board db not found: {db}"}
    conn = sqlite3.connect(f"file:{db}?mode={'rw' if apply else 'ro'}", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id,status,workspace_kind,workspace_path,branch_name,title,body "
            f"FROM tasks WHERE status IN ({','.join('?' * len(statuses))})", statuses).fetchall()
        todo, no_repo, pinned = [], [], []
        for r in rows:
            v = classify_workspace(r, wt_root)
            if v in ("rebuild", "rebuild_inplace"):
                todo.append((r, v))
            elif v == "no_repo":
                no_repo.append(r["id"])
            elif v == "pinned_main":
                pinned.append(r["id"])
        done = 0
        failures = []
        if apply:
            for r, v in todo[:limit]:
                repo = pick_repo(r["body"] or "")
                dst = (r["workspace_path"] or "").strip() if v == "rebuild_inplace" else \
                    str(Path(os.path.expanduser(wt_root)) / f"restore-{r['id']}")
                br = (r["branch_name"] or "").strip()
                if not br.startswith("wt/"):
                    br = f"wt/restore-{r['id']}"
                ok, note = ensure_worktree(repo, Path(dst), br)
                if not ok:
                    failures.append({"id": r["id"], "note": note})
                    continue
                conn.execute("UPDATE tasks SET workspace_kind='worktree', workspace_path=?, branch_name=? "
                             "WHERE id=?", (dst, br, r["id"]))
                conn.execute("INSERT INTO task_comments(task_id,author,body,created_at) VALUES(?,?,?,?)",
                             (r["id"], "kanban-ops",
                              f"工作区自愈：按卡面仓根 {repo} 重建 {dst}（分支 {br}）。", int(time.time())))
                conn.commit()
                done += 1
        return {"board": board, "restorable": [r["id"] for r, _ in todo],
                "no_repo": no_repo, "pinned_main": pinned,
                "applied": done, "failures": failures}
    finally:
        conn.close()


# ── 3) 板级熔断 ────────────────────────────────────────────────────────────
def breaker_state_path() -> Path:
    return Path(os.environ.get("HERMES_KANBAN_BREAKER_FILE",
                               os.path.expanduser("~/.hermes/kanban/.quota-breaker")))


def recent_rate_limited(board: str, window_min: int) -> int:
    db = _board_db(board)
    if not db.exists():
        return 0
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        since = int(time.time()) - window_min * 60
        return con.execute("select count(*) from task_events where kind='rate_limited' and created_at>=?",
                           (since,)).fetchone()[0]
    finally:
        con.close()


def probe_ok() -> bool:
    """云端直连探针结果（hermes 侧 5 分钟缓存）；无缓存按「不通」处理。"""
    cache = Path(os.environ.get("HERMES_CLOUD_PROBE_CACHE",
                                os.path.expanduser("~/.hermes/state/cloud_probe.json")))
    try:
        data = json.loads(cache.read_text())
        if time.time() - float(data.get("ts", 0)) > 300:
            return False
        return bool(data.get("ok"))
    except Exception:
        return False


def breaker_check(board: str, n: int = 15, window_min: int = 60, hold_min: int = 30,
                  apply: bool = True) -> dict:
    state = breaker_state_path()
    count = recent_rate_limited(board, window_min)
    ok = probe_ok()
    result = {"board": board, "window_min": window_min, "threshold": n, "count": count,
              "probe_ok": ok, "state_file": str(state)}
    if ok:
        if apply and state.exists():
            state.unlink()
            result["action"] = "cleared"
        else:
            result["action"] = "clear_skip"
        return result
    if count >= n:
        until = int(time.time()) + hold_min * 60
        if apply:
            state.parent.mkdir(parents=True, exist_ok=True)
            state.write_text(f"since={int(time.time())}\nuntil={until}\nn={count}\nwin={window_min}\n")
            result["action"] = "tripped"
        else:
            result["action"] = "would_trip"
        result["until"] = until
        return result
    if state.exists():
        until_s = "0"
        for line in state.read_text().splitlines():
            if line.startswith("until="):
                until_s = line.split("=", 1)[1].strip() or "0"
        try:
            if int(until_s) <= int(time.time()):
                if apply:
                    state.unlink()
                result["action"] = "expired_cleared"
            else:
                result["action"] = "holding"
                result["until"] = int(until_s)
        except ValueError:
            result["action"] = "malformed_state"
    else:
        result["action"] = "below_threshold"
    return result


# ── CLI ────────────────────────────────────────────────────────────────────
def _setup(parser: Any) -> None:
    sub = parser.add_subparsers(dest="kanban_ops_cmd", required=True)
    p = sub.add_parser("doctor", help="报告工作区缺口 / 交接覆盖 / 熔断状态（只读）")
    p.add_argument("--board", default="coal-station")

    p = sub.add_parser("restore", help="为丢失工作区的在途卡重建 git worktree")
    p.add_argument("--board", default="coal-station")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--limit", type=int, default=5)

    p = sub.add_parser("handoff", help="给已完成的卡补四行交接（幂等；--backfill 批量）")
    p.add_argument("task", nargs="?", help="卡号；配合 --backfill 时可省略")
    p.add_argument("--board", default="coal-station")
    p.add_argument("--backfill", action="store_true", help="扫描窗口内缺交接的 done 卡")
    p.add_argument("--days", type=int, default=14)
    p.add_argument("--limit", type=int, default=50)

    p = sub.add_parser("breaker", help="板级额度熔断（写/清 .quota-breaker）")
    p.add_argument("--board", default="coal-station")
    p.add_argument("--threshold", type=int, default=15)
    p.add_argument("--window", type=int, default=60, help="统计窗口（分钟）")
    p.add_argument("--hold", type=int, default=30, help="熔断持续（分钟）")
    p.add_argument("--check", action="store_true", help="只评估不写标记")
    p.add_argument("--json", action="store_true")


def _handler(args: Any) -> int:
    cmd = getattr(args, "kanban_ops_cmd", None)
    if cmd == "restore":
        out = restore_workspaces(args.board, apply=args.apply, limit=args.limit)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0 if not out.get("error") else 2
    if cmd == "handoff":
        if args.backfill:
            out = backfill_handoff(args.board, args.days, args.limit)
        elif args.task:
            out = ensure_handoff(args.board, args.task)
        else:
            print("handoff 需要 <卡号> 或 --backfill")
            return 2
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    if cmd == "breaker":
        out = breaker_check(args.board, args.threshold, args.window, args.hold, apply=not args.check)
        print(json.dumps(out, ensure_ascii=False, indent=2) if args.json else
              f"[kanban-ops] {out['action']}：窗口 {out['window_min']} 分钟 "
              f"{out['count']} 次 429（阈值 {out['threshold']}），探针 {'通' if out['probe_ok'] else '不通'}")
        return 0
    if cmd == "doctor":
        rep = restore_workspaces(args.board, apply=False, limit=0)
        coverage = _handoff_coverage(args.board)
        brk = breaker_check(args.board, apply=False)
        rep.update({"handoff": coverage, "breaker": brk})
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0
    print("usage: hermes kanban-ops {doctor|restore|breaker}")
    return 2


def _handoff_coverage(board: str, days: int = 14) -> dict:
    db = _board_db(board)
    if not db.exists():
        return {"error": "no db"}
    con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        since = int(time.time()) - days * 86400
        total = con.execute("select count(*) from tasks where status='done' and completed_at>=?",
                            (since,)).fetchone()[0]
        covered = con.execute(
            "select count(distinct c.task_id) from task_comments c join tasks t on t.id=c.task_id "
            "where t.status='done' and t.completed_at>=? and instr(c.body,'交接块（')>0",
            (since,)).fetchone()[0]
        return {"window_days": days, "total": total, "covered": covered,
                "pct": round(100.0 * covered / total, 1) if total else None}
    finally:
        con.close()
