"""Tests unitaires de l'adaptateur Vibe (formats réels capturés sur vibe 3.2.7)."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_runner.adapters.base import AttemptResult, RunRequest
from agent_runner.adapters import vibe as vibe_module
from agent_runner.adapters.vibe import THINKING_MAP, VibeAdapter


class VibeBuildCommandTests(unittest.TestCase):
    def setUp(self):
        self.adapter = VibeAdapter()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self._cleanup_adapter)
        self.cwd = Path(self.tmp.name)

    def _cleanup_adapter(self):
        if self.adapter._tmp_dir is not None:
            self.adapter._tmp_dir.cleanup()
            self.adapter._tmp_dir = None

    def _req(self, **kw) -> RunRequest:
        defaults = {"prompt": "test", "model": "mistral-5-0-flash", "cwd": self.cwd}
        defaults.update(kw)
        return RunRequest(**defaults)

    def test_basic_command(self):
        req = self._req()
        cmd = self.adapter.build_command(req)
        self.assertEqual(cmd[0], "vibe")
        self.assertIn("-p", cmd)
        self.assertIn("test", cmd)
        self.assertIn("--output", cmd)
        self.assertIn("streaming", cmd)
        self.assertIn("--output-dir", cmd)
        self.assertIn("--model", cmd)
        self.assertIn("mistral-5-0-flash", cmd)

    def test_no_enabled_tools(self):
        """allowed_tools ne doit PAS être transmis (syntaxe incompatible)."""
        req = self._req(allowed_tools=["Bash(git:*)", "Read"])
        cmd = self.adapter.build_command(req)
        self.assertNotIn("--enabled-tools", cmd)

    def test_no_time_limit(self):
        """--time-limit ne doit PAS être utilisé (double le timeout runner)."""
        req = self._req(timeout_sec=60)
        cmd = self.adapter.build_command(req)
        self.assertNotIn("--time-limit", cmd)

    def test_effort_conversion_flash_medium_to_high(self):
        """Flash ne supporte pas medium → converti en high."""
        req = self._req(model="mistral-5-0-flash", effort="medium")
        cmd = self.adapter.build_command(req)
        idx = cmd.index("--thinking")
        self.assertEqual(cmd[idx + 1], "high")

    def test_effort_conversion_large_medium_stays_medium(self):
        """Large supporte medium → reste medium."""
        req = self._req(model="mistral-large-4-0", effort="medium")
        cmd = self.adapter.build_command(req)
        idx = cmd.index("--thinking")
        self.assertEqual(cmd[idx + 1], "medium")

    def test_effort_conversion_nano_xhigh_to_max(self):
        """Nano: xhigh → max."""
        req = self._req(model="mistral-5-0-nano", effort="xhigh")
        cmd = self.adapter.build_command(req)
        idx = cmd.index("--thinking")
        self.assertEqual(cmd[idx + 1], "max")

    def test_no_thinking_when_no_effort(self):
        req = self._req(effort=None)
        cmd = self.adapter.build_command(req)
        self.assertNotIn("--thinking", cmd)

    def test_max_turns(self):
        req = self._req(max_turns=10)
        cmd = self.adapter.build_command(req)
        idx = cmd.index("--max-turns")
        self.assertEqual(cmd[idx + 1], "10")

    def test_no_max_price(self):
        """--max-price n'est PAS transmis : cost_usd=0 avec auth OIDC."""
        req = self._req(max_budget_usd=5.0)
        cmd = self.adapter.build_command(req)
        self.assertNotIn("--max-price", cmd)

    def test_permission_bypass(self):
        req = self._req(permission_mode="bypass")
        cmd = self.adapter.build_command(req)
        self.assertIn("--auto-approve", cmd)
        self.assertNotIn("--approval-policy", cmd)

    def test_permission_accept(self):
        req = self._req(permission_mode="accept")
        cmd = self.adapter.build_command(req)
        self.assertIn("--approval-policy", cmd)
        idx = cmd.index("--approval-policy")
        self.assertEqual(cmd[idx + 1], "accept-edits")
        self.assertNotIn("--auto-approve", cmd)

    def test_session_id_new(self):
        req = self._req(session_id="abc-123", resume=False)
        cmd = self.adapter.build_command(req)
        self.assertIn("--session-id", cmd)
        idx = cmd.index("--session-id")
        self.assertEqual(cmd[idx + 1], "abc-123")
        self.assertNotIn("--resume", cmd)

    def test_session_id_resume(self):
        """Avec resume, --model et --thinking sont omis."""
        req = self._req(session_id="abc-123", resume=True, effort="high")
        cmd = self.adapter.build_command(req)
        self.assertIn("--resume", cmd)
        idx = cmd.index("--resume")
        self.assertEqual(cmd[idx + 1], "abc-123")
        self.assertNotIn("--session-id", cmd)
        self.assertNotIn("--model", cmd)
        self.assertNotIn("--thinking", cmd)

    def test_extra_args(self):
        req = self._req(extra_args=["--verbose", "--foo"])
        cmd = self.adapter.build_command(req)
        self.assertIn("--verbose", cmd)
        self.assertIn("--foo", cmd)

    def test_tmp_dir_cleaned_between_calls(self):
        """Le répertoire temporaire précédent est nettoyé."""
        req = self._req()
        cmd1 = self.adapter.build_command(req)
        dir1 = cmd1[cmd1.index("--output-dir") + 1]
        cmd2 = self.adapter.build_command(req)
        dir2 = cmd2[cmd2.index("--output-dir") + 1]
        self.assertNotEqual(dir1, dir2)
        self.assertFalse(Path(dir1).exists())


