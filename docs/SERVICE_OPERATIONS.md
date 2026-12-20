# Service operations

[简体中文](SERVICE_OPERATIONS.zh-CN.md)

Service operations add health facts, writer parking, retained execution references, backup sets, repository audits and compatible runtime upgrades. They use the existing Service, Run, TestRunner and storage controllers. Operations return persistent IDs, and CLI, Text UI and Python use the same authenticated control API.

## Host policy

Add operations settings to the external ServiceSpec:

```json
{
  "operations": {
    "mode": "isolated",
    "git_executable": "/ABSOLUTE/PATH/TO/GIT",
    "backup_directory": "/path/to/private/backups",
    "operation_seconds": 120,
    "stale_seconds": 30,
    "min_free_bytes": 16000000,
    "retention_days": 15,
    "keep_recent": 10,
    "candidate_retention_days": 30,
    "audit_globs": ["src/**", "tests/**"],
    "diagnose_incidents": false
  },
  "schedules": [{
    "name": "repository-review",
    "every_seconds": 43200,
    "action": "review_repository"
  }]
}
```

Backup and candidate paths remain outside the project and private control directory. Create the backup directory with owner-only access. The Git executable is fixed by the host. `audit_model` optionally selects a model catalog alias. Repository audit schedules require the maintenance profile.

`mode="isolated"` requires actual ContainerBackend evidence for candidate runtime tests. Explicit `local` mode supports trusted, credential-free test fixtures with native execution. Fees remain provider-managed; deadlines and bounded attempts control execution.

## Repository overview

Use `overview` to see what is waiting and where to find the evidence. CLI, Text UI (omit the service ID), Python and remote clients share this read-only query. It makes no model calls, polls no platform and grants no authority.

```sh
homebrew-harness service overview SERVICE_ID
homebrew-harness service overview SERVICE_ID --section deliveries --json
homebrew-harness service overview SERVICE_ID --section blockers --limit 10
```

Each page has service state, pause scope, health, counts across all sections, and a shared `version`. The default `all` view lists blockers first. Use a section to focus on one question.

| Section | What to check |
| --- | --- |
| `blockers` | Health issues, affected actions and workspaces, paused or failed work, blocked Runs and operations. Follow incident and recovery job IDs only when the evidence still matches. |
| `decisions` | Service and active Run requests. Only `pending` requests await a decision. Recheck `expired` and `unavailable` records in the inbox before acting. |
| `work` | Open and recoverable work with requirements revision, Run, progress and current candidate references. |
| `deliveries` | Current candidates and linked PRs. A PR waiting on external CI can be healthy. |
| `discussions` | Active threads, their input revisions and associated work. |
| `changes` | Up to 100 recent activity records, source events and accepted submission, pause, resume, retry or cancellation receipts in reverse insertion order. `history_has_more` flags older records. This window provides context and can contain several records for one change. |

`waiting_on` records the observed dependency, such as `maintainer`, `participant`, `reviewer`, `runtime` or `external_ci`. An uncertain dependency is `unknown`. Check service pause scope separately. Inspect details through `service.work.get(id)`, `service.delivery(id)`, `service.discussion(id)`, `service.record("incidents", id)` or `service.operation(id)`. Previews are short and may still contain private content.

Read each object's `waiting_on` independently. A paused Work waits for its maintainer while a delegated approval can still wait for the runtime. If a current recovery job is queued or running, the Work waits for the runtime. When evidence is missing, the Work reports `unknown` and flags the affected reference with `delivery_unavailable`, `progress_unavailable` or `recovery_unavailable`. Other records remain readable. Shared database failures still fail the query.

Health, incident observation and the overview ignore failures from candidates tied to earlier requirements or handoffs. A policy change, cancellation request or revoked authority appears on the Work as `delivery_inactive_reason`. These checks do not discard the previous candidate or modify any approval.

```python
page = service.overview(section="blockers")
version = page["version"]
items = list(page["items"])
while page["next_cursor"] is not None:
    page = service.overview(section="blockers", cursor=page["next_cursor"],
                            expected_version=version)
    items.extend(page["items"])
```

Keep the section fixed and pass the first version with every nonzero cursor. The CLI prints continuation flags. Pages default to 20 items, allow up to 100 and may be shorter to fit the control frame. `details_omitted` flags an abbreviated item. Discard partial results and restart at zero on a version mismatch, including after a service restart. A page reads one Service database snapshot and samples child Run stores independently. The version covers the projected facts across sections and the service generation. Observation time alone does not invalidate it.

## Supervisor wake and memory

