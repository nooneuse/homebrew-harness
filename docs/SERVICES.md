# Persistent services

Current budget defaults and migration: [Runtime budgets](LIMITS.md).

[简体中文](SERVICES.zh-CN.md)

A service owns a persistent work queue and fixed schedules. Each work item runs through the existing managed Run supervisor. The `manual` profile is the first stage of service support: an operator submits work, watches progress, answers native requests, and pauses or stops execution.

The `repository_maintenance` profile adds GitHub input, requirement triage, scoped work authority, operator discussions and reports. Service work reaches `review` when its delegated Run completes. Optional delivery adds grouped publication approval, fixed candidate validation and remote delivery; community communication adds multi-round issue and PR review.

With Delivery enabled, the development Run finishes implementation, authorized cleanup and registered verification, then reports its results and remaining acceptance limits. The Service prepares and reviews the candidate and handles branch/PR publication under its configured approval policy. The development Run completes before PR creation; its code tools do not need platform credentials. Configured identity, text prefixes and merge responsibility remain in force throughout this handoff.

Service Runs expose `get_work_progress` and `submit_work_progress`. Save a concise summary and remaining work at useful boundaries; submit `complete=true` by itself when development is done. A verified source snapshot and the accepted handoff remain attached to the Work when its Run is replaced. Resume advances an existing handoff or ChangeSet rather than opening another development Run. Ordinary successful Run completion also follows this handoff contract.

Delivery validates the frozen candidate. Matching stable evidence from the same declared test input and container environment may be referenced across Runs; `run_tests` always executes. Reused evidence identifies its original receipt and execution time. Changed inputs or contracts, partial test scope and newer related failures require current verification. External observations and undeclared native environments are not reused by default.

Candidate preparation preserves the original work input and Git base while integrating an observed target commit in an isolated repository. Existing input drafts must be explicitly proposed for inclusion. Already published changes are excluded from the candidate delta; conflicts are exposed to the scoped repair flow. A target that already contains the reviewed result is reported as existing content, without inventing a PR or merge.

## Host setup

The bundled host-project skill guides setup from the default interaction. See [Host a repository](HOSTING.md). Use `service validate --spec ... --host-config ... --cwd ...` for offline configuration checks before startup.

Use separate directories for private service control state and the mutable execution workspace. The control directory must be owner-only. Install the runtime outside the target workspace; this also applies when maintaining the harness itself.

Create the control directory and an external service specification:

```sh
mkdir -m 700 /path/to/private-control
homebrew-harness service --cwd /path/to/private-control start \
  --spec /path/to/private/service.json \
  --host-config /path/to/private/host.json --detach
```

The host configuration uses the same `InteractionConfig` fields as automatic interaction: model/tool file references, capability catalog, model alias and execution defaults. Configuration files stay outside both workspaces. An external environment file can instead be selected with `--env-file`.

The service specification contains:

```json
{
  "version": 1,
  "profile": "manual",
  "workspace": "/path/to/project",
  "run_defaults": {
    "total_seconds": 1800,
    "episode_model_calls": 12,
    "write_paths": ["src", "tests"]
  },
  "schedules": [
    {"name": "checkpoint", "every_seconds": 43200, "action": "record_tick"}
  ]
}
```

Unspecified Run defaults inherit the host settings. Explicit `run_defaults` use the existing RunSpec contract. Its test, model, scope, stage, and permission validation remains in effect.

`record_tick` accepts a durable scheduled marker without using a model. `submit_work` additionally requires a `prompt` and queues the fixed host-declared task. Missed intervals coalesce into one trigger. An outstanding scheduled work item prevents another copy from being queued. Trigger acceptance and task completion are reported separately.

By default, Runs use the declared `workspace` (`"workspace_mode": "shared"`) and execute one Work at a time. The service waits for externally owned Runs instead of stopping them. Set `"workspace_mode": "isolated"` to provision a private checkout for each new Work under the control directory. Delivery-backed Work starts at the remote target commit; without delivery, Work starts from a copy of visible files in the declared workspace. Restart reopens the existing checkout, and delivery never synchronizes an isolated Work back into the declared workspace.