class VibeOnLineTests(unittest.TestCase):
    def setUp(self):
        self.adapter = VibeAdapter()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self._cleanup_adapter)
        self.cwd = Path(self.tmp.name)

    def _cleanup_adapter(self):
        if self.adapter._tmp_dir is not None:
            self.adapter._tmp_dir.cleanup()
            self.adapter._tmp_dir = None

    def _req(self, **kw) -> RunRequest:
        defaults = {"prompt": "test", "model": "mistral-5-0-flash", "cwd": self.cwd, "max_turns": 35}
        defaults.update(kw)
        return RunRequest(**defaults)

    def test_counts_steps_not_turn_ids(self):
        """turnId est commun à tout le prompt : les tours se distinguent par l'uuid des blocs."""
        a, b = "c06207e2-b6be-586e-863c-783d0c4f298a", "99e0192b-19e8-5c2b-9264-24675396122b"
        state = AttemptResult()
        for ev in (
            {"id": "message-f8f2dd1071224b52f7dcf07d", "type": "message", "role": "user"},
            {"id": f"reasoning-{a}-0", "type": "reasoning", "text": "x"},
            {"id": f"assistant-{a}", "type": "message", "role": "assistant",
             "content": [{"type": "text", "text": "hello"}]},
            {"id": "effect-84afa58a-3896-51e5-94e4-5225696143bb", "type": "effect"},
            {"id": f"reasoning-{b}-0", "type": "reasoning", "text": "y"},
        ):
            # max_turns=1 : c'est le CLI qui applique le plafond, jamais on_line
            self.assertFalse(self.adapter.on_line(json.dumps({**ev, "turnId": "turn-1"}), state, self._req(max_turns=1)))
        self.assertEqual(state.turns, 2)
        self.assertEqual(state.result_text, "hello")

    def test_non_json_lines_ignored(self):
        req = self._req()
        state = AttemptResult()
        self.assertFalse(self.adapter.on_line("Stopped: turn_limit", state, req))
        self.assertFalse(self.adapter.on_line("some random text", state, req))
        self.assertEqual(state.turns, 0)

    def test_result_text_captured(self):
        req = self._req()
        state = AttemptResult()
        line = json.dumps({"type": "message", "role": "assistant", "turnId": "turn-1",
                           "content": [{"type": "text", "text": "Bonjour !"}]})
        self.adapter.on_line(line, state, req)
        self.assertEqual(state.result_text, "Bonjour !")


