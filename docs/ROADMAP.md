# Roadmap for unattended repository maintenance

[简体中文](ROADMAP.zh-CN.md) · [Hosting guide](HOSTING.md)

Once a user selects a GitHub repository, delegates authority and defines acceptance criteria on their machine, the service should follow issues, implement changes, verify them and follow PRs. Ask the right person when essential facts are missing, authority is insufficient or a decision requires a trade-off.

The model interprets context, chooses tools, evaluates progress and proposes next steps. The harness supplies tools, enforces permissions and resource limits, saves recoverable state and checks results against execution receipts. Before adding a rule, distinguish a verifiable constraint from a judgment that requires context.

The four phases below cover five work items in priority order. See [Services](SERVICES.md) for current deployment options.

## Phase 1 · P0 · Correct misleading behavior

Let the model interpret new comments in context, including short confirmations and thanks. Reuse valid evidence on retries of the same job. Align prompts, tool schemas and runtime behavior for phase completion, read offsets and versioned pagination.

**Check** that the model sees an open scope question and the reply “OK” together and can decide whether the question is resolved. Development guidance should match available tools. Unicode source and record pages should join correctly or report a version mismatch.

## Phase 2 · P0 · Keep independent work moving

Prefer isolated workspaces. Let long assessments, repeated failures and requests for human input yield execution time and resume from saved progress. Preserve authorization and execution receipts.

**Check** that B finishes development while A waits for a reply, other discussions and reviews progress during a stalled assessment, and restarts avoid duplicate publication.

## Phase 3 · P1 · Reduce human intervention and model overhead

### Delegate routine actions within an agreed scope

Preview hosting presets that specify which clarifications, development work, tests, PR publications and CI repairs are authorized. Consolidate repeated approvals. Preserve human decisions about project direction, expanded authority and repository policy.

### Make tool use more efficient

Offer task-specific tools and structured proposal parameters. Load evidence on demand and reduce repeated history and ineffective retries. Measure total usage per completed task alongside verification quality.

**Check** that the same routine issues need fewer manual actions and redundant calls under the same policy. Required checks and authorization boundaries must still hold.

## Phase 4 · P2 · Simplify setup and supervision

Guide users through configuration and review in conversation. Show recent deliveries, active work, pending decisions, failures and usage together. Link each pending decision to the original request and evidence.

**Check** that a first-time user can set up hosting, understand a blocker, answer a question and confirm that work resumed without knowing internal record types.

## Repository Supervisor · A two-stage plan alongside phases 3 and 4

The Supervisor will coordinate work across issues and PRs. Specialist agents retain their own decisions. The runtime enforces scope, permissions, resources and receipts. Routine authorized work must keep moving with supervision disabled. We will use local replay and a test repository to evaluate changes without maintaining a second live scheduling system.

### A · Make the repository observable

- **A1 · Reliable incidents.** Track every blocker independently of display limits. Preserve recurrences, commit diagnosis requests with the incident, distinguish telemetry from changed evidence and link retry outcomes to the original operation.
- **A2 · [Shared read-only view](SERVICE_OPERATIONS.md#repository-overview).** Give operators and the Supervisor the same versioned, paginated view of active work, PRs, blockers, recent changes, pending decisions and evidence. Show who is expected to act next, including external CI. Check for missing or misattributed work across page changes, restarts and late results.

### B · Run the Supervisor on an opt-in repository

- **B1 · [Wake and remember](SERVICE_OPERATIONS.md#supervisor-wake-and-memory).** Wake on material changes or a due `next_check_at`. Persist the consumed position and a short watch list with reasons, evidence references and conditions for review. Revalidate notes against current facts. Reconcile missed work locally. Target zero Supervisor calls over 24 hours without new evidence or a due check.
- **B2 · [Coordinate through scoped tools](SERVICE_OPERATIONS.md#supervisor-coordination).** Request internal diagnoses and recovery plans, suggest ordering or temporary deferrals and group questions into a briefing with separate links to each decision. Expiring deferrals carry their owner and reason. The Supervisor may withdraw only its own constraints. Preserve user pauses, approval boundaries and human decisions about project direction.
- **B3 · [Verify locally](SERVICE_OPERATIONS.md#supervisor-dry-run).** Use `service supervisor SERVICE_ID --dry-run` to preview actions and evidence through the coordination model and eligibility checks. Keep dispatch, live memory, the event cursor and notifications untouched. Replay conflicts, independent edits to the same file, stale evidence, restarts, authority changes and recovery. Check idle cost and confirm resolved work stops waking the model.
- **B4 · Try it on a test repository.** Enable coordination explicitly. Check current versions and permissions before executing a proposal and keep a single owner for each decision. Compare intervention counts, time stalled and total tokens per completed task. Retire replaced policy code after sustained improvement.

## Measuring progress

Hold the repository, task set and authorization policy constant. Track the share completed without intervention, interventions per issue, total tokens per delivered PR, time stalled by failures and tool call failure rate. Separate external waits from failures, include retry and failure costs, and flag missing usage data.
