"""Commande agent-runner init : initialisation d'un dépôt."""
from __future__ import annotations

import difflib
import json
import re
import sys
import tomllib
from pathlib import Path

from agent_runner.adapters import ADAPTERS
from agent_runner.config import DEFAULTS, load_config
from agent_runner.gitutil import branch_exists, git, repo_root
from agent_runner.probe import is_installed, probe_runners
from agent_runner.task import Fail, TASKS_DIR, read_tool_resource
from agent_runner.ui import _ansi

RULES_BEGIN = "<!-- BEGIN agent-task-runner -->"
RULES_END = "<!-- END agent-task-runner -->"


def detect_stack(root: Path) -> tuple[str, list[str]]:
    verify, tools = "", []
    checks = sorted((root / "tools").glob("check-*.sh")) if (root / "tools").is_dir() else []
    if checks:
        verify = f"tools/{checks[0].name}"
        tools += [f"Bash(tools/{c.name}:*)" for c in checks]
    if (root / "Cargo.toml").exists():
        verify = verify or "cargo test --quiet"
        tools.append("Bash(cargo:*)")
    if (root / "gradlew").exists():
        verify = verify or "./gradlew test"
        tools.append("Bash(./gradlew:*)")
    if (root / "pyproject.toml").exists():
        verify = verify or "python -m pytest -q"
        tools += ["Bash(python:*)", "Bash(pytest:*)"]
    if (root / "package.json").exists():
        verify = verify or "npm test --silent"
        tools += ["Bash(npm:*)", "Bash(npx:*)"]
    return verify, tools


def models_block() -> str:
    """Sections `[escalation]`, `[exclude_models]` et `[fallback_map.*]` aux valeurs par défaut."""
    j = json.dumps
    esc = "\n".join(f"{name} = {j(chain)}" for name, chain in DEFAULTS["escalation"].items())
    excl = "\n".join(f"{name} = {j(pats)}" for name, pats in DEFAULTS["exclude_models"].items())
    fmap = "\n\n".join(f"[fallback_map.{dst}]\n" + "\n".join(f"{j(k)} = {j(v)}" for k, v in m.items())
                       for dst, m in DEFAULTS["fallback_map"].items())
    return f"""# Chaînes d'escalade, du modèle le moins cher au plus puissant.
# agy : familles sans suffixe d'effort ; le runner compose `<famille>-<effort>` d'après `agy models`
# (`agent-runner models` affiche le catalogue disponible).
[escalation]
{esc}

# Modèles à ne jamais utiliser via un CLI (motifs fnmatch).
[exclude_models]
{excl}

# Équivalences lors d'une bascule vers le runner de repli (table = runner de destination).
{fmap}
"""


def level_runner_block() -> str:
    lines = "\n".join(f"{lvl} = {json.dumps(r)}" for lvl, r in DEFAULTS["routing"]["level_runner"].items())
    return ("# Liste : runners adaptés au niveau, départagés par le rythme (quota restant / temps restant avant reset).\n"
            "# Chaîne (ex. N1 = \"agy\") : runner fixe, sauf quota dépassé ou indisponibilité.\n"
            f"[routing.level_runner]\n{lines}\n")


def routing_block() -> str:
    """Sections `[routing*]` aux valeurs par défaut (générées depuis DEFAULTS)."""
    quota_lines = "\n".join(
        f"{name} = {threshold}"
        for name, threshold in DEFAULTS["routing"]["quota_threshold"].items()
    )
    return f"""# Routage dynamique par niveau (fiches avec `level: N1|N2|N3` sans `runner` épinglé) et seuils de quota.
{level_runner_block()}
[routing.quota_threshold]
{quota_lines}

[routing]
reset_grace_min = 20       # relâche le seuil si le reset est imminent (<= N min) et quota < 95%
usage_refresh_sec = 300    # intervalle minimal (s) entre deux interrogations de quota en cours de run
usage_refresh_tasks = 5    # rafraîchissement paresseux toutes les N tâches
"""


