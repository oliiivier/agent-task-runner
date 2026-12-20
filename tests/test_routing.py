"""Tests unitaires du module routing."""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent_runner import routing
from agent_runner.adapters.base import WindowQuota
from agent_runner.config import DEFAULTS
from agent_runner.task import Task


class RoutingUnitTests(unittest.TestCase):
    def test_map_model(self):
        claude, agy = ["haiku", "sonnet", "opus", "fable"], ["flash", "pro", "ultra"]
        self.assertEqual([routing.map_model(m, claude, agy) for m in claude], ["flash", "pro", "pro", "ultra"])
        self.assertEqual([routing.map_model(m, agy, claude) for m in agy], ["haiku", "opus", "fable"])
        self.assertEqual(routing.map_model("sonnet", claude, agy, {"sonnet": "ultra"}), "ultra")

    def test_resolve_task_routing_pure(self):
        cfg = json.loads(json.dumps(DEFAULTS))
        pref = ["agy", "claude"]
        healthy = {
            "agy": [WindowQuota("session (5h)", 15.0, reset_minutes=120.0)],
            "claude": [WindowQuota("session (5h)", 30.0, reset_minutes=120.0)],
        }

        def mk_task(**kw):
            defaults = {"path": Path("01-t.md"), "id": "01-t", "branch": "feat/t", "body": "",
                        "allowed_tools": ["Bash(git:*)"]}
            defaults.update(kw)
            return Task(**defaults)

        # 1. Préférence par niveau (N1->agy, N3->claude)
        self.assertEqual(routing.resolve_task_routing(mk_task(level="N1"), cfg, set(), healthy, set(), pref),
                         ("agy", "niveau N1"))
        self.assertEqual(routing.resolve_task_routing(mk_task(level="N3"), cfg, set(), healthy, set(), pref),
                         ("claude", "niveau N3"))

        # 2. Pin explicite respecté même si le seuil est dépassé
        over_claude = {"agy": healthy["agy"], "claude": [WindowQuota("session (5h)", 90.0, reset_minutes=120.0)]}
        self.assertEqual(
            routing.resolve_task_routing(mk_task(level="N1", runner="claude", runner_pinned=True),
                                         cfg, set(), over_claude, set(), pref),
            ("claude", "pin"),
        )

        # 3. strict_allowed_tools force claude même en N1
        strict_cfg = json.loads(json.dumps(cfg))
        strict_cfg["strict_allowed_tools"] = True
        self.assertEqual(routing.resolve_task_routing(mk_task(level="N1"), strict_cfg, set(), healthy, set(), pref),
                         ("claude", "niveau N1"))

        # 4. max_budget_usd force claude même en N2
        self.assertEqual(
            routing.resolve_task_routing(mk_task(level="N2", max_budget_usd=1.5), cfg, set(), healthy, set(), pref),
            ("claude", "niveau N2"),
        )

        # 5. Seuil dépassé -> bascule sur l'alternative saine
        runner, reason = routing.resolve_task_routing(mk_task(level="N3"), cfg, set(), over_claude, set(), pref)
        self.assertEqual(runner, "agy")
        self.assertIn("évités : claude: session (5h) 90% >= 80%", reason)

        # 6. Reset imminent (15m <= 20m et < 95%) relâche la contrainte
        imminent_claude = {"agy": healthy["agy"], "claude": [WindowQuota("session (5h)", 85.0, reset_minutes=15.0)]}
        self.assertEqual(routing.resolve_task_routing(mk_task(level="N3"), cfg, set(), imminent_claude, set(), pref),
                         ("claude", "niveau N3"))

        # 7. Usage indisponible -> dégradation gracieuse vers préférence par niveau
        unknown = {"agy": None, "claude": None}
        self.assertEqual(routing.resolve_task_routing(mk_task(level="N2"), cfg, set(), unknown, set(), pref),
                         ("agy", "niveau N2, usage inconnu"))

        # 8. Runner indisponible -> repli propre
        runner, reason = routing.resolve_task_routing(mk_task(level="N1"), cfg, {"agy"}, healthy, set(), pref)
        self.assertEqual(runner, "claude")
        fixed = json.loads(json.dumps(cfg))
        fixed["routing"]["level_runner"]["N1"] = "agy"
        runner, reason = routing.resolve_task_routing(mk_task(level="N1"), fixed, {"agy"}, healthy, set(), pref)
        self.assertEqual(runner, "claude")
        self.assertIn("indisponible", reason)

        # 9. prefer_runner oriente le choix mais bascule librement sur quota
        self.assertEqual(
            routing.resolve_task_routing(mk_task(level="N2", prefer_runner="claude"), cfg, set(), healthy, set(), pref),
            ("claude", "préférence claude (N2)"),
        )
        runner, reason = routing.resolve_task_routing(
            mk_task(level="N2", prefer_runner="claude"), cfg, set(), over_claude, set(), pref
        )
        self.assertEqual(runner, "agy")
        self.assertIn("bascule (claude:", reason)

        # 10. un groupe de quota dédié élevé ne bloque pas agy globalement, mais filtre son modèle de la file
        #     (mécanisme générique : aucun modèle agy par défaut n'a de quota dédié, on en déclare un pour le test)
        from unittest import mock
        from agent_runner.adapters.agy import AgyAdapter

        meta = {**AgyAdapter.model_metadata,
                "gemini-4-carbon": {**AgyAdapter.model_metadata["gemini-4-carbon"], "quota_group": "carbon"}}
        cfg_group = json.loads(json.dumps(DEFAULTS))
        cfg_group["routing"]["model_quota_threshold"] = {"carbon": 60.0}
        cfg_group["escalation"]["agy"] = ["gemini-4-hydrogen", "gemini-4-carbon"]  # réactivé explicitement
        high_group = {
            "agy": [
                WindowQuota("session (5h)", 15.0, reset_minutes=120.0),
                WindowQuota("carbon (7j)", 85.0, reset_minutes=1440.0),
            ],
            "claude": healthy["claude"],
        }
        with mock.patch.object(AgyAdapter, "model_metadata", meta):
            self.assertEqual(
                routing.resolve_task_routing(mk_task(level="N2"), cfg_group, set(), high_group, set(), pref),
                ("agy", "niveau N2"))
            self.assertEqual(
                routing.candidate_models(mk_task(level="N2"), cfg_group, None, False, "agy",
                                         windows=high_group["agy"]),
                ["gemini-4-hydrogen"],
            )

        # 11. allow_premium=False bride l'escalade vers les modèles premium (carbon/neon/opus/fable)
        self.assertEqual(
            routing.candidate_models(mk_task(level="N2", allow_premium=False), cfg, None, False, "agy"),
            ["gemini-4-hydrogen"],
        )
        self.assertEqual(
            routing.candidate_models(mk_task(level="N2", allow_premium=False), cfg, None, False, "claude"),
            ["sonnet"],
        )


