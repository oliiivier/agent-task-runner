"""Vérification non intrusive de mise à jour via les releases GitHub."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.request

from agent_runner.task import GITHUB_REPO, VERSION


def parse_version(tag: str) -> tuple[int, ...]:
    """Convertit un tag de version (ex. 'v0.2.1' ou '0.2.1') en tuple d'entiers."""
    clean = tag.strip().lstrip("vV")
    core = re.split(r"[-+]", clean, maxsplit=1)[0]
    parts: list[int] = []
    for part in core.split("."):
        m = re.match(r"^(\d+)", part)
        if not m:
            break
        parts.append(int(m.group(1)))
    return tuple(parts)


def cache_path() -> Path:
    """Retourne le chemin du fichier cache de version."""
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "agent-runner" / "version.json"


def fetch_latest_version(timeout: float = 1.5) -> str | None:
    """Interroge l'API GitHub pour récupérer la dernière version publiée."""
    url = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": f"agent-runner/{VERSION}",
            "Accept": "application/vnd.github+json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (OSError, ValueError, http.client.HTTPException):
        return None
    if not isinstance(data, dict):
        return None
    tag = data.get("tag_name")
    if not isinstance(tag, str) or not tag.strip():
        return None
    normalized = tag.strip().lstrip("vV")
    if not parse_version(normalized):
        return None
    return normalized


def _read_cache(path: Path, ttl_sec: int) -> str | None:
    """Lit la version en cache si elle est présente et encore fraîche."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    checked_at = raw.get("checked_at")
    latest = raw.get("latest_version")
    if not isinstance(checked_at, (int, float)) or not isinstance(latest, str):
        return None
    if time.time() - checked_at < ttl_sec:
        return latest
    return None


def _write_cache(path: Path, latest: str) -> None:
    """Écrit le cache de version sans lever d'erreur si le disque est inaccessible."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"checked_at": time.time(), "latest_version": latest}),
            encoding="utf-8",
        )
    except OSError:
        pass


def check_update_cached(ttl_sec: int = 86400) -> str | None:
    """Retourne une version plus récente disponible (avec cache 24 h), ou None."""
    if os.environ.get("AGENT_RUNNER_NO_UPDATE_CHECK") == "1":
        return None
    path = cache_path()
    latest = _read_cache(path, ttl_sec)
    if latest is None:
        latest = fetch_latest_version()
        if latest is None:
            return None
        _write_cache(path, latest)
    if parse_version(latest) > parse_version(VERSION):
        return latest
    return None


def maybe_notify_update(cmd_name: str) -> None:
    """Affiche une notification sur stderr si une nouvelle version est disponible."""
    if cmd_name in ("install", "update"):
        return
    latest = check_update_cached()
    if latest:
        print(
            f"agent-runner: nouvelle version {latest} disponible "
            f"(installée : {VERSION}) — lancez 'agent-runner update'",
            file=sys.stderr,
        )
