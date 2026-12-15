#!/usr/bin/env bash
# Installation globale : binaire zipapp ~/.local/bin/agent-runner + symlinks pour les helpers
# (move-lines, file-outline, replace-block), les skills (~/.claude/skills, ~/.gemini/config/skills
# et, si Codex est installé, ~/.codex/skills : plan-tasks, lancer-lot, triage-failed, review-batch)
# et les règles (Antigravity ~/.gemini/config/rules/file-helpers.md, Claude ~/.claude/CLAUDE.md
# et, si Codex est installé, ~/.codex/AGENTS.md).
# Usage : ./install.sh [--uninstall | -h | --help]
set -euo pipefail

usage() {
  cat <<'EOF'
Usage : ./install.sh [--uninstall | -h | --help]

Installe globalement le binaire agent-runner (~/.local/bin/agent-runner),
les symlinks pour les helpers, les skills (Claude, Antigravity, Codex si présent)
et les règles associées.

Options :
  --uninstall   Supprime le binaire, les symlinks et les blocs de règles installés
  -h, --help    Affiche cette aide et quitte
EOF
}

MODE="install"
case "${1:-}" in
  "") ;;
  -h|--help)
    usage
    exit 0
    ;;
  --uninstall)
    if [[ $# -gt 1 ]]; then
      echo "Argument inattendu : $2" >&2
      usage >&2
      exit 2
    fi
    MODE="uninstall"
    ;;
  *)
    echo "Option inconnue : $1" >&2
    usage >&2
    exit 2
    ;;
esac

SRC="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BIN_DIR="${BIN_DIR:-$HOME/.local/bin}"
AGENT_RUNNER_BIN="$BIN_DIR/agent-runner"
CLAUDE_HOME="${CLAUDE_HOME:-$HOME/.claude}"
CLAUDE_SKILLS_DIR="${CLAUDE_SKILLS_DIR:-$CLAUDE_HOME/skills}"
AGY_SKILLS_DIR="${AGY_SKILLS_DIR:-$HOME/.gemini/config/skills}"
AGY_RULES_DIR="${AGY_RULES_DIR:-$HOME/.gemini/config/rules}"
CODEX_HOME="${CODEX_HOME:-$HOME/.codex}"

SKILLS=(plan-tasks lancer-lot triage-failed review-batch)
RULES=(file-helpers.md)
LINKS=(
  "$SRC/helpers/move-lines|$BIN_DIR/move-lines"
  "$SRC/helpers/file-outline|$BIN_DIR/file-outline"
  "$SRC/helpers/replace-block|$BIN_DIR/replace-block"
)
for sk in "${SKILLS[@]}"; do
  LINKS+=(
    "$SRC/skills/$sk|$CLAUDE_SKILLS_DIR/$sk"
    "$SRC/skills/$sk|$AGY_SKILLS_DIR/$sk"
  )
done
for rl in "${RULES[@]}"; do
  LINKS+=("$SRC/rules/$rl|$AGY_RULES_DIR/$rl")
done
# Codex est optionnel : on n'installe les skills que s'il a déjà été lancé (dossier de config présent).
# Relancer ./install.sh après avoir installé Codex suffit (installation idempotente).
if [[ -d "$CODEX_HOME" || -L "$CODEX_HOME/skills/plan-tasks" ]]; then
  for sk in "${SKILLS[@]}"; do
    LINKS+=("$SRC/skills/$sk|$CODEX_HOME/skills/$sk")
  done
fi

RULE_FILES=("$CLAUDE_HOME/CLAUDE.md")
if [[ -d "$CODEX_HOME" ]]; then
  RULE_FILES+=("$CODEX_HOME/AGENTS.md")
fi

sync_rule_block() {
  local mode="$1" target="$2" rule_src="$SRC/rules/file-helpers.md"
  python3 - "$mode" "$target" "$rule_src" <<'PY'
import re, sys
from pathlib import Path

mode, target, rule_src = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3])
begin, end = "<!-- BEGIN agent-task-runner-file-helpers -->", "<!-- END agent-task-runner-file-helpers -->"
pat = re.compile(r"\n?" + re.escape(begin) + r".*?" + re.escape(end) + r"\n?", re.S)

if mode == "uninstall":
    if not target.is_file():
        sys.exit(0)
    text = target.read_text()
    if not pat.search(text):
        sys.exit(0)
    new = pat.sub("\n", text).strip()
    if new:
        target.write_text(new + "\n")
        print(f"nettoyé : {target}")
    else:
        target.unlink()
        print(f"supprimé : {target}")
else:
    block = f"{begin}\n{rule_src.read_text().strip()}\n{end}\n"
    target.parent.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        target.write_text(block)
        print(f"créé : {target}")
    else:
        text = target.read_text()
        if pat.search(text):
            new = re.sub(re.escape(begin) + r".*?" + re.escape(end) + r"\n?", lambda _m: block, text, flags=re.S)
        else:
            new = (text.rstrip("\n") + "\n\n" + block) if text.strip() else block
        if new != text:
            target.write_text(new)
            print(f"mis à jour : {target}")
PY
}

if [[ "$MODE" == "uninstall" ]]; then
  if [[ -L "$AGENT_RUNNER_BIN" || -f "$AGENT_RUNNER_BIN" ]]; then
    rm "$AGENT_RUNNER_BIN"; echo "supprimé : $AGENT_RUNNER_BIN"
  fi
  for entry in "${LINKS[@]}"; do
    dst="${entry#*|}"
    if [[ -L "$dst" ]]; then rm "$dst"; echo "supprimé : $dst"; fi
  done
  for rf in "${RULE_FILES[@]}"; do
    sync_rule_block uninstall "$rf"
  done
  exit 0
fi

command -v python3 >/dev/null || { echo "python3 requis" >&2; exit 1; }
python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))' || { echo "Python 3.11+ requis" >&2; exit 1; }
command -v git >/dev/null || { echo "git requis" >&2; exit 1; }

STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
cp -R "$SRC/agent_runner" "$SRC/templates" "$SRC/skills" "$SRC/helpers" "$SRC/rules" "$STAGE/"
find "$STAGE" -type d -name '__pycache__' -exec rm -rf {} +

mkdir -p "$BIN_DIR"
if [[ -L "$AGENT_RUNNER_BIN" ]]; then
  rm "$AGENT_RUNNER_BIN"
fi
python3 -m zipapp "$STAGE" -p "/usr/bin/env python3" -m "agent_runner.cli:main" -o "$AGENT_RUNNER_BIN"
chmod +x "$AGENT_RUNNER_BIN"
echo "compilé : $AGENT_RUNNER_BIN"

chmod +x "$SRC/bin/agent-runner" "$SRC/helpers/move-lines" "$SRC/helpers/file-outline" "$SRC/helpers/replace-block"
for entry in "${LINKS[@]}"; do
  target="${entry%%|*}" dst="${entry#*|}"
  mkdir -p "$(dirname "$dst")"
  if [[ -e "$dst" && ! -L "$dst" ]]; then
    echo "ignoré : $dst existe et n'est pas un symlink" >&2; continue
  fi
  ln -sfn "$target" "$dst"
  echo "lié : $dst -> $target"
done

for rf in "${RULE_FILES[@]}"; do
  sync_rule_block install "$rf"
done

case ":$PATH:" in *":$BIN_DIR:"*) ;; *) echo "Attention : $BIN_DIR n'est pas dans le PATH." >&2 ;; esac
