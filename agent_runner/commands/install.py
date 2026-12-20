"""Commande autonome d'installation et de désinstallation d'agent-runner."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from ..adapters import ADAPTERS
from ..task import TOOL_ROOT, VERSION, Fail, list_tool_resources, read_tool_resource

_BEGIN_MARKER = "<!-- BEGIN agent-task-runner-file-helpers -->"
_END_MARKER = "<!-- END agent-task-runner-file-helpers -->"
_BLOCK_RE = re.compile(
    r"\n?" + re.escape(_BEGIN_MARKER) + r".*?" + re.escape(_END_MARKER) + r"\n?",
    re.S,
)
_BLOCK_REPLACE_RE = re.compile(
    re.escape(_BEGIN_MARKER) + r".*?" + re.escape(_END_MARKER) + r"\n?",
    re.S,
)


def _env_path(name: str, default: Path) -> Path:
    val = os.environ.get(name)
    return Path(val).expanduser() if val else default


def _resolve_paths() -> dict[str, Path]:
    home = Path.home()
    bin_dir = _env_path("BIN_DIR", home / ".local" / "bin")
    claude_home = _env_path("CLAUDE_HOME", home / ".claude")
    claude_skills_dir = _env_path("CLAUDE_SKILLS_DIR", claude_home / "skills")
    agy_skills_dir = _env_path("AGY_SKILLS_DIR", home / ".gemini" / "config" / "skills")
    agy_rules_dir = _env_path("AGY_RULES_DIR", home / ".gemini" / "config" / "rules")
    codex_home = _env_path("CODEX_HOME", home / ".codex")
    return {
        "bin_dir": bin_dir,
        "claude_home": claude_home,
        "claude_skills_dir": claude_skills_dir,
        "agy_skills_dir": agy_skills_dir,
        "agy_rules_dir": agy_rules_dir,
        "codex_home": codex_home,
    }


def _write_file(dst: Path, content: str, mode: int | None = None) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.is_symlink():
        dst.unlink()
    dst.write_text(content, encoding="utf-8")
    if mode is not None:
        dst.chmod(mode)


def _remove_file_or_symlink(path: Path) -> bool:
    if path.is_symlink() or path.is_file():
        path.unlink()
        return True
    return False


def _sync_rule_block(target: Path, rule_text: str | None, uninstall: bool) -> None:
    if uninstall:
        if not target.is_file():
            return
        text = target.read_text(encoding="utf-8")
        if not _BLOCK_RE.search(text):
            return
        cleaned = _BLOCK_RE.sub("\n", text).strip()
        if cleaned:
            target.write_text(cleaned + "\n", encoding="utf-8")
            print(f"nettoyé : {target}")
        else:
            target.unlink()
            print(f"supprimé : {target}")
        return

    assert rule_text is not None
    block = f"{_BEGIN_MARKER}\n{rule_text.strip()}\n{_END_MARKER}\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text(block, encoding="utf-8")
        print(f"créé : {target}")
        return

    text = target.read_text(encoding="utf-8")
    if _BLOCK_RE.search(text):
        updated = _BLOCK_REPLACE_RE.sub(lambda _m: block, text)
    else:
        updated = (text.rstrip("\n") + "\n\n" + block) if text.strip() else block
    if updated != text:
        target.write_text(updated, encoding="utf-8")
        print(f"mis à jour : {target}")


def _install(paths: dict[str, Path]) -> int:
    bin_dir = paths["bin_dir"]
    codex_home = paths["codex_home"]

    # 1. Binaire zipapp si exécuté depuis un zipapp
    if TOOL_ROOT.is_file():
        dst_bin = bin_dir / "agent-runner"
        if dst_bin.is_symlink() or TOOL_ROOT.resolve() != dst_bin.resolve():
            bin_dir.mkdir(parents=True, exist_ok=True)
            if dst_bin.is_symlink():
                dst_bin.unlink()
            shutil.copyfile(TOOL_ROOT, dst_bin)
            dst_bin.chmod(0o755)
            print(f"installé : {dst_bin}")

    # 2. Helpers
    for rel in list_tool_resources("helpers"):
        sub = Path(rel).relative_to("helpers")
        dst = bin_dir / sub
        _write_file(dst, read_tool_resource(rel), mode=0o755)
        print(f"installé : {dst}")

    # 3. Skills
    skill_files = list_tool_resources("skills")
    skill_names = sorted({Path(rel).relative_to("skills").parts[0] for rel in skill_files})
    skill_targets = [paths["claude_skills_dir"], paths["agy_skills_dir"]]
    if codex_home.is_dir():
        skill_targets.append(codex_home / "skills")

    for target_dir in skill_targets:
        for skill_name in skill_names:
            skill_root = target_dir / skill_name
            if skill_root.is_symlink():
                skill_root.unlink()
        for rel in skill_files:
            sub = Path(rel).relative_to("skills")
            dst = target_dir / sub
            _write_file(dst, read_tool_resource(rel))
        for skill_name in skill_names:
            print(f"installé : {target_dir / skill_name}")

    # 4. Règle agy + blocs CLAUDE.md / AGENTS.md
    rule_text = read_tool_resource("rules", "file-helpers.md")
    agy_rule = paths["agy_rules_dir"] / "file-helpers.md"
    _write_file(agy_rule, rule_text)
    print(f"installé : {agy_rule}")

    _sync_rule_block(paths["claude_home"] / "CLAUDE.md", rule_text, uninstall=False)
    if codex_home.is_dir():
        _sync_rule_block(codex_home / "AGENTS.md", rule_text, uninstall=False)

    # 5. Vérification PATH
    path_entries = os.environ.get("PATH", "").split(os.pathsep)
    if str(bin_dir) not in path_entries:
        print(f"Attention : {bin_dir} n'est pas dans le PATH.", file=sys.stderr)

    return 0


def _uninstall(paths: dict[str, Path]) -> int:
    bin_dir = paths["bin_dir"]
    codex_home = paths["codex_home"]

    dst_bin = bin_dir / "agent-runner"
    if _remove_file_or_symlink(dst_bin):
        print(f"supprimé : {dst_bin}")

    for rel in list_tool_resources("helpers"):
        dst = bin_dir / Path(rel).relative_to("helpers")
        if _remove_file_or_symlink(dst):
            print(f"supprimé : {dst}")

    skill_files = list_tool_resources("skills")
    skill_names = sorted({Path(rel).relative_to("skills").parts[0] for rel in skill_files})
    skill_targets = [paths["claude_skills_dir"], paths["agy_skills_dir"]]
    if codex_home.is_dir():
        skill_targets.append(codex_home / "skills")

    for target_dir in skill_targets:
        for skill_name in skill_names:
            skill_dst = target_dir / skill_name
            if skill_dst.is_symlink() or skill_dst.is_file():
                skill_dst.unlink()
                print(f"supprimé : {skill_dst}")
            elif skill_dst.is_dir():
                shutil.rmtree(skill_dst)
                print(f"supprimé : {skill_dst}")

    agy_rule = paths["agy_rules_dir"] / "file-helpers.md"
    if _remove_file_or_symlink(agy_rule):
        print(f"supprimé : {agy_rule}")

    _sync_rule_block(paths["claude_home"] / "CLAUDE.md", None, uninstall=True)
    if codex_home.is_dir():
        _sync_rule_block(codex_home / "AGENTS.md", None, uninstall=True)

    return 0


def _download_script(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": f"agent-runner/{VERSION}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        if not resp.url.startswith("https://"):
            raise OSError(f"redirection non chiffrée vers {resp.url}")
        data = resp.read()
    if not data.startswith(b"#!"):
        raise OSError("la réponse n'est pas un script")
    return data


def _install_agents(names: list[str], yes: bool) -> int:
    """Installe des CLI d'agents avec le script officiel de leur éditeur."""
    names = list(dict.fromkeys(names))
    unknown = [n for n in names if n not in ADAPTERS]
    if unknown:
        raise Fail(f"agent inconnu : {', '.join(unknown)} (attendu : {', '.join(ADAPTERS)} ; "
                   "séparés par des espaces, ex. `agent-runner install vibe agy`)")
    todo = []
    for name in names:
        if path := shutil.which(ADAPTERS[name].executable):
            print(f"{name} : déjà installé ({path})")
        else:
            todo.append(name)
    if not todo:
        return 0
    print("Scripts officiels à télécharger et exécuter :")
    for name in todo:
        print(f"  {name} : {ADAPTERS[name].install_url}")
    if not yes:
        if not sys.stdin.isatty():
            raise Fail("confirmation impossible sans terminal : relancer avec --yes")
        if input("Continuer ? [o/N] ").strip().lower() not in ("o", "oui", "y", "yes"):
            print("Annulé.")
            return 1

    failed = []
    for name in todo:
        adapter = ADAPTERS[name]
        print(f"\n== {name} ==", flush=True)
        # Téléchargé en entier avant exécution : `curl | bash` pourrait exécuter un script tronqué.
        with tempfile.TemporaryDirectory(prefix="agent-runner-install-") as tmp:
            script = Path(tmp) / "install.sh"
            try:
                script.write_bytes(_download_script(adapter.install_url))
                code = subprocess.run([adapter.install_shell, str(script)],
                                      env={**os.environ, **(adapter.install_yes_env if yes else {})}).returncode
                problem = f"code retour {code}" if code else ""
            except OSError as exc:
                problem = str(exc)
        if problem:
            failed.append(name)
            print(f"{name} : échec de l'installation ({problem})", file=sys.stderr)
        elif shutil.which(adapter.executable):
            print(f"{name} : installé ; lancer `{adapter.executable}` une fois pour se connecter")
        else:
            print(f"{name} : script terminé, mais `{adapter.executable}` n'est pas dans le PATH ; "
                  "ouvrir un nouveau terminal ou compléter le PATH", file=sys.stderr)
    return 1 if failed else 0


def cmd_install(args) -> int:
    """Installe ou désinstalle agent-runner, ses helpers, skills et règles ; ou installe des CLI d'agents."""
    agents = getattr(args, "agents", None)
    if agents:
        if args.uninstall:
            raise Fail("--uninstall ne désinstalle pas les CLI d'agents : utiliser la procédure de leur éditeur")
        return _install_agents(agents, args.yes)
    paths = _resolve_paths()
    if getattr(args, "uninstall", False):
        return _uninstall(paths)
    return _install(paths)
