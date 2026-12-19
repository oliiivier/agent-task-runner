# Plan : Ajouter le support de Mistral Vibe (`vibe`) comme runner

## Objectif

Créer un adaptateur dédié `VibeAdapter` dans `agent_runner/adapters/vibe.py` permettant d'utiliser le CLI
Mistral Vibe (`vibe`) comme runner dans agent-task-runner, au même titre que `claude`, `codex` et `agy`.

## Étape 0 : Capture de vraies sorties (prérequis)

Avant toute implémentation, capturer des sorties réelles de `vibe` pour figer les formats exacts
et servir de données de test :

```bash
# 1. Succès simple avec tool call
vibe -p "Crée un fichier hello.txt avec 'hello' dedans puis fais git add et git commit" \
  --output streaming --output-dir /tmp/vibe-cap-success --auto-approve

# 2. Cas max-turns
vibe -p "Réponds juste 'ok'" --output streaming --output-dir /tmp/vibe-cap-maxturns --max-turns 1

# 3. Cas erreur / quota (si possible de simuler)
vibe -p "test" --output streaming --output-dir /tmp/vibe-cap-error --model alias-inexistant

# 4. Reprise de session
vibe -p "première question" --output streaming --output-dir /tmp/vibe-cap-s1 --session-id <UUID>
vibe --resume <UUID> -p "deuxième question" --output streaming --output-dir /tmp/vibe-cap-s2

# 5. Comportement accept-edits sur git commit en headless
vibe -p "fais git commit" --output streaming --output-dir /tmp/vibe-cap-accept --approval-policy accept-edits

# 6. vibe config schema SANS clé API (déconnecté)
env -u MISTRAL_API_KEY vibe config schema
```

**À documenter dans les résultats de capture** :
- Format JSON exact des événements `tool_call` et `tool_result` (champs, structure)
- Répétition ou non de `turnId` entre événements d'un même tour
- Structure exacte de `export.json` : `outcome`, `stop_reason`, `error`, `usage`, valeurs en cas de max-turns/erreur/SIGTERM
- Code retour de `--time-limit` (exit 3 ?) et présence/absence d'export.json
- Comportement de `--approval-policy accept-edits` sur `git commit` en headless (auto-approuvé ou refusé ?)
- Tokens/coût cumulés ou non après `--resume`
- Sortie de `vibe config schema` sans authentification (prouve-t-elle la connexion ?)

Ces captures serviront de fixtures pour les tests unitaires et d'intégration.

---

## Contexte technique

### Interface `Adapter` (dans `adapters/base.py`)

Tout adaptateur hérite de `Adapter` et implémente :

| Méthode | Rôle |
|---|---|
| `build_command(req) -> list[str]` | Construit la ligne de commande CLI |
| `on_line(line, state, req) -> bool` | Parse chaque ligne de sortie ; `True` = interruption (max_turns) |
| `finalize(state, lines, req)` | Complète tokens/coût/résultat après terminaison du process |
| `auth_problem() -> str \| None` | Motif d'indisponibilité (non connecté) |
| `list_models() -> dict \| None` | Catalogue `{famille: [efforts]}` exposé par le CLI |
| `get_usage_windows() -> list[WindowQuota] \| None` | Fenêtres de quota fournisseur |
| `resolve_model(model, effort, catalog) -> str` | Résolution de l'alias modèle réel |

Flags de capacité (attributs de classe) : `name`, `executable`, `default_chain`, `requires_result`,
`supports_allowed_tools`, `supports_resume`, `supports_max_turns`, `supports_max_budget`,
`supports_timeout`, `recommended_usage`, `baseline_model`, `model_metadata`, `exclude`.

**Contrainte d'architecture** : `adapters/*` ne dépend que de `adapters/base.py` et de la stdlib.

### Mistral Vibe CLI (v3.2.7) — faits vérifiés et corrections

- Exécutable : `vibe`
- Mode headless : `vibe -p <prompt>` (ou stdin)
- Format streaming : `--output streaming` → JSONL (un événement JSON par ligne)
- Export final : `--output-dir <DIR>` → écrit `export.json` avec `outcome`, `stop_reason`, `error`,
  `session_id`, `usage{input_tokens, output_tokens, cached_input_tokens}`, `cost_usd`, `steps`,
  `config{active_model, ...}`
