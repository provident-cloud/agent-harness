"""Regression checks for private pins reaching proxy startup."""
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import harness_lib as h


class RuntimeProfileTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        shutil.copytree(ROOT / "litellm", self.root / "litellm")
        environment = patch.dict(os.environ, HARNESS_ROOT=str(self.root))
        environment.start()
        self.addCleanup(environment.stop)

    def override(self, data):
        h.save_yaml(self.root / "config" / "tier-overrides.yaml", data)

    def test_no_overrides_uses_original_without_writing(self):
        for tier in h.TIERS:
            self.assertEqual(h.runtime_profile(tier), self.root / "litellm/profiles" / f"{tier}.yaml")
        self.assertFalse((self.root / "var").exists())

    def test_pins_and_false_parameters_reach_runtime_profile(self):
        source = self.root / "litellm/profiles/128gb.yaml"
        original = source.read_bytes()
        self.override({
            "models": {"local-big": "ollama/local-big"},
            "keep_alive": "5m",
            "litellm_params": {"local-big": {"think": False, "num_ctx": 32768}},
        })
        generated = h.runtime_profile("128gb")
        result = h.load_yaml(generated)
        entries = {e["model_name"]: e["litellm_params"] for e in result["model_list"]}
        self.assertEqual(entries["local-big"]["model"], h.tier_models("128gb")["local-big"])
        self.assertIs(entries["local-big"]["think"], False)
        self.assertEqual(entries["local-big"]["num_ctx"], 32768)
        self.assertEqual(entries["local-fast"]["keep_alive"], "5m")
        self.assertNotIn("keep_alive", entries["local-big-remote"])
        self.assertEqual(result["litellm_settings"], h.load_yaml(source)["litellm_settings"])
        self.assertEqual(source.read_bytes(), original)
        self.assertEqual(generated.stat().st_mode & 0o777, 0o600)

    def test_remote_api_base_keeps_fallback_ladder(self):
        self.override({
            "models": {"local-big": "ollama/remote-model"},
            "litellm_params": {"local-big": {"api_base": "http://192.0.2.10:11434"}},
        })
        source = h.load_yaml(self.root / "litellm/profiles/32gb.yaml")
        result = h.load_yaml(h.runtime_profile("32gb"))
        entries = {e["model_name"]: e["litellm_params"] for e in result["model_list"]}
        self.assertEqual(entries["local-big"]["model"], "ollama/remote-model")
        self.assertEqual(entries["local-big"]["api_base"], "http://192.0.2.10:11434")
        self.assertEqual(entries["local-fast"]["api_base"], "http://127.0.0.1:11434")
        self.assertEqual(result["litellm_settings"]["fallbacks"],
                         source["litellm_settings"]["fallbacks"])

    def test_remote_aliases_only_names_non_loopback_api_base(self):
        self.override({"litellm_params": {
            "local-big": {"api_base": "http://192.0.2.10:11434"},
            "local-fast": {"api_base": "http://127.0.0.1:11434"},
            "local-embed": {"api_base": "http://localhost:11434"},
            "local-big-degraded": {"think": False},
        }})
        self.assertEqual(h.remote_aliases(), {"local-big"})

    def test_remote_aliases_empty_without_overrides(self):
        self.assertEqual(h.remote_aliases(), set())

    def test_rewrite_drops_removed_parameters(self):
        self.override({"litellm_params": {"local-big": {"think": False}}})
        h.runtime_profile("128gb")
        self.override({"keep_alive": "7m"})
        result = h.load_yaml(h.runtime_profile("128gb"))
        self.assertNotIn("think", result["model_list"][0]["litellm_params"])

    def test_bad_overrides_fail_instead_of_silently_serving_defaults(self):
        for data in [
            {"models": {"typo": "local-big"}},
            {"litellm_params": {"local-big": {"model": "local-big"}}},
            {"litellm_params": {"local-big": "invalid"}},
            {"models": ["invalid"]},
            ["invalid"],
        ]:
            with self.subTest(data=data):
                self.override(data)
                with self.assertRaises(h.HarnessError):
                    h.runtime_profile("128gb")


if __name__ == "__main__":
    unittest.main()
