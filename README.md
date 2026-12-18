# hermes-kanban-ops

Operations guardrails for the **Hermes kanban board**. A native Hermes plugin:
no core changes, install/uninstall as any other plugin.

| Guardrail | Trigger | What it does |
|---|---|---|
| Four-line handoff draft | `kanban_task_completed` | Card closed without a `## 交接块（` comment → writes 已完成 / 验证 / 下一步 / 阻塞 from the result summary |
| Workspace self-heal | `kanban_task_claimed` (+ CLI) | Card declares a worktree but `workspace_path` is empty or the directory is gone → rebuilds it from the absolute repo root written on the card |
| Board quota breaker | CLI + scheduler | ≥ N `rate_limited` events inside a window while the cloud probe is down → writes `~/.hermes/kanban/.quota-breaker` so the dispatcher idles this tick; a passing probe clears it |

## Install

```bash
# from a git checkout
hermes plugins install https://gitee.com/ecuzu/hermes-kanban-ops.git

# or validate a local dir first
hermes plugins validate ~/work/hermes-kanban-ops
cp -r ~/work/hermes-kanban-ops ~/.hermes/plugins/kanban-ops
hermes plugins enable kanban-ops
```

## CLI

```bash
hermes kanban-ops doctor  --board coal-station          # read-only report (JSON)
hermes kanban-ops handoff t_xxxx --board coal-station     # idempotent four-line draft for one card
hermes kanban-ops handoff --backfill --days 14            # sweep completed cards that lack one
hermes kanban-ops restore --board coal-station --apply   # rebuild missing worktrees
hermes kanban-ops breaker --board coal-station --check   # evaluate only
hermes kanban-ops breaker --board coal-station           # write/clear the marker
```

`doctor` prints: restorable cards, cards with no repo, cards pinned to the main tree,
14-day handoff coverage, and breaker state.

## Environment knobs

| Var | Default | Meaning |
|---|---|---|
| `HERMES_KANBAN_OPS_HANDOFF` | `1` | `0` disables auto handoff drafts |
| `HERMES_KANBAN_OPS_WS` | `1` | `0` disables claim-time workspace healing |
| `HERMES_KANBAN_WT_ROOT` | `~/.hermes/kanban/worktrees` | where rebuilt worktrees go |
| `HERMES_KANBAN_BREAKER_FILE` | `~/.hermes/kanban/.quota-breaker` | breaker marker path |
| `HERMES_CLOUD_PROBE_CACHE` | `~/.hermes/state/cloud_probe.json` | cloud probe cache |

## Design notes

- Hooks are **fail-open**: an exception only logs; card completion and dispatch are never blocked by the plugin.
- DB writes go through `hermes_cli.kanban_db.add_comment` (transaction + event), never raw INSERT.
- Repos are only trusted under `$HOME` (or an explicit allow-root for tests).
- Existing branches are checked out, never reset with `-B` — worktree healing cannot drop commits.

## Tests

```bash
python -m pytest tests/ -q
```

License: MIT.