The Supervisor is off by default. To enable it when creating a `repository_maintenance` service, merge this setting into the external ServiceSpec. Restarting by ID reuses the saved configuration. To use another configured model, also set `operations.supervisor_model` to its catalog alias. Otherwise the Supervisor uses the maintenance model.

```json
{"operations": {"supervisor": true}}
```

The local health loop checks for changes every `operations.health_seconds` while running. It compares active work, deliveries, decisions, discussions and blockers with the last observation. It also reads new maintainer messages, work controls and non-echo source events beyond the overview's 100-entry history, revisiting unresolved receipts even below the cursor. Heartbeats, retry timestamps and the overview page version do not trigger shifts. An empty repository starts quietly. Once the backlog is clear, 24 hours with unchanged evidence and no due check require zero Supervisor model calls.

Each batch examines up to 100 input records, or fewer if `service_page_rows` is smaller. The serialized event list uses at most 64 KiB or one quarter of `storage_record_bytes`, whichever is smaller. This leaves room for the overview, checkpoints and result. The complete job must still fit the host record limit. The service tracks unresolved receipts separately and revisits them after confirmation. Pending or invalid inputs alone require no model call.

Messages appended during reasoning wait for the next shift. If a poll detects a replacement or withdrawal of an input already in this batch, or a change in repository facts, the old result expires. For example, a new maintainer message can wait, while a PR moving from review to merged calls for a fresh assessment.

Each shift gets the previous watch list and a frozen snapshot. The preview prioritizes watched objects. With `service_read(kind="overview", identity=...)` the model can page through `facts`, `changed`, `removed` and `events`. A removed reference means the object left the view. It does not prove success. Previews and notes may contain private text. Treat them as untrusted data.

The model replaces the list through `service_propose` with up to 12 notes. Each note names a `target`, `reason`, `evidence` and `check_when` (up to 240 characters each). Target and evidence IDs must appear in current facts or new events. The model may set `next_check_at` to a future Unix time in seconds or leave it null. The first active check at or after that time can queue one shift. B1 grants no authority to approve, dispatch, change work or publish.

```sh
homebrew-harness service supervisor SERVICE_ID
homebrew-harness service job SERVICE_ID JOB_ID
```

The first command and `service.supervisor_status()` show the last accepted memory, deadline, event position, and latest job ID, state and trigger. A `cursor` below `epoch` means the latest observation is still unconsumed. Memory and cursor commit together. After restart, a shift waiting for its first fresh sample does not compete with other jobs for a scheduling slot. Interrupted attempts may repeat under the maintenance retry policy.

- With `job_state="unavailable"`, the referenced job is unavailable. The last accepted memory remains readable. A poll rebuilds only unfinished shifts.
- With `job_state="failed"`, the previous memory stays intact. Inspect the failure and use `service.retry_job(job_id)` to retry the current job. Appending a message alone cannot bypass the retry policy.
- `last_invalid_event` gives the section, ID and position of the latest skipped malformed input for investigation. Other inputs continue to be processed.

## Supervisor coordination

Coordination is a separate opt-in for a new repository maintenance service. Enabling only `supervisor` keeps B1 observation and memory. Merge the following fields into the external ServiceSpec to enable B2.

```json
{
  "operations": {
    "supervisor": true,
    "supervisor_coordination": true,
    "supervisor_max_delay_seconds": 3600
  }
}
```

The model can include an optional `actions` list in its final `service_propose` alongside `memory` and `next_check_at`. Reading evidence and preparing a proposal have no effects. At settlement the runtime checks the service, target versions and applicable authority against fresh observations. The local requests, receipts, memory and cursor commit together. Unrelated authorized work proceeds without waiting for a Supervisor response.

| Action | Scope and effect |
| --- | --- |
| `diagnose` | Request an internal diagnosis of an open incident. Reuse the existing operations queue. Skip an incident already being diagnosed or assessed. |
| `plan_recovery` | Request a plan for paused work after execution cleanup. The planner receives a labeled Supervisor suggestion. Existing plans and user pauses are preserved. The request cannot authorize execution. |
| `prefer` | Give a ready Work precedence over others of equal priority. Preserve its stored priority and the concurrency limit. |
| `defer` | Delay a new start for eligible work. Leave running tasks, user pauses and approvals alone. Other work can use the slot. |
| `release` | Withdraw the Supervisor's own active preference or deferral by its exact directive ID. |
| `brief` | Group 2–12 distinct pending maintainer decisions in a local summary. Keep each original inbox reference with its target, ID and revision. If any reference has changed, skip the whole brief. |

