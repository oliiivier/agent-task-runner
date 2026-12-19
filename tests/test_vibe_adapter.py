"""Tests unitaires de l'adaptateur Vibe (formats réels capturés sur vibe 3.2.7)."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_runner.adapters.base import AttemptResult, RunRequest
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

    def test_counts_distinct_turn_ids(self):
        """Plusieurs events avec le même turnId = 1 seul tour."""
        req = self._req()
        state = AttemptResult()
        lines = [
            # Tour 1 : reasoning + message assistant + effect (même turnId)
            json.dumps({"type": "reasoning", "turnId": "turn-1", "text": "thinking"}),
            json.dumps({"type": "message", "role": "assistant", "turnId": "turn-1",
                        "content": [{"type": "text", "text": "hello"}]}),
            json.dumps({"type": "effect", "turnId": "turn-1", "detail": {"toolName": "file_system.bash"}}),
            # Tour 2 : nouveau turnId
            json.dumps({"type": "message", "role": "assistant", "turnId": "turn-2",
                        "content": [{"type": "text", "text": "world"}]}),
        ]
        for line in lines:
            self.adapter.on_line(line, state, req)
        self.assertEqual(state.turns, 2)
        self.assertEqual(state.result_text, "world")

    def test_user_messages_not_counted(self):
        req = self._req()
        state = AttemptResult()
        line = json.dumps({"type": "message", "role": "user", "turnId": "turn-0",
                           "content": [{"type": "text", "text": "prompt"}]})
        self.adapter.on_line(line, state, req)
        self.assertEqual(state.turns, 0)

    def test_max_turns_exceeded(self):
        req = self._req(max_turns=2)
        state = AttemptResult()
        for i in range(3):
            line = json.dumps({"type": "message", "role": "assistant", "turnId": f"turn-{i}",
                               "content": [{"type": "text", "text": f"msg{i}"}]})
            result = self.adapter.on_line(line, state, req)
            if i < 2:
                self.assertFalse(result)
            else:
                self.assertTrue(result)  # 3e tour > max_turns=2
        self.assertEqual(state.turns, 3)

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
            "cost_usd": 0.01,
            "steps": 3,
        })
        state = AttemptResult()
        state.turns = 2  # depuis on_line
        self.adapter.finalize(state, [], self._req(model="mistral-5-0-flash"))
        self.assertTrue(state.has_result)
        self.assertFalse(state.is_error)
        self.assertFalse(state.max_turns_hit)
        # input_tokens (100) inclut cached (80) → tokens_in = 100 - 80 = 20
        self.assertEqual(state.tokens_in, 20)
        self.assertEqual(state.tokens_out, 50)
        self.assertEqual(state.cache_read, 80)
        self.assertEqual(state.cost_usd, 0.01)  # coût réel conservé si > 0
        self.assertEqual(state.turns, 3)  # max(2, steps=3)
        self.assertIsNotNone(state.final_json)
        self.assertEqual(state.final_json["outcome"], "finished")

    def test_cost_estimated_when_zero(self):
        """cost_usd=0 (OIDC) → coût estimé depuis les tokens et les tarifs."""
        self._write_export({
            "outcome": "finished",
            "stop_reason": None,
            "error": None,
            "usage": {"input_tokens": 1000, "output_tokens": 500, "cached_input_tokens": 800},
            "cost_usd": 0.0,
            "steps": 1,
        })
        state = AttemptResult()
        self.adapter.finalize(state, [], self._req(model="mistral-5-0-flash"))
        # tokens_in = 1000 - 800 = 200, cache_read = 800, tokens_out = 500
        # pricing flash: (0.21, 0.21, 0.025, 0.60)
        # coût = (200*0.21 + 800*0.025 + 500*0.60) / 1M = (42 + 20 + 300) / 1M = 362/1M
        expected = (200 * 0.21 + 800 * 0.025 + 500 * 0.60) / 1_000_000.0
        self.assertAlmostEqual(state.cost_usd, expected, places=10)
        self.assertGreater(state.cost_usd, 0.0)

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
        self.assertIsNotNone(state.final_json)
        self.assertIn("error", state.final_json)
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

    def test_final_json_set_for_detect_quota(self):
        """final_json doit être renseigné pour detect_quota (base.py)."""
        self._write_export({
            "outcome": "usage_error",
            "error": {"message": "rate limit exceeded", "code": "rate_limit"},
            "usage": {},
            "cost_usd": 0.0,
            "steps": 0,
        })
        state = AttemptResult()
        self.adapter.finalize(state, [], self._req())
        self.assertIsNotNone(state.final_json)
        self.assertIn("error", state.final_json)


class VibeAuthAndModelsTests(unittest.TestCase):
    def test_auth_problem_returns_none(self):
        adapter = VibeAdapter()
        self.assertIsNone(adapter.auth_problem())

    def test_list_models_returns_none(self):
        adapter = VibeAdapter()
        self.assertIsNone(adapter.list_models())

    def test_get_usage_windows_returns_none_with_error(self):
        adapter = VibeAdapter()
        result = adapter.get_usage_windows()
        self.assertIsNone(result)
        self.assertEqual(adapter.last_usage_error, "non exposé par le CLI")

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


if __name__ == "__main__":
    unittest.main()