- Flags clés :
  - `--model <ALIAS>` : alias modèle — **ne s'applique qu'aux nouvelles sessions** (à omettre avec `--resume`)
  - `--thinking <LEVEL>` : `off|low|medium|high|xhigh|max` — **niveaux dépendants du modèle**
    (Flash/Nano : low/high/max ; Large : low/medium/high) — **ne s'applique qu'aux nouvelles sessions**
  - `--max-turns <N>` : plafond de tours assistant
  - `--max-price <USD>` : plafond coût cumulatif
  - `--session-id <UUID>` / `--resume <UUID>` : persistance/reprise de session
  - `--approval-policy <NAME>` : `ask|accept-edits|smart-approve|auto-approve`
  - `--auto-approve` (alias `--yolo`) : approuve tout (équivalent `bypass`)
  - ~~`--enabled-tools <TOOL>`~~ : **non utilisé** (syntaxe incompatible avec `allowed_tools` Claude)
  - ~~`--time-limit <SEC>`~~ : **non utilisé** (double le timeout déjà surveillé par le runner)
- Catalogue modèles par défaut : `mistral-large-4-0`, `mistral-5-0-flash`, `mistral-5-0-nano`, `zai-glm-5-3`
- Auth : OIDC ou `MISTRAL_API_KEY` ; **pas de moyen fiable de vérifier la connexion**
  (`vibe config schema` affiche un schéma statique même déconnecté)
- Pas d'endpoint HTTP de quota/usage exposé
- `vibe config schema` retourne un **JSON Schema** (pas une liste de modèles) :
  `catalog_model_aliases` n'y est qu'une définition de type, pas les valeurs réelles

### Événements streaming Vibe (JSONL) — formats à confirmer par l'étape 0

```json
{"type":"message","role":"user","content":[{"type":"text","text":"..."}],"sessionId":"...","turnId":"..."}
{"type":"reasoning","text":"...","outcome":{"type":"committed"}}
{"type":"message","role":"assistant","content":[{"type":"text","text":"..."}],"source":"harness","turnId":"..."}
{"type":"tool_call", ...}     // format exact à capturer
{"type":"tool_result", ...}   // format exact à capturer
```

**Différence clé avec Claude/Codex** : pas d'événement `result` final dans le flux streaming.
Les métriques finales (tokens, coût, outcome) sont dans `export.json` écrit via `--output-dir`.

**Pas de collision avec Claude/Codex dans `logs.py`** : Claude utilise `type` ∈
(`system`, `assistant`, `user`, `result`), Codex utilise `thread.started`, `item.completed`, etc.
Le type `message` de Vibe est distinct.

---

## Fichiers à créer / modifier

### 1. Créer `agent_runner/adapters/vibe.py`

Nouvelle classe `VibeAdapter(Adapter)` :

```python
"""Adaptateur pour `vibe -p` (Mistral Vibe CLI, flux `--output streaming` : JSONL).

Particularités par rapport aux autres adaptateurs :
- Pas d'événement `result` final dans le flux streaming : les métriques (tokens, coût, outcome)
  sont lues dans `export.json` écrit via `--output-dir` dans un répertoire temporaire.
- Pas de moyen fiable de vérifier la connexion : `auth_problem()` retourne None (indéterminable).
- Pas d'endpoint de quota/usage : `get_usage_windows()` retourne None.
- Pas de catalogue de modèles exposé : `list_models()` retourne None (vibe config schema
  est un JSON Schema, pas une liste de modèles).
- `allowed_tools` (syntaxe Claude `Bash(git:*)`) n'est pas transmis : `--enabled-tools` attend
  des noms d'outils natifs Vibe. `supports_allowed_tools = False`.
- `--model` et `--thinking` ne s'appliquent qu'aux nouvelles sessions : omis avec `--resume`.
- Les niveaux `--thinking` dépendent du modèle : une table de conversion mappe les efforts
  génériques (low/medium/high/xhigh/max) vers les niveaux supportés par chaque modèle.
"""
```

