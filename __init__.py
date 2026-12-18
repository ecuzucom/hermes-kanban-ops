"""Root entry point: Hermes loads ``register(ctx)`` from the plugin package root.

The ``__package__`` guard keeps ``pytest`` collection from treating this file as a
standalone module (relative imports need a real package parent).
"""

if __package__:
    from .kanban_ops import register  # noqa: F401
    from .kanban_ops import ops  # noqa: F401
else:  # pragma: no cover - collected directly by tooling, not by Hermes
    register = None
