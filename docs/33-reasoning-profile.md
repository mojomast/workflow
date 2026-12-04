# Reasoning profile

The coordinator's reasoning calibration is a **checked deployment fact**, not a
remembered setting. This chapter defines the `rizzstack.reasoning-profile/1`
document and the read-only checker in
[`tools/profile_readiness.py`](../tools/profile_readiness.py). Applying the
profile stays the owner's act; the check only reports what a deployment says
and refuses a contradiction.

## What the profile describes

The routine main loop runs at low effort; with thinking enabled a profile whose
main loop resolves to any other level is refused, because AC-001 names low as
the routine calibration rather than a default. Review and compression work one level
above it, auxiliary security keeps a margin, and a same-model background review
inherits its parent. The model id and provider are supplied by the deployment;
the checker never defaults or hardcodes either.

```json
{
  "schema": "rizzstack.reasoning-profile/1",
  "provider": "<deployment provider>",
  "model": "<deployment model id>",
  "effort": { "global": "low" },
  "roles": {
    "main_loop": "global",
    "approval": "+1",
    "compression": "+1",
    "auxiliary_security": "+1",
    "background_review": "inherit"
  },
  "thinking": { "enabled": true },
  "ultra_allowed": false
}
```

The example names no provider or model on purpose: those two values come from
the deployment's own configuration and are passed through verbatim.

## Levels and resolution

Effort levels are `none`, `low`, `medium`, `high` and `ultra`. A role spec is
one of:

- `"global"` — use `effort.global`;
- a concrete level such as `"low"` or `"medium"`;
- `"+N"` — move `N` levels above `effort.global`;
- `"inherit"` — the parent's level (only valid for `background_review`).

The shipped profile resolves to:

| Role | Resolved level | Rule |
|---|---|---|
| `main_loop` | `low` | the deployment's global effort |
| `approval` | `medium` | exactly one level above the main loop |
| `compression` | `medium` | exactly one level above the main loop |
| `auxiliary_security` | `medium` | keeps a margin above the main loop |
| `background_review` | `inherit` | inherits the parent; it cannot be raised |

`ultra` is never sent on this wire. It is refused rather than clamped. The
same applies to any role that would resolve to it.

## Refusals

The checker reports one entry per contradiction, each with a stable `code`, the
offending `field` where one exists, and a human-readable `detail`:

| Code | Meaning |
|---|---|
| `schema_not_supported` | `schema` is not `rizzstack.reasoning-profile/1` |
| `model_not_supplied` | the deployment did not supply a model id |
| `provider_not_supplied` | the deployment did not supply a provider |
| `global_effort_not_supplied` | `effort.global` is missing or not a known level |
| `role_not_resolved` | a role spec is not a level, `+N` offset, `global` or `inherit` |
| `role_not_one_level_above` | approval or compression is not exactly one level above the main loop |
| `auxiliary_not_above_main` | auxiliary security is at or below the main loop |
| `background_review_cannot_be_raised` | a key tries to raise the inheriting background review |
| `reasoning_drop_requires_thinking_disabled` | an effort level tries to drop reasoning while thinking is enabled |
| `ultra_not_permitted` | the profile or a role asks for `ultra` |
| `config_not_an_object` | the document is not a JSON object |
| `config_unreadable` | the configured path exists but is not readable JSON, or the path cannot be looked up |
| `config_duplicate_member` | the configuration names the same member twice, so its value would depend on key order |
| `thinking_not_supplied` | `thinking.enabled` is missing, so the profile does not say whether reasoning is on |
| `thinking_enabled_not_boolean` | `thinking.enabled` is not a JSON boolean (a string such as `"false"` does not disable reasoning) |
| `roles_not_an_object` | `roles` is supplied but is not an object (an explicit `null` included) |
| `main_loop_not_global` | the main loop resolves to a level other than `effort.global` |
| `main_loop_not_low` | with thinking enabled, the routine main loop does not resolve to `low` (AC-001) |
| `ultra_allowed_not_permitted` | `ultra_allowed` is `true` |
| `ultra_allowed_not_boolean` | `ultra_allowed` is present but is not the boolean `false` |