class VibeFinalizeTests(unittest.TestCase):
    def setUp(self):
        self.adapter = VibeAdapter()
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(self._cleanup_adapter)
        self.cwd = Path(self.tmp.name)

    def _cleanup_adapter(self):
        if self.adapter._tmp_dir is not None:
            self.adapter._tmp_dir.cleanup()
            self.adapter._tmp_dir = None

    def _req(self, **kw) -> RunRequest:
        defaults = {"prompt": "test", "model": "mistral-5-0-flash", "cwd": self.cwd}
        defaults.update(kw)
        return RunRequest(**defaults)

    def _write_export(self, data: dict) -> None:
        """Écrit un export.json dans le répertoire temporaire de l'adaptateur."""
        req = self._req()
        self.adapter.build_command(req)
        export_path = Path(self.adapter._tmp_dir.name) / "export.json"
        export_path.write_text(json.dumps(data))

    def test_success(self):
        self._write_export({
            "outcome": "finished",
            "stop_reason": None,
            "error": None,
            "session_id": "abc-123",
            "usage": {"input_tokens": 100, "output_tokens": 50, "cached_input_tokens": 80},
            "cost_usd": 0.0,
            "steps": 3,
        })
        state = AttemptResult()
        state.turns = 2  # depuis on_line : `steps` fait foi
        self.adapter.finalize(state, [], self._req(model="mistral-5-0-flash"))
        self.assertTrue(state.has_result)
        self.assertFalse(state.is_error)
        self.assertFalse(state.max_turns_hit)
        # input_tokens (100) inclut cached (80) → tokens_in = 100 - 80 = 20
        self.assertEqual(state.tokens_in, 20)
        self.assertEqual(state.tokens_out, 50)
        self.assertEqual(state.cache_read, 80)
        # cost_usd reste à 0 (pattern agy/codex) : report.py estime à la volée
        self.assertEqual(state.cost_usd, 0.0)
        self.assertEqual(state.turns, 3)
        self.assertIsNotNone(state.final_json)
        self.assertEqual(state.final_json["outcome"], "finished")

    def test_cost_usd_passthrough(self):
        """Si le CLI remonte un coût réel (> 0), on le conserve."""
        self._write_export({
            "outcome": "finished",
            "stop_reason": None,
            "error": None,
            "usage": {"input_tokens": 100, "output_tokens": 50, "cached_input_tokens": 80},
            "cost_usd": 0.42,
            "steps": 1,
        })
        state = AttemptResult()
        self.adapter.finalize(state, [], self._req(model="mistral-5-0-flash"))
        self.assertEqual(state.cost_usd, 0.42)

    def test_tokens_in_never_negative(self):
        """Si cached > input (cas pathologique), tokens_in ne doit pas être négatif."""
        self._write_export({
            "outcome": "finished",
            "stop_reason": None,
            "error": None,
            "usage": {"input_tokens": 50, "output_tokens": 10, "cached_input_tokens": 80},
            "cost_usd": 0.0,
            "steps": 1,
        })
        state = AttemptResult()
        self.adapter.finalize(state, [], self._req())
        self.assertEqual(state.tokens_in, 0)  # max(0, 50-80) = 0
        self.assertEqual(state.cache_read, 80)

    def test_turn_limit(self):
        self._write_export({
            "outcome": "turn_limit",
            "stop_reason": "limit",
            "error": None,
            "usage": {"input_tokens": 50, "output_tokens": 20, "cached_input_tokens": 40},
            "cost_usd": 0.0,
            "steps": 1,
        })
        state = AttemptResult()
        self.adapter.finalize(state, [], self._req())
        self.assertFalse(state.has_result)
        self.assertTrue(state.max_turns_hit)
        self.assertFalse(state.is_error)

    def test_usage_error(self):
        self._write_export({
            "outcome": "usage_error",
            "stop_reason": None,
            "error": {"message": "Unknown model: foo", "code": None},
            "usage": {},
            "cost_usd": 0.0,
            "steps": 0,
        })
        state = AttemptResult()
        self.adapter.finalize(state, [], self._req())
        self.assertFalse(state.has_result)
        self.assertTrue(state.is_error)
        self.assertEqual(state.result_text, "Unknown model: foo")

    def test_missing_export_json(self):
        """Process tué avant d'écrire export.json."""
        req = self._req()
        self.adapter.build_command(req)
        # Ne pas écrire export.json
        state = AttemptResult()
        state.turns = 1
        state.result_text = "partial"
        self.adapter.finalize(state, [], req)
        self.assertFalse(state.has_result)
        self.assertIsNone(state.final_json)
        # Les données de on_line sont préservées
        self.assertEqual(state.turns, 1)
        self.assertEqual(state.result_text, "partial")

    def test_tmp_dir_cleaned_after_finalize(self):
        req = self._req()
        self.adapter.build_command(req)
        dir_path = self.adapter._tmp_dir.name
        self.adapter.finalize(AttemptResult(), [], req)
        self.assertFalse(Path(dir_path).exists())
        self.assertIsNone(self.adapter._tmp_dir)

    def _finalize(self, data, lines=(), agent_text="", returncode=1, **kw) -> AttemptResult:
        self._write_export(data)
        state = AttemptResult(returncode=returncode, result_text=agent_text)
        self.adapter.finalize(state, list(lines), self._req(**kw))
        state.quota_hit = self.adapter.detect_quota(state, list(lines))
        return state

    def test_agent_prose_is_not_a_quota(self):
        """L'agent parle de quota, puis une erreur réseau survient : ce n'est pas un quota."""
        state = self._finalize({"outcome": "infrastructure_failure",
                                "error": {"message": "connection reset", "code": "backend_error"}},
                               agent_text="Je modifie la gestion du quota")
        self.assertTrue(state.is_error)
        self.assertFalse(state.quota_hit)
        self.assertEqual(state.result_text, "connection reset")

    def test_agent_prose_is_not_a_quota_without_error(self):
        state = self._finalize({"outcome": "terminated", "stop_reason": "interrupted", "error": None},
                               agent_text="Je modifie la gestion du quota", returncode=3)
        self.assertTrue(state.is_error)
        self.assertFalse(state.quota_hit)

    def test_real_quota_error(self):
        state = self._finalize({"outcome": "infrastructure_failure",
                                "error": {"message": "API error occurred: Status 429.", "code": "backend_error"}})
        self.assertTrue(state.quota_hit)

    def test_price_limit_is_not_turn_limit(self):
        state = self._finalize({"outcome": "price_limit", "stop_reason": "limit", "error": None}, returncode=3)
        self.assertFalse(state.max_turns_hit)
        self.assertTrue(state.is_error)

    def test_null_metrics(self):
        """Modèle inconnu ou non connecté : usage, steps et cost_usd valent null."""
        state = self._finalize({"outcome": "config_error", "usage": None, "steps": None, "cost_usd": None,
                                "error": {"message": "Missing MISTRAL_API_KEY", "code": None}})
        self.assertEqual((state.turns, state.tokens_in, state.cost_usd), (0, 0, 0.0))
        self.assertTrue(state.is_error)

    def test_permission_denied(self):
        denied = "Tool call denied: file_system.bash (needs approval, which a headless run cannot give)\n"
        done = {"outcome": "finished", "error": None}
        self.assertTrue(self._finalize(done, [denied], returncode=0).permission_denied)
        self.assertFalse(self._finalize(done, [denied], returncode=0, permission_mode="bypass").permission_denied)
        quoted = json.dumps({"type": "reasoning", "text": denied})
        self.assertFalse(self._finalize(done, [quoted], returncode=0).permission_denied)

    def test_config_not_logged(self):
        state = self._finalize({"outcome": "finished", "config": {"mcp_servers": ["secret"]}}, returncode=0)
        self.assertNotIn("config", state.final_json)