def render_config(main: str, verify: str, tools: list[str], default_runner: str = "claude") -> str:
    j = json.dumps
    allowed = list(DEFAULTS["default_allowed_tools"]) + [t for t in tools if t not in DEFAULTS["default_allowed_tools"]]
    return f"""# Configuration agent-runner (projet). Surcharge ~/.config/agent-task-runner/config.toml.
main_branch = {j(main)}
default_runner = {j(default_runner)}   # choisi par `agent-runner init` parmi les runners installés et connectés
# runners = {j(list(ADAPTERS))}   # runners autorisés (défaut : tous) ; les autres sont traités comme indisponibles
auto_fallback = true   # fiche sans fallback_runner : repli sur l'autre runner (`fallback_runner: none` l'interdit)
default_verify_cmd = {j(verify)}
default_allowed_tools = {j(allowed, ensure_ascii=False)}
default_max_turns = {DEFAULTS["default_max_turns"]}
default_timeout_sec = {DEFAULTS["default_timeout_sec"]}
default_verify_retries = {DEFAULTS["default_verify_retries"]}   # corrections sur le même modèle après un verify_cmd en échec (0 : escalade directe)
permission = "accept"   # "accept" (acceptEdits) ou "bypass" (--dangerously-skip-permissions)
strict_allowed_tools = false   # true : pas de repli auto vers un runner qui ignore allowed_tools (agy, codex, vibe)
# on_finish_cmd = 'notify-send agent-runner "$AGENT_RUNNER_STATUS : $AGENT_RUNNER_DONE/$AGENT_RUNNER_TOTAL"'
#   lancé en fin de `run` ; variables AGENT_RUNNER_{{STATUS,EXIT_CODE,TOTAL,DONE,FAILED,DONE_IDS,FAILED_IDS,REPO}}

{models_block()}
# Arguments CLI supplémentaires par runner.
[extra_args]
{chr(10).join(f'# {name} = []' for name in ADAPTERS)}

{routing_block()}"""


def choose_default_runner(current: str, status: dict[str, str | None]) -> str | None:
    """Garde `current` s'il est utilisable, sinon le premier runner utilisable (ordre de ADAPTERS)."""
    if not status.get(current):
        return current
    return next((r for r in ADAPTERS if not status.get(r)), None)


def set_toml_key(text: str, key: str, value: str) -> str:
    """Fixe une clé de premier niveau d'un TOML en préservant le reste du fichier (commentaires compris)."""
    literal = json.dumps(value)
    pat = re.compile(rf'^({re.escape(key)}\s*=\s*)("[^"]*"|\S+)', re.M)
    # Une clé de premier niveau précède toute table : on ne cherche qu'avant le premier `[table]`.
    first_table = re.search(r"^\s*\[", text, re.M)
    head_end = first_table.start() if first_table else len(text)
    m = pat.search(text, 0, head_end)
    if m:
        return text[: m.start(2)] + literal + text[m.end(2):]
    line = f"{key} = {literal}\n"
    if first_table:
        return text[:head_end] + line + "\n" + text[head_end:]
    return text + ("" if not text or text.endswith("\n") else "\n") + line


def configure_default_runner(root: Path, cfg_path: Path) -> str | None:
    """Vérifie les runners (PATH + connexion) et retourne le default_runner à utiliser (None si aucun)."""
    try:
        cfg = load_config(root)
    except Fail as exc:
        print(f"avertissement : {exc} ; détection des runners avec la configuration par défaut", file=sys.stderr)
        cfg = json.loads(json.dumps(DEFAULTS))
    status, _ = probe_runners(cfg, ADAPTERS)
    for r in (r for r in ADAPTERS if is_installed(r, cfg)):
        print(f"runner {r} : " + (f"indisponible ({status[r]})" if status[r] else "installé et connecté"))
    current = cfg["default_runner"] if cfg.get("default_runner") in ADAPTERS else "claude"
    chosen = choose_default_runner(current, status)
    if chosen is None:
        print("avertissement : aucun runner utilisable ; default_runner inchangé "
              f"({current}). Installer (`agent-runner install <agent>`) ou connecter {' ou '.join(ADAPTERS)}, puis relancer `agent-runner init`.", file=sys.stderr)
        return None
    if not cfg_path.exists():
        return chosen
    text = cfg_path.read_text()
    if chosen != current:
        try:
            tomllib.loads(text)
        except tomllib.TOMLDecodeError:
            print(f"avertissement : {cfg_path} invalide, default_runner non modifié", file=sys.stderr)
            return chosen
        cfg_path.write_text(set_toml_key(text, "default_runner", chosen))
        print(f"default_runner : {current} -> {chosen} ({current} {status[current]})")
    else:
        print(f"default_runner : {chosen} (inchangé)")
    return chosen


def agent_rules_block() -> str:
    return (
        f"{RULES_BEGIN}\n"
        "## agent-task-runner\n\n"
        "- Ne modifie jamais `.agent-tasks/` (file de tâches gérée par `agent-runner`).\n"
        "- Utilise `file-outline <fichier>` pour repérer les plages de lignes exactes avant de lire un fichier entier.\n"
        "- Pour déplacer un gros bloc de lignes (300+) entre fichiers, utilise "
        "`move-lines <src> <début> <fin> <dst>` au lieu de réécrire le code.\n"
        f"{RULES_END}\n"
    )