Reasoning is dropped only by disabling thinking. With
`"thinking": { "enabled": false }` every level resolves to `disabled` and a
request carries no `reasoning` block at all.

## Interfaces

```python
check(config) -> dict
check_path(path) -> dict
wire_request(config, messages, role="main_loop") -> dict
```

`check(config)` is pure and never writes. It returns
`{ok, status, levels, refusals}`: `levels` names every role's resolved level,
and `refusals` is empty exactly when `ok` is true.

One check reports every independent field error together (contract
`perf-p8-diagnostics`). An invalid `effort.global` doesn't hide a non-boolean
`thinking.enabled`, and neither hides a malformed role spec. An unresolved
`main_loop` doesn't hide a malformed approval, compression or auxiliary spec,
including `ultra`, an offset that leaves the range, or a dropped level while
thinking is on. A
relationship between two fields, such as "one level above" or "a margin above
the main loop", is still checked only once both sides resolve, so no spurious
second refusal appears.

`check_path(path)` reads one configured path and returns the same report. An
absent file is a clean **skip** — `status: "skipped"`, `ok: true`, no refusals
— never a silent pass. A present, consistent configuration reports
`status: "ok"`. The check never writes beside the configuration.

`wire_request(config, messages, role="main_loop")` builds the request body for
one role. The model and provider are copied verbatim from the configuration;
`reasoning.effort` is the role's resolved level. When thinking is disabled the
`reasoning` block is absent, and `ultra` is never emitted. An inconsistent
profile is refused rather than turned into a request.

## CLI

```bash
python3 tools/profile_readiness.py --config <path>
```

The CLI prints one JSON report and exits:

- `0` when the profile is `ok` or the configured path is absent (skipped);
- `2` on a contradiction.

## Inheritance limitation

The background review runs on the same model under the same provider and
inherits the parent's reasoning level. It cannot be raised with a configuration
key. This is stated by the check itself (a raised value is refused with
`background_review_cannot_be_raised`), not left implicit.

## Applying the profile

Deploying the profile — writing the deployment's configuration, choosing the
provider and model, and turning the check on — is an owner act. The tool is
read-only and cannot apply, install or mutate anything. Its job is to make the
calibration inspectable and to fail closed on a contradiction before a request
is built.

## Acceptance

The behavior is pinned by `tests/test_profile_readiness.py` and the frozen
contract `perf-p8-reasoning-profile`:

| Criterion | Statement |
|---|---|
| AC-001 | The routine main loop resolves to low effort and a request built for it carries reasoning effort low on the wire. |
| AC-002 | Approval and compression resolve to exactly one level above the main loop, and asking for two levels above is refused (`role_not_one_level_above`) instead of being capped silently. |
| AC-003 | Auxiliary security keeps a margin above the main loop, and a configuration that puts it at the main loop's level is a contradiction (`auxiliary_not_above_main`). |
| AC-004 | A same-model background review inherits the parent and any key that tries to raise it is refused (`background_review_cannot_be_raised`); the inheritance limitation is stated by the check, not implied. |
| AC-005 | Reasoning is dropped only by disabling thinking: an effort level of none is refused (`reasoning_drop_requires_thinking_disabled`), while thinking disabled resolves every level to disabled and produces a request with no reasoning block. |
| AC-006 | The model id and provider come from the deployment configuration and are passed through verbatim: a missing model is refused naming the field (`model_not_supplied`), never defaulted, and no model family literal appears in the checker. |
| AC-007 | Ultra is refused (`ultra_not_permitted`) rather than clamped, and no accepted configuration ever produces a request containing ultra. |
| AC-008 | The check reads one configured path and skips cleanly when it is absent (status skipped, exit 0), reports ok for a consistent configuration, never writes beside the configuration, and exits 2 on a contradiction. |
| AC-009 | The five shipped profile manifests still parse with components and their cannot_do list. (Passes at source_rev; a regression guard, not RED.) |