class VibeAuthAndModelsTests(unittest.TestCase):
    def test_list_models_returns_none(self):
        adapter = VibeAdapter()
        self.assertIsNone(adapter.list_models())

    def test_resolve_model_passthrough(self):
        adapter = VibeAdapter()
        self.assertEqual(adapter.resolve_model("mistral-5-0-flash", "high", None), "mistral-5-0-flash")


class VibeThinkingMapTests(unittest.TestCase):
    def test_all_models_have_mapping(self):
        for model in ("mistral-5-0-nano", "mistral-5-0-flash", "mistral-large-4-0"):
            self.assertIn(model, THINKING_MAP)

    def test_flash_medium_converted(self):
        adapter = VibeAdapter()
        result = adapter._convert_effort("mistral-5-0-flash", "medium")
        self.assertEqual(result, "high")

    def test_large_medium_unchanged(self):
        adapter = VibeAdapter()
        result = adapter._convert_effort("mistral-large-4-0", "medium")
        self.assertEqual(result, "medium")

    def test_unknown_model_passthrough(self):
        adapter = VibeAdapter()
        result = adapter._convert_effort("unknown-model", "high")
        self.assertEqual(result, "high")

    def test_glm_has_no_medium(self):
        """GLM répond HTTP 400 à medium (niveaux : low, high, max)."""
        adapter = VibeAdapter()
        self.assertEqual(adapter._convert_effort("zai-glm-5-3", "medium"), "high")
        self.assertEqual(adapter._convert_effort("zai-glm-5-3", "max"), "max")

    def test_none_effort(self):
        adapter = VibeAdapter()
        result = adapter._convert_effort("mistral-5-0-flash", None)
        self.assertIsNone(result)


