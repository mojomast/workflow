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
import os
from pathlib import Path
from typing import Any

SCHEMA = "rizzstack.reasoning-profile/1"

LEVELS: tuple[str, ...] = ("none", "low", "medium", "high", "ultra")
DISABLED = "disabled"
INHERIT = "inherit"

ROLE_ORDER = ("main_loop", "approval", "compression", "auxiliary_security", "background_review")
ONE_LEVEL_ROLES = ("approval", "compression")

INHERITANCE_NOTE = (
    "background_review inherits the main loop's level and cannot be raised; "
    "a request built for it carries the parent's effort"
)


def _refusal(code: str, detail: str, *, field: str | None = None) -> dict[str, Any]:
    entry: dict[str, Any] = {"code": code, "detail": detail}
    if field is not None:
        entry["field"] = field
    return entry


def _parse_offset(spec: str) -> int | None:
    """Parse ``+N`` with ASCII digits only; anything else is not an offset."""

    if not spec.startswith("+"):
        return None
    digits = spec[1:]
    if not digits.isascii() or not digits.isdigit():
        return None
    try:
        return int(digits)
    except ValueError:
        return None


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


def _thinking_state(config: dict[str, Any]) -> tuple[bool | None, dict[str, Any] | None]:
    """Return the configured thinking state; only an explicit boolean is accepted."""

    thinking = config.get("thinking")
    if not isinstance(thinking, dict):
        return None, _refusal(
            "thinking_not_supplied",
            "thinking.enabled must be supplied as a boolean; only an explicit false disables reasoning",
            field="thinking",
        )
    enabled = thinking.get("enabled")
    if not isinstance(enabled, bool):
        return None, _refusal(
            "thinking_enabled_not_boolean",
            "thinking.enabled must be a boolean; a string such as 'false' does not disable reasoning",
            field="thinking.enabled",
        )
    return enabled, None


def _global_context(
    config: dict[str, Any],
) -> tuple[str | None, bool | None, list[dict[str, Any]]]:
    effort = config.get("effort")
    global_level = effort.get("global") if isinstance(effort, dict) else None
    thinking_enabled, thinking_refusal = _thinking_state(config)
    refusals: list[dict[str, Any]] = []
    if thinking_refusal is not None:
        refusals.append(thinking_refusal)
    if not isinstance(global_level, str) or global_level not in LEVELS:
        refusals.insert(0, _refusal(
            "global_effort_not_supplied",
            "effort.global must name the deployment's global effort level",
            field="effort.global",
        ))
        return None, thinking_enabled, refusals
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