In isolated mode, waiting, paused, and blocked Runs free an execution slot, so queued Works can start without waiting for an operator decision or a resume. `max_concurrent_works` defaults to `1` and can be set from `1` to `8`; values above `1` require isolated mode. This limit controls the admission of new Runs for parallel execution. An existing Work can resume without having to queue again.

Set `control_port` to choose a fixed local HTTP port; the default is an automatically allocated loopback port.

## Observe and submit work

The start response contains `svc_...`. Use that ID to reconnect:

```sh
homebrew-harness service --cwd /path/to/private-control status SERVICE_ID
homebrew-harness service --cwd /path/to/private-control attach SERVICE_ID
homebrew-harness service --cwd /path/to/private-control work SERVICE_ID submit \
  "Implement the requested local change" --request-id feature-1
homebrew-harness service --cwd /path/to/private-control work SERVICE_ID list
homebrew-harness service --cwd /path/to/private-control requests SERVICE_ID
```

The line interface uses the same commands without the `service SERVICE_ID` prefix:

```text
service> status
service> work submit "Implement the local change" --request-id feature-1
service> work list
service> work show WORK_ID
service> focus WORK_ID
service> requests
service> answer REQUEST_ID REVISION "Keep current behavior" --decision-id answer-1
service> approve REQUEST_ID REVISION --decision-id approve-1
service> pause execution
service> resume
service> exit
```

Unrecognized text is submitted as ordinary work. `focus WORK_ID` selects the work and captured version for steering; `focus` clears it. Focus is saved per control context and restored on reconnect. A work without native execution reports that condition. Text is never treated as an approval. `work steer WORK_ID TEXT` and `work interrupt WORK_ID TEXT` target that work's native execution. `work pause`, `work resume`, and `work cancel` send explicit controls.

Submission output confirms acceptance with the work ID and request_id. Use status/show to observe execution. Transport errors also display their request_id so a lost acknowledgment can be inspected without creating another task.

`approve`/`deny` handle tool requests; `answer` handles requirements; `renew-tests` renews fixed-test grants with `--runs` and `--seconds`. Requests retain their original target, revision, parameters and expiry. Refresh after a stale-reference error. There is no grouped approval in P1.

External host settings can enable [Approval review](APPROVALS.md). Native Runs review their delegated tool requests; explicit business kinds enable independent review of Service work, delivery or communication requests. Uncertain requests continue through these same human controls.

Service approval uses the current accepted Work requirements and execution instructions, the frozen action, candidate identity, and recorded review and verification facts. It shares the Work evidence projection with reasoning jobs; repository contents are located through the candidate evidence navigation.

A waiting change request follows changes to its target branch. Clean integrations return to verification and review; conflicting integrations supply a fixed private candidate and the conflicting paths to the existing diagnosis job. Earlier review and verification remain historical facts. Repair authority, limits and exact publication approval still apply, and updates keep the same change request.

Delivery approval receives one exact action plan; identical copies in request and publication metadata point to that plan. Each reviewer round reports remaining input space so the model can choose relevant reads and page sizes.

`exit` or EOF disconnects the UI and leaves a detached service running. Ctrl-C cancels the current input/observation. `stop` explicitly requests service shutdown. Output is plain JSON/text; external terminal control characters are escaped. No terminal UI library is required. Text UI and individual control commands use the same authenticated HTTP API.

## Inbox notifications