class VibeCapabilitiesTests(unittest.TestCase):
    def test_capabilities(self):
        adapter = VibeAdapter()
        self.assertEqual(adapter.name, "vibe")
        self.assertEqual(adapter.executable, "vibe")
        self.assertFalse(adapter.supports_allowed_tools)
        self.assertTrue(adapter.supports_resume)
        self.assertTrue(adapter.supports_max_turns)
        self.assertFalse(adapter.supports_max_budget)  # cost_usd=0 avec OIDC
        self.assertTrue(adapter.supports_timeout)
        self.assertFalse(adapter.max_turns_partial)

    def test_default_chain(self):
        adapter = VibeAdapter()
        self.assertEqual(adapter.default_chain,
                         ["mistral-5-0-nano", "mistral-5-0-flash", "mistral-large-4-0"])

    def test_model_metadata_premium(self):
        adapter = VibeAdapter()
        info = adapter.get_model_info("mistral-large-4-0")
        self.assertIsNotNone(info)
        self.assertTrue(info.get("premium"))

    def test_model_metadata_pricing(self):
        adapter = VibeAdapter()
        pricing = adapter.get_model_pricing("mistral-5-0-flash")
        self.assertIsNotNone(pricing)
        self.assertEqual(len(pricing), 4)  # (in, cache_write, cache_read, out)