A shift can propose up to 12 actions, with at most one per Work or incident and one brief. Each preference or deferral records its reason, source job and expiry in Unix seconds. The host sets the maximum duration from observation time (default one hour). A changed launch or authority invalidates the directive. Expiry works locally without a model call.

The blockers view includes pending manual diagnoses for the current incident evidence. When an incident spans several rows, settlement checks all of them. Paused work can qualify for planning after a previous run has finished cleanup, including after failure. If its workspace is retired or required evidence becomes unavailable, the runtime skips that proposal and can still settle other actions.

Dispatching a diagnosis or plan, claiming the plan, or advancing a Work revision alone does not wake the Supervisor. Results, failures and independent changes during reasoning still trigger observation. The next shift receives a compact copy of the receipts in `prior_receipts`. Retries and replacement shifts retain it until a shift settles successfully. The latest receipts remain available to operators.

Use `homebrew-harness service overview SERVICE_ID --section work` to inspect active directives. Deferred work shows `waiting_on=supervisor`. Use `homebrew-harness service supervisor SERVICE_ID` or `service.supervisor_status()` for the latest action receipts and `last_brief`. An `applied` receipt for diagnosis or planning confirms dispatch. Follow its operation or job ID for the outcome. A `stale` receipt means the action did not apply. The brief is a historical summary. Recheck the inbox before deciding. No action sends a message, publishes a change, grants permission or answers a question.

## Supervisor dry run

To see what the Supervisor would propose before enabling it, use a running `repository_maintenance` service. When creating the service, you can set `operations.supervisor_model` to a registered catalog alias to evaluate a candidate model with both `supervisor` and `supervisor_coordination` off. Omit it to use the maintenance model. Starting a preview requires control access and consumes model tokens and a slot in the ordinary reasoning queue. Each new request explicitly asks for a preview, even during a quiet period.

```sh
homebrew-harness service supervisor SERVICE_ID --dry-run --request-id trial-1
homebrew-harness service supervisor SERVICE_ID --preview JOB_ID
```

The first command waits up to 30 seconds by default. Use `--wait 0` to return immediately. A pending response includes the `job_id` to pass to the second command. Both `--request-id` and `--preview` require nonblank values when supplied. Request IDs can contain up to 256 characters. Reading a preview or replaying the same request ID reuses the frozen input without another model call. To sample again, supply a new request ID or omit `--request-id` to generate one. One attempt can include multiple model turns and checkpointed yields. A failed preview waits for an explicit retry.

```python
receipt = service.supervisor_dry_run(request_id="trial-1")
report = service.supervisor_preview(receipt["job_id"])
```

The report and model input include `event_window` to explain how the preview selected events.

- `recent` applies when the live Supervisor is off and has no saved progress. The preview keeps the newest events that fit and presents them in chronological order. Echoes, pending echoes and unaccepted control commands take no space in this window.
- `pending` applies when the live Supervisor is on or has saved progress. The preview reads one batch in live processing order from the last committed position. A shift already in progress has its own snapshot and may see different events.

`event_count` counts all events in the snapshot. The report's `events` excerpt contains at most the last five. `events_truncated` indicates that the row or byte limit excluded input from the snapshot. Each batch covers up to 100 rows or the configured service page size, whichever is smaller. The event budget is the smaller of 64 KiB and one quarter of the storage record byte limit.

On completion, inspect `result.actions`, their reasons or brief, and the frozen `evidence` and `events` excerpts. A `would_apply` action passed the coordination checks at preview settlement. A `stale` action failed revalidation, for example after a grant changed. Neither status grants future authority. The full job, including the frozen input and candidate, is available through paginated `service.record("jobs", job_id, offset=..., limit=...)` or `service record SERVICE_ID jobs JOB_ID`. Large responses may omit excerpts or the result to fit the control frame.

Preview jobs, checkpoints and usage are recorded separately from live shifts. They never apply actions, send notifications, consume events or receipts, change live memory, or schedule the proposed `next_check_at`. The rest of the service, including any enabled live Supervisor, continues independently.

Run `python -m unittest tests.services.test_supervisor_dry_run` for the local replay suite. Git checks the merge outcomes. Scripted model responses exercise the service boundary without contacting a hosted model or repository.

## Health and operation records

```sh
homebrew-harness service ops SERVICE_ID health
homebrew-harness service ops SERVICE_ID list
homebrew-harness service ops SERVICE_ID show OPERATION_ID
homebrew-harness service ops SERVICE_ID read OPERATION_ID --offset 0 --limit 4000
```