**Attributs de classe** :
- `name = "vibe"`
- `executable = "vibe"`
- `default_chain = ["mistral-5-0-nano", "mistral-5-0-flash", "mistral-large-4-0"]`
- `requires_result = True` (via export.json `outcome`)
- `supports_allowed_tools = False` (syntaxe incompatible : `Bash(git:*)` vs noms d'outils Vibe)
- `supports_resume = True` (via `--session-id` / `--resume`)
- `supports_max_turns = True` (via `--max-turns`, natif Vibe)
- `supports_max_budget = True` (via `--max-price`)
- `supports_timeout = True` (surveillance runner uniquement, pas de `--time-limit`)
- `recommended_usage = "tâches Mistral, grand contexte, rapport qualité/prix"`
- `baseline_model = "mistral-large-4-0"`
- `model_metadata` :
  ```python
  model_metadata = {
      "mistral-5-0-nano": {
          "level": "N1", "context": "128k", "cost": "$",
          "pricing": (0.10, 0.10, 0.02, 0.30),  # à ajuster avec les vrais tarifs
          "desc": "tâches mécaniques, format, doc, scripts simples",
      },
      "mistral-5-0-flash": {
          "level": "N2", "context": "256k", "cost": "$$",
          "pricing": (0.50, 0.50, 0.10, 1.50),  # à ajuster avec les vrais tarifs
          "desc": "logique standard, nouvelles fonctions, refactor",
      },
      "mistral-large-4-0": {
          "level": "N3", "context": "256k", "cost": "$$$",
          "pricing": (2.00, 2.00, 0.50, 6.00),  # à ajuster avec les vrais tarifs
          "premium": True,
          "desc": "raisonnement avancé, architecture, diagnostic",
      },
  }
  ```

**Table de conversion des efforts** (niveaux `--thinking` par modèle) :

```python
# Niveaux --thinking supportés par chaque modèle (à confirmer par l'étape 0).
# N2 utilise "medium" par défaut or Flash/Nano ne supportent pas "medium" : conversion nécessaire.
THINKING_MAP = {
    "mistral-5-0-nano":  {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"},
    "mistral-5-0-flash": {"low": "low", "medium": "high", "high": "high", "xhigh": "max", "max": "max"},
    "mistral-large-4-0": {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"},
}
DEFAULT_THINKING = "medium"
```

**Méthodes à implémenter** :

| Méthode | Implémentation |
|---|---|
| `build_command(req)` | Nettoie l'éventuel `--output-dir` précédent. Crée un `tempfile.TemporaryDirectory()` (conserve l'objet, pas seulement le chemin). Construit : `vibe -p <prompt> --output streaming --output-dir <tmp> [--model <alias> si pas resume] [--thinking <level converti> si pas resume] [--max-turns N] [--max-price USD] [--session-id UUID / --resume UUID] [--approval-policy accept-edits \| --auto-approve] <extra_args>`. **Ne passe pas `--enabled-tools` ni `--time-limit`**. |
| `on_line(line, state, req)` | Parse JSONL. Déduplique les tours par `turnId` (set `self._seen_turns`, comme `self._seen` dans claude.py). Incrémente `state.turns` pour chaque nouveau `turnId` d'event `message` role=`assistant`. Capture `result_text` du dernier message assistant. Retourne `True` si `turns > max_turns`. |
| `finalize(state, lines, req)` | Lit `export.json` depuis `--output-dir` (gère l'absence du fichier si process tué). Remplit `state.final_json = export_data` (pour `detect_quota` et le fichier `<task>.json`). Remplit `tokens_in`, `cache_read`, `tokens_out`, `cost_usd`, `turns` (steps), `has_result` (outcome=="finished"), `is_error` (outcome=="error" ou error!=null), `result_text`. Détecte `max_turns_hit` via `stop_reason`. Détecte `timed_out` si returncode == 3 (--time-limit, si utilisé). Nettoie le TemporaryDirectory dans un `finally`. |
| `auth_problem()` | Retourne `None` (indéterminable de façon fiable : `vibe config schema` réussit même déconnecté, OIDC sans variable d'env). |
| `list_models()` | Retourne `None` (pas de catalogue exposé ; `vibe config schema` est un JSON Schema). |
| `get_usage_windows()` | Retourne `None` et pose `self.last_usage_error = "non exposé par le CLI"`. |
| `resolve_model(model, effort, catalog)` | Retourne `model` tel quel (les alias Vibe sont des identifiants complets). |

**Gestion du cycle de vie du `--output-dir` temporaire** :
- `build_command` : nettoie l'éventuel répertoire précédent (`self._tmp_dir.cleanup()` si existant),
  puis crée un nouveau `tempfile.TemporaryDirectory()` stocké dans `self._tmp_dir`.
- `finalize` : lit `export.json`, puis nettoie dans un bloc `finally`.
- **Cas `Popen` qui lève `OSError`** (base.py:160-166) : `finalize` n'est jamais appelé → fuite.
  Solution : surcharger `run()` ou nettoyer au début du prochain `build_command` (déjà prévu).
  Alternative : utiliser un répertoire déterministe sous `logs/` plutôt que `tempfile`.

**Détection `permission_denied`** (à implémenter si l'étape 0 confirme que accept-edits bloque git commit) :
- Dans `finalize`, chercher dans les lignes de sortie un motif de refus headless (comme
  `HEADLESS_DENIED_RE` dans agy.py) et poser `state.permission_denied = True`.

### 2. Modifier `agent_runner/adapters/__init__.py`

```python
from .vibe import VibeAdapter

ADAPTERS: dict[str, type[Adapter]] = {
    "claude": ClaudeAdapter,
    "agy": AgyAdapter,
    "codex": CodexAdapter,
    "vibe": VibeAdapter,  # optionnel : sans effet s'il n'est pas installé
}
```

### 3. Modifier `agent_runner/config.py` (DEFAULTS)

- `escalation` : inclus automatiquement via `{adapter: list(cls.default_chain) for adapter, cls in ADAPTERS.items()}`
- `fallback_map` : **uniquement les mappings Claude ↔ Vibe** (le calcul par rang dans `map_model`
  gère déjà agy↔vibe et codex↔vibe de façon équivalente) :
  ```python
  "fallback_map": {
      "agy": { ... inchangé ... },
      "claude": {
          "gemini-4-hydrogen": "haiku", "gemini-4-carbon": "sonnet", "gemini-4-neon": "opus",
          "mistral-5-0-nano": "haiku", "mistral-5-0-flash": "sonnet", "mistral-large-4-0": "opus",
      },
      "codex": { ... inchangé ... },
      "vibe": {
          "haiku": "mistral-5-0-nano", "sonnet": "mistral-5-0-flash",
          "opus": "mistral-large-4-0", "fable": "mistral-large-4-0",
      },
  }
  ```
- `routing.quota_threshold` : ajouter `"vibe": 80.0`
- `routing.level_runner` : inchangé par défaut

### 4. Modifier `agent_runner/commands/init.py`

**Factorisation recommandée** : générer les lignes de `[routing.quota_threshold]` et `[extra_args]`
depuis `DEFAULTS` / `ADAPTERS` plutôt que de les coder en dur.

- `routing_block()` : générer les lignes `quota_threshold` depuis `DEFAULTS["routing"]["quota_threshold"]`
- `render_config()` : générer les commentaires `# <runner> = []` dans `[extra_args]` depuis `ADAPTERS`
- `update_config_file()` : idem pour les chunks de mise à jour

### 5. Modifier `templates/config.toml`

Mettre à jour le modèle statique :
- Ajouter `vibe = ["mistral-5-0-nano", "mistral-5-0-flash", "mistral-large-4-0"]` dans `[escalation]`
- Ajouter les mappings `[fallback_map.vibe]` et les entrées vibe dans `[fallback_map.claude]`
- Ajouter `vibe = 80.0` dans `[routing.quota_threshold]`
- Ajouter `# vibe = []` dans `[extra_args]`
- Mettre à jour le commentaire `# runners = ["claude", "agy", "codex"]` → inclure `"vibe"`

### 6. Modifier `agent_runner/commands/models.py`

- **Ligne `turns_st`** : conserver la nuance "partiel" pour codex. Approche : ajouter un attribut
  de classe `max_turns_partial = False` sur `Adapter`, le passer à `True` sur `CodexAdapter`, et :
  ```python
  turns_st = "oui" if adapter.supports_max_turns and not getattr(adapter, "max_turns_partial", False) \
      else ("partiel" if getattr(adapter, "max_turns_partial", False) else "non")
  ```
- **Ligne catalogue** : le libellé `catalogue ({runner} models)` sera trompeur pour Vibe
  (qui n'expose pas de catalogue). Si `list_models()` retourne `None`, le message
  `(pas de catalogue exposé par le CLI : alias de la chaîne utilisés tels quels)` s'affichera,
  ce qui est correct.

### 7. Modifier `agent_runner/commands/run.py`

Si l'étape 0 confirme que `--approval-policy accept-edits` bloque `git commit` en headless,
ajouter un avertissement dans le bloc `if cfg.get("permission") != "bypass":` (ligne ~112) :

```python
if "vibe" in routed:
    print(_ansi("33", 'avertissement : vibe avec permission = "accept" peut bloquer les commandes '
                'shell (git commit) en mode headless ; utiliser permission = "bypass" si besoin.',
                sys.stderr), file=sys.stderr)
```

### 8. Modifier `agent_runner/log_format.py` et `agent_runner/logs.py`

Ajouter `_format_vibe_event(event, style)` dans `log_format.py` :

| Type événement Vibe | Rendu |
|---|---|
| `message` role=`user` | `[prompt] <texte tronqué>` (dim) |
| `reasoning` | `[thinking] <aperçu>` (dim) |
| `message` role=`assistant` | texte brut |
| `tool_call` | `[tool:<name>] <args>` (yellow/bold) — format exact àcapturer à l'étape 0 |
| `tool_result` | `[result]` ou `[result:error]` + sortie tronquée — format exact à capturer à l'étape 0 |

Dans `logs.py` → `format_log_line()`, ajouter le branchement **avant** les vérifications Claude/Codex :

```python
# Vibe : type "message" (role user/assistant), "reasoning", "tool_call", "tool_result"
# Distinct de Claude (type: system/assistant/user/result) et Codex (thread.started, etc.)
kind = str(event.get("type") or "")
if kind in ("message", "reasoning", "tool_call", "tool_result"):
    lines = _format_vibe_event(event, style)
    if lines is not None:
        return lines
```

**Pas de collision** : Claude n'utilise jamais `type: "message"`.

### 9. Modifier `agent_runner/commands/install.py` et `skills/`

**À trancher explicitement** : les skills (`plan-tasks`, `lancer-lot`, `review-batch`, `triage-failed`)
et rules doivent-ils aussi être installés dans `~/.vibe/` (skills/, rules/) ?
- Si oui : étendre `install.py` pour détecter Vibe et copier les fichiers au bon endroit.
- Si non : documenter comme hors périmètre dans le README.

### 10. Modifier `README.md` et `docs/`

- Documenter le runner `vibe` : installation, configuration, limites (pas de catalogue, pas de quota,
  pas de `allowed_tools`).
- Mentionner les prérequis : `vibe` installé et authentifié.

### 11. Tests

#### a. Créer `tests/test_vibe_adapter.py`

Tests unitaires basés sur les **captures réelles de l'étape 0** (pas de formats inventés) :

- `build_command` : vérifier les flags (model, thinking converti, max-turns, max-price,
  session-id, resume, approval-policy, auto-approve, extra_args) ; vérifier l'**absence** de
  `--enabled-tools` et `--time-limit` ; vérifier que `--model`/`--thinking` sont omis avec `--resume`
- `on_line` : parser des events JSONL **réels** (capturés à l'étape 0) ; vérifier la déduplication
  par `turnId` et la détection max_turns
- `finalize` : simuler un `export.json` **réel** et vérifier le remplissage d'`AttemptResult`
  (tokens, coût, outcome, is_error, stop_reason, `final_json` renseigné) ; gérer l'absence
  d'export.json (process tué)
- `auth_problem` : retourne toujours `None`
- `list_models` : retourne toujours `None`
- `get_usage_windows` : retourne `None` et pose `last_usage_error`
- `resolve_model` : retour tel quel
- Conversion des efforts : vérifier `THINKING_MAP` pour chaque modèle

#### b. Modifier `tests/test_integration.py`

**Isolation des tests existants** (critique) : `Base.setUp` hérite du PATH système. Si le vrai
binaire `vibe` est installé, il sera détecté pendant les tests existants. Il faut :

1. Placer un faux `vibe` **déconnecté par défaut** dans `Base.setUp` (comme `codex` avec
   `FAKE_CODEX_LOGGED_IN`) :
   ```python
   vibe = bindir / "vibe"
   vibe.write_text(FAKE_VIBE)
   vibe.chmod(0o755)
   ```
2. Exclure `MISTRAL_API_KEY` de `self.env` :
   ```python
   self.env = {
       **{k: v for k, v in os.environ.items()
          if k not in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN", "MISTRAL_API_KEY")},
       ...
   }
   ```

**Fake CLI `vibe`** basé sur les captures réelles de l'étape 0 :

```python
FAKE_VIBE = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
argv = sys.argv[1:]
# Déconnecté par défaut (comme codex) ; connecté si FAKE_VIBE_LOGGED_IN=1
# Note : vibe n'a pas de commande auth status ; on simule via le comportement de -p
prompt = argv[argv.index("-p") + 1] if "-p" in argv else sys.stdin.read()
model = argv[argv.index("--model") + 1] if "--model" in argv else "mistral-5-0-flash"
out_dir = argv[argv.index("--output-dir") + 1] if "--output-dir" in argv else None
with open(os.environ["FAKE_LOG"], "a") as fh:
    fh.write(json.dumps({"runner": "vibe", "model": model, "prompt": prompt, "argv": argv}) + "\n")
n = len(open(os.environ["FAKE_LOG"]).read().splitlines())
# Quota simulé
if model in [m for m in os.environ.get("FAKE_QUOTA_MODELS", "").split(",") if m]:
    # Format réel capturé à l'étape 0
    print(json.dumps({"type": "message", "role": "assistant", "content": [{"type": "text", "text": "rate limit"}]}))
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        json.dump({"outcome": "error", "error": "rate limit exceeded", "usage": {}, "cost_usd": 0},
                  open(os.path.join(out_dir, "export.json"), "w"))
    sys.exit(1)
# Émission streaming (format réel capturé à l'étape 0)
print(json.dumps({"type": "message", "role": "user", "sessionId": "s", "turnId": "t0",
                  "content": [{"type": "text", "text": prompt}]}))
print(json.dumps({"type": "message", "role": "assistant", "sessionId": "s", "turnId": "t1",
                  "content": [{"type": "text", "text": "done"}]}))
# Travail + commit
open(f"vibe-{n}.txt", "w").write(model)
subprocess.run(["git", "add", "-A"], check=True)
subprocess.run(["git", "commit", "-q", "-m", f"feat: vibe work {n}"], check=True)
# export.json (format réel capturé à l'étape 0)
if out_dir:
    os.makedirs(out_dir, exist_ok=True)
    json.dump({
        "outcome": "finished", "stop_reason": None, "error": None,
        "session_id": "fake-session-id",
        "usage": {"input_tokens": 100, "output_tokens": 50, "cached_input_tokens": 80},
        "cost_usd": 0.01, "steps": 1,
    }, open(os.path.join(out_dir, "export.json"), "w"))
'''
```

Tests d'intégration à ajouter :
- `test_vibe_runner_success` : tâche avec `runner="vibe"` → succès, vérif modèle/usage.tsv
- `test_vibe_quota_fallback` : quota sur vibe → bascule sur runner de repli (via `final_json["error"]`)
- `test_vibe_max_turns` : dépassement de max_turns (déduplication turnId)
- `test_vibe_resume_session` : reprise de session après verify_cmd en échec ; vérif que
  `--model`/`--thinking` sont absents de la commande `--resume`
- `test_vibe_absent_no_impact` : vibe déconnecté → aucun impact sur les autres tests
- `test_vibe_effort_conversion` : vérifier que `effort="medium"` sur flash produit `--thinking high`

---

## Décision à trancher : activation par défaut

**Problème** : `DEFAULTS["runners"] = list(ADAPTERS)` — tous les runners sont autorisés par défaut.
Dès que `vibe` est enregistré dans `ADAPTERS` et installé sur la machine, il devient éligible comme
repli automatique (`auto_fallback = true`).

**Options** :
1. **Laisser activé par défaut** (cohérent avec claude/agy/codex) — l'utilisateur désactive via
   `runners = [...]` dans config.toml s'il ne veut pas de vibe.
2. **Désactiver par défaut** — ajouter une liste `DEFAULTS["runners"]` explicite qui exclut vibe,
   ou documenter que vibe doit être ajouté manuellement dans `runners`.

**Recommandation** : option 1 (cohérence avec les autres runners), mais documenter clairement
dans le README que vibe devient un repli potentiel dès son installation.

---

## Ordre d'implémentation recommandé

0. **Étape 0** — Capturer de vraies sorties vibe (succès, tool call, max-turns, erreur, resume,
   accept-edits, config schema déconnecté)
1. **`adapters/vibe.py`** — adaptateur minimal : `build_command`, `on_line` (dédup turnId),
   `finalize` (lecture export.json + `final_json`), `auth_problem` → None, `list_models` → None,
   `get_usage_windows` → None + `last_usage_error`
2. **`adapters/__init__.py`** — enregistrement dans `ADAPTERS`
3. **`config.py`** — DEFAULTS (fallback_map Claude↔Vibe uniquement, quota_threshold)
4. **`templates/config.toml`** — modèle statique
5. **`commands/init.py`** — factorisation (génération depuis DEFAULTS/ADAPTERS)
6. **`commands/models.py`** — attribut `max_turns_partial` pour codex
7. **`commands/run.py`** — avertissement permission accept (si confirmé par étape 0)
8. **`log_format.py` + `logs.py`** — rendu des logs Vibe (formats réels de l'étape 0)
9. **`tests/test_vibe_adapter.py`** — tests unitaires (fixtures réelles)
10. **`tests/test_integration.py`** — fake CLI + isolation (MISTRAL_API_KEY, faux vibe déconnecté)
    + tests d'intégration
11. **`README.md` / `docs/`** — documentation
12. **`commands/install.py` / `skills/`** — à trancher (hors périmètre ou extension)
13. **Validation** : `python3 -m unittest discover -s tests`

---

## Points d'attention / risques

1. **Pas d'événement `result` final** : le `finalize()` doit obligatoirement lire `export.json`
   via `--output-dir` et renseigner `state.final_json` (pour `detect_quota` et le fichier JSON).

2. **Cycle de vie du répertoire temporaire** : `finalize()` n'est pas appelé si `Popen` échoue
   (OSError) ou sur Ctrl-C. Le nettoyage au début de `build_command` couvre le premier cas ;
   envisager un répertoire déterministe sous `logs/` pour le second.

3. **Efforts dépendants du modèle** : N2 utilise `medium` par défaut, mais Flash/Nano ne le
   supportent pas → table `THINKING_MAP` de conversion obligatoire.

4. **`--model` / `--thinking` avec `--resume`** : ces flags ne s'appliquent qu'aux nouvelles
   sessions → les omettre dans `build_command` quand `req.resume` est `True`.

5. **Pas de catalogue ni de quota** : `list_models()` et `get_usage_windows()` retournent `None`.
   Le routage par quota affichera "usage inconnu" pour vibe. `check_models` ne filtrera pas la
   chaîne (comportement correct quand catalog est None).

6. **`allowed_tools` non supporté** : `supports_allowed_tools = False`. Avec
   `strict_allowed_tools = true`, vibe sera exclu du routage pour les tâches avec `allowed_tools`.

7. **Isolation des tests** : exclure `MISTRAL_API_KEY` de l'env de test et placer un faux `vibe`
   déconnecté dans le PATH pour éviter que le vrai binaire soit détecté.

8. **Modèles et pricing** : les tarifs dans `model_metadata` sont des estimations à ajuster
   avec les vrais tarifs Mistral AI. Le champ `premium: True` sur `mistral-large-4-0` est
   utilisé par `allow_premium: false` (routing.py) et le calcul d'économies (report.py).

9. **Contrainte d'architecture** : `adapters/vibe.py` ne doit importer que `adapters/base.py`
   et la stdlib (pas d'import de couches supérieures).
