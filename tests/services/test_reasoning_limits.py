"""Long service reasoning remains explicitly bounded and configurable."""
import tempfile
import unittest
from pathlib import Path
from homebrew_harness import ServiceSpec


class ReasoningLimits(unittest.TestCase):
    def test_documented_maintenance_defaults_and_explicit_example(self):
        import json
        import re
        from tests.support.paths import PROJECT_ROOT

        with tempfile.TemporaryDirectory() as directory:
            options = {"workspace": str(Path(directory).resolve()), "profile": "repository_maintenance"}
            policy = ServiceSpec(**options).maintenance
            self.assertIsNone(policy["job_seconds"])
            self.assertIsNone(policy["job_turns"])
            self.assertEqual(policy["job_warning_seconds"], 1500)
            self.assertEqual(policy["job_call_warning"], 40)
            for name in ("MODELS.md", "MODELS.zh-CN.md"):
                text = (PROJECT_ROOT / "docs" / name).read_text()
                example = next(json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", text, re.S)
                               if '"maintenance"' in block and '"job_turns"' in block)
                configured = ServiceSpec(**options, **example).maintenance
                self.assertEqual((configured["job_seconds"], configured["job_turns"]), (1500, 24))

    def test_self_maintenance_capacity_and_finite_ceiling(self):
        with tempfile.TemporaryDirectory() as directory:
            workspace = str(Path(directory).resolve())
            spec = ServiceSpec(workspace, profile="repository_maintenance", maintenance={"job_seconds": 2700})
            self.assertIsNone(spec.maintenance["job_turns"])
            self.assertEqual(spec.maintenance["job_call_warning"], 40)
            self.assertEqual(spec.maintenance["job_seconds"], 2700)
            configured = ServiceSpec(workspace, profile="repository_maintenance", maintenance={"job_turns": 512})
            self.assertEqual(configured.maintenance["job_turns"], 512)
            for invalid in (0, True, 1.5):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    ServiceSpec(workspace, profile="repository_maintenance", maintenance={"job_turns": invalid})
