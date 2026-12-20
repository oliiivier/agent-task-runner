"""Adaptateur pour `vibe -p` (Mistral Vibe CLI, flux `--output streaming` : JSONL).

Vérifié par des exécutions réelles sur vibe 3.2.7 (connexion OIDC) :
- pas d'événement `result` final : les métriques viennent d'`export.json` (`--output-dir`), écrit à chaque
  sortie, y compris sur SIGTERM (`outcome: terminated`) ;
- `turnId` identifie le prompt, pas un tour d'assistant : le plafond est appliqué par `--max-turns`
  (`outcome: turn_limit`, code 3) et les tours sont lus dans `steps` ;
- `steps` et `usage` ne couvrent que l'exécution en cours, même avec `--resume` (pas de cumul) ;
- `input_tokens` inclut les tokens en cache, soustraits ici pour ne pas les compter deux fois ;
- `cost_usd` vaut 0 et `--max-price` ne coupe rien, même sur Large : budget non pris en charge, coût estimé
  par `report` depuis les tokens ;
- avec `accept-edits`, les commandes shell sont refusées en headless mais `outcome` reste `finished` (code 0) ;
- un niveau `--thinking` non proposé par le modèle fait échouer l'appel (HTTP 400) ;
- `--model` et `--thinking` ne valent que pour une nouvelle session : omis avec `--resume`.
Connexion et usage mensuel du forfait sont lus via `vibe-app-server` (installé avec `vibe`, protocole interne :
toute réponse inattendue vaut « inconnu »), sans appel au modèle. Pas de catalogue exposé ; `allowed_tools`
(syntaxe Claude) n'est pas transmis.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import tempfile
import threading
from dataclasses import replace
from pathlib import Path

from .base import MONTH_MIN, Adapter, AttemptResult, RunRequest, WindowQuota, format_reset_delay

# Conversion de l'effort générique vers les niveaux acceptés par chaque modèle.
_LOW_HIGH_MAX = {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"}
_LOW_MEDIUM_HIGH = {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"}
THINKING_MAP: dict[str, dict[str, str]] = {
    "mistral-5-0-nano": _LOW_HIGH_MAX,
    "mistral-5-0-flash": _LOW_HIGH_MAX,
    "mistral-large-4-0": _LOW_MEDIUM_HIGH,
    "zai-glm-5-3": _LOW_HIGH_MAX,
    "zai-glm-5-3-flash": _LOW_HIGH_MAX,
    "deepseek-v4-1-flash-1017": _LOW_HIGH_MAX,
}

ACCOUNT_TIMEOUT_SEC = 15  # ~4,5 s constatées, surtout le démarrage de vibe-app-server
OUTCOME_FINISHED = "finished"
OUTCOME_TURN_LIMIT = "turn_limit"
HEADLESS_DENIED_RE = re.compile(r"needs approval, which a headless run cannot give", re.IGNORECASE)
# Les blocs `reasoning-<uuid>-N` et `assistant-<uuid>` d'un même tour partagent le même uuid.
_STEP_ID_RE = re.compile(r"(?:assistant|reasoning)-([0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12})")


class AccountError(Exception):
    """Compte Vibe illisible ; `signed_out` si Vibe répond explicitement qu'il n'est pas connecté."""

    def __init__(self, message: str, signed_out: bool = False) -> None:
        super().__init__(message)
        self.signed_out = signed_out


def read_account(executable: str) -> dict:
    """Lit le compte (`status`, `plan`, `budget`) en JSON-RPC auprès de `vibe-app-server`, comme `/usage`."""
    found = shutil.which(executable)
    if not found:
        raise AccountError(f"{executable} introuvable dans le PATH")
    # Même installation que `vibe` : jamais un autre vibe-app-server du PATH.
    servers = [p.parent / "vibe-app-server" for p in (Path(found), Path(found).resolve())]
    server = next((p for p in servers if p.is_file()), None)
    if server is None:
        raise AccountError("vibe-app-server introuvable à côté de vibe")
    with tempfile.TemporaryDirectory(prefix="agent-runner-vibe-") as cwd:  # hors dépôt : aucune config projet lue
        try:
            proc = subprocess.Popen([str(server)], cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, errors="replace", start_new_session=True)
        except OSError as exc:
            raise AccountError(f"impossible de lancer vibe-app-server : {exc}") from exc

        def kill() -> None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        def send(message: dict) -> None:
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
            proc.stdin.flush()

        def call(id_: int, method: str, params: dict) -> dict:
            send({"id": id_, "method": method, "params": params})
            for line in proc.stdout:
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(msg, dict) or msg.get("id") != id_ or "method" in msg:
                    continue  # notification, ou requête du serveur
                if error := msg.get("error"):
                    code = error.get("code") if isinstance(error, dict) else error
                    raise AccountError(f"vibe-app-server : {code} sur {method}", signed_out=code == "unauthorized")
                return msg["result"]
            raise AccountError(f"vibe-app-server : pas de réponse à {method}")

        timer = threading.Timer(ACCOUNT_TIMEOUT_SEC, kill)
        timer.daemon = True
        timer.start()
        try:
            # Sans `entrypoint`, le serveur ignore la connexion du CLI et réclame une clé API.
            call(1, "initialize", {"clientInfo": {"name": "agent-runner", "version": "1",
                                                  "entrypoint": "programmatic"}})
            send({"method": "initialized", "params": {}})
            opened = call(2, "session/start", {"kind": "ephemeral", "agentConfig": {"cwd": cwd}})
            account = call(3, "account/read", {"sessionId": opened["state"]["session"]["id"]})["account"]
            if not isinstance(account, dict):
                raise TypeError("account")
            return account
        except (OSError, KeyError, TypeError) as exc:
            raise AccountError(f"réponse inattendue de vibe-app-server ({type(exc).__name__})") from exc
        finally:
            timer.cancel()
            kill()
            proc.wait()
            for pipe in (proc.stdin, proc.stdout):
                try:
                    pipe.close()
                except OSError:
                    pass  # requête restée dans le tampon d'un serveur déjà arrêté


class VibeAdapter(Adapter):
    name = "vibe"
    executable = "vibe"
    install_url = "https://mistral.ai/vibe/install.sh"
    # À ajouter dans [escalation] pour les activer : `mistral-5-0-nano` (avant flash : moins cher, nettement moins
    # bien noté) et `mistral-large-4-0` (après flash : plus cher, et moins bien noté).
    default_chain = ["mistral-5-0-flash"]
    requires_result = True
    supports_allowed_tools = False  # syntaxe Claude (Bash(git:*)) incompatible avec --enabled-tools
    supports_resume = True
    supports_max_turns = True  # natif via --max-turns
    supports_max_budget = False  # --max-price sans effet constaté (cost_usd à 0)
    commits_with_accept = False  # shell refusé en headless
    supports_timeout = True  # surveillance runner uniquement (pas de --time-limit)
    recommended_usage = "tâches Mistral, grand contexte, rapport qualité/prix"
    baseline_model = "mistral-large-4-0"
    model_metadata = {
        "mistral-5-0-nano": {
            "level": "N1",
            "context": "1M",
            "cost": "$",
            # Prix officiels Mistral (docs.mistral.ai/inference/pricing, déc. 2026) :
            # input=$0.105/M, cached_input=$0.0125/M, output=$0.30/M
            "pricing": (0.105, 0.105, 0.0125, 0.30),
            "desc": "tâches mécaniques, format, doc, scripts simples",
        },
        "mistral-5-0-flash": {
            "level": "N1",
            "also_levels": ("N2",),  # point de départ du N1 et du N2 (l'effort les distingue)
            "context": "1M",
            "cost": "$$",
            # input=$0.21/M, cached_input=$0.025/M, output=$0.60/M
            "pricing": (0.21, 0.21, 0.025, 0.60),
            "needs_verify": ("N2",),  # affecté automatiquement en N2 seulement si `verify_cmd` contrôle le résultat
            "desc": "mécanique (low) à logique standard, nouvelles fonctions, refactor",
        },
        "mistral-large-4-0": {
            "level": "N3",
            "context": "1M",
            "cost": "$$$",
            # input=$0.70/M, cached_input=$0.07/M, output=$2.10/M
            "pricing": (0.70, 0.70, 0.07, 2.10),
            "premium": True,
            "desc": "raisonnement avancé, architecture, diagnostic",
        },
    }

    _probed_account: dict | None = None  # partagé entre instances : probe et usage en créent chacun une

    def __init__(self, exclude: list[str] | None = None) -> None:
        super().__init__(exclude)
        self._seen_steps: set[str] = set()
        self._tmp_dir: tempfile.TemporaryDirectory | None = None

    def _convert_effort(self, model: str, effort: str | None) -> str | None:
        """Convertit l'effort générique en niveau --thinking supporté par le modèle."""
        if not effort:
            return None
        mapping = THINKING_MAP.get(model, {})
        return mapping.get(effort, effort)

    def auth_problem(self) -> str | None:
        try:
            account = read_account(self.executable)
        except AccountError as exc:
            # Autre échec (protocole modifié, délai) : indéterminable, on ne bloque pas.
            return "non connecté (lancer `vibe`)" if exc.signed_out else None
        if account.get("status") in ("missing_key", "unauthorized"):
            return "non connecté (lancer `vibe`)"
        VibeAdapter._probed_account = account
        return None

    def list_models(self) -> dict[str, list[str]] | None:
        # Pas de catalogue exposé : `vibe config schema` est un JSON Schema, pas une liste.
        return None

    def get_usage_windows(self) -> list[WindowQuota] | None:
        """Part utilisée du forfait mensuel Vibe (seule fenêtre exposée)."""
        self.last_usage_error = None
        # La sonde de connexion vient de lire le compte : sa réponse sert une fois, puis on relit.
        account, VibeAdapter._probed_account = VibeAdapter._probed_account, None
        try:
            budget = (account or read_account(self.executable)).get("budget")
        except AccountError as exc:
            self.last_usage_error = str(exc)
            return None
        used = budget.get("usagePercentage") if isinstance(budget, dict) else None
        if not isinstance(used, (int, float)):
            self.last_usage_error = "aucun forfait Vibe lisible (clé API ou droits insuffisants)"
            return None
        resets_at = budget.get("resetAt")
        delay, mins = format_reset_delay(resets_at)
        return [WindowQuota("mois", float(used), resets_at, delay, mins, MONTH_MIN)]

    def resolve_model(self, model: str, effort: str | None, catalog: dict[str, list[str]] | None) -> str:
        return model

    def build_command(self, req: RunRequest) -> list[str]:
        # Nettoie l'éventuel répertoire temporaire précédent (fuite si Popen a échoué).
        if self._tmp_dir is not None:
            self._tmp_dir.cleanup()
            self._tmp_dir = None
        self._seen_steps = set()
        self._tmp_dir = tempfile.TemporaryDirectory(prefix="agent-runner-vibe-")

        cmd = [
            self.executable,
            "-p", req.prompt,
            "--output", "streaming",
            "--output-dir", self._tmp_dir.name,
        ]
        # --model et --thinking ne s'appliquent qu'aux nouvelles sessions.
        if not req.resume:
            cmd += ["--model", req.model]
            thinking = self._convert_effort(req.model, req.effort)
            if thinking:
                cmd += ["--thinking", thinking]
        if req.session_id:
            cmd += ["--resume", req.session_id] if req.resume else ["--session-id", req.session_id]
        if req.max_turns > 0:
            cmd += ["--max-turns", str(req.max_turns)]
        if req.permission_mode == "bypass":
            cmd.append("--auto-approve")
        else:
            cmd += ["--approval-policy", "accept-edits"]
        cmd += req.extra_args
        return cmd

    def on_line(self, line: str, state: AttemptResult, req: RunRequest) -> bool:
        line = line.strip()
        if not line.startswith("{"):
            return False
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return False
        step = _STEP_ID_RE.match(str(event.get("id") or ""))
        if step and step[1] not in self._seen_steps:  # repli si export.json manque ; sinon `steps` fait foi
            self._seen_steps.add(step[1])
            state.turns += 1
        if event.get("type") == "message" and event.get("role") == "assistant":
            for block in event.get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    state.result_text = str(block.get("text") or "")
        return False  # plafond de tours appliqué par le CLI (`--max-turns`)

    def finalize(self, state: AttemptResult, lines: list[str], req: RunRequest) -> None:
        if req.permission_mode != "bypass":
            state.permission_denied = any(
                HEADLESS_DENIED_RE.search(ln) for ln in lines if not ln.lstrip().startswith("{"))
        data = self._read_export()
        if data is None:
            return  # processus tué avant l'export : base.py signale l'absence de résultat
        state.final_json = data  # alimente detect_quota() et le .json de la tentative

        outcome = data.get("outcome")
        error = data.get("error")
        message = error.get("message") if isinstance(error, dict) else error
        state.has_result = outcome == OUTCOME_FINISHED
        state.max_turns_hit = outcome == OUTCOME_TURN_LIMIT
        state.is_error = bool(message) or outcome not in (OUTCOME_FINISHED, OUTCOME_TURN_LIMIT)
        if message:
            state.result_text = str(message)

        usage = data.get("usage") or {}
        cached = int(usage.get("cached_input_tokens") or 0)
        state.tokens_in = max(0, int(usage.get("input_tokens") or 0) - cached)
        state.cache_read = cached
        state.tokens_out = int(usage.get("output_tokens") or 0)
        state.cost_usd = float(data.get("cost_usd") or 0.0)
        state.turns = int(data.get("steps") or state.turns)

    def _read_export(self) -> dict | None:
        """Lit `export.json` puis supprime le répertoire temporaire de la tentative."""
        if self._tmp_dir is None:
            return None
        try:
            data = json.loads((Path(self._tmp_dir.name) / "export.json").read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return None
            data.pop("config", None)  # volumineux, et peut contenir des réglages privés (serveurs MCP)
            return data
        except (OSError, json.JSONDecodeError):
            return None
        finally:
            self._tmp_dir.cleanup()
            self._tmp_dir = None

    def detect_quota(self, state: AttemptResult, lines: list[str]) -> bool:
        # `result_text` peut contenir la prose de l'agent ; l'erreur du CLI est dans final_json et sur stderr.
        return super().detect_quota(replace(state, result_text=""), lines)
