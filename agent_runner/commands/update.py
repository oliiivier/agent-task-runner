"""Commande `agent-runner update` : mise à jour depuis les releases GitHub."""
from __future__ import annotations

from .. import update as _update


def cmd_update(args) -> int:
    """Met à jour le binaire installé (ou vérifie seulement avec `--check`)."""
    return _update.perform_update(check_only=bool(getattr(args, "check", False)))
