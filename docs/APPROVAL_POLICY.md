# Builder approval policy

This document defines when an approval is legitimate and how the guard/agent must
behave. The goal is to stop using operator approval as a debugging or polling loop.

## 1. Only builder capability changes need approval

Approval is for:

- new builder code / geometry / port behaviour;
- new builder parameters or enum values;
- additional custom code outside the fixed interfaces.

Approval is **not** for:

- choosing a parameter value already allowed by the schema;
- changing frequency, image size, plot selection, cut or report name;
- exporting an existing saved report (`export_report_image(..., report_name=...)`);
- sampling complex E/H from an existing HFSS solution, including a different archived
  project, frequency, component or set of points (`export_saved_fields`);
- re-running an approved builder;
- recovering an orphan AEDT session (use `disconnect_from_aedt(close_desktop=true)`).

The following fixed tools are zero-approval:

- [`export_saved_results`](../README.md#batch-export-without-builder-approval)
  (batch exports of archived HFSS design data, CAD, model images, results,
  field plots, far-field cuts, reports and complex solution tables);
- `export_results` (Touchstone, solver profile, convergence and mesh statistics);
- `export_config` (design settings);
- `export_report_image` (3D / E / H; `report_name` for saved reports; custom
  `report_specs` / `overlay_specs`);
- `set_infinite_sphere` (far-field sampling ranges only; no FEM re-solve);
- `export_farfield_report` (multi-frequency CSV cuts and full-sphere data);
- `export_saved_fields` (complex Cartesian E/H samples on an isolated project copy);
- `screenshot` (model view or named HFSS plot);
- `run_approved_builder` with parameters already in the schema.

For near fields, prepare the sampling coordinates as data and use
[`export_saved_fields`](../README.md#saved-complex-hfss-fields) directly.
Compute phase, power flow and other derived quantities from the exported values
offline. The tool takes no Python code. A custom Builder that changes the design,
starts a solve or performs additional scripting still follows the Builder policy.

### When a proposed Builder only exports data

The MCP checks new `run` candidates for recognizable export calls before opening
an approval request. A `use_export_tool` response means no request was submitted
and no script was approved or executed. Follow `next_tool` and supply only its
typed data. Do not execute the proposed file. The suggestion never grants access
to Python, even if the classifier is wrong. The user's automatic approval toggle
and debug mode have no bearing on this flow.

Mixed actions keep normal review. If a custom capability falls outside the
fixed tools, `submit_custom_builder=True` sends the original candidate through
normal preflight and approval. Saving a project, keeping a newly created plot,
changing a sweep or sphere and solving again are distinct actions. A missing
field or frequency is a failed export and does not authorize these actions.

## 2. Server-side preflight is mandatory

`request_builder_approval` now runs `aedt_guard.approval_policy.preflight_candidate`
before writing a request. It rejects the request with `status=preflight_failed` when:

- the candidate is missing or does not compile;
- the candidate has no `run` entrypoint;
- a `run(...)` argument is neither in the existing allowlist nor declared in
  `new_params` / `new_enum_values` in the same request;
- a declared parameter has an invalid schema shape.

This prevents the old failure mode “hash approved, but parameter table missing”.
The response contains a `preflight` report with `checks`, `errors`, `warnings`
and a static `risk_level` (`low` / `medium` / `high`).

Request template:

```python
request_builder_approval(
    builder_id="p0_model",
    candidate_path=r"C:\...\scripts\candidates\p0_model_20261123.py",
    reason="implement curve_k profile exponent",
    change_summary=["implement curve_k", "no new parameters"],
    new_params=[],                 # only if run() gained parameters
    new_enum_values={},
    tested=["py_compile", "dry-run", "end-to-end temporary run"],
)
```

Do not submit a request until the candidate has been run end-to-end in a
temporary directory. `tested` empty is reported as a warning; repeated incomplete
requests are discouraged.

## 2b. First registration of a new builder

`request_type="builder_change"` requires the builder to already exist. For a new
builder id use:

```python
request_builder_approval(
    builder_id="coax_tem_twoport_coupon",
    candidate_path=r"C:\...\coax_coupon.py",
    request_type="new_builder",
    reason="independent coax coupon validation",
    new_params=[...],                       # complete run() parameter schema
    output_roots=[r"C:\...\outputs"],
    targets=[{"project_path": r"C:\...\CoaxCoupon.aedt", "design": "Coupon"}],  # optional
    tested=["py_compile OK"],
)
```

Submitting a request records the candidate for review. The desktop approver
registers the builder after manual approval or when an operator-enabled
[low-risk scan](BUILDERS.md#low-risk-automatic-approval) accepts the registration.
The request stays pending if any of the automatic checks require manual review.
Use `targets` to pin the project and design, and `project_sha256` to pin the
template contents when needed.

## 3. Wait once; do not poll in a loop

Use the single-call wait tool instead of querying the pending file every step:

```python
wait_for_builder_approval(request_id, timeout_s=1800)
```

Returns `approved` / `denied` / `superseded` / `pending` (with `timed_out=true`).
On timeout, park the task and continue independent work; do not immediately call
it again. When approved, retry `run_approved_builder` (or check the allowlist
hash directly).

## 4. One active request per builder

`request_builder_approval` auto-supersedes older pending requests for the same
builder. The old request gets a `superseded` tombstone and the response lists
`superseded_requests`. If the allowlist already matches the candidate and no
schema additions are requested, the tool returns `status=approved` with
`already_approved=true` instead of asking the operator again.

## 5. Optional approval budget

An operator can cap approval churn per builder in `builders.local.json`:

```json
"p0_model": {
  "approval_budget_per_day": 4
}
```

When the cap is reached, `request_builder_approval` returns an error telling the
agent to **consolidate the candidate and all required parameters/test evidence
into one request**. `0` or absent means unlimited.

## 6. Pending state machine for agents

```text
running
  -> need builder capability change
  -> request_builder_approval (preflight must pass)
  -> wait_for_builder_approval once
       approved  -> retry run_approved_builder
       denied    -> stop this line, report
       superseded/new request id -> follow the new request
       timeout   -> parked; continue non-AEDT work; do not hot-loop
```

Do not use goal auto-rounds as an approval poller. A pending approval is a
checkpoint, not a reason to consume rounds or ask the operator to close windows.

## 7. Far-field sphere sampling is a fixed tool, not a builder approval

Changing the HFSS infinite-sphere sampling range/step is **not** a builder
capability change. Use the fixed tool:

```python
set_infinite_sphere(
    project_path=...,
    design_name=...,
    theta_start=-180,
    theta_stop=180,
    theta_step=5,
    phi_start=0,
    phi_stop=360,
    phi_step=5,
    pid=...,
)
```

It edits only the named Radiation field setup (geometry, ports, materials,
excitations and solve setup are untouched), needs no builder/allowlist approval,
and reports `requires_resolve=false`. Far-field sampling is post-processing over
the already solved fields; no FEM re-solve is required. Recreate/export the
report to read the new angles. A report cannot invent angles for a design with no
solved field data at all.

Use builder approval only when the builder script itself changes (geometry, port
behaviour, or new code). Do not add a new builder parameter just to widen or
shift the far-field sampling sphere.

## 8. Approval churn: stop using production builder as a dev branch

`request_builder_approval` now returns an `approval_churn` object:

```json
{
  "requests_24h": 4,
  "warn_after": 3,
  "limit": null,
  "level": "warning",
  "message": "p0_model has 4 approval request(s) in the last 24h ..."
}
```

Optional builder settings (operator-owned, in `builders.local.json`):

```json
"p0_model": {
  "approval_churn_warn_after": 3,
  "approval_churn_limit": 5
}
```

- `approval_churn_warn_after` is a soft warning (default 3);
- `approval_churn_limit` is a hard cap per 24h; the next request is refused;
- this is separate from `approval_budget_per_day` and is intended to stop
  incremental fix → approve → fix → approve loops.

Recommended rule for a feature under active development:

1. first failed solve: one corrective request;
2. second failure: stop changing the production builder;
3. move the experiment to a `*_dev` builder or a parameterized branch;
4. freeze a candidate and request **one** production promotion.

The dev builder must still be operator-approved and tagged `experimental`; it
must not be used for delivery evidence until promoted.

## 9. Operator-visible rule

The GUI shows pending requests, source, preflight risk and campaign gate. The
operator should not have to:
- manually add a schema entry after approving a hash;
- approve the same builder capability repeatedly because the agent forgot a
  parameter;
- close AEDT windows to break a launch deadlock.
