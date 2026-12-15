"""Tests pour la vérification non intrusive de mise à jour."""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock
import urllib.error

from agent_runner import cli, task, update
from agent_runner.task import Fail


class _FakeResponse:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *args: object) -> None:
        return None


class ParseVersionTest(unittest.TestCase):
    def test_standard_tags(self) -> None:
        self.assertEqual(update.parse_version("v0.2.1"), (0, 2, 1))
        self.assertEqual(update.parse_version("0.2.1"), (0, 2, 1))
        self.assertEqual(update.parse_version("V1.10.3"), (1, 10, 3))

    def test_suffixes(self) -> None:
        self.assertEqual(update.parse_version("v0.2.1-rc1"), (0, 2, 1))
        self.assertEqual(update.parse_version("0.2.1+build.42"), (0, 2, 1))
        self.assertEqual(update.parse_version("v1.2.3a1"), (1, 2, 3))

    def test_comparison(self) -> None:
        self.assertGreater(update.parse_version("v0.10.0"), update.parse_version("0.2.0"))
        self.assertEqual(update.parse_version("v0.1.0"), update.parse_version("0.1.0"))


class UpdateCheckTest(unittest.TestCase):
    def test_cache_path_xdg_and_default(self) -> None:
        with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": "/tmp/xdg-cache"}, clear=False):
            self.assertEqual(
                update.cache_path(),
                Path("/tmp/xdg-cache/agent-runner/version.json"),
            )
        env = {k: v for k, v in os.environ.items() if k != "XDG_CACHE_HOME"}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(
                update.cache_path(),
                Path.home() / ".cache" / "agent-runner" / "version.json",
            )

    def test_fresh_cache_skips_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "agent-runner" / "version.json"
            cache_file.parent.mkdir(parents=True)
            cache_file.write_text(
                json.dumps({"checked_at": time.time(), "latest_version": "9.9.9"}),
                encoding="utf-8",
            )
            env = {"XDG_CACHE_HOME": tmp, "AGENT_RUNNER_NO_UPDATE_CHECK": "0"}
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch("urllib.request.urlopen") as m_open:
                self.assertEqual(update.check_update_cached(), "9.9.9")
                m_open.assert_not_called()

    def test_expired_cache_fetches_and_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cache_file = Path(tmp) / "agent-runner" / "version.json"
            cache_file.parent.mkdir(parents=True)
            cache_file.write_text(
                json.dumps({"checked_at": time.time() - 90000, "latest_version": "0.0.1"}),
                encoding="utf-8",
            )
            payload = json.dumps({"tag_name": "v9.2.0"}).encode("utf-8")
            env = {"XDG_CACHE_HOME": tmp, "AGENT_RUNNER_NO_UPDATE_CHECK": "0"}
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch("urllib.request.urlopen", return_value=_FakeResponse(payload)) as m_open:
                self.assertEqual(update.check_update_cached(), "9.2.0")
                m_open.assert_called_once()
            written = json.loads(cache_file.read_text(encoding="utf-8"))
            self.assertEqual(written["latest_version"], "9.2.0")

    def test_same_or_older_version_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            payload = json.dumps({"tag_name": f"v{task.VERSION}"}).encode("utf-8")
            env = {"XDG_CACHE_HOME": tmp, "AGENT_RUNNER_NO_UPDATE_CHECK": "0"}
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch("urllib.request.urlopen", return_value=_FakeResponse(payload)):
                self.assertIsNone(update.check_update_cached())

    def test_network_error_and_invalid_json_silent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp, "AGENT_RUNNER_NO_UPDATE_CHECK": "0"}
            with mock.patch.dict(os.environ, env, clear=False):
                with mock.patch(
                    "urllib.request.urlopen",
                    side_effect=urllib.error.URLError("offline"),
                ):
                    self.assertIsNone(update.check_update_cached())
                with mock.patch("urllib.request.urlopen", side_effect=TimeoutError("timed out")):
                    self.assertIsNone(update.check_update_cached())
                with mock.patch(
                    "urllib.request.urlopen",
                    return_value=_FakeResponse(b"{not-json"),
                ):
                    self.assertIsNone(update.check_update_cached())

    def test_opt_out_env_var(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env = {"XDG_CACHE_HOME": tmp, "AGENT_RUNNER_NO_UPDATE_CHECK": "1"}
            with mock.patch.dict(os.environ, env, clear=False), \
                 mock.patch("urllib.request.urlopen") as m_open:
                self.assertIsNone(update.check_update_cached())
                m_open.assert_not_called()

    def test_maybe_notify_update_stderr_and_skip_cmds(self) -> None:
        with mock.patch.object(update, "check_update_cached", return_value="9.9.9"):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                update.maybe_notify_update("status")
            self.assertIn(
                f"agent-runner: nouvelle version 9.9.9 disponible (installée : {task.VERSION}) — lancez 'agent-runner update'",
                buf.getvalue(),
            )

            for skipped in ("install", "update"):
                buf = io.StringIO()
                with contextlib.redirect_stderr(buf):
                    update.maybe_notify_update(skipped)
                self.assertEqual(buf.getvalue(), "")

    def test_cli_main_calls_notify_only_on_zero(self) -> None:
        fake_args = mock.Mock(cmd="status")
        fake_args.func.return_value = 0
        fake_parser = mock.Mock()
        fake_parser.parse_args.return_value = fake_args

        with mock.patch.object(cli, "build_parser", return_value=fake_parser), \
             mock.patch("agent_runner.update.maybe_notify_update") as m_notify:
            self.assertEqual(cli.main(["status"]), 0)
            m_notify.assert_called_once_with("status")

        fake_args.func.return_value = 1
        with mock.patch.object(cli, "build_parser", return_value=fake_parser), \
             mock.patch("agent_runner.update.maybe_notify_update") as m_notify:
            self.assertEqual(cli.main(["status"]), 1)
            m_notify.assert_not_called()


class VerifySha256Test(unittest.TestCase):
    def test_formats(self) -> None:
        data = b"payload"
        digest = hashlib.sha256(data).hexdigest()
        self.assertTrue(update.verify_sha256(data, digest))
        self.assertTrue(update.verify_sha256(data, f"{digest}  agent-runner\n"))
        self.assertTrue(update.verify_sha256(data, f"{digest.upper()} *agent-runner\n"))
        self.assertTrue(update.verify_sha256(data, f"{'0' * 64}  other\n{digest}  dist/agent-runner\n"))

    def test_mismatch_or_garbage(self) -> None:
        data = b"payload"
        self.assertFalse(update.verify_sha256(data, "0" * 64))
        self.assertFalse(update.verify_sha256(data, ""))
        self.assertFalse(update.verify_sha256(data, "not-a-hash  agent-runner"))
        digest = hashlib.sha256(data).hexdigest()
        self.assertFalse(update.verify_sha256(data, f"{digest}  other-file"))


class PerformUpdateTest(unittest.TestCase):
    NEW_BIN = b"#!/usr/bin/env python3\nprint('new')\n"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.target = self.tmp / "bin" / "agent-runner"
        self.target.parent.mkdir()
        self.target.write_bytes(b"old-binary")
        os.chmod(self.target, 0o644)
        patcher = mock.patch.dict(
            os.environ, {"XDG_CACHE_HOME": str(self.tmp / "cache")}, clear=False
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _urlopen(self, tag: str, sha_text: str | None):
        def fake(req, timeout=None):
            url = req.full_url if hasattr(req, "full_url") else req
            if url.startswith("https://api.github.com/"):
                return _FakeResponse(json.dumps({"tag_name": tag}).encode("utf-8"))
            if url.endswith("/agent-runner.sha256"):
                if sha_text is None:
                    raise urllib.error.URLError("404 Not Found")
                return _FakeResponse(sha_text.encode("utf-8"))
            if url.endswith("/agent-runner"):
                return _FakeResponse(self.NEW_BIN)
            raise AssertionError(f"URL inattendue : {url}")

        return fake

    def _run(self, tag: str, sha_text: str | None, check_only: bool = False):
        out = io.StringIO()
        with mock.patch("urllib.request.urlopen", side_effect=self._urlopen(tag, sha_text)) as m_open, \
             mock.patch("agent_runner.update.subprocess.run") as m_run, \
             contextlib.redirect_stdout(out):
            m_run.return_value = mock.Mock(returncode=0)
            rc = update.perform_update(self.target, check_only=check_only)
        return rc, out.getvalue(), m_open, m_run

    def _leftover_temp_files(self) -> list[Path]:
        return [p for p in self.target.parent.iterdir() if p != self.target]

    def test_already_up_to_date(self) -> None:
        rc, out, m_open, m_run = self._run(f"v{task.VERSION}", None)
        self.assertEqual(rc, 0)
        self.assertIn(f"agent-runner {task.VERSION} est déjà à jour.", out)
        self.assertEqual(m_open.call_count, 1)
        m_run.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"old-binary")

    def test_check_only(self) -> None:
        rc, out, m_open, m_run = self._run("v99.0.0", None, check_only=True)
        self.assertEqual(rc, 0)
        self.assertIn("99.0.0", out)
        self.assertEqual(m_open.call_count, 1)
        m_run.assert_not_called()
        self.assertEqual(self.target.read_bytes(), b"old-binary")

    def test_successful_update(self) -> None:
        digest = hashlib.sha256(self.NEW_BIN).hexdigest()
        with mock.patch("agent_runner.update.os.replace", wraps=os.replace) as m_replace:
            rc, out, _m_open, m_run = self._run("v99.0.0", f"{digest}  agent-runner\n")
        self.assertEqual(rc, 0)
        self.assertEqual(self.target.read_bytes(), self.NEW_BIN)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o755)
        m_replace.assert_called_once()
        src, dst = m_replace.call_args.args
        self.assertEqual(Path(dst), self.target)
        self.assertEqual(Path(src).parent, self.target.parent)
        self.assertEqual(self._leftover_temp_files(), [])
        m_run.assert_called_once()
        self.assertEqual(m_run.call_args.args[0], [str(self.target), "install"])
        cached = json.loads(update.cache_path().read_text(encoding="utf-8"))
        self.assertEqual(cached["latest_version"], "99.0.0")
        self.assertIn("99.0.0", out)

    def test_invalid_sha256_leaves_target_untouched(self) -> None:
        for sha_text in ("0" * 64 + "  agent-runner\n", None, ""):
            with self.subTest(sha_text=sha_text):
                with self.assertRaises(Fail) as ctx:
                    self._run("v99.0.0", sha_text)
                self.assertIn("vérification SHA256 échouée", str(ctx.exception))
                self.assertEqual(self.target.read_bytes(), b"old-binary")
                self.assertEqual(self.target.stat().st_mode & 0o777, 0o644)
                self.assertEqual(self._leftover_temp_files(), [])

    def test_github_unreachable_raises(self) -> None:
        with mock.patch("urllib.request.urlopen", side_effect=urllib.error.URLError("offline")):
            with self.assertRaises(Fail):
                update.perform_update(self.target)
        self.assertEqual(self.target.read_bytes(), b"old-binary")

    def test_replace_failure_cleans_temp_file(self) -> None:
        digest = hashlib.sha256(self.NEW_BIN).hexdigest()
        with mock.patch("agent_runner.update.os.replace", side_effect=OSError("boom")):
            with self.assertRaises(Fail):
                self._run("v99.0.0", digest)
        self.assertEqual(self.target.read_bytes(), b"old-binary")
        self.assertEqual(self._leftover_temp_files(), [])

    def test_cli_registers_update(self) -> None:
        args = cli.build_parser().parse_args(["update", "--check"])
        self.assertTrue(args.check)
        with mock.patch("agent_runner.update.perform_update", return_value=0) as m_perform:
            self.assertEqual(args.func(args), 0)
        m_perform.assert_called_once_with(check_only=True)


if __name__ == "__main__":
    unittest.main()
