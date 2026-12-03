"""RED contract tests for tools/profile_readiness.py (PERF-P8).

The readiness check exists so the coordinator's reasoning calibration is a *checked
deployment fact*, not a remembered one. These tests pin the contract:

- the routine main loop runs at low effort and low effort is what goes on the wire;
- approval and compression are exactly one level above the main loop, never two;
- auxiliary security keeps its own margin above the main loop;
- a same-model background review inherits the parent and cannot be raised by any key;
- reasoning is dropped only by disabling thinking, never by an effort level;
- the model id is supplied by the deployment and is never defaulted or hardcoded;
- ultra is never sent on this wire, refused rather than clamped;
- an absent configuration is a clean skip, not a pass and not a crash;
- applying the profile is the owner's act, so the check never writes.

Everything here is hermetic: temporary directories, an explicit config path, no live
configuration, no home-directory paths, no network.
"""

from __future__ import annotations

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]

def load_module() -> Any:
    path = ROOT / "tools" / "profile_readiness.py"
    if not path.is_file():
        return None
    spec = importlib.util.spec_from_file_location("profile_readiness", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


GOOD = {
    "schema": "rizzstack.reasoning-profile/1",
    "provider": "deployment-provider",
    "model": "deployment/model-id",
    "effort": {"global": "low"},
    "roles": {
        "main_loop": "global",
        "approval": "+1",
        "compression": "+1",
        "auxiliary_security": "+1",
        "background_review": "inherit",
    },
    "thinking": {"enabled": True},
    "ultra_allowed": False,
}


def config(**overrides: Any) -> dict:
    body = json.loads(json.dumps(GOOD))
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(body.get(key), dict):
            body[key].update(value)
        else:
            body[key] = value
    return body


class ReadinessBase(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_module()
        if self.module is None:
            self.fail("tools/profile_readiness.py is missing")

    def check(self, cfg: dict) -> dict:
        return self.module.check(cfg)


class MainLoopEffortTest(ReadinessBase):
    def test_low_puts_reasoning_effort_low_on_the_wire(self) -> None:
        report = self.check(config())
        self.assertTrue(report["ok"], report)
        wire = self.module.wire_request(config(), [{"role": "user", "content": "tick"}])
        self.assertEqual(wire["reasoning"]["effort"], "low")

    def test_deployed_global_effort_is_low(self) -> None:
        report = self.check(config())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["levels"]["main_loop"], "low")


class OneLevelAboveTest(ReadinessBase):
    def test_approval_and_compression_are_one_level_above_the_main_loop(self) -> None:
        report = self.check(config())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["levels"]["approval"], "medium")
        self.assertEqual(report["levels"]["compression"], "medium")
        wire = self.module.wire_request(config(), [], role="approval")
        self.assertEqual(wire["reasoning"]["effort"], "medium")

    def test_two_levels_above_is_refused_not_capped(self) -> None:
        report = self.check(config(roles={"approval": "+2"}))
        self.assertFalse(report["ok"])
        self.assertIn("role_not_one_level_above", [r["code"] for r in report["refusals"]])

    def test_auxiliary_security_keeps_a_margin(self) -> None:
        report = self.check(config())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["levels"]["auxiliary_security"], "medium")

    def test_auxiliary_equal_to_the_main_loop_is_a_contradiction(self) -> None:
        report = self.check(config(roles={"auxiliary_security": "global"}))
        self.assertFalse(report["ok"])
        self.assertIn("auxiliary_not_above_main", [r["code"] for r in report["refusals"]])


class InheritanceTest(ReadinessBase):
    def test_background_review_inherits_the_parent(self) -> None:
        report = self.check(config())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["levels"]["background_review"], "inherit")

    def test_background_review_cannot_be_raised_by_a_key(self) -> None:
        report = self.check(config(roles={"background_review": "high"}))
        self.assertFalse(report["ok"])
        self.assertIn(
            "background_review_cannot_be_raised",
            [r["code"] for r in report["refusals"]],
        )