Both `manual` and `repository_maintenance` services can send their [operator inbox](#operator-inbox) to a host-configured JSON webhook. Omit the top-level `notifications` object or set it to `{}` to keep the existing behavior: no outbound notifications. A nonempty object enables notifications by default (`enabled: true`) and requires `url_env`; set `enabled: false` to disable sending while retaining the declaration.

```json
{
  "notifications": {
    "url_env": "HARNESS_INBOX_WEBHOOK_URL",
    "token_env": "HARNESS_INBOX_WEBHOOK_TOKEN",
    "credentials_file": "/path/to/private/inbox-webhook.env",
    "min_pending": 3
  }
}
```

`mode` defaults to `remote`. Both modes require HTTPS for non-loopback destinations and allow HTTP only on `localhost`, `127.0.0.1`, or `::1`; `local` restricts the destination to those loopback hosts, even over HTTPS. The URL may have a path, but no userinfo, query, or fragment. `url_env`, optional Bearer `token_env`, and optional `ca_file_env` name host variables, not literal connection values. See [webhook host setup](HOSTING.md#configure-the-inbox-webhook) for credential sources and offline validation.

| Field | Default | Accepted values |
| --- | --- | --- |
| `every_seconds` | `43200` (12 hours) | `0.1`–`31536000` seconds |
| `min_pending` | `null` (no early trigger) | `null` or a positive integer |
| `cooldown_seconds` | `300` (5 minutes) | `0`–`86400` seconds |
| `request_seconds` | `10` | `0.1`–`60` seconds per POST, subject to host transport limits |
| `include_expired` | `true` | Boolean |

The webhook receives a JSON POST with `event: "service.inbox.digest"`, `service_id`, `trigger` (`schedule`, `threshold`, or `manual`), and `generated_at`, plus the same bounded `items`, `counts`, `oldest_created_at`, `digest`, and human-readable `summary` as `inbox list --json` (all Work, up to 50 items, possibly fewer under the size limit). The items and summary can contain request titles and clipped previews. Expired items appear after pending items when included, and do not count as actionable. Use only an endpoint you trust to receive this private context. The webhook is a reminder, not a way to approve, answer, or refresh a request; re-list the live inbox before acting on its short numbers.

Automatic delivery only runs while the service is running and not draining or parked. It does not send an empty or expired-only inbox, and it may send the first actionable inbox immediately. After a successful send, the same pending-item digest is suppressed until a full `every_seconds` interval has elapsed. The optional threshold can send earlier only when the actionable count shown reaches `min_pending` **and** the digest has changed. All automatic sends respect the cooldown, and failures delay the next attempt using backoff (including bounded `Retry-After` on HTTP `429` or `503`).

Pausing the service suspends automatic sends. Manual sends bypass the automatic timing rules and work during an ordinary pause, but are blocked during draining, parking, or shutdown. Without `--force`, manual sends also require an actionable item; `--force` permits empty or expired-only snapshots, but does not enable notifications on a disabled service.

```sh
homebrew-harness service inbox SERVICE_ID notify-status
homebrew-harness service inbox SERVICE_ID notify --force --request-id inbox-notify-1
homebrew-harness service receipt SERVICE_ID inbox-notify-1
```

In Text UI, omit the service ID: `inbox notify-status`, `inbox notify --force --request-id inbox-notify-1`, and `receipt inbox-notify-1`. In synchronous or asynchronous Python, use `service.notification_status()`, `service.send_notification(force=True, request_id="inbox-notify-1")`, and `service.receipt("inbox-notify-1")`. Status shows the effective non-secret settings, the last successful delivery, and retry/error state.

The POST carries an `Idempotency-Key` identifying the logical delivery. Give each intended manual send a stable `--request-id`. On a lost response or `delivery_unknown`/`delivery_failed`, inspect the receipt and check the receiver before choosing to send again. Repeating the accepted ID with the same arguments returns its existing receipt instead of resending. The receiver should deduplicate by the `Idempotency-Key`; notifications do not guarantee exactly-once delivery.

## HTTP connections and remote clients

The service binds to loopback. A private control credential is generated once per service, and each instance publishes a private endpoint descriptor in `.harness/control/endpoint.json`. Local commands discover only this connection configuration; they do not read the service database.

Remote clients use an external connection file:

```json
{
  "version": 1,
  "service_id": "SERVICE_ID",
  "endpoint": "CONTROL_ENDPOINT",
  "token_env": "HARNESS_CONTROL_TOKEN"
}
```

Replace the ID and endpoint in that private file. `token_file` can instead reference an owner-protected credential JSON containing version, service_id and token; use exactly one credential source. A local descriptor also binds its instance. Do not put connection values or credentials in committed files, command-line token arguments or application logs.

```sh
homebrew-harness service --connection /path/to/private/client.json status SERVICE_ID
homebrew-harness service --connection /path/to/private/client.json attach SERVICE_ID
```

Use an SSH tunnel to reach the loopback server remotely. Plain HTTP client connections are restricted to loopback; an explicitly deployed remote endpoint must use HTTPS. The client retains certificate validation and disables environment proxies, redirects and automatic command retries.

The versioned interface uses `POST /v1/control` for registered queries/commands, `GET /v1/services/{id}` for snapshots and authenticated `GET /v1/health`. The command body retains version, service_id, method, payload and request_id. All API calls require Bearer authentication; Host/Origin checks reject unexpected browser access and CORS is not enabled. A future Web UI can use the same API and same-origin hosting.

HTTP and JSON sizes, connection count and read time are bounded. Keep large input/diff/report queries paginated. An HTTP timeout or lost response retains the original request_id and does not prove the command was unaccepted. Query its receipt or repeat that same ID/payload when the service is available.

The service may become unreachable after `stop`; remote clients report connection uncertainty rather than guessing `stopped`. `service inspect SERVICE_ID --cwd CONTROL_DIR` is an explicit host-local inspection operation for saved state. There is no local database fallback in remote clients or Text UI.

## Pause, stop and restart

```sh
homebrew-harness service --cwd /path/to/private-control pause SERVICE_ID --scope execution
homebrew-harness service --cwd /path/to/private-control resume SERVICE_ID
homebrew-harness service --cwd /path/to/private-control stop SERVICE_ID
homebrew-harness service --cwd /path/to/private-control start SERVICE_ID --detach
```

Pausing stops new work and requests native pause at its safe boundary. Work submitted while paused stays queued. Pausing a queued work item does not block other eligible queue entries; a paused native Run still occupies its workspace.

Stopping pauses owned active Runs and waits for actual resources. `state`, `resources_closed`, `live_owner`, and the native execution state are separate facts. A pending close retains ownership. If native cleanup requires inspection, use the existing Run recovery commands and then retry shutdown.

Restart reconstructs the saved host configuration and verifies its runtime and execution binding. It retains work IDs, accepted Run IDs, requests and scheduled positions. A Run paused by the service can continue after restart; an independently paused or blocked Run requires its explicit work control.

An unacknowledged detached launch is `startup_pending`. Inspect its saved token; the explicit `recover-launch SERVICE_ID --token TOKEN` command fences the old token only after acquiring real ownership locks. A delayed old child cannot use that token afterward. A confirmed dead supervisor can be reconstructed while native worker recovery continues through the existing Run fencing.

## Python API

```python
from homebrew_harness import Harness, HostConfig, ServiceSpec, ScheduleSpec

with Harness(workdir=control_dir, config=HostConfig.from_files(env_file=env_file)) as host:
    service = host.services.start(
        ServiceSpec(str(project_dir), schedules=(ScheduleSpec("checkpoint", 43200),)),
        lifetime="detached",
        request_id="maintenance",
    )
    work = service.work.submit("Implement a local change", request_id="feature-1")
    report = work.wait(120)
    print(report.data())
```

`host.services.get(id)` observes; use `control=True` to send controls. The live in-process owner can also start with `lifetime="attached"`; closing its Harness stops the owned service. A detached service remains owned by its supervisor. Host-local SDK inspection can read saved stopped state; remote clients use HTTP only.

`service.work.list(state=..., cursor=..., limit=...)` returns paginated summaries. `work.input(offset=..., limit=...)` reads the original task in bounded chunks. `work.snapshot()` projects the native execution and original work identity; `work.result()` reads its confirmed delegated result. `review` is an actionable state.

`host.requests.list(target=service.ref)` and `host.requests.answer/approve/...` route service-owned native requests to their actual Run controller. `service.receipt(request_id)` queries a control receipt when an acknowledgment may be lost. Repeating a stable ID with another command payload fails.

AsyncHarness includes the same awaitable service and nested work methods:

```python
service = await host.services.start(spec)
work = await service.work.submit("Implement the change", request_id="feature-1")
report = await work.wait(120)
```

Persistent services require reconstructable host files. P1 does not serialize process-local clients, hooks or workflow callables into the supervisor.

An independent application can connect without a local control directory:

```python
from homebrew_harness import RemoteService

with RemoteService.from_file(connection_file, control=True) as service:
    work = service.work.submit("Implement a local change", request_id="feature-1")
    print(work.wait(120).data())
```

RemoteService, ControlConnection and their shared DTO/observation layer do not import POSIX execution backends. This makes the client suitable for a Windows operator connecting to a Linux/macOS service. Native Windows service execution still requires separate file, lease and process adaptation.

Closing RemoteService releases its owned HTTP connection. Passing an existing ControlClient borrows it by default; use `own_client=True` to transfer close responsibility. Closing a local observer Harness also releases its HTTP connections while the external service continues running.

## Deployment and verification

Run a deterministic local demonstration without paid model access:

```sh
python examples/service_demo.py --output /tmp/harness-service-demo
```

System-level startup and restart belong to systemd, launchd or the existing container host. The service itself records execution ownership and preserves paused/stopping intent. The HTTP control protocol has bounded requests and connections and exposes only registered service methods. The local standard-library server is a restricted control endpoint; public Web deployment and browser session authentication require their own validation.

The control store, work queue and schedules use the current SQLite backend. The runtime, model/tool bindings and native deadlines are preserved. Fees remain provider-managed. Future service stages build on these contracts.

## Repository maintenance (P2)

Repository input is selected by an explicit provider/instance/project declaration. The current adapter implements GitHub; common work and authorization remain platform-independent. See [Code platforms](PLATFORMS.md) for configuration, object identity and extension contracts.

The `repository_maintenance` profile adds repository input, requirement triage, work authority, persistent operator discussions and reports. GitHub writes and publication remain separate delivery features. A model proposal selects a host scope; the runtime validates that scope and records authority before starting a native Run.

Add these fields to an external service specification:

```json
{
  "profile": "repository_maintenance",
  "sources": [{
    "name": "project",
    "provider": "github",
    "instance": "primary",
    "project": "OWNER/REPOSITORY",
    "api_url_env": "PROJECT_API_ENDPOINT",
    "token_env": "PROJECT_READ_TOKEN",
    "poll_seconds": 43200,
    "max_pages": 5
  }],
  "maintenance": {
    "objectives": "Maintain documented behavior and compatibility.",
    "non_goals": "Do not publish or add unsupported platforms.",
    "scopes": {
      "code": {
        "write_paths": ["src", "tests"],
        "tools": ["read_file", "write_file", "edit_file", "delete_file", "glob", "search_text"],
        "allow_tests": []
      }
    },
    "auto_categories": ["bug", "documentation"],
    "authority_seconds": 3600,
    "report_seconds": 43200
  }
}
```

The usual workspace, version and Run defaults also apply. Fill connection values only in external host files—either the host environment or an optional per-source owner-only `credentials_file` (read exclusively without inheriting the host environment). Source credentials are used by the fixed read adapter. Scopes must fit within the host Run defaults for paths, tools and registered tests. Omitting `auto_categories` sends executable proposals to the operator for approval. Automatic categories choose among already authorized scopes; they do not expand permissions. Native tool approvals remain in effect.

When the host Run includes `request_attention`, the maintenance compiler retains it in the development scope even if the scope's tool list omits it. Set the optional Boolean `allow_attention: false` to exclude it from the compiled scope; do not also list `request_attention` in that scope's `tools`. This setting controls scope compilation, not the native Run's fixed control tools.

By default, approving a `discussion_requirements` request still requires a separate `work_authority` decision before development. Set `maintenance.grant_on_requirements_acceptance: true` (default `false`) to grant development authority immediately on acceptance. The native Run remains bound to the original approved scope, registered tests and existing tool approvals.

Repository polling records issue/PR identities and issue-comment versions, with durable page positions, overlap and deduplication. A poll observes available versions; it cannot reconstruct an edit or deletion that disappeared between polls. Source failures retain their cursor and show retry state. Unchanged polling makes no model calls.

Maintenance jobs share one model worker. Eligible jobs run in queue order across job kinds. When another job is waiting, the worker saves the complete tool batch and any accepted operator input before the next model request, then moves the current job behind the waiting jobs. A lone job continues without a scheduling round trip. An in-flight request or tool must still return or time out.

Messages in the same conversation wait behind an earlier message even during retry backoff or a pause. Other conversations can proceed. Use `resume` to continue a paused message or `stop` to end it permanently. A stopped message remains in the history as `stopped` and releases the next message.

Pausing a Work before a Run starts also holds ordinary triage, including a result that arrives after the pause. This keeps the Work state stable while a recovery plan takes multiple turns. A Run suspended by changed requirements can still receive an updated assessment.

A job that yields returns to `queued` with `yielded_at` and an incremented `yield_count`. It resumes from its checkpoint in a new execution, even after a service restart. Its `attempts` count and any configured per-phase `job_turns` budget carry over. Time spent running counts toward `job_seconds`. Time waiting in the queue does not.

When a retry starts, the job keeps the previous diagnostic in `last_failure` for troubleshooting and model feedback. A later yield or success no longer shows that failure as a current error.

Triage uses three packaged skills: requirement-triage, maintenance-planning and maintenance-reporting. Their bodies load on demand. Service reasoning can read service records and visible project files, and submit candidates; it cannot execute Bash, approve requests or publish changes. Plans and scopes are validated by the host.

Optional `maintenance.instructions` stores bounded text preferences by task: common, development, triage, discussion, review, ci_triage, validation_plan, publication, audit, conversation, report, incident, upgrade_assessment, recovery_plan and integration_assessment. Each reasoning job receives common plus its own entry; compiled development Runs receive common plus development, preserving the original requirements and scope. Unknown names, empty/non-text entries, private connection values, entries over 8,000 characters or a combined total over 16,000 characters are rejected. Instructions guide model behavior; model selection, paths, tests and authority retain their structured contracts. See [hosting customization](HOSTING.md#customize-the-deployment).

```sh
homebrew-harness service records SERVICE_ID events
homebrew-harness service records SERVICE_ID sources
homebrew-harness service records SERVICE_ID jobs
homebrew-harness service requests SERVICE_ID
homebrew-harness service approve SERVICE_ID REQUEST_ID REVISION --decision-id decision-1
homebrew-harness service chat SERVICE_ID "What should we prioritize next?" --request-id discussion-1
homebrew-harness service message SERVICE_ID MESSAGE_ID
homebrew-harness service report SERVICE_ID
homebrew-harness service records SERVICE_ID reports
homebrew-harness service report SERVICE_ID REPORT_ID
homebrew-harness service report-ack SERVICE_ID REPORT_ID
```

The same commands work with an external `--connection` file. `record KIND ID --offset ... --limit ...` reads long service records in chunks. `work revise WORK_ID TEXT` revises an inactive work contract; `work revoke WORK_ID` revokes its authority. Active execution still uses explicit steering, pause, cancellation and recovery. Authority renewal and execution resumption are separate controls.

For this profile, ordinary Text UI input starts or continues an operator discussion. Use `work submit` to request new work and explicit `work steer` to amend an active Run. Focus binds discussion to the selected work; a proposed plan must still match its current requirements when accepted. Model text is never interpreted as an approval.

Python uses the same remote views:

```python
with RemoteService.from_file(connection_file, control=True) as service:
    message = service.converse("Discuss the next release", request_id="discussion-1")
    print(service.conversation(message["id"]))
    print(service.records("jobs"))
    print(service.records("reports"))
```

Each maintenance job has one input and result contract. Conversations read same-context history through the current message and evidence associated with their explicitly selected Work. General conversations can browse a minimal Work directory. Reports read their frozen activity window and referenced records, distinguishing those historical facts from current details. Candidate submission prepares a result; the runtime validates and applies it with the job completion in one transaction.

Messages are durable and their replies can be read after reconnect. Reports reference recorded work and execution facts; acknowledging one updates that reader's position. Reports are available through the control interface, not sent outbound. Public GitHub replies and PR publication require their optional capabilities.

`reports` lists unread ready reports for a control context. `job-retry JOB_ID --request-id ...` explicitly authorizes another bounded reasoning attempt cycle; cumulative attempts remain recorded. `work request-authority WORK_ID` refreshes an expired or denied request for the current plan, without rerunning triage or granting execution. Work triage questions (`work_information`) use `answer`; their replies amend requirements before a new triage pass. Delivery clarification requests (`delivery_information`) also use `answer`, but append execution context without revising requirements or granting approval.

### Operator inbox

`inbox` combines service approvals and questions with requests from the active Run. It prints a numbered summary and a snapshot digest of the pending refs shown; `--json` adds exact refs and counts. Use `--work-id` to restrict the list and `--include-expired` to display expired requests after pending ones. The default limit is 50 (maximum 100).

```sh
homebrew-harness service inbox SERVICE_ID list --include-expired
homebrew-harness service inbox SERVICE_ID decide --snapshot DIGEST --approve 1 --deny 2 --answer '3=Keep the existing behavior' --request-id inbox-1
homebrew-harness service inbox SERVICE_ID refresh-expired --request-id refresh-1
```

Short numbers and bare request IDs require the displayed snapshot digest and the same Work scope and limit that you listed. If the pending items change, list the inbox again. Exact `REQUEST_ID:REVISION` tokens from the JSON refs work without a snapshot. In Text UI, omit the command prefix and service ID; the last listed snapshot, scope, and limit are used by default. Repeat `--answer TOKEN=TEXT` for multiple questions. Only use `--allow-extra-attempt TOKEN` with an explicitly approved CI repair. If a response is lost, repeat the same decision command with the same `--request-id` to recover its result.

Batches and expiry refresh are available in `repository_maintenance` even without delivery or communication. `batch decide` also accepts `--answer REQUEST_ID=TEXT`. Refresh reopens only eligible, still-current service decisions; it neither approves them nor renews native Run requests. Pass `--ids REQUEST_ID ...` to restrict the refresh. If a response contains `has_more: true`, pass its `next_cursor` as `--cursor` with the same ordered `--ids` selection (if any) and a new request ID. In synchronous or asynchronous Python, use `service.inbox(...)`, `service.decide_inbox(actions, ...)`, or `service.refresh_expired(ids=..., cursor=..., request_id=...)`.

Run the complete deterministic P2 scenario:

```sh
python examples/maintenance_demo.py --output /tmp/harness-maintenance-demo
```

The scenario polls a local GitHub fixture, automatically handles a scoped bug, retains a feature decision across a service restart, executes fixed tests, restores a discussion, and creates a report. It uses no paid model access.

Work snapshots expose a verification reference. Read its `evidence` record to inspect the actual native test receipts and the requirements version they belong to. When source requirements change during execution, completion of the earlier Run remains historical evidence; the updated work continues through triage and authority. Structured Goals submitted with work remain in the compiled RunSpec. Expired requests stay expired until an explicit refresh. Repository sweeps reconcile page identities before advancing their watermark; an unstable sweep exposes `rescan_required` and keeps the old position.

## Fixed-candidate delivery (P3)

Optional delivery prepares a private Git candidate from reviewed work, rechecks fixed tests and original Goal conditions, runs an independent review, publishes a review branch/change request, and waits for exact-SHA CI. The default waits for a maintainer to merge the PR; service_approved mode obtains explicit authority for a native platform merge. The actual result is verified before Work completion, and public comments have separate approval. CI code repair reuses native Runs with the original scope and cumulative limits. Grouped decisions, action receipts and restart recovery use the same HTTP/SDK/Text UI. See [Repository delivery](DELIVERY.md) for configuration and the offline demonstration.

CI counts are advisory by default: `ci_fix_limit=null` and `ci_fix_warning=2`. Diagnosis receives repair and recheck progress so the model can choose whether to continue or revise its plan. An explicitly configured integer budget remains a hard ceiling. Persisted integer configurations keep that ceiling; set the limit to `null` to adopt advisory behavior. While the Service is paused with scope `all`, `service.configure_ci_limits()` or `delivery ci-limits --limit null --warning 2` updates these settings while retaining accepted candidate and publication facts.

A paused repair Run resumes as the current execution. An earlier candidate remains available as delivery context, but it does not replace the active Run; completed accepted handoffs still continue through Delivery.

A scoped CI repair can request one additional attempt beyond the configured ceiling. It requires manual approval via `service.decide(request, "approve", allow_extra_attempt=True)` or the CLI/Text UI `approve ... --allow-extra-attempt`; the extension belongs to this plan and its next attempt. `service.refresh_delivery()` can renew an expired pending CI decision or retry an accepted preparation, including baseline conflict repair. Earlier Runs, verification and decisions remain historical records.

Failed candidate tests retain their receipts and readable output for model diagnosis. Scoped code repairs use native Runs; local transient failures can request a recheck of the same candidate, bounded only by an explicitly configured `ci_fix_limit`. Publication requires passing candidate checks. `work.progress()` shows delivery status, and health reports current blocked candidates. `service.refresh_delivery(changeset_id)` can explicitly recheck a settled, unpublished candidate after resolving a blocker, preserving its failure history. If an approved CI repair failed before creating its Run, the same operation retries that preparation while keeping the original candidate verification records. It does not grant a missing repair decision or restart an already accepted repair Run. A subsequent requirements revision uses the verified synchronized integration as its baseline while retaining prior delivery records.

Publication wording is recorded separately from code review. Wording supplied by review goes into the action plan. If review is required and wording is missing, a publication job can draft it from accepted requirements, review and verification facts when PR creation is not preauthorized or `delivery.auto_publish_pr_text` is enabled. The [Delivery opt-in](DELIVERY.md#fixed-candidates-and-actual-results) can publish that wording without a separate publication decision, but does not authorize a merge. Denied wording can be revised with the recorded feedback; any required publication decision binds the new exact wording. Reviewed code, quality receipts and confirmed branches are reused. Operator referrals await new instructions; failed publication jobs can be retried independently. Health and Work progress show denials and their reasons.

Candidate review and CI diagnosis receive the bound Work's current execution context, accepted requirements, completed handoff and prior validation evidence. Their record reads use the same evidence projection, while internal file inventories remain in storage. A changed Work instruction requires a fresh proposal. Retrying a failed reasoning job preserves its failure history and candidate receipts; the subsequent repair Run receives current execution instructions. Health and Work progress show the reasoning job and its actual failure reason.

Review of a repaired candidate covers the complete proposed change against its target base, with the latest repair shown separately. `maintenance.job_call_warning` defaults to an advisory at 40 model calls; later reminders are spaced further apart. The model can continue evaluating evidence after a reminder. `job_turns` defaults to `null`; a configured integer provides an explicit hard call limit. `job_seconds` defaults to null and only an explicit finite value bounds time, and verification and publication requirements remain in effect.

## Service operations (P4)

[Service operations](SERVICE_OPERATIONS.md) add deterministic health, native writer parking, cross-workspace retention, backup sets/restoration, fixed repository audits and explicit compatible runtime handoff. CLI, Text UI and Python share the authenticated control methods.

Optional community communication preserves multi-round issues and external PR reviews separately from code delivery. See [Community discussion](COMMUNICATION.md).


## Retry a blocked development Run

After renewing the Work's current authority, use `homebrew-harness service work SERVICE_ID retry WORK_ID --request-id retry-1`. Optional `--seconds` selects a bounded window for the same native Run and checkpoint. The Python equivalent is `service.work.get(work_id).retry(...)`.

Expected model-output failures become observations for the Lead to assess. It may continue with ordinary tools or report a Run blocker; the controller retains the error and enforces the existing execution limits. Permission, storage-integrity, and unknown tool-outcome checks keep their ordinary recovery paths.


[Execution views and controls](EXECUTION.md)

A Run may contain up to 2,000,000 characters in its combined original request, accepted amendments and maintenance plan. The selected model profile must provide enough context; the normal request context check still applies.

Existing Work recovery proposals and owner budget migration are described in [Recovery](RECOVERY.md).

See [Work sources and execution control](WORK_CONTROL.md) for source selection, same-Work continuation and interactive candidate verification.