Health separates service liveness, execution readiness, pending operator decisions and progress facts. It includes worker errors, source collection positions, work/request/action counts, heartbeat age, disk space and unresolved delivery or workspace synchronization. Ordinary approval waiting is visible as a waiting state. Health queries make no model calls.

Communication progress shows up to ten examples per group. Internal observation checks all issues. The public `health` query returns the total `issue_count` and a page of `issues` (default 20, maximum 100). A page may contain fewer entries to fit the control response. `issues_truncated` indicates that this page omits some issues. If `summary_truncated` is true, secondary examples and source details were omitted to fit the response.

Follow `next_cursor` until it is null. Pass the first page’s `issues_version` as `expected_version` to detect changes to the issue list. Restart at zero on a mismatch. Heartbeat age and other summary fields refresh independently.

```python
page = service.health()
version = page["issues_version"]
issues = list(page["issues"])
while page["next_cursor"] is not None:
    page = service.health(cursor=page["next_cursor"], expected_version=version)
    issues.extend(page["issues"])
```

The CLI accepts `health --cursor N --limit 20 --expected-version VERSION`. Use the cursor and version returned by the previous query.

### Incident diagnosis

Each occurrence keeps its ID until observed recovery. A recurrence gets a new ID. A retry count or timestamp can advance the record revision without invalidating a diagnosis. When evidence such as the error message or candidate changes, the last assessment moves to `previous_assessment` with its evidence and job reference. A late result for superseded evidence is marked `stale`.

Automatic diagnosis is off by default. With repository maintenance and `diagnose_incidents` enabled, observation queues one diagnosis per evidence version in the incident transaction. This includes still-open, undiagnosed incidents without a dispatch receipt. The service can resume the operation after restart. While a maintenance job retries, the operation stays `running` with `waiting_job_id`. The final job outcome updates the same operation. Check `result.state` for a stale outcome before using an assessment. Diagnosis uses the existing model connection and `service-incident-triage` skill. Model text grants no recovery authority.

Operations progress through queued, running, completed or blocked. Stable request IDs retain acceptance receipts. A completed preparation operation may reference an independent audit/model job; inspect that referenced job for its final result. Lists return summaries, and long plans use paginated record reads.

Failures include a short reason and, where relevant, `error_info` identifying the component, phase and observed cause. Delivery actions distinguish preparation, execution and inspection failures; preparation retries expose `next_attempt`. Use the existing action, job or operation record for details.

`waiting_for_operator` counts currently actionable service decisions. `decisions.unavailable` and its bounded examples explain pending records whose basis changed or whose authority expired. Source health entries provide a short reason and a reference to the saved source record. These queries leave decisions unchanged.

Service snapshots retain component failures under `runtime_failures`, including occurrence counts and recovery times. A successful phase resolves its own temporary failure. Shutdown progress retains the resource owner, cleanup reason and repeated-failure count until actual closure is confirmed.

## Park and resume

```sh
homebrew-harness service ops SERVICE_ID park --request-id maintenance-1
homebrew-harness service ops SERVICE_ID resume --request-id resume-1
```

Parking stops new business work, closes source/delivery workers, pauses and drains owned native Runs, and retains the HTTP control server. `draining` means resources are still ending; `parked` confirms the local writer boundary. Queries and approved maintenance operations remain available. Business-changing commands wait for explicit resumption.

Parking and restart preserve native work identity and pending decisions. Resumption verifies the installed runtime/model/skill binding and reconstructs business workers. Arbitrary extension threads still need cooperative cancellation; ownership remains retained until they finish. `stop` closes the control server and the service itself.

## Retention and backups

```sh
homebrew-harness service ops SERVICE_ID retention-preview --request-id retention-1
homebrew-harness service ops SERVICE_ID retention-apply PLAN_OPERATION_ID --request-id prune-1
homebrew-harness service ops SERVICE_ID backup --request-id backup-1
homebrew-harness service ops SERVICE_ID verify-backup BACKUP_ID --request-id verify-1
homebrew-harness service ops SERVICE_ID restore-backup BACKUP_ID --request-id restore-1
```

Retention extends existing GC roots into Service-owned execution workspaces. Unfinished work, applicable decisions, unread reports, uncertain external actions and pending workspace synchronization protect required sessions and evidence. Closing a service retains these references. Existing checkpoint retirement keeps its policy of completed cleanup older than 15 days and exclusion of the most recent ten sessions. Old unreferenced candidate payloads and expired terminal isolated workspaces can also retire while their Work records and confirmed delivery facts remain queryable.

Preview and application bind to current business facts, retained references and file versions. Host application rechecks those facts and records progress. Models cannot select arbitrary directories for deletion.