# Imite vibe-app-server 3.2.7 : même ordre imposé, mêmes codes d'erreur, notifications intercalées.
FAKE_APP_SERVER = r'''#!/usr/bin/env python3
import json, os, sys, time
here = os.path.dirname(os.path.realpath(__file__))
mode = open(os.path.join(here, "mode")).read()
open(os.path.join(here, "starts"), "a").write("x")
ready = oidc = False
def out(**m): print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    method, params, i = m["method"], m["params"], m.get("id")
    if mode == "hang": time.sleep(60)
    if mode == "crash": sys.exit(1)
    if method == "initialize":
        oidc = params["clientInfo"].get("entrypoint") == "programmatic"
        out(id=i, result={"protocolVersion": 1})
    elif method == "initialized":
        ready = True
    elif not ready:
        out(id=i, error={"code": "not_initialized"})
    elif method == "session/start":
        print("pas du JSON", flush=True)
        out(method="session/updated", params={})
        out(id=i, method="clientTool/x", params={})
        if mode == "signed_out" or not oidc:
            out(id=i, error={"code": "unauthorized", "message": "Missing MISTRAL_API_KEY"})
        elif mode == "changed":
            out(id=i, result={"other": 1})
        else:
            out(id=i, result={"state": {"session": {"id": "s1"}}})
    elif method == "account/read" and params == {"sessionId": "s1"}:
        budget = None if mode == "no_budget" else {
            "usagePercentage": 42.5, "resetAt": "2099-01-19T00:00:00Z", "paygEnabled": False}
        out(id=i, result={"account": {"status": "unauthorized" if mode == "expired" else "ready", "budget": budget}})
'''


class VibeAccountTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tool, bindir = Path(tmp.name) / "tool", Path(tmp.name) / "bin"
        self.tool.mkdir()
        bindir.mkdir()
        for name, text in (("vibe", "#!/bin/sh\n"), ("vibe-app-server", FAKE_APP_SERVER)):
            (self.tool / name).write_text(text)
            (self.tool / name).chmod(0o755)
        (bindir / "vibe").symlink_to(self.tool / "vibe")  # comme `uv tool install`
        env = mock.patch.dict(os.environ, {"PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(setattr, VibeAdapter, "_probed_account", None)
        VibeAdapter._probed_account = None
        self.mode("ok")

    def mode(self, name: str) -> None:
        (self.tool / "mode").write_text(name)

    def test_monthly_window(self):
        adapter = VibeAdapter()
        [window] = adapter.get_usage_windows()
        self.assertEqual((window.name, window.utilization, window.resets_at), ("mois", 42.5, "2099-01-19T00:00:00Z"))
        self.assertGreater(window.reset_minutes, 0)
        self.assertIsNone(adapter.last_usage_error)

    def test_probe_answer_is_used_once(self):
        self.assertIsNone(VibeAdapter().auth_problem())
        VibeAdapter().get_usage_windows()
        self.assertEqual((self.tool / "starts").read_text(), "x")
        VibeAdapter().get_usage_windows()  # rafraîchissement en cours de lot : relu pour de vrai
        self.assertEqual((self.tool / "starts").read_text(), "xx")

    def test_signed_out(self):
        for mode in ("signed_out", "expired"):
            with self.subTest(mode):
                self.mode(mode)
                self.assertIn("non connecté", VibeAdapter().auth_problem())

    def test_unknown_answers_never_block(self):
        for mode in ("crash", "changed"):
            with self.subTest(mode):
                self.mode(mode)
                adapter = VibeAdapter()
                self.assertIsNone(adapter.auth_problem())
                self.assertIsNone(adapter.get_usage_windows())
                self.assertIn("vibe-app-server", adapter.last_usage_error)

    def test_missing_app_server(self):
        (self.tool / "vibe-app-server").unlink()
        adapter = VibeAdapter()
        self.assertIsNone(adapter.auth_problem())
        self.assertIsNone(adapter.get_usage_windows())
        self.assertIn("introuvable", adapter.last_usage_error)

    def test_no_budget(self):
        self.mode("no_budget")
        adapter = VibeAdapter()
        self.assertIsNone(adapter.get_usage_windows())
        self.assertIn("aucun forfait", adapter.last_usage_error)

    def test_timeout(self):
        self.mode("hang")
        start = time.monotonic()
        with mock.patch.object(vibe_module, "ACCOUNT_TIMEOUT_SEC", 0.5):
            self.assertIsNone(VibeAdapter().get_usage_windows())
        self.assertLess(time.monotonic() - start, 10)


if __name__ == "__main__":
    unittest.main()