class QuotaPaceTests(unittest.TestCase):
    def setUp(self):
        self.cfg = json.loads(json.dumps(DEFAULTS))
        self.cfg["permission"] = "bypass"

    @staticmethod
    def window(used, left, total, name="semaine (7j)"):
        return WindowQuota(name, used, reset_minutes=left * 1440.0, duration_min=total * 1440.0)

    def pick(self, usage, level="N2", unavailable=(), **kw):
        kw = {"verify_cmd": "make test", **kw}
        task = Task(path=Path("01-t.md"), id="01-t", branch="b", body="", level=level, **kw)
        return routing.resolve_task_routing(task, self.cfg, set(unavailable), usage, set(),
                                            ["claude", "agy", "codex", "vibe"])

    def test_pace(self):
        pace = routing.quota_pace
        self.assertIsNone(pace(None, self.cfg))
        self.assertIsNone(pace([WindowQuota("session (5h)", 99.0, reset_minutes=60.0, duration_min=300.0)], self.cfg))
        self.assertAlmostEqual(pace([self.window(50, 3.5, 7)], self.cfg), 1.0)
        self.assertAlmostEqual(pace([self.window(50, 15, 30, "mois")], self.cfg), 1.0)  # mois et semaine comparables
        self.assertAlmostEqual(pace([self.window(0, 7, 7), self.window(90, 7, 7)], self.cfg), 0.1)
        self.assertAlmostEqual(pace([self.window(0, 31, 30)], self.cfg), 1.0)
        self.assertAlmostEqual(pace([self.window(20, 0, 7)], self.cfg), 80.0)  # pas de division par zéro

    def test_expiring_quota_is_used_first(self):
        usage = {"claude": [self.window(20, 1.08, 7)], "agy": [self.window(0, 6.6, 7)],
                 "vibe": [self.window(0.3, 29.7, 30.44, "mois")]}
        runner, reason = self.pick(usage, unavailable={"codex"})
        self.assertEqual(runner, "claude")
        self.assertIn("rythme agy=1.1 claude=5.2 vibe=1.0", reason)

    def test_n1_starting_models(self):
        task = Task(path=Path("01-t.md"), id="01-t", branch="b", body="", level="N1")
        models = lambda cfg, runner: routing.candidate_models(task, cfg, None, False, runner)
        self.assertEqual(models(self.cfg, "vibe"), ["mistral-5-0-flash"])
        self.assertEqual(models(self.cfg, "claude"), ["sonnet", "opus"])
        self.assertEqual(self.pick({}, level="N1")[0], "vibe")
        self.cfg["routing"]["level_runner"]["N1"] = "claude"  # choix explicite
        self.cfg["escalation"]["vibe"].insert(0, "mistral-5-0-nano")
        self.assertEqual(models(self.cfg, "claude"), ["haiku", "sonnet"])
        self.assertEqual(models(self.cfg, "vibe"), ["mistral-5-0-nano", "mistral-5-0-flash"])

    def test_close_paces_follow_list_order(self):
        usage = {"claude": [self.window(0, 7, 7)], "agy": [self.window(5, 7, 7)], "vibe": None}
        self.assertEqual(self.pick(usage)[0], "agy")

    def test_monthly_plan_is_not_burnt_early(self):
        usage = {"claude": [self.window(30, 5, 7)], "agy": [self.window(30, 5, 7)],
                 "vibe": [self.window(50, 27, 30.44, "mois")]}  # sous le seuil de 80 %, mais très en avance
        self.assertEqual(self.pick(usage, level="N1")[0], "agy")

    def test_session_threshold_still_applies(self):
        usage = {"claude": [self.window(0, 1, 7), WindowQuota("session (5h)", 85.0, reset_minutes=120.0)],
                 "agy": [self.window(60, 6, 7)], "vibe": None}
        runner, reason = self.pick(usage, level="N3")
        self.assertEqual(runner, "agy")
        self.assertIn("évités : claude: session (5h) 85%", reason)
        usage["agy"] = [self.window(90, 6, 7)]
        self.assertIn("sans alternative", self.pick(usage, level="N3")[1])

    def test_vibe_needs_verification_at_n2_and_bypass_to_commit(self):
        usage = {"claude": [self.window(70, 6, 7)], "agy": [self.window(70, 6, 7)],
                 "vibe": [self.window(0, 10, 30.44, "mois")]}
        self.assertEqual(self.pick(usage)[0], "vibe")
        self.assertEqual(self.pick(usage, level="N1", verify_cmd="")[0], "vibe")
        self.assertNotEqual(self.pick(usage, verify_cmd="")[0], "vibe")
        self.assertNotEqual(self.pick(usage, level="N3")[0], "vibe")
        self.cfg["permission"] = "accept"
        self.assertNotEqual(self.pick(usage)[0], "vibe")
        self.assertEqual(self.pick(usage, require_commit=False)[0], "vibe")


class DefaultChainTests(unittest.TestCase):
    def test_fallback_targets_and_optional_models(self):
        chains = DEFAULTS["escalation"]
        for runner, mapping in DEFAULTS["fallback_map"].items():
            self.assertLessEqual(set(mapping.values()), set(chains[runner]), runner)
        for runner, model in (("claude", "fable"), ("agy", "gemini-4-carbon"), ("vibe", "mistral-5-0-nano"),
                              ("vibe", "mistral-large-4-0")):
            self.assertNotIn(model, chains[runner])
            self.assertIsNotNone(routing.adapter_for(runner, DEFAULTS).get_model_pricing(model))  # réactivable


if __name__ == "__main__":
    unittest.main()