def inject_rules(path: Path, create: bool) -> bool:
    if not path.exists():
        if not create:
            return False
        path.write_text(agent_rules_block())
        return True
    text = path.read_text()
    block = agent_rules_block()
    pat = re.compile(re.escape(RULES_BEGIN) + r".*?" + re.escape(RULES_END) + r"\n?", re.S)
    new = pat.sub(lambda _m: block, text) if pat.search(text) else text.rstrip("\n") + "\n\n" + block
    if new != text:
        path.write_text(new)
    return True


def update_config_file(cfg_path: Path, dry_run: bool = False) -> tuple[list[str], str]:
    """Ajoute les sections `[routing*]` manquantes dans un config.toml existant sans écraser l'existant.

    Retourne (sections ajoutées, diff) ; avec `dry_run`, n'écrit rien.
    """
    text = cfg_path.read_text()
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise Fail(f"{cfg_path} : TOML invalide : {exc}") from exc
    routing = parsed.get("routing") if isinstance(parsed.get("routing"), dict) else {}
    added: list[str] = []
    chunks: list[str] = []
    if "level_runner" not in routing:
        added.append("routing.level_runner")
        chunks.append(
            "\n# Routage dynamique par niveau (fiches avec `level: N1|N2|N3` sans `runner` épinglé)\n"
            + level_runner_block()
        )
    if "quota_threshold" not in routing:
        added.append("routing.quota_threshold")
        quota_lines = "\n".join(
            f"{name} = {threshold}"
            for name, threshold in DEFAULTS["routing"]["quota_threshold"].items()
        )
        chunks.append(f"\n[routing.quota_threshold]\n{quota_lines}\n")
    if not any(k in routing for k in ("reset_grace_min", "usage_refresh_sec", "usage_refresh_tasks")):
        added.append("routing")
        chunks.append(
            "\n[routing]\n"
            "reset_grace_min = 20       # relâche le seuil si le reset est imminent (<= N min) et quota < 95%\n"
            "usage_refresh_sec = 300    # intervalle minimal (s) entre deux interrogations de quota en cours de run\n"
            "usage_refresh_tasks = 5    # rafraîchissement paresseux toutes les N tâches\n"
        )
    new = text
    if chunks:
        sep = "" if not text or text.endswith("\n") else "\n"
        new = text + sep + "".join(chunks)
        if not dry_run:
            cfg_path.write_text(new)
    return added, _diff(text, new)


def _color_diff(diff: str) -> str:
    """Colore un diff unifié (rouge : retraits, vert : ajouts, cyan : repères) sur un terminal interactif."""
    def one(ln: str) -> str:
        if ln.startswith(("+++", "---")):
            return _ansi("1", ln)
        if ln.startswith("@@"):
            return _ansi("36", ln)
        return _ansi("32", ln) if ln.startswith("+") else _ansi("31", ln) if ln.startswith("-") else ln
    return "\n".join(one(ln) for ln in diff.split("\n"))


def _diff(old: str, new: str) -> str:
    return "".join(difflib.unified_diff(old.splitlines(keepends=True), new.splitlines(keepends=True),
                                        "config.toml", "config.toml (après)"))


MANAGED_TABLES = ("escalation", "exclude_models", "fallback_map", "routing")
TABLE_HEADER = re.compile(r"^\s*\[\[?\s*([^\]\s]+)\s*\]\]?\s*(#.*)?$")


def _is_managed(table: str) -> bool:
    return any(table == m or table.startswith(m + ".") for m in MANAGED_TABLES)


def force_config_text(text: str) -> str:
    """Remplace les sections gérées par l'outil (escalation, exclude_models, fallback_map, routing) par les défauts.

    Les clés de premier niveau et les autres sections (extra_args, sections libres) sont conservées telles quelles.
    Un bloc de commentaires collé juste au-dessus d'un en-tête appartient à sa section.
    """
    lines = text.splitlines(keepends=True)
    starts: list[tuple[int, str]] = []
    for i, ln in enumerate(lines):
        m = TABLE_HEADER.match(ln)
        if m:
            k = i
            while k > 0 and lines[k - 1].lstrip().startswith("#"):
                k -= 1
            starts.append((k, m.group(1)))
    bounds = [k for k, _ in starts] + [len(lines)]
    out = lines[:bounds[0]]
    block = models_block() + "\n" + routing_block()
    inserted = False
    for n, (_, table) in enumerate(starts):
        seg = lines[bounds[n]:bounds[n + 1]]
        if not _is_managed(table):
            out += seg
        elif not inserted:
            if out and out[-1].strip():
                out.append("\n")
            out.append(block)
            if bounds[n + 1] < len(lines):
                out.append("\n")
            inserted = True
    if not inserted:
        sep = "" if not out or out[-1].endswith("\n") else "\n"
        out.append(sep + ("\n" if out else "") + block)
    return "".join(out)


