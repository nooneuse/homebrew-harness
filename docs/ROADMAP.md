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

## Repository Supervisor · A parallel track for phases 3 and 4

The proposed Supervisor coordinates work across issues and PRs. The runtime owns permissions, resource limits, durable execution and receipts. Existing agents retain their specialist decisions. Ordinary authorized work must keep moving with supervision disabled.

1. **S1 · Reliable observation.** S1.1 separates display samples from incident detection, preserves each recurrence and records diagnosis requests atomically. S1.2 provides paginated, versioned read-only views of blockers, recent changes, evidence and who is expected to act. Verify that a list longer than one page, a restart and a late result cannot lose or misattribute a blocker.
2. **S2 · Shadow evaluation.** Replay recorded situations, then compare live suggestions with the existing policy and a simple grouping baseline. Keep suggestions, queues and budgets separate. A shadow run must leave scheduling, approvals and notifications unchanged. Aim for zero Supervisor calls over 24 hours without new evidence or a due check.
3. **S3 · Delegate one decision at a time.** Start with opt-in diagnosis dispatch. Allow requests for internal diagnosis or a later check. Give each decision one owner and recheck current evidence and authority before acting. Switching back must avoid duplicate actions and missed alerts.
4. **S4 · Long-running supervision.** Evaluate coordination across tasks, recovery planning and grouping questions for maintainers. Wake on material changes or scheduled checks and reconcile missed work locally. Retire an earlier policy only after demonstrating better outcomes over sustained runs. Preserve human control over project direction and expanded authority.

## Measuring progress

Hold the repository, task set and authorization policy constant. Track the share completed without intervention, interventions per issue, total tokens per delivered PR, time stalled by failures and tool call failure rate. Separate external waits from failures, include retry and failure costs, and flag missing usage data.
