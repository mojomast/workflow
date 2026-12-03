"""Reasoning-profile readiness check (PERF-P8).

The readiness check turns the coordinator's reasoning calibration into a
checked deployment fact instead of a remembered one.  It validates a
``rizzstack.reasoning-profile/1`` document, resolves the effort level each
role runs at, and builds the request payload that is actually sent on the
wire.

Contract summary:

- the routine ``main_loop`` runs at the deployment's global effort (low in the
  shipped profile) and that low effort is what goes on the wire;
- ``approval`` and ``compression`` are exactly one level above the main loop,
  never two;
- ``auxiliary_security`` keeps its own margin above the main loop;
- a same-model ``background_review`` inherits the parent and cannot be raised;
- reasoning is dropped only by disabling thinking, never by an effort level;
- the model id and provider come from the configuration and are never
  defaulted or hardcoded;
- ``ultra`` is never sent on this wire: it is refused rather than clamped;
- an absent configuration is a clean skip, not a pass and not a crash;
- applying the profile is the owner's act, so the check never writes.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

SCHEMA = "rizzstack.reasoning-profile/1"

LEVELS: tuple[str, ...] = ("none", "low", "medium", "high", "ultra")
DISABLED = "disabled"
INHERIT = "inherit"

ROLE_ORDER = ("main_loop", "approval", "compression", "auxiliary_security", "background_review")
ONE_LEVEL_ROLES = ("approval", "compression")


def _refusal(code: str, detail: str, *, field: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "detail": detail}
    if field is not None:
        entry["field"] = field
    return entry


def _parse_offset(spec: str) -> int | None:
    if not spec.startswith("+"):
        return None
    digits = spec[1:]
    if not digits.isdigit():
        return None
    return int(digits)


def _resolve_spec(spec: str, global_level: str) -> tuple[str | None, str | None]:
    """Resolve a role spec to a level, or to an ``unknown``/``range`` reason."""

    if spec == "global":
        return global_level, None
    if spec in LEVELS:
        return spec, None
    offset = _parse_offset(spec)
    if offset is None:
        return None, "unknown"
    base = LEVELS.index(global_level)
    target = base + offset
    if target < 0 or target >= len(LEVELS):
        return None, "range"
    return LEVELS[target], None


def _resolve_role(
    role: str,
    spec: Any,
    global_level: str,
    *,
    thinking_enabled: bool,
) -> tuple[str | None, dict[str, Any] | None]:
    if role == "background_review":
        return _resolve_review(spec)
    if not isinstance(spec, str):
        return None, _refusal(
            "role_not_resolved",
            f"role {role} must be a level, '+N' offset or 'global'",
            field=f"roles.{role}",
        )
    level, reason = _resolve_spec(spec, global_level)
    if reason == "unknown":
        return None, _refusal(
            "role_not_resolved",
            f"role {role} has unknown effort spec {spec!r}",
            field=f"roles.{role}",
        )
    if reason == "range":
        return None, _refusal(
            "role_not_one_level_above",
            f"role {role} offset {spec} leaves the effort range",
            field=f"roles.{role}",
        )
    if level == "none" and thinking_enabled:
        return None, _refusal(
            "reasoning_drop_requires_thinking_disabled",
            "reasoning can only be dropped by disabling thinking, never by an effort level",
            field=f"roles.{role}",
        )
    return level, None


def _resolve_review(spec: Any) -> tuple[str | None, dict[str, Any] | None]:
    if spec != INHERIT:
        return None, _refusal(
            "background_review_cannot_be_raised",
            "background_review must inherit the parent and cannot be raised",
            field="roles.background_review",
        )
    return INHERIT, None


def _global_context(config: dict[str, Any]) -> tuple[str | None, bool, list[dict[str, Any]]]:
    effort = config.get("effort")
    global_level = effort.get("global") if isinstance(effort, dict) else None
    if not isinstance(global_level, str) or global_level not in LEVELS:
        return None, False, [
            _refusal(
                "global_effort_not_supplied",
                "effort.global must name the deployment's global effort level",
                field="effort.global",
            )
        ]

    thinking = config.get("thinking")
    thinking_enabled = bool(thinking.get("enabled")) if isinstance(thinking, dict) else False

    refusals: list[dict[str, Any]] = []
    if global_level == "ultra":
        refusals.append(_ultra_refusal("effort.global"))
    if global_level == "none" and thinking_enabled:
        refusals.append(_drop_refusal("effort.global"))
    return global_level, thinking_enabled, refusals


def _ultra_refusal(field: str) -> dict[str, Any]:
    return _refusal(
        "ultra_not_permitted",
        "ultra is never sent on this wire; refuse rather than clamp",
        field=field,
    )


def _drop_refusal(field: str) -> dict[str, Any]:
    return _refusal(
        "reasoning_drop_requires_thinking_disabled",
        "reasoning can only be dropped by disabling thinking, never by an effort level",
        field=field,
    )


def _one_level_role(
    role: str,
    roles: dict[str, Any],
    global_level: str,
    main_index: int,
    thinking_enabled: bool,
) -> tuple[str | None, list[dict[str, Any]]]:
    level, refusal = _resolve_role(
        role, roles.get(role, "+1"), global_level, thinking_enabled=thinking_enabled
    )
    if refusal is not None:
        return None, [refusal]
    assert level is not None
    refusals: list[dict[str, Any]] = []
    if LEVELS.index(level) != main_index + 1:
        refusals.append(
            _refusal(
                "role_not_one_level_above",
                f"role {role} must be exactly one level above the main loop",
                field=f"roles.{role}",
            )
        )
    if level == "ultra":
        refusals.append(_ultra_refusal(f"roles.{role}"))
    return level, refusals


def _auxiliary_role(
    roles: dict[str, Any],
    global_level: str,
    main_index: int,
    thinking_enabled: bool,
) -> tuple[str | None, list[dict[str, Any]]]:
    level, refusal = _resolve_role(
        "auxiliary_security",
        roles.get("auxiliary_security", "+1"),
        global_level,
        thinking_enabled=thinking_enabled,
    )
    if refusal is not None:
        return None, [refusal]
    assert level is not None
    refusals: list[dict[str, Any]] = []
    if LEVELS.index(level) <= main_index:
        refusals.append(
            _refusal(
                "auxiliary_not_above_main",
                "auxiliary_security must keep a margin above the main loop",
                field="roles.auxiliary_security",
            )
        )
    if level == "ultra":
        refusals.append(_ultra_refusal("roles.auxiliary_security"))
    return level, refusals


def _review_role(
    roles: dict[str, Any],
    global_level: str,
    thinking_enabled: bool,
) -> tuple[str | None, list[dict[str, Any]]]:
    level, refusal = _resolve_role(
        "background_review",
        roles.get("background_review", INHERIT),
        global_level,
        thinking_enabled=thinking_enabled,
    )
    if refusal is not None:
        return None, [refusal]
    return level, []


def _resolve_levels(config: dict[str, Any]) -> tuple[dict[str, str] | None, list[dict[str, Any]]]:
    global_level, thinking_enabled, refusals = _global_context(config)
    if global_level is None:
        return None, refusals

    if not thinking_enabled:
        return {role: DISABLED for role in ROLE_ORDER}, refusals

    roles = config.get("roles")
    roles = roles if isinstance(roles, dict) else {}

    main_level, refusal = _resolve_role(
        "main_loop", roles.get("main_loop", "global"), global_level,
        thinking_enabled=thinking_enabled,
    )
    if refusal is not None:
        return None, refusals + [refusal]
    assert main_level is not None
    levels: dict[str, str] = {"main_loop": main_level}
    if main_level == "ultra":
        refusals.append(_ultra_refusal("roles.main_loop"))

    main_index = LEVELS.index(main_level)
    for role in ONE_LEVEL_ROLES:
        level, role_refusals = _one_level_role(
            role, roles, global_level, main_index, thinking_enabled
        )
        refusals.extend(role_refusals)
        if level is not None:
            levels[role] = level

    level, role_refusals = _auxiliary_role(
        roles, global_level, main_index, thinking_enabled
    )
    refusals.extend(role_refusals)
    if level is not None:
        levels["auxiliary_security"] = level

    review_level, review_refusals = _review_role(roles, global_level, thinking_enabled)
    refusals.extend(review_refusals)
    if review_level is not None:
        levels["background_review"] = review_level

    return levels, refusals


def check(config: Any) -> dict[str, Any]:
    """Validate a reasoning-profile document and report its resolved levels."""

    if not isinstance(config, dict):
        return {
            "status": "refused",
            "ok": False,
            "levels": {},
            "refusals": [_refusal("config_not_an_object", "configuration must be a JSON object")],
        }

    refusals: list[dict[str, Any]] = []
    if config.get("schema") != SCHEMA:
        refusals.append(
            _refusal("schema_not_supported", f"schema must be {SCHEMA!r}", field="schema")
        )

    model = config.get("model")
    if not isinstance(model, str) or not model.strip():
        refusals.append(
            _refusal(
                "model_not_supplied",
                "the model id must be supplied by the deployment",
                field="model",
            )
        )

    provider = config.get("provider")
    if not isinstance(provider, str) or not provider.strip():
        refusals.append(
            _refusal(
                "provider_not_supplied",
                "the provider must be supplied by the deployment",
                field="provider",
            )
        )

    levels, level_refusals = _resolve_levels(config)
    refusals.extend(level_refusals)
    ok = not refusals
    return {
        "status": "ok" if ok else "refused",
        "ok": ok,
        "levels": levels or {},
        "refusals": refusals,
    }


def check_path(path: str | Path) -> dict[str, Any]:
    """Check the profile at ``path``; an absent file is a clean skip."""

    config_path = Path(path)
    if not config_path.exists():
        return {
            "status": "skipped",
            "ok": True,
            "levels": {},
            "refusals": [],
            "path": str(config_path),
        }

    try:
        body = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return {
            "status": "refused",
            "ok": False,
            "levels": {},
            "refusals": [
                _refusal(
                    "config_unreadable",
                    f"configuration could not be read as JSON: {type(exc).__name__}",
                    field="config",
                )
            ],
            "path": str(config_path),
        }

    report = check(body)
    report["path"] = str(config_path)
    return report


def wire_request(
    config: dict[str, Any],
    messages: list[dict[str, Any]],
    role: str = "main_loop",
) -> dict[str, Any]:
    """Build the request payload for ``role`` from the deployment config."""

    report = check(config)
    if not report["ok"]:
        codes = ", ".join(entry["code"] for entry in report["refusals"])
        raise ValueError(f"reasoning profile is not ready: {codes}")

    level = report["levels"].get(role, DISABLED)
    wire: dict[str, Any] = {
        "model": config.get("model"),
        "provider": config.get("provider"),
        "messages": messages,
    }
    if level != DISABLED and level != INHERIT:
        wire["reasoning"] = {"effort": level}
    return wire


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Check a rizzstack reasoning profile (read-only)."
    )
    parser.add_argument(
        "--config",
        required=True,
        help="path to a rizzstack.reasoning-profile/1 JSON document",
    )
    args = parser.parse_args(argv)

    report = check_path(args.config)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report.get("ok") else 2


if __name__ == "__main__":
    raise SystemExit(main())