def force_config_file(cfg_path: Path, dry_run: bool = False) -> str:
    """Réécrit les sections gérées ; retourne le diff. Sauvegarde l'ancien fichier en `config.toml.bak`."""
    old = cfg_path.read_text()
    try:
        tomllib.loads(old)
    except tomllib.TOMLDecodeError as exc:
        raise Fail(f"{cfg_path} : TOML invalide : {exc}") from exc
    new = force_config_text(old)
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as exc:  # garde-fou : ne jamais écrire un fichier invalide
        raise Fail(f"réécriture de {cfg_path} abandonnée : TOML invalide : {exc}") from exc
    diff = _diff(old, new)
    if diff and not dry_run:
        cfg_path.with_name(cfg_path.name + ".bak").write_text(old)
        cfg_path.write_text(new)
    return diff


def cmd_init(args) -> int:
    if (args.force or args.dry_run) and not args.update_config:
        raise Fail("--force et --dry-run s'utilisent avec --update-config")
    root = repo_root()
    base = root / TASKS_DIR
    for d in ("todo", "done", "failed", "logs"):
        (base / d).mkdir(parents=True, exist_ok=True)
    example = base / "todo" / "00-example.md.disabled"
    if not example.exists():
        example.write_text(read_tool_resource("templates", "example-task.md"), encoding="utf-8")

    if args.gitignore:
        target = root / ".gitignore"
    else:
        target = Path(git("rev-parse", "--git-path", "info/exclude", cwd=root).stdout.strip())
        if not target.is_absolute():
            target = root / target
        target.parent.mkdir(parents=True, exist_ok=True)
    existing = target.read_text() if target.exists() else ""
    if not any(ln.strip() in (".agent-tasks/", ".agent-tasks", "/.agent-tasks/", "/.agent-tasks") for ln in existing.splitlines()):
        with target.open("a") as fh:
            fh.write(("" if not existing or existing.endswith("\n") else "\n") + ".agent-tasks/\n")

    cfg_path = base / "config.toml"
    if args.dry_run and not cfg_path.exists():
        raise Fail(f"--dry-run : {cfg_path} n'existe pas")
    default_runner = None if args.dry_run else configure_default_runner(root, cfg_path)
    if not cfg_path.exists():
        main = next((b for b in ("main", "master") if branch_exists(root, b)), "main")
        verify, tools = detect_stack(root)
        cfg_path.write_text(render_config(main, verify, tools, default_runner or "claude"))
        print(f"config.toml généré (default_runner : {default_runner or 'claude'}, verify par défaut : {verify or '-'})")
    elif args.update_config and args.dry_run:
        _, plain = update_config_file(cfg_path, dry_run=True)
        forced = force_config_file(cfg_path, dry_run=True)
        # cyan : modification douce (ajouts) ; jaune : --force (écrase des valeurs existantes)
        for code, title, diff in (("1;36", "sans --force : sections manquantes ajoutées", plain),
                                  ("1;33", "avec --force : sections gérées remises aux défauts", forced)):
            print(_ansi(code, f"=== {title} ==="))
            print(_color_diff(diff.rstrip("\n")) if diff else _ansi("2", "(aucun changement)"))
        print("(--dry-run : config.toml non modifié)")
    elif args.update_config and args.force:
        diff = force_config_file(cfg_path)
        print("config.toml réécrit (sections gérées remises aux défauts) ; sauvegarde : config.toml.bak"
              if diff else "config.toml déjà aux valeurs par défaut")
    elif args.update_config:
        added, _ = update_config_file(cfg_path)
        print(f"config.toml complété ({', '.join(added)})" if added else "config.toml déjà à jour")
    if args.with_agent_rules:
        inject_rules(root / "CLAUDE.md", create=True)
        inject_rules(root / "AGENTS.md", create=False)
        print("consignes ajoutées à CLAUDE.md (et AGENTS.md s'il existe)")
    print(f"{TASKS_DIR}/ initialisé dans {root}")
    return 0
