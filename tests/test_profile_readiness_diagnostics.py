"""RED: the readiness check reports independent field errors together.

PERF-P8 follow-up (host review 6168656102, non-blocking item 2). Today an
invalid ``effort.global`` hides an independently invalid ``thinking.enabled``
and every malformed role spec, and an unresolved ``main_loop`` hides a malformed
``approval``/``compression``/``auxiliary_security`` spec. Both profiles are
refused either way, but the caller has to fix one field and rerun to find the
next. These tests pin the rule: every field's own form is checked whatever the
other fields say; only a *relationship* between two fields (one level above,
margin above the main loop) waits until both sides resolve, so an unresolved
field never produces a spurious second refusal about its neighbours.

Hermetic: no files, no network; the module is loaded by path like the frozen
P8 suite, which this file does not edit.
"""

from __future__ import annotations

import importlib.util
import json
import unittest
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]


def load_module() -> Any:
    path = ROOT / "tools" / "profile_readiness.py"
    spec = importlib.util.spec_from_file_location("profile_readiness_diag", path)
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


def config(*, roles: dict | None = None, **overrides: Any) -> dict:
    body = json.loads(json.dumps(GOOD))
    if roles is not None:
        body["roles"].update(roles)
    body.update(overrides)
    return body


class DiagnosticsBase(unittest.TestCase):
    def setUp(self) -> None:
        self.module = load_module()

    def pairs(self, cfg: dict) -> set[tuple[str, str | None]]:
        report = self.module.check(cfg)
        self.assertFalse(report["ok"], report)
        return {(entry["code"], entry.get("field")) for entry in report["refusals"]}


class IndependentFieldsTest(DiagnosticsBase):
    def test_an_invalid_global_does_not_hide_a_non_boolean_thinking_flag(self) -> None:
        found = self.pairs(config(effort={"global": "turbo"}, thinking={"enabled": "yes"}))
        self.assertIn(("global_effort_not_supplied", "effort.global"), found)
        self.assertIn(("thinking_enabled_not_boolean", "thinking.enabled"), found)

    def test_an_invalid_global_does_not_hide_a_malformed_role_spec(self) -> None:
        found = self.pairs(config(effort={"global": "turbo"}, roles={"approval": "bogus"}))
        self.assertIn(("global_effort_not_supplied", "effort.global"), found)
        self.assertIn(("role_not_resolved", "roles.approval"), found)

    def test_an_invalid_global_does_not_hide_a_non_string_role_spec(self) -> None:
        found = self.pairs(config(effort={"global": "turbo"}, roles={"compression": 7}))
        self.assertIn(("role_not_resolved", "roles.compression"), found)

    def test_an_invalid_global_does_not_hide_a_raised_background_review(self) -> None:
        found = self.pairs(config(effort={"global": "turbo"}, roles={"background_review": "high"}))
        self.assertIn(("background_review_cannot_be_raised", "roles.background_review"), found)

    def test_a_non_boolean_thinking_flag_does_not_hide_a_malformed_role_spec(self) -> None:
        found = self.pairs(config(thinking={"enabled": "true"}, roles={"approval": "bogus"}))
        self.assertIn(("thinking_enabled_not_boolean", "thinking.enabled"), found)
        self.assertIn(("role_not_resolved", "roles.approval"), found)

    def test_an_unresolved_main_loop_does_not_hide_a_malformed_approval(self) -> None:
        found = self.pairs(config(roles={"main_loop": "bogus", "approval": "nonsense"}))
        self.assertIn(("role_not_resolved", "roles.main_loop"), found)
        self.assertIn(("role_not_resolved", "roles.approval"), found)

    def test_an_unresolved_main_loop_does_not_hide_a_malformed_compression(self) -> None:
        found = self.pairs(config(roles={"main_loop": "bogus", "compression": ["+1"]}))
        self.assertIn(("role_not_resolved", "roles.main_loop"), found)
        self.assertIn(("role_not_resolved", "roles.compression"), found)

    def test_an_unresolved_main_loop_does_not_hide_a_malformed_auxiliary_spec(self) -> None:
        found = self.pairs(
            config(roles={"main_loop": "bogus", "auxiliary_security": "+x"})
        )
        self.assertIn(("role_not_resolved", "roles.auxiliary_security"), found)

    def test_every_independent_error_is_reported_in_one_pass(self) -> None:
        found = self.pairs(
            config(
                effort={"global": "turbo"},
                thinking={"enabled": "no"},
                roles={"approval": "bogus", "compression": 3, "auxiliary_security": "+z"},
            )
        )
        expected = {
            ("global_effort_not_supplied", "effort.global"),
            ("thinking_enabled_not_boolean", "thinking.enabled"),
            ("role_not_resolved", "roles.approval"),
            ("role_not_resolved", "roles.compression"),
            ("role_not_resolved", "roles.auxiliary_security"),
        }
        self.assertTrue(expected <= found, sorted(found))


class NoCascadeTest(DiagnosticsBase):
    """A relationship waits for both sides; an unresolved field adds nothing else."""

    def test_an_unresolved_main_loop_adds_no_relationship_refusal_for_valid_roles(self) -> None:
        found = self.pairs(config(roles={"main_loop": "bogus"}))
        self.assertEqual(found, {("role_not_resolved", "roles.main_loop")})

    def test_an_invalid_global_adds_no_relationship_refusal_for_valid_roles(self) -> None:
        found = self.pairs(config(effort={"global": "turbo"}))
        self.assertEqual(found, {("global_effort_not_supplied", "effort.global")})

    def test_a_valid_profile_is_still_ok(self) -> None:
        report = self.module.check(config())
        self.assertTrue(report["ok"], report)
        self.assertEqual(report["refusals"], [])


if __name__ == "__main__":
    unittest.main()
