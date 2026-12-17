"""Event-driven discussion preparation and authorized outbox execution."""
from homebrew_harness.runtime.limits import expired

from contextlib import contextmanager
import threading
import time
from weakref import WeakValueDictionary
from homebrew_harness.runtime.errors import error_info, error_message
from homebrew_harness.runtime.runtime_state import RecoveryRequired
from pathlib import Path

from homebrew_harness.execution.execution_control import (
    check,
    control_scope,
    operation_deadline,
    cleanup_scope,
    ControlledRLock,
)
from homebrew_harness.execution.execution_leases import ExecutionLeases
from homebrew_harness.platforms.contracts import ObjectRef, SourceEvent, digest
from homebrew_harness.services.protocol import fingerprint, request_key
from homebrew_harness.services.sources import retry_after
from .spec import open_projects
from .store import CommunicationStore, SECTIONS
from .snapshots import materialize, verify
from homebrew_harness.runtime.runtime_control import ClosePending, WorkAccepted
from homebrew_harness.services.resources import TestResources
from .transitions import request_analysis, preparation_applies


class CommunicationRuntime:
    def __init__(self, runtime, maintenance, environment):
        self.runtime, self.ms, self.policy = (
            runtime,
            maintenance,
            runtime.spec.communication,
        )
        self.store = CommunicationStore(runtime, maintenance, self.policy)
        self.projects = open_projects(
            self.policy, environment, (runtime.store.root, runtime.spec.workspace)
        )
        self.stop = threading.Event()
        self.finished = threading.Event()
        self.started = False
        self.error = None
        self.closed = set()
        self.leases = ExecutionLeases(runtime.store.root)
        self.tests = TestResources(self.leases, "communication-review")
        self.observation_locks = WeakValueDictionary()
        self.publication_lock = ControlledRLock()
        # Each loop owns the cursor for its own section.
        self.cursors = {}
        self.busy = set()
        self.busy_lock = threading.Lock()
        self.review_projects = {}
        try:
            # Background observation and snapshot capture hold the adapter lock
            # across many requests. Keep that traffic off the publishing transport.
            self.review_projects = open_projects(
                self.policy, environment, (runtime.store.root, runtime.spec.workspace)
            )
            for scope, (adapter, identity) in self.projects.items():
                review, binding = self.review_projects[scope]
                if (binding != identity or review.transport.credential_identity
                        != adapter.transport.credential_identity):
                    raise ValueError("Communication binding changed during startup.")
                if set(self.policy["enabled_actions"]) - set(adapter.capabilities):
                    raise ValueError(
                        "Platform cannot perform enabled communication actions."
                    )
        except BaseException:
            self.close_projects()
            self.leases.close()
            raise
        self.ms.communication = self.store
        self.store.actor_provider = self.ensure_actor

    def identity(self, *, legacy=False):
        return {
            "policy": fingerprint(self.policy),
            "projects": {
                digest(scope): {
                    "identity": digest({"connection": identity, "credential": adapter.transport.credential_identity})
                    if legacy else identity,
                    "publisher_verification": "before_use",
                }
                for scope, (adapter, identity) in self.projects.items()
            },
        }

    @property
    def test_runner(self):
        return self.tests.runner

    def adapter(self, subject, *, review=False):
        ref = ObjectRef(**subject)
        if ref.scope() not in self.projects:
            raise ValueError("Discussion project is not configured.")
        self.ensure_actor(ref.scope())
        projects = self.review_projects if review else self.projects
        return projects[ref.scope()][0]

    def ensure_actor(self, scope):
        if scope not in self.projects:
            raise ValueError("Discussion project is not configured.")
        actor = self.projects[scope][0].identity()
        if self.store.actor_ids.get(scope) != actor:
            # Authenticate on first remote use so offline startup stays available.
            with self.ms.db.write() as conn:
                meta = self.runtime.store.guard(conn, self.runtime.header)
                publishers = meta.setdefault("communication_publishers", {})
                key = digest(scope)
                if key in publishers and publishers[key] != actor:
                    raise ValueError("Authenticated communication publisher changed.")
                if key not in publishers:
                    publishers[key] = actor
                    self.ms.db._put(conn, "service_meta", self.runtime.id, meta)
            self.store.actor_ids[scope] = actor
        return actor

    def rows(self, kind, limit=100):
        import json

        now = time.time()
        condition = (
            " AND coalesce(json_extract(value,'$.retry_after'),0)<=?"
            " AND (json_extract(value,'$.next_poll')<=? OR"
            " (json_extract(value,'$.state')='ready_to_assess' AND coalesce(json_extract(value,'$.ready_after'),0)<=?))"
            if kind == "discussions"
            else " AND json_extract(value,'$.state')='queued' AND "
                 "(coalesce(json_extract(value,'$.next_attempt'),0)<=? OR json_extract(value,'$.expires_at')<=?)"
        )
        times = (now, now, now) if kind == "discussions" else (now, now)
        with self.ms.db.connection() as conn:
            rows = conn.execute(
                "SELECT rowid,value FROM records WHERE section=? AND owner=?"
                + condition
                + " ORDER BY CASE WHEN rowid>? THEN 0 ELSE 1 END,rowid LIMIT ?",
                (
                    SECTIONS[kind],
                    "service:" + self.runtime.id,
                    *times,
                    self.cursors.get(kind, 0),
                    limit,
                ),
            ).fetchall()
        if rows:
            self.cursors[kind] = rows[-1][0]
        return [json.loads(row[1]) for row in rows]

    @contextmanager
    def reserve(self, discussion_id):
        # Skip a busy discussion without making unrelated rows wait behind it.
        with self.busy_lock:
            available = discussion_id not in self.busy
            if available:
                self.busy.add(discussion_id)
        try:
            yield available
        finally:
            if available:
                with self.busy_lock:
                    self.busy.remove(discussion_id)

    def publish_loop(self):
        try:
            while not self.stop.wait(0.05):
                meta = self.runtime.store.get(self.runtime.id)
                if meta["state"] != "running" or meta.get("operations_phase", "active") != "active":
                    continue
                for action in self.rows("communication_actions"):
                    if self.stop.is_set():
                        return
                    with self.reserve(action["discussion_id"]) as available:
                        if available:
                            self.execute(action)
        except Exception as error:
            self.worker_failed(error)

    def worker_failed(self, error):
        self.stop.set()
        self.error = type(error).__name__
        # The review worker owns settlement and releases the lease only after
        # cleanup is confirmed. Wake an active test even if the outbox failed.
        self.tests.request_close()
        self.runtime.report_failure("communication", error)

    def loop(self):
        self.started = True
        publisher = None
        try:
            self.runtime.store.runtime_failure(self.runtime.header, "communication")
            self.store.recover()
            try:
                publisher = self.runtime.workers.start(
                    self.publish_loop, name="service-outbox", track_operation=False
                )
            except WorkAccepted as accepted:
                publisher = accepted.thread
            while not self.stop.wait(0.05):
                try:
                    self.tests.settle()
                except ClosePending:
                    continue
                meta = self.runtime.store.get(self.runtime.id)
                if meta["state"] == "stopping":
                    return
                if (
                    meta.get("operations_phase", "active") != "active"
                    or meta["state"] == "paused"
                    and meta["scope"] == "all"
                ):
                    continue
                for row in self.rows("discussions"):
                    if self.stop.is_set():
                        return
                    if row.get("poll_budget_blocked"):
                        continue
                    with self.reserve(row["id"]) as available:
                        if available:
                            self.process_discussion(row)
        except Exception as error:
            self.worker_failed(error)
        finally:
            self.stop.set()
            if publisher is not None:
                publisher.join()
            self.finished.set()

    def process_discussion(self, row):
        try:
            if row["next_poll"] <= time.time():
                self.poll(row)
            current = self.store.get("discussions", row["id"])
            if (
                current["subject"]["kind"] == "change_request"
                and not current.get("review_id")
                and current["state"] not in {"paused", "blocked"}
                and self.should_prepare_review(current)
            ):
                self.prepare_review(current)
            current = self.store.get("discussions", row["id"])
            if current["state"] == "ready_to_assess":
                self.store.queue_round(
                    current, force=current.get("ready_after") == 0
                )
        except Exception as error:
            if self.stop.is_set():
                return
            self.fail(row, error)

    def fail(self, row, error):
        with self.ms.db.write() as conn:
            self.runtime.store.guard(conn, self.runtime.header)
            current = self.store.get("discussions", row["id"], conn)
            current.update(
                error=type(error).__name__,
                error_detail=error_message(error),
                error_info=error_info(error),
                next_poll=time.time()
                + retry_after(error, current.get("poll_attempts", 0) + 1),
                poll_attempts=current.get("poll_attempts", 0) + 1,
                retry_after=time.time()
                + retry_after(error, current.get("poll_attempts", 0) + 1),
            )
            from homebrew_harness.runtime.limits import current_limits, advisory, reached
            current["poll_advisory"] = advisory(current["poll_attempts"], current_limits().communication_poll_warning,
                                                "communication_poll_attempts", unit="attempts")
            if reached(current_limits().communication_poll_attempts, current["poll_attempts"]):
                current["state"] = "blocked"
                current["poll_budget_blocked"] = True
            self.store.put(conn, "discussions", current)

    def poll(self, row):
        with control_scope(
            deadline=operation_deadline(self.policy["prepare_seconds"]),
            cancel_events=(self.stop,),
        ):
            self.freshness(row, review=True)
        with self.ms.db.write() as conn:
            self.runtime.store.guard(conn, self.runtime.header)
            current = self.store.get("discussions", row["id"], conn)
            work = self.ms.db._get(conn, "service_work", current.get("work_id") or "")
            owned = (work and work["state"] not in {"delivered", "cancelled", "rejected"}
                     and self.store.delivery_work(conn, current["subject"]) == work["id"]
                     and (current.get("observed_basis") or {}).get("state") == "open")
            interval = min(self.policy["poll_seconds"], self.policy["own_pr_poll_seconds"]) if owned else self.policy["poll_seconds"]
            current.update(
                next_poll=time.time() + interval,
                error=None,
                poll_attempts=0,
            )
            self.store.put(conn, "discussions", current)

    def should_prepare_review(self, row):
        state = (row.get("observed_basis") or {}).get("state")
        if state == "open":
            return True
        # Closed PRs do not need code just to discuss an event. An explicit
        # request may prepare the observed version for a substantive question.
        identity = row.get("review_operation")
        if state != "closed" or not identity:
            return False
        operation = self.ms.db.get("service_review_operations", identity) or {}
        return (operation.get("explicit") and operation.get("state") in {"queued", "running"}
                and operation.get("basis") == row.get("observed_basis"))

    def request_review(self, identity, revision, request_id):
        def apply(conn):
            row = self.store.get("discussions", identity, conn)
            if (
                row["revision"] != revision
                or row["subject"]["kind"] != "change_request"
            ):
                raise ValueError("Review request requires the current PR reference.")
            operation = "review_prepare_" + request_key(
                "review-prepare", self.runtime.id, request_id
            )
            request_analysis(row)
            value = {
                "id": operation,
                "discussion_id": identity,
                "state": "queued",
                "explicit": True,
                "basis": row.get("observed_basis"),
                "epoch": row["analysis_epoch"],
                "created_at": time.time(),
            }
            self.store.put(conn, "review_operations", value)
            row.update(
                review_operation=operation,
                review_id=None,
                next_poll=0,
            )
            self.store.put(conn, "discussions", row)
            self.store.supersede(conn, row)
            return {"id": operation, "state": "queued"}

        return self.runtime.store.command(
            self.runtime.header,
            "discussion_prepare_review",
            {"id": identity, "revision": revision},
            request_id,
            apply,
        )

    def prepare_review(self, row):
        self.tests.settle()
        operation = row.get("review_operation") or "review_prepare_" + request_key(
            "review-prepare",
            self.runtime.id,
            row["id"]
            + ":"
            + digest([row.get("observed_basis"), row["analysis_epoch"]]),
        )
        with (
            self.leases.use("communication-review"),
            control_scope(
                deadline=operation_deadline(self.policy["prepare_seconds"]),
                cancel_events=(self.stop,),
            ),
        ):
            with self.ms.db.write() as conn:
                self.runtime.store.guard(conn, self.runtime.header)
                current = self.store.get("discussions", row["id"], conn)
                if (
                    current["state"] == "paused"
                    or current["analysis_epoch"] != row["analysis_epoch"]
                    or current.get("observed_basis") != row.get("observed_basis")
                ):
                    return {"id": operation, "state": "superseded"}
                record = self.ms.db._get(
                    conn, "service_review_operations", operation
                ) or {
                    "id": operation,
                    "discussion_id": row["id"],
                    "basis": row.get("observed_basis"),
                    "epoch": row["analysis_epoch"],
                    "created_at": time.time(),
                }
                record.update(
                    state="running", generation=self.runtime.header["generation"]
                )
                current["review_operation"] = operation
                self.store.put(conn, "discussions", current)
                self.store.put(conn, "review_operations", record)
            try:
                options = {}
                if record.get("explicit") and (record.get("basis") or {}).get("state") == "closed":
                    options["expected_closed_basis"] = record["basis"]
                captured = self.adapter(row["subject"], review=True).snapshot(row["subject"], self.policy, **options)
                snapshot = materialize(
                    self.runtime.store.root, row["subject"], captured, self.policy
                )
                with self.ms.db.connection() as conn:
                    existing = self.ms.db._get(
                        conn, "service_review_snapshots", snapshot["id"]
                    )
                if existing:
                    verify(existing, self.policy)
                    snapshot = existing
                elif self.policy["required_tests"]:
                    self.run_tests(snapshot)
                verify(snapshot, self.policy)
                with self.ms.db.write() as conn:
                    self.runtime.store.guard(conn, self.runtime.header)
                    current = self.store.get("discussions", row["id"], conn)
                    self.store.put(conn, "review_snapshots", snapshot)
                    if not preparation_applies(current, record, snapshot):
                        self.store.put(
                            conn, "review_operations", {**record, "state": "superseded"}
                        )
                        return {"id": operation, "state": "superseded"}
                    current.update(
                        review_id=snapshot["id"],
                        revision=current["revision"] + 1,
                        state="ready_to_assess",
                        ready_after=0,
                    )
                    self.store.put(conn, "discussions", current)
                    self.store.supersede(conn, current)
                    self.store.put(
                        conn,
                        "review_operations",
                        {
                            **record,
                            "state": "completed",
                            "snapshot_id": snapshot["id"],
                            "finished_at": time.time(),
                        },
                    )
                return {
                    "id": operation,
                    "state": "completed",
                    "snapshot_id": snapshot["id"],
                }
            except BaseException as error:
                with cleanup_scope(), self.ms.db.write() as conn:
                    self.runtime.store.guard(conn, self.runtime.header)
                    self.store.put(
                        conn,
                        "review_operations",
                        {**record, "state": "failed", "error": type(error).__name__},
                    )
                raise

    def run_tests(self, snapshot):
        from homebrew_harness.execution.test_runner import load_test_runner
        from homebrew_harness.execution.execution_backend import ContainerBackend

        runner = load_test_runner(
            self.runtime.core.config.settings.test_config, Path(snapshot["workspace"])
        )
        self.tests.own(runner)
        try:
            receipts = []
            for name in self.policy["required_tests"]:
                check(cancel_events=(self.stop,))
                runner._recipe(name)
                if self.policy["mode"] == "remote" and not isinstance(
                    runner.backend, ContainerBackend
                ):
                    raise ValueError(
                        "External PR execution requires a container test backend."
                    )
                runner.approve(name)
                receipts.append(runner.run(name))
            snapshot.update(
                tests=receipts,
                tests_passed=all(
                    r.get("status") == "passed" and r.get("source_stable")
                    for r in receipts
                ),
            )
        finally:
            self.tests.settle()

    def freshness(self, row, *, review=False):
        # Manual reconciliation can also refresh a discussion outside the two
        # background loops. Serialize its read and ingest with the same subject.
        with self.busy_lock:
            lock = self.observation_locks.get(row["id"])
            if lock is None:
                lock = self.observation_locks[row["id"]] = ControlledRLock()
        with lock:
            through = self.store.get("discussions", row["id"])["seq"]
            observed = self.adapter(row["subject"], review=review).observe(row["subject"])
            items = self.store.observed_events(
                row["subject"],
                observed["events"],
                complete=observed.get("complete", False),
                through=through,
            )
            if row["subject"]["kind"] == "change_request":
                items.append(
                    SourceEvent(
                        ObjectRef(**row["subject"]),
                        ObjectRef(**row["subject"]),
                        digest(observed["basis"]),
                        {
                            "title": "",
                            "body": "",
                            "state": observed["basis"]["state"],
                            "actor_id": None,
                            "metadata": {"review_basis": observed["basis"]},
                        },
                    )
                )
            self.store.ingest(
                "communication",
                items,
                ObjectRef(**row["subject"]).scope(),
                observed=True,
            )

    def execute(self, action):
        accepted = None
        with (
            control_scope(
                deadline=operation_deadline(self.policy["request_seconds"]),
                cancel_events=(self.stop,),
            ),
            self.publication_lock,
            self.leases.use("communication-publish"),
        ):
            row = self.store.get("discussions", action["discussion_id"])
            if expired(action["expires_at"], time.time()) or action["basis"] != self.store.basis(row):
                self.store.check_publication(action)
                return
            try:
                self.freshness(row)
                if (
                    self.store.get("communication_actions", action["id"])["state"]
                    != "queued"
                ):
                    return
                if row.get("review_id"):
                    verify(
                        self.store.get("review_snapshots", row["review_id"]),
                        self.policy,
                    )
                adapter = self.adapter(row["subject"])
                accepted = self.store.check_publication(action, dispatch=True)
                if accepted is None:
                    return
                result = adapter.publish(
                    {**accepted["plan"], "correlation": accepted["id"]}
                )
                try:
                    self.freshness(self.store.get("discussions", row["id"]))
                except Exception:
                    result["freshness"] = "unverified"
                with cleanup_scope():
                    self.store.finish_action(accepted, "confirmed", result)
            except Exception as error:
                if accepted is not None:
                    from homebrew_harness.services.action_runtime import failed_state

                    with cleanup_scope():
                        self.store.finish_action(
                            accepted,
                            failed_state(error),
                            error=error,
                        )
                elif isinstance(error, RecoveryRequired):
                    raise
                elif not self.stop.is_set():
                    # The read deadline may have elapsed. Persist its outcome
                    # independently so it cannot stop the communication loop.
                    with cleanup_scope():
                        self.store.check_publication(action, error)

    def reconcile(self, identity):
        with (
            control_scope(deadline=operation_deadline(self.policy["request_seconds"])),
            self.publication_lock,
            self.leases.use("communication-publish"),
        ):
            action = self.store.get("communication_actions", identity)
            if action["state"] == "confirmed":
                return action
            if action["state"] != "unknown":
                raise ValueError("Only unknown actions can be reconciled.")
            result = self.adapter(action["plan"]["subject"]).publish(
                {**action["plan"], "correlation": action["id"]}, reconcile=True
            )
            if result:
                try:
                    self.freshness(
                        self.store.get("discussions", action["discussion_id"])
                    )
                except Exception:
                    result["freshness"] = "unverified"
                return self.store.finish_action(action, "confirmed", result)
            return action

    def inspect(self, payload, request_id):
        if payload.get("conclusion", "reconcile") == "reconcile":
            return self.reconcile(payload["id"])
        if payload.get("conclusion") != "retry_not_executed":
            raise ValueError("Unknown publication inspection conclusion.")
        from homebrew_harness.services.action_runtime import confirm_unexecuted

        def apply(conn):
            self.runtime.store.guard(conn, self.runtime.header)
            action = self.store.get("communication_actions", payload["id"], conn)
            row = self.store.get("discussions", action["discussion_id"], conn)
            value = confirm_unexecuted(
                action,
                revision=payload.get("revision"),
                confirmed=payload.get("confirmed"),
                decision=request_id,
            )
            if action["basis"] != self.store.basis(row):
                value["state"] = "superseded"
            else:
                value["finished_at"] = None
            self.store.put(conn, "communication_actions", value)
            if value["state"] == "awaiting_approval":
                self.store.request_authority(conn, row, value)
            return value

        with self.publication_lock, self.leases.use("communication-publish"):
            return self.runtime.store.command(
                self.runtime.header, "communication_inspect", payload, request_id, apply
            )

    def close(self):
        self.stop.set()
        self.tests.request_close()
        if not self.started:
            self.finished.set()
        self.finished.wait()
        self.tests.settle()
        if not self.publication_lock.acquire(blocking=False):
            raise ClosePending(
                "A communication control still owns its platform connection."
            )
        self.publication_lock.release()
        self.close_projects()
        self.leases.close()

    def close_projects(self):
        for projects in (self.projects, self.review_projects):
            for adapter, _identity in projects.values():
                if id(adapter) not in self.closed:
                    adapter.close()
                    self.closed.add(id(adapter))
