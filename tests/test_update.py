"""Tests pour la vérification non intrusive de mise à jour."""
from __future__ import annotations

import contextlib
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


if __name__ == "__main__":
    unittest.main()
