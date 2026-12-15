"""Vérification non intrusive de mise à jour via les releases GitHub."""
from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
import urllib.request

from agent_runner.task import GITHUB_REPO, VERSION, Fail

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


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


def verify_sha256(data: bytes, sha256_text: str, filename: str = "agent-runner") -> bool:
    """Vérifie `data` contre une empreinte au format `sha256sum` (`<hex>  <fichier>` ou `<hex>`)."""
    expected: str | None = None
    for line in sha256_text.splitlines():
        fields = line.strip().split(None, 1)
        if not fields or not _SHA256_RE.match(fields[0]):
            continue
        if len(fields) == 1:
            expected = fields[0]
            break
        name = fields[1].strip().lstrip("*")
        if Path(name).name == filename:
            expected = fields[0]
            break
    if expected is None:
        return False
    actual = hashlib.sha256(data).hexdigest()
    return hmac.compare_digest(actual.lower(), expected.lower())


def _download(url: str, timeout: float = 30) -> bytes:
    """Télécharge `url` et retourne son contenu brut (lève `Fail` en cas d'erreur)."""
    req = urllib.request.Request(url, headers={"User-Agent": f"agent-runner/{VERSION}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except (OSError, http.client.HTTPException) as exc:
        raise Fail(f"téléchargement impossible : {url} ({exc})") from exc


def _default_target_bin() -> Path:
    return Path(os.environ.get("BIN_DIR") or Path.home() / ".local/bin") / "agent-runner"


def _replace_atomically(target_bin: Path, data: bytes) -> None:
    """Écrit `data` dans un fichier temporaire voisin puis remplace `target_bin` atomiquement."""
    target_bin.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target_bin.parent, prefix=".agent-runner-", delete=False
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(data)
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target_bin)
    except BaseException:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise


def perform_update(target_bin: Path | None = None, check_only: bool = False) -> int:
    """Télécharge la dernière release, vérifie son SHA256 et remplace le binaire."""
    target_bin = Path(target_bin) if target_bin is not None else _default_target_bin()
    latest = fetch_latest_version(timeout=10)
    if latest is None:
        raise Fail(f"impossible d'interroger les releases GitHub de {GITHUB_REPO}")
    _write_cache(cache_path(), latest)
    if parse_version(latest) <= parse_version(VERSION):
        print(f"agent-runner {VERSION} est déjà à jour.")
        return 0
    if check_only:
        print(f"Nouvelle version disponible : {latest} (installée : {VERSION}) — lancez 'agent-runner update'.")
        return 0

    base = f"https://github.com/{GITHUB_REPO}/releases/latest/download"
    binary = _download(f"{base}/agent-runner", timeout=30)
    try:
        sha_text = _download(f"{base}/agent-runner.sha256", timeout=30).decode("utf-8", "replace")
    except Fail:
        sha_text = ""
    if not sha_text.strip() or not verify_sha256(binary, sha_text, "agent-runner"):
        raise Fail("vérification SHA256 échouée — mise à jour annulée")

    try:
        _replace_atomically(target_bin, binary)
    except OSError as exc:
        raise Fail(f"remplacement de {target_bin} impossible : {exc}") from exc
    _write_cache(cache_path(), latest)
    print(f"agent-runner mis à jour : {VERSION} → {latest} ({target_bin})")

    try:
        proc = subprocess.run([str(target_bin), "install"], check=False)
    except OSError as exc:
        raise Fail(f"binaire mis à jour mais 'agent-runner install' a échoué : {exc}") from exc
    if proc.returncode != 0:
        raise Fail(
            f"binaire mis à jour mais 'agent-runner install' a échoué (code {proc.returncode})"
        )
    return 0