A backup set contains consistent SQLite copies and necessary attachments for the control and owned execution roots, with a complete hash manifest. It also preserves visible source files in private isolated checkouts; it does not capture source files from the primary workspace. Connection credentials, HTTP tokens/endpoints, locks and external host files are excluded. Verification can run while business execution is active. Creation and restoration require parked writers.

Restoration preserves current maintenance receipts and the live control connection. Its journal records progress across roots. The first implementation restores original directory relationships and requires unchanged business facts; newly accepted work, inputs or delivery prevent an older snapshot from replacing current state. Keep complete backup sets for host-led disaster investigation or migration when current facts cannot be established.

## Repository review

```sh
homebrew-harness service ops SERVICE_ID audit --request-id review-1
homebrew-harness service ops SERVICE_ID audit --force --request-id full-review-1
```

The audit captures a fixed working snapshot and its observed Git HEAD, then uses an independent model context to review that snapshot. The `code-review` skill produces structured findings. Findings enter normal requirement triage and work authorization; duplicate unresolved findings link to existing work. The same content and scope reuse a successful review unless the host requests a forced review. A changed working snapshot requires new evidence even when HEAD is unchanged.

Each ordinary development Run uses a separate review branch; CI repairs keep the same branch and change request for that lineage. A subsequent work version captures a fresh input baseline. Confirmed CI-repair delivery synchronizes changed files back to the primary workspace only after other writers stop and the expected old contents match. Conflicting new local changes are preserved and surfaced through health/work state.

## Compatible runtime upgrades

Declare upgrade candidates by host alias:

```json
{
  "upgrade_candidates": {
    "candidate": {
      "workspace": "/path/to/verified-source",
      "package": "/path/to/installed/homebrew_harness",
      "recipe": "candidate-tests",
      "version": "CANDIDATE_VERSION"
    }
  }
}
```

Place this catalog inside `operations`. The source uses the project `src/homebrew_harness` layout. Its fixed test recipe must watch every installed Python and Skill file. Preparation verifies source/package equality and fresh passing tests; isolated mode uses ContainerBackend. Candidate tests receive no publishing credentials.

```sh
homebrew-harness service ops SERVICE_ID upgrade-prepare candidate --request-id upgrade-1
homebrew-harness service ops SERVICE_ID upgrade-arm PLAN_ID --request-id authorize-1
homebrew-harness service stop SERVICE_ID
```

The host installs/selects the approved version and starts the saved service using that environment. The recorded handoff permits only the exact approved binding. The new instance remains parked in probation:

```sh
homebrew-harness service ops SERVICE_ID upgrade-confirm PLAN_ID --request-id confirm-1
homebrew-harness service ops SERVICE_ID resume --request-id resume-new-1
```

The first upgrade path preserves current state schema and execution configuration contracts. Keep the interpreter/test-command identity compatible with saved execution bindings. It updates Python runtime and Skill bindings explicitly; it does not install packages or replace modules in a live Python process. `service-upgrade-assessment` explains evidence and compatibility before the operator arms a plan.

An unconfirmed handoff with unchanged business facts can roll back after the process has stopped. The following is an explicit host-local maintenance command:

```sh
homebrew-harness service ops SERVICE_ID upgrade-rollback PLAN_ID --request-id rollback-1 --cwd CONTROL_DIR
```

Start the recorded old installed version afterward; it remains parked. Confirmed upgrades or newly accepted business effects require a new recovery decision, preserving their journals and receipts.

## Python and demonstration

```python
health = service.health()
park = service.quiesce(request_id="maintenance-1")
state = service.operation(park["id"])
# After state confirms parked:
backup = service.backup(request_id="backup-1")
print(service.operation(backup["id"]))
service.resume_operations(request_id="resume-1")
```

The Service view also exposes audit, diagnosis, retention, backup verification/restoration and upgrade methods. AsyncHarness provides corresponding awaitable calls. Offline rollback uses `host.admin.service_upgrade_rollback` with the Service reference and stable request ID.

```sh
python examples/service_operations_demo.py --output /tmp/harness-service-operations-demo
```

Use a new output directory. The scenario extends real local Git/Run/CI delivery with another audited iteration, unchanged-review skipping, discussion, live HTTP parking, retention, verified backup/restoration and upgrade preparation/authorization. Actual new-version probation, native execution and rollback are covered by separate process tests. The synthetic model/platform peer makes no paid model calls.

Queued repository audits retain their intent while writers are active. Their execution deadline begins when claimed, and repeated schedule ticks coalesce into one pending audit. Test cleanup has independent bounded attempts; unfinished resources keep their lease and closing state until a later attempt confirms release.