def _roles_mapping(config: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Read ``roles`` as a mapping of known role names only.

    An omitted key is the documented default; an explicitly supplied value that
    is not an object is a contradiction, including an explicit ``null``.
    """

    if "roles" not in config:
        return {}, []
    supplied = config["roles"]
    if not isinstance(supplied, dict):
        return {}, [
            _refusal(
                "roles_not_an_object",
                "roles must be an object mapping role names to effort specs",
                field="roles",
            )
        ]
    refusals: list[dict[str, Any]] = []
    for name in supplied:
        if name not in ROLE_ORDER:
            refusals.append(
                _refusal(
                    "role_not_resolved",
                    f"roles names an unknown role {name!r}",
                    field=f"roles.{name}",
                )
            )
    return supplied, refusals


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


def _main_loop_level(
    roles: dict[str, Any], global_level: str, thinking_enabled: bool
) -> tuple[str | None, list[dict[str, Any]]]:
    level, refusal = _resolve_role(
        "main_loop",
        roles.get("main_loop", "global"),
        global_level,
        thinking_enabled=thinking_enabled,
    )
    if refusal is not None:
        return None, [refusal]
    assert level is not None
    refusals: list[dict[str, Any]] = []
    if level != global_level:
        refusals.append(
            _refusal(
                "main_loop_not_global",
                "the main loop must resolve to effort.global, not to another level",
                field="roles.main_loop",
            )
        )
    if level == "ultra":
        refusals.append(_ultra_refusal("roles.main_loop"))
    if thinking_enabled and level != "low":
        refusals.append(
            _refusal(
                "main_loop_not_low",
                "the routine main loop must run at low effort (AC-001), not at another level",
                field="roles.main_loop",
            )
        )
    return level, refusals


def _spec_form_refusal(role: str, spec: Any, field: str) -> dict[str, Any] | None:
    """Refuse a spec that is not a string, a level, ``global`` or a ``+N`` offset."""
    if not isinstance(spec, str):
        return _refusal("role_not_resolved",
                        f"role {role} must be a level, '+N' offset or 'global'", field=field)
    if spec != "global" and spec not in LEVELS and _parse_offset(spec) is None:
        return _refusal("role_not_resolved",
                        f"role {role} has unknown effort spec {spec!r}", field=field)
    return None


def _partial_role_refusal(
    role: str, spec: Any, global_level: str | None, thinking_enabled: bool | None
) -> dict[str, Any] | None:
    """One role's own refusal, evaluating each rule only when its own inputs are known.

    The spec's form and a literal ``ultra`` need nothing else. An offset's range
    needs the global level, and a dropped level needs the thinking flag. A
    relationship with another role is never checked here.
    """
    if role == "background_review":
        return _resolve_review(spec)[1]
    field = f"roles.{role}"
    form = _spec_form_refusal(role, spec, field)
    if form is not None:
        return form
    level: str | None = spec if spec in LEVELS else None
    if level is None and global_level is not None:
        level, reason = _resolve_spec(spec, global_level)
        if reason == "range":
            return _refusal("role_not_one_level_above",
                            f"role {role} offset {spec} leaves the effort range", field=field)
    if level == "ultra":
        return _ultra_refusal(field)
    if level == "none" and thinking_enabled:
        return _drop_refusal(field)
    return None


def _partial_role_refusals(
    roles: dict[str, Any],
    global_level: str | None,
    thinking_enabled: bool | None,
    only: tuple[str, ...] = ROLE_ORDER,
) -> list[dict[str, Any]]:
    """Each supplied role's own refusals when a relationship can't be evaluated."""
    refusals: list[dict[str, Any]] = []
    for role in only:
        if role not in roles:
            continue
        refusal = _partial_role_refusal(role, roles[role], global_level, thinking_enabled)
        if refusal is not None:
            refusals.append(refusal)
    return refusals


def _dropped_main_margin_refusals(roles: dict[str, Any], global_level: str) -> list[dict[str, Any]]:
    """Role comparisons for a main loop refused only as a dropped level.

    A main loop that resolves to ``none`` while thinking is on is refused, but
    its level is still known, so supplied roles that resolve cleanly are still
    compared with it. An unresolvable main loop compares nothing.
    """
    spec = roles.get("main_loop", "global")
    if not isinstance(spec, str):
        return []
    main, reason = _resolve_spec(spec, global_level)
    if reason is not None or main != "none":
        return []
    levels: dict[str, str | None] = {}
    for role in (*ONE_LEVEL_ROLES, "auxiliary_security"):
        role_spec = roles.get(role)
        if isinstance(role_spec, str):
            level, role_reason = _resolve_spec(role_spec, global_level)
            levels[role] = level if role_reason is None else None
    return _margin_refusals(levels, LEVELS.index(main))


def _resolved_levels(
    roles: dict[str, Any], global_level: str, thinking_enabled: bool
) -> tuple[dict[str, str] | None, list[dict[str, Any]]]:
    """Resolve every role and check the documented relationships."""

    refusals: list[dict[str, Any]] = []
    main_level, main_refusals = _main_loop_level(roles, global_level, thinking_enabled)
    refusals.extend(main_refusals)
    review_level, review_refusals = _review_role(
        roles, global_level, thinking_enabled
    )
    refusals.extend(review_refusals)
    if main_level is None:
        refusals.extend(_partial_role_refusals(
            roles, global_level, thinking_enabled, only=(*ONE_LEVEL_ROLES, "auxiliary_security")
        ))
        refusals.extend(_dropped_main_margin_refusals(roles, global_level))
        return None, refusals

    levels: dict[str, str] = {"main_loop": main_level}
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

    if review_level is not None:
        levels["background_review"] = review_level

    return levels, refusals


def _literal_relationship_refusals(
    roles: dict[str, Any], thinking_enabled: bool | None
) -> list[dict[str, Any]]:
    """Relationship checks whose inputs are literal levels, needing no global level.

    Used when effort.global is unavailable: a literal main_loop level still
    decides main_loop_not_low (when thinking is known) and, against literal
    approval, compression and auxiliary levels, the one-level and margin rules.
    Specs that need the global level ("global", "+N") are deferred.
    """
    main = roles.get("main_loop", "global")
    if not isinstance(main, str) or main not in LEVELS:
        return []
    refusals: list[dict[str, Any]] = []
    # A dropped main loop (none with thinking on) is already refused as a drop;
    # it still has a known level, so the role comparisons below still run.
    if thinking_enabled and main not in ("low", "none"):
        refusals.append(_refusal(
            "main_loop_not_low",
            "the routine main loop must run at low effort (AC-001), not at another level",
            field="roles.main_loop",
        ))
    literal = {role: _literal_level(roles.get(role)) for role in (*ONE_LEVEL_ROLES, "auxiliary_security")}
    refusals.extend(_margin_refusals(literal, LEVELS.index(main)))
    return refusals


def _margin_refusals(levels: dict[str, str | None], main_index: int) -> list[dict[str, Any]]:
    """One-level and margin rules for known role levels against a known main-loop level."""
    refusals: list[dict[str, Any]] = []
    for role in ONE_LEVEL_ROLES:
        level = levels.get(role)
        if level is not None and LEVELS.index(level) != main_index + 1:
            refusals.append(_refusal(
                "role_not_one_level_above",
                f"role {role} must be exactly one level above the main loop",
                field=f"roles.{role}",
            ))
    auxiliary = levels.get("auxiliary_security")
    if auxiliary is not None and LEVELS.index(auxiliary) <= main_index:
        refusals.append(_refusal(
            "auxiliary_not_above_main",
            "auxiliary_security must keep a margin above the main loop",
            field="roles.auxiliary_security",
        ))
    return refusals


def _literal_level(spec: Any) -> str | None:
    return spec if isinstance(spec, str) and spec in LEVELS else None


def _resolve_levels(config: dict[str, Any]) -> tuple[dict[str, str] | None, list[dict[str, Any]]]:
    global_level, thinking_enabled, context_refusals = _global_context(config)
    roles, role_refusals = _roles_mapping(config)
    refusals = role_refusals + context_refusals
    if global_level is None:
        refusals.extend(_partial_role_refusals(roles, None, thinking_enabled))
        refusals.extend(_literal_relationship_refusals(roles, thinking_enabled))
        return None, refusals

    # The documented relationships are checked the same way whether or not
    # thinking is enabled; a disabled profile still may not be contradictory
    # (AC-002 refuses "+2" rather than letting the disabled return hide it).
    # An invalid thinking flag hides only the rules that need it (a dropped
    # level, a low main loop); every relationship between resolved levels is
    # still checked against the known global level.
    levels, level_refusals = _resolved_levels(roles, global_level, thinking_enabled)
    refusals.extend(level_refusals)
    if thinking_enabled is None:
        return None, refusals
    if not thinking_enabled:
        return {role: DISABLED for role in ROLE_ORDER}, refusals
    return levels, refusals


def _dedupe(refusals: list[dict[str, Any]]) -> list[dict[str, Any]]:
    seen: set[tuple[Any, ...]] = set()
    unique: list[dict[str, Any]] = []
    for entry in refusals:
        key = (entry.get("code"), entry.get("field"), entry.get("detail"))
        if key in seen:
            continue
        seen.add(key)
        unique.append(entry)
    return unique


def _ultra_policy_refusals(config: dict[str, Any]) -> list[dict[str, Any]]:
    """The documented ``ultra_allowed`` field may only ever be false."""

    if "ultra_allowed" not in config:
        return []
    allowed = config.get("ultra_allowed")
    if isinstance(allowed, bool) and allowed is False:
        return []
    if isinstance(allowed, bool):
        return [
            _refusal(
                "ultra_allowed_not_permitted",
                "ultra_allowed must be false: ultra is never permitted on this wire",
                field="ultra_allowed",
            )
        ]
    return [
        _refusal(
            "ultra_allowed_not_boolean",
            "ultra_allowed must be the boolean false, not a truthy substitute",
            field="ultra_allowed",
        )
    ]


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

    refusals.extend(_ultra_policy_refusals(config))

    levels, level_refusals = _resolve_levels(config)
    refusals.extend(level_refusals)
    refusals = _dedupe(refusals)
    ok = not refusals
    report: dict[str, Any] = {
        "status": "ok" if ok else "refused",
        "ok": ok,
        "levels": levels or {},
        "refusals": refusals,
    }
    notes = [INHERITANCE_NOTE] if (levels or {}).get("background_review") == INHERIT else []
    if notes:
        report["notes"] = notes
    return report


class _DuplicateMember(ValueError):
    """A JSON object names the same member twice."""


def _reject_constant(name: str) -> Any:
    """Refuse ``NaN``/``Infinity``, which JSON does not allow."""

    raise ValueError(f"non-JSON constant {name}")


def _no_duplicate_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for name, value in pairs:
        if name in seen:
            raise _DuplicateMember(f"duplicate member {name!r}")
        seen[name] = value
    return seen


def _refused_report(path: Path, code: str, detail: str) -> dict[str, Any]:
    return {
        "status": "refused",
        "ok": False,
        "levels": {},
        "refusals": [_refusal(code, detail, field="config")],
        "path": str(path),
    }


def _skipped_report(path: Path) -> dict[str, Any]:
    return {
        "status": "skipped",
        "ok": True,
        "levels": {},
        "refusals": [],
        "path": str(path),
    }


def _broken_symlink(path: Path) -> Path | None:
    """Return the first component of ``path`` that is a symlink pointing nowhere."""

    for candidate in (path, *path.parents):
        try:
            if candidate.is_symlink() and not candidate.exists():
                return candidate
        except OSError:
            return candidate
    return None


def _load_profile(path: Path) -> tuple[Any, dict[str, Any] | None]:
    """Read and parse the profile; a rejection comes back as a report."""

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, RecursionError) as exc:
        return None, _refused_report(
            path, "config_unreadable", f"configuration could not be read: {type(exc).__name__}"
        )
    try:
        body = json.loads(
            text,
            object_pairs_hook=_no_duplicate_members,
            parse_constant=_reject_constant,
        )
    except _DuplicateMember as exc:
        return None, _refused_report(path, "config_duplicate_member", str(exc))
    except (ValueError, RecursionError) as exc:
        return None, _refused_report(
            path,
            "config_unreadable",
            f"configuration could not be read as JSON: {type(exc).__name__}",
        )
    return body, None


def check_path(path: str | Path) -> dict[str, Any]:
    """Check the profile at ``path``; an absent file is a clean skip."""

    config_path = Path(path)
    try:
        os.stat(config_path)
    except ValueError:
        return _refused_report(
            config_path, "config_unreadable", "configuration path is not a usable path"
        )
    except FileNotFoundError:
        if _broken_symlink(config_path) is not None:
            return _refused_report(
                config_path,
                "config_unreadable",
                "configuration path passes through a symlink that resolves to nothing",
            )
        return _skipped_report(config_path)
    except OSError as exc:
        return _refused_report(
            config_path,
            "config_unreadable",
            f"configuration path could not be looked up: {type(exc).__name__}",
        )

    body, refusal_report = _load_profile(config_path)
    if refusal_report is not None:
        return refusal_report
    report = check(body)
    report["path"] = str(config_path)
    return report


def wire_request(
    config: dict[str, Any],
    messages: list[dict[str, Any]],
    role: str = "main_loop",
) -> dict[str, Any]:
    """Build the request payload for ``role`` from the deployment config."""

    if role not in ROLE_ORDER:
        raise ValueError(
            f"unknown request role {role!r}; expected one of {', '.join(ROLE_ORDER)}"
        )

    report = check(config)
    if not report["ok"]:
        codes = ", ".join(entry["code"] for entry in report["refusals"])
        raise ValueError(f"reasoning profile is not ready: {codes}")

    levels = report["levels"]
    level = levels.get(role, DISABLED)
    if level == INHERIT:
        level = levels.get("main_loop", DISABLED)
    wire: dict[str, Any] = {
        "model": config.get("model"),
        "provider": config.get("provider"),
        "messages": messages,
    }
    if level != DISABLED:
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