class DropReasoningTest(ReadinessBase):
    def test_an_effort_level_cannot_drop_reasoning(self) -> None:
        report = self.check(config(roles={"main_loop": "none"}))
        self.assertFalse(report["ok"])
        self.assertIn(
            "reasoning_drop_requires_thinking_disabled",
            [r["code"] for r in report["refusals"]],
        )

    def test_disabled_thinking_is_the_only_way_to_drop_reasoning(self) -> None:
        report = self.check(config(thinking={"enabled": False}))
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["levels"]["main_loop"], "disabled")
        wire = self.module.wire_request(config(thinking={"enabled": False}), [])
        self.assertNotIn("reasoning", wire)


class ModelIdentityTest(ReadinessBase):
    def test_a_missing_model_id_is_refused_naming_the_field(self) -> None:
        body = config()
        body.pop("model")
        report = self.check(body)
        self.assertFalse(report["ok"])
        refusal = [r for r in report["refusals"] if r["code"] == "model_not_supplied"]
        self.assertEqual(len(refusal), 1, report)
        self.assertEqual(refusal[0]["field"], "model")

    def test_the_model_id_is_passed_through_verbatim(self) -> None:
        wire = self.module.wire_request(config(model="deployment/any-id"), [])
        self.assertEqual(wire["model"], "deployment/any-id")

    def test_no_model_id_is_hardcoded_in_the_checker(self) -> None:
        source = (ROOT / "tools" / "profile_readiness.py").read_text(encoding="utf-8")
        for literal in ("gpt-", "deepseek-", "claude-", "gemini-"):
            self.assertNotIn(literal, source, f"hardcoded model family {literal!r}")


class UltraTest(ReadinessBase):
    def test_ultra_is_never_sent_to_this_wire(self) -> None:
        report = self.check(config(effort={"global": "ultra"}))
        self.assertFalse(report["ok"])
        self.assertIn("ultra_not_permitted", [r["code"] for r in report["refusals"]])

    def test_an_ok_config_never_produces_an_ultra_request(self) -> None:
        for role in ("main_loop", "approval", "compression", "auxiliary_security"):
            wire = self.module.wire_request(config(), [], role=role)
            self.assertNotIn("ultra", json.dumps(wire).lower())


class PortablePathTest(ReadinessBase):
    def test_an_absent_configuration_is_a_clean_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "absent.json"
            report = self.module.check_path(missing)
        self.assertEqual(report["status"], "skipped")
        self.assertTrue(report["ok"])
        self.assertEqual(report["refusals"], [])

    def test_a_configured_path_is_read_and_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile.json"
            path.write_text(json.dumps(config()), encoding="utf-8")
            report = self.module.check_path(path)
        self.assertEqual(report["status"], "ok")
        self.assertEqual(report["levels"]["main_loop"], "low")

    def test_the_check_never_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "profile.json"
            path.write_text(json.dumps(config()), encoding="utf-8")
            before = sorted(p.name for p in Path(tmp).iterdir())
            self.module.check_path(path)
            after = sorted(p.name for p in Path(tmp).iterdir())
        self.assertEqual(before, after)

    def test_cli_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            good = Path(tmp) / "good.json"
            good.write_text(json.dumps(config()), encoding="utf-8")
            bad = Path(tmp) / "bad.json"
            bad.write_text(json.dumps(config(effort={"global": "ultra"})), encoding="utf-8")
            self.assertEqual(self.module.main(["--config", str(good)]), 0)
            self.assertEqual(self.module.main(["--config", str(bad)]), 2)
            self.assertEqual(self.module.main(["--config", str(Path(tmp) / "none.json")]), 0)


class ShippedProfilesTest(unittest.TestCase):
    """Regression guard: the check must not break the manifests already in the repo."""

    def test_every_shipped_profile_still_parses(self) -> None:
        profiles = []
        for path in sorted((ROOT / "profiles").glob("*.json")):
            body = json.loads(path.read_text(encoding="utf-8"))
            if body.get("schema") == "rizzstack.modularity.profile/1":
                profiles.append((path, body))
        self.assertGreaterEqual(len(profiles), 5)
        for path, body in profiles:
            with self.subTest(profile=path.name):
                self.assertIn("cannot_do", body)
                self.assertTrue(body.get("components"))


if __name__ == "__main__":
    unittest.main()
