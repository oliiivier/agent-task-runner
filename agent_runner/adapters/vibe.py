"""Adaptateur pour `vibe -p` (Mistral Vibe CLI, flux `--output streaming` : JSONL).

Particularités par rapport aux autres adaptateurs (formats vérifiés sur vibe 3.2.7) :
- Pas d'événement `result` final dans le flux streaming : les métriques (tokens, coût, outcome)
  sont lues dans `export.json` écrit via `--output-dir` dans un répertoire temporaire.
- Événements streaming : `message` (role user/assistant), `reasoning`, `effect` (appels d'outils).
  Tous les événements d'un même tour partagent le même `turnId`.
- `outcome` dans export.json : `finished` (succès), `turn_limit` (max-turns atteint, exit 3),
  `usage_error` (modèle invalide, exit 1).
- Pas de moyen fiable de vérifier la connexion : `auth_problem()` retourne None (indéterminable).
- Pas d'endpoint de quota/usage : `get_usage_windows()` retourne None.
- Pas de catalogue de modèles exposé : `list_models()` retourne None.
- `allowed_tools` (syntaxe Claude `Bash(git:*)`) n'est pas transmis : `--enabled-tools` attend
  des noms d'outils natifs Vibe. `supports_allowed_tools = False`.
- `--model` et `--thinking` ne s'appliquent qu'aux nouvelles sessions : omis avec `--resume`.
- Les niveaux `--thinking` dépendent du modèle : table `THINKING_MAP` de conversion.
- `cost_usd` vaut toujours 0 dans export.json (auth OIDC, pas de facturation par token) :
  `supports_max_budget = False` (--max-price inopérant) et le coût est estimé à partir
  des tokens et des tarifs publics dans `finalize()`.
- `input_tokens` dans export.json inclut les tokens cachés : `tokens_in` est calculé
  comme `max(0, input_tokens - cached_input_tokens)`.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from pathlib import Path

from .base import Adapter, AttemptResult, RunRequest

# Niveaux --thinking supportés par chaque modèle (vérifié sur vibe 3.2.7).
# N2 utilise "medium" par défaut or Flash/Nano ne supportent pas "medium" : conversion nécessaire.
THINKING_MAP: dict[str, dict[str, str]] = {
    "mistral-5-0-nano": {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"},
    "mistral-5-0-flash": {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"},
    "mistral-large-4-0": {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"},
    "zai-glm-5-3": {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"},
    "deepseek-v4-1-flash-1017": {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"},
}
DEFAULT_THINKING = "medium"

# Outcomes export.json → interprétation
OUTCOME_FINISHED = "finished"
OUTCOME_TURN_LIMIT = "turn_limit"
OUTCOME_USAGE_ERROR = "usage_error"


class VibeAdapter(Adapter):
    name = "vibe"
    executable = "vibe"
    default_chain = ["mistral-5-0-nano", "mistral-5-0-flash", "mistral-large-4-0"]
    requires_result = True
    supports_allowed_tools = False  # syntaxe Claude (Bash(git:*)) incompatible avec --enabled-tools
    supports_resume = True
    supports_max_turns = True  # natif via --max-turns
    supports_max_budget = False  # cost_usd toujours 0 (auth OIDC) : --max-price inopérant
    supports_timeout = True  # surveillance runner uniquement (pas de --time-limit)
    recommended_usage = "tâches Mistral, grand contexte, rapport qualité/prix"
    baseline_model = "mistral-large-4-0"
    model_metadata = {
        "mistral-5-0-nano": {
            "level": "N1",
            "context": "128k",
            "cost": "$",
            # Prix officiels Mistral (docs.mistral.ai/inference/pricing, déc. 2026) :
            # input=$0.105/M, cached_input=$0.0125/M, output=$0.30/M
            "pricing": (0.105, 0.105, 0.0125, 0.30),
            "desc": "tâches mécaniques, format, doc, scripts simples",
        },
        "mistral-5-0-flash": {
            "level": "N2",
            "context": "256k",
            "cost": "$$",
            # input=$0.21/M, cached_input=$0.025/M, output=$0.60/M
            "pricing": (0.21, 0.21, 0.025, 0.60),
            "desc": "logique standard, nouvelles fonctions, refactor",
        },
        "mistral-large-4-0": {
            "level": "N3",
            "context": "256k",
            "cost": "$$$",
            # input=$0.70/M, cached_input=$0.07/M, output=$2.10/M
            "pricing": (0.70, 0.70, 0.07, 2.10),
            "premium": True,
            "desc": "raisonnement avancé, architecture, diagnostic",
        },
    }

    def __init__(self, exclude: list[str] | None = None) -> None:
        super().__init__(exclude)
        self._seen_turns: set[str] = set()
        self._tmp_dir: tempfile.TemporaryDirectory | None = None

    def _convert_effort(self, model: str, effort: str | None) -> str | None:
        """Convertit l'effort générique en niveau --thinking supporté par le modèle."""
        if not effort:
            return None
        mapping = THINKING_MAP.get(model, {})
        return mapping.get(effort, effort)

    def auth_problem(self) -> str | None:
        # Indéterminable de façon fiable : `vibe config schema` réussit même déconnecté,
        # l'auth OIDC n'expose pas de variable d'env. On ne bloque pas.
        return None

    def list_models(self) -> dict[str, list[str]] | None:
        # Pas de catalogue exposé : `vibe config schema` est un JSON Schema, pas une liste.
        return None

    def get_usage_windows(self) -> list | None:
        self.last_usage_error = "non exposé par le CLI"
        return None

    def resolve_model(self, model: str, effort: str | None, catalog: dict[str, list[str]] | None) -> str:
        return model

    def build_command(self, req: RunRequest) -> list[str]:
        # Nettoie l'éventuel répertoire temporaire précédent (fuite si Popen a échoué).
        if self._tmp_dir is not None:
            self._tmp_dir.cleanup()
            self._tmp_dir = None
        self._seen_turns = set()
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
        # --max-price non transmis : cost_usd vaut toujours 0 avec l'auth OIDC,
        # donc le plafond budget côté CLI ne peut pas fonctionner.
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
        kind = event.get("type", "")
        if kind == "message":
            role = event.get("role", "")
            if role == "assistant":
                turn_id = event.get("turnId", "")
                if turn_id and turn_id not in self._seen_turns:
                    self._seen_turns.add(turn_id)
                    state.turns += 1
                    # Le plafond est dépassé dès qu'un tour de plus que max_turns démarre.
                    if state.turns > req.max_turns:
                        return True
                # Capture le texte du dernier message assistant.
                content = event.get("content") or []
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        state.result_text = str(block.get("text") or "")
        return False

    def finalize(self, state: AttemptResult, lines: list[str], req: RunRequest) -> None:
        try:
            export_path = Path(self._tmp_dir.name) / "export.json" if self._tmp_dir else None
            data: dict | None = None
            if export_path and export_path.is_file():
                try:
                    data = json.loads(export_path.read_text(encoding="utf-8"))
                except (OSError, json.JSONDecodeError):
                    data = None

            if data is None:
                # Pas d'export.json (process tué avant écriture) : on garde ce qu'on a pu
                # collecter dans on_line (turns, result_text) et on laisse les compteurs à 0.
                state.final_json = {"error": "export.json absent (process interrompu)"}
                return

            # final_json alimente detect_quota() et le fichier <task>.json (base.py).
            state.final_json = data

            outcome = data.get("outcome", "")
            stop_reason = data.get("stop_reason")
            error = data.get("error")

            state.has_result = outcome == OUTCOME_FINISHED
            state.is_error = (
                outcome == OUTCOME_USAGE_ERROR
                or (isinstance(error, dict) and error.get("message"))
                or (isinstance(error, str) and bool(error))
            )
            state.max_turns_hit = outcome == OUTCOME_TURN_LIMIT or stop_reason == "limit"

            usage = data.get("usage") or {}
            # input_tokens inclut les tokens cachés : on soustrait pour obtenir
            # les tokens d'entrée "réels" (non cachés), comme pour Claude.
            raw_input = int(usage.get("input_tokens") or 0)
            cached = int(usage.get("cached_input_tokens") or 0)
            state.tokens_in = max(0, raw_input - cached)
            state.cache_read = cached
            state.tokens_out = int(usage.get("output_tokens") or 0)
            state.cost_usd = float(data.get("cost_usd") or 0.0)
            # cost_usd vaut toujours 0 avec l'auth OIDC : on estime le coût
            # à partir des tokens et des tarifs publics pour le reporting.
            if state.cost_usd == 0.0:
                pricing = self.get_model_pricing(req.model)
                if pricing:
                    state.cost_usd = self.estimate_cost(
                        pricing, state.tokens_in, 0, state.cache_read, state.tokens_out
                    )
            state.turns = max(state.turns, int(data.get("steps") or 0))

            # Message d'erreur lisible pour le diagnostic.
            if state.is_error and not state.result_text:
                if isinstance(error, dict):
                    state.result_text = str(error.get("message") or "")
                elif isinstance(error, str):
                    state.result_text = error

        finally:
            if self._tmp_dir is not None:
                self._tmp_dir.cleanup()
                self._tmp_dir = None
