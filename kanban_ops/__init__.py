"""kanban-ops plugin entry point (Hermes native plugin).

Registers two kanban hooks and one CLI command:

* ``kanban_task_completed`` → four-line handoff draft when the card has none
* ``kanban_task_claimed``   → workspace self-heal (rebuild missing git worktree)
* ``hermes kanban-ops``      → doctor / restore / breaker

Nothing here touches core files: the hooks and the CLI registrar are the
generic plugin surface described in ``plugins/AGENTS.md``.
"""

from __future__ import annotations

from .ops import (  # noqa: F401  (re-exported for tests / advanced use)
    breaker_check,
    ensure_worktree,
    handoff_body,
    has_handoff,
    on_task_claimed,
    on_task_completed,
    pick_repo,
    restore_workspaces,
)

__version__ = "0.1.0"


def register(ctx) -> None:
    ctx.register_hook("kanban_task_completed", on_task_completed)
    ctx.register_hook("kanban_task_claimed", on_task_claimed)
    from .ops import _handler, _setup
    ctx.register_cli_command(
        "kanban-ops",
        help="Hermes kanban operations guardrails (handoff / workspace / quota breaker)",
        setup_fn=_setup,
        handler_fn=_handler,
        description="doctor | restore | breaker — hooks do the rest automatically",
    )
