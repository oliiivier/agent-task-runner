"""Tests pour la commande autonome `agent-runner install` (--uninstall)."""
from __future__ import annotations

import contextlib
import io
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipapp
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from agent_runner.adapters import ADAPTERS
from agent_runner.cli import build_parser
from agent_runner.commands import install
from agent_runner.task import Fail


def _build_zipapp(dest: Path) -> Path:
    stage = dest / "stage"
    stage.mkdir()
    for name in ("agent_runner", "templates", "skills", "helpers", "rules"):
        shutil.copytree(
            REPO_ROOT / name,
            stage / name,
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
    pyz = dest / "agent-runner.pyz"
    zipapp.create_archive(
        stage,
        target=pyz,
        interpreter="/usr/bin/env python3",
        main="agent_runner.cli:main",
    )
    return pyz


class TestInstallCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.pyz = _build_zipapp(self.root)

        self.bin_dir = self.root / "bin"
        self.claude_home = self.root / "claude"
        self.claude_skills = self.claude_home / "skills"
        self.agy_skills = self.root / "agy" / "skills"
        self.agy_rules = self.root / "agy" / "rules"
        self.codex_home = self.root / "codex"
        self.codex_home.mkdir()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _env(self, include_bin_in_path: bool = False) -> dict[str, str]:
        env = os.environ.copy()
        env.update(
            {
                "BIN_DIR": str(self.bin_dir),
                "CLAUDE_HOME": str(self.claude_home),
                "CLAUDE_SKILLS_DIR": str(self.claude_skills),
                "AGY_SKILLS_DIR": str(self.agy_skills),
                "AGY_RULES_DIR": str(self.agy_rules),
                "CODEX_HOME": str(self.codex_home),
            }
        )
        if include_bin_in_path:
            env["PATH"] = f"{self.bin_dir}{os.pathsep}{env.get('PATH', '')}"
        else:
            parts = [p for p in env.get("PATH", "").split(os.pathsep) if p != str(self.bin_dir)]
            env["PATH"] = os.pathsep.join(parts)
        return env

    def _run(self, *args: str, include_bin_in_path: bool = False) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.pyz), *args],
            capture_output=True,
            text=True,
            env=self._env(include_bin_in_path=include_bin_in_path),
            check=False,
        )

    def test_install_and_uninstall_from_zipapp(self) -> None:
        # Contenu préexistant dans CLAUDE.md + anciens symlinks à remplacer
        self.claude_home.mkdir(parents=True)
        claude_md = self.claude_home / "CLAUDE.md"
        claude_md.write_text("# Mes règles\n\nConserver ceci.\n", encoding="utf-8")

        self.bin_dir.mkdir(parents=True)
        (self.bin_dir / "file-outline").symlink_to("/nonexistent/file-outline")
        self.claude_skills.mkdir(parents=True)
        (self.claude_skills / "plan-tasks").symlink_to("/nonexistent/plan-tasks")

        res = self._run("install", include_bin_in_path=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertIn("n'est pas dans le PATH", res.stderr)

        # Binaire copié et exécutable
        installed_bin = self.bin_dir / "agent-runner"
        self.assertTrue(installed_bin.is_file())
        self.assertFalse(installed_bin.is_symlink())
        self.assertTrue(stat.S_IMODE(installed_bin.stat().st_mode) & stat.S_IXUSR)

        # Helpers copiés et exécutables (et symlink remplacé)
        for helper in ("file-outline", "move-lines", "replace-block"):
            hp = self.bin_dir / helper
            self.assertTrue(hp.is_file(), helper)
            self.assertFalse(hp.is_symlink(), helper)
            self.assertTrue(stat.S_IMODE(hp.stat().st_mode) & stat.S_IXUSR, helper)

        # Skills copiés dans Claude, Agy et Codex
        for skill in ("plan-tasks", "lancer-lot", "triage-failed", "review-batch"):
            for target_dir in (self.claude_skills, self.agy_skills, self.codex_home / "skills"):
                sp = target_dir / skill / "SKILL.md"
                self.assertTrue(sp.is_file(), sp)
                self.assertFalse((target_dir / skill).is_symlink())

        # Règle Agy + blocs CLAUDE.md / AGENTS.md
        agy_rule = self.agy_rules / "file-helpers.md"
        self.assertTrue(agy_rule.is_file())

        claude_text = claude_md.read_text(encoding="utf-8")
        self.assertIn("# Mes règles", claude_text)
        self.assertIn("<!-- BEGIN agent-task-runner-file-helpers -->", claude_text)
        self.assertIn("<!-- END agent-task-runner-file-helpers -->", claude_text)

        agents_md = self.codex_home / "AGENTS.md"
        self.assertTrue(agents_md.is_file())
        self.assertIn("<!-- BEGIN agent-task-runner-file-helpers -->", agents_md.read_text(encoding="utf-8"))

        # Idempotence + pas d'avertissement PATH quand BIN_DIR est dans PATH
        res2 = self._run("install", include_bin_in_path=True)
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertNotIn("n'est pas dans le PATH", res2.stderr)
        self.assertEqual(claude_md.read_text(encoding="utf-8"), claude_text)

        # Désinstallation
        res_un = self._run("install", "--uninstall", include_bin_in_path=True)
        self.assertEqual(res_un.returncode, 0, res_un.stderr)

        self.assertFalse(installed_bin.exists())
        for helper in ("file-outline", "move-lines", "replace-block"):
            self.assertFalse((self.bin_dir / helper).exists())
        for skill in ("plan-tasks", "lancer-lot", "triage-failed", "review-batch"):
            for target_dir in (self.claude_skills, self.agy_skills, self.codex_home / "skills"):
                self.assertFalse((target_dir / skill).exists())
        self.assertFalse(agy_rule.exists())

        # AGENTS.md devenu vide -> supprimé ; CLAUDE.md -> bloc retiré, contenu conservé
        self.assertFalse(agents_md.exists())
        self.assertEqual(claude_md.read_text(encoding="utf-8"), "# Mes règles\n\nConserver ceci.\n")

    def test_install_without_codex_home(self) -> None:
        shutil.rmtree(self.codex_home)
        res = self._run("install", include_bin_in_path=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertFalse(self.codex_home.exists())
        self.assertTrue((self.claude_skills / "plan-tasks" / "SKILL.md").is_file())


class TestInstallAgents(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        for tool in ("sh", "bash", "chmod"):  # seuls outils visibles : aucun vrai CLI d'agent
            (self.bin / tool).symlink_to(shutil.which(tool))
        env = mock.patch.dict(os.environ, {"PATH": str(self.bin), "DEST": str(self.bin)})
        env.start()
        self.addCleanup(env.stop)
        self.urls: list[str] = []

    def _install(self, *argv: str, script: str = "", tty: bool = False, answer: str = "") -> tuple[int, str]:
        def download(url: str) -> bytes:
            self.urls.append(url)
            if not script:
                raise OSError("hors ligne")
            return script.encode()

        out = io.StringIO()
        with mock.patch.object(install, "_download_script", download), \
                mock.patch.object(install.sys.stdin, "isatty", lambda: tty), \
                mock.patch("builtins.input", lambda _prompt: answer), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = install.cmd_install(build_parser().parse_args(["install", *argv]))
        return code, out.getvalue()

    def _script(self, name: str) -> str:
        return f'#!/bin/sh\necho "$CODEX_NON_INTERACTIVE" > "$DEST/env"\n: > "$DEST/{name}"\n' \
               f'chmod +x "$DEST/{name}"\n'

    def test_installs_only_missing_agents(self) -> None:
        (self.bin / "vibe").symlink_to(self.bin / "sh")
        code, out = self._install("vibe", "codex", "codex", "--yes", script=self._script("codex"))
        self.assertEqual(code, 0, out)
        self.assertEqual(self.urls, ["https://chatgpt.com/codex/install.sh"])
        self.assertIn("vibe : déjà installé", out)
        self.assertIn("codex : installé", out)
        self.assertEqual((self.bin / "env").read_text(), "true\n")
        self.assertFalse((self.bin / "file-outline").exists())  # rien d'autre n'est déployé

    def test_confirmation(self) -> None:
        with self.assertRaisesRegex(Fail, "--yes"):
            self._install("vibe", script=self._script("vibe"))
        self.assertEqual(self._install("vibe", script=self._script("vibe"), tty=True, answer="")[0], 1)
        self.assertEqual(self.urls, [])
        self.assertEqual(self._install("vibe", script=self._script("vibe"), tty=True, answer="o")[0], 0)

    def test_failures(self) -> None:
        code, out = self._install("vibe", "agy", "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.urls), 2)  # un échec n'empêche pas les suivants
        self.assertIn("hors ligne", out)
        code, out = self._install("vibe", "--yes", script="#!/bin/sh\nexit 3\n")
        self.assertEqual(code, 1)
        self.assertIn("code retour 3", out)
        for argv, message in ((["vibe,agy"], "séparés par des espaces"), (["vibe", "--uninstall"], "--uninstall")):
            with self.assertRaisesRegex(Fail, message):
                self._install(*argv)

    def test_every_agent_has_an_official_https_script(self) -> None:
        for name, adapter in ADAPTERS.items():
            self.assertTrue(adapter.install_url.startswith("https://"), name)


if __name__ == "__main__":
    unittest.main()
