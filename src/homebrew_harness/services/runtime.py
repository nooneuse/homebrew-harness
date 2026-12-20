"""Service coordinator; all agent execution stays in native Runs."""

import json
from homebrew_harness.runtime.errors import failure_fields
import threading
import time
import uuid
from contextlib import nullcontext
from pathlib import Path

from homebrew_harness.api.config import HostConfig
from homebrew_harness.api.types import SDKError, ExecutionRef, RequestRef
from homebrew_harness.execution.execution_leases import ExecutionLeases
from homebrew_harness.runtime.runtime_control import Workers, Shutdown
from homebrew_harness.runs.spec import TERMINAL
from .control import ControlServer
from .protocol import validate_method, MAINTENANCE_COMMANDS, MAINTENANCE_QUERIES
from .spec import ServiceSpec, runtime_binding, fingerprint, request_key
from .work_workspaces import ISOLATED_ROOT, is_owned_workspace, prepare_work_workspace, run_storage


class _RunAdmissionChanged(Exception):
    """Native preflight finished after the Work lost launch eligibility."""


def saved_config(values):
    return HostConfig.from_files(**values)


def prepare_binding(core, spec):
    from homebrew_harness.api.core import Harness
    from homebrew_harness.runtime.limits import limits_scope

    with limits_scope(core.config.settings.runtime_limits):
        spec.validate_location(core.workdir)
        core.config.require_reconstructable()
        core.config.settings.worker_arguments(core.workdir)
        coding_resources = None
        if spec.preset == "self_maintenance":
            from .self_maintenance import preflight

            coding_resources = preflight(spec, core.config.settings, core.workdir, live=True)
        with Harness(workdir=spec.workspace, config=core.config) as host:
            bindings, _head, controls = host.runs.prepare(
                spec.run_spec("Validate service execution scope")
            )
        result = {"runtime": runtime_binding(), "execution": bindings, "controls": controls}
        if coding_resources is not None:
            if coding_resources["bash"] is not None and coding_resources["bash"] != bindings["bash"]:
                raise ValueError("The self_maintenance Bash policy changed during admission.")
            result["coding_resources"] = coding_resources
        if spec.profile == "repository_maintenance":
            from types import SimpleNamespace
            from .maintenance import Maintenance

            probe = Maintenance(
                SimpleNamespace(
                    core=core,
                    store=__import__(
                        "homebrew_harness.services.store", fromlist=["ServiceStore"]
                    ).ServiceStore(core.workdir),
                    header={"id": "svc_" + "0" * 32},
                    spec=spec,
                )
            )
            try:
                result["maintenance"] = probe.identity()
            finally:
                probe.close()
        return result


class ServiceRuntime:
    def __init__(self, core, store, identity, *, token=None):
        from homebrew_harness.runtime.limits import limits_scope

        with limits_scope(core.config.settings.runtime_limits):
            self._init_runtime(core, store, identity, token=token)

    def _init_runtime(self, core, store, identity, *, token=None):
        self.core, self.store, self.id = core, store, identity
        self.spec = ServiceSpec(**store.get(identity)["spec"])
        self.spec.validate_location(store.root)
        self.lock = threading.RLock()
        self.tick_lock = threading.Lock()
        self.transition_lock = threading.Lock()
        self.workers = Workers()
        self.shutdown = Shutdown()
        self.finished = threading.Event()
        self.closed = False
        self.server = None
        self.child = None
        self.maintenance = None
        self.current = None
        self.handles = {}
        self.audit_preparing = False
        from .approval_review import ServiceApprovalReview

        self.approval_review = ServiceApprovalReview(self)
        self.children = {}
        self.retiring_children = set()
        self.children_closing = False
        self.error = None
        self.start_error = None
        self.unpersisted_failure = None
        self.next_close_retry = 0
        from .work_executions import WorkExecutions

        self.work_executions = WorkExecutions(self)
        self.leases = ExecutionLeases(store.root)
        self.workspace_lease = ExecutionLeases(Path(self.spec.workspace))
        try:
            self.leases.acquire("service")
            self.workspace_lease.acquire("service-workspace")
            meta = store.get(identity)
            self.saved_model_bindings = meta.get("binding")
            if token is not None and (
                (meta.get("launch") or {}).get("token") != token
                or (meta.get("launch") or {}).get("phase") != "pending"
            ):
                raise ValueError("Service startup token was superseded.")
            from homebrew_harness.api.core import Harness

            self.child = Harness(
                workdir=self.spec.workspace, config=saved_config(meta["config"])
            )
            self.children[str(self.child.workdir)] = self.child
            binding = self._binding()
            if self.spec.profile == "repository_maintenance":
                from .operations.upgrade import candidate_binding

                expected = candidate_binding(store, identity, binding["runtime"])
                binding["maintenance"] = expected.get("maintenance")
            self.header = store.claim(identity, binding)
            meta = store.get(identity)
            if self.spec.profile == "repository_maintenance":
                from .maintenance import Maintenance

                self.maintenance = Maintenance(self)
                self.maintenance.verify_binding(meta["binding"]["maintenance"])
            self.server = ControlServer(
                store.root,
                self.dispatch,
                service_id=self.id,
                port=self.spec.control_port,
                runtime_limits=self.core.config.settings.runtime_limits,
            )
            from .notifications import ServiceNotifications
            from .operations.runtime import Operations

            self.operations = Operations(self)
            self.notifications = ServiceNotifications(self)
            self.token = token
            self.started = False
            self.server_started = False
        except BaseException:
            if self.maintenance is not None:
                self.maintenance.close()
            if self.server is not None:
                self.server.server_close()
            if self.child is not None:
                self.child.close()
            self.workspace_lease.close()
            self.leases.close()
            raise

    def start(self):
        from homebrew_harness.runtime.limits import limits_scope

        with limits_scope(self.core.config.settings.runtime_limits):
            return self._start()

    def _start(self):
        from homebrew_harness.runtime.runtime_control import WorkAccepted

        if self.started:
            return
        self.started = True
        try:
            self.workers.start(
                lambda: self.server.serve_forever(poll_interval=0.05),
                name="service-control",
                track_operation=False,
            )
        except WorkAccepted:
            pass
        self.server_started = True
        try:
            self.workers.start(
                self.loop, name="service-coordinator", track_operation=False
            )
        except WorkAccepted:
            pass
        try:
            self.workers.start(
                self.operations.loop, name="service-operations", track_operation=False
            )
        except WorkAccepted:
            pass
        if self.store.get(self.id).get("operations_phase", "active") == "active":
            self.start_business()
        self.store.runtime_failure(self.header, "service", phase="start")
        self.store.update(
            self.header, launch={"token": self.token, "phase": "accepted"}, error=None
        )
        self.notifications.start()

    def start_business(self, *, await_activation=None):
        from homebrew_harness.runtime.runtime_control import WorkAccepted

        maintenance = self.maintenance
        if maintenance is None:
            return
        for worker, name in (
            (maintenance.communication, "service-communication"),
            (maintenance, "service-maintenance"),
            (maintenance.delivery, "service-delivery"),
        ):
            if worker is None or worker.started:
                continue

            def run(worker=worker):
                if await_activation is None or await_activation():
                    worker.loop()
                else:
                    worker.finished.set()

            # Close must wait for an accepted worker even if its loop has not run.
            worker.started = True
            try:
                self.workers.start(run, name=name, track_operation=False)
            except WorkAccepted:
                pass
            except BaseException:
                worker.started = False
                raise

    def _binding(self):
        bindings, _head, controls = self.child.runs.prepare(
            self.spec.run_spec("Validate service execution scope"),
            model_bindings=self.saved_model_bindings,
        )
        result = {"runtime": runtime_binding(), "execution": bindings, "controls": controls}
        if self.spec.preset == "self_maintenance":
            from .self_maintenance import preflight

            result["coding_resources"] = preflight(self.spec, self.child.config.settings, self.store.root, return_pins=True)
        return result

    def snapshot(self):
        meta = self.store.get(self.id)
        with self.store.db.connection() as conn:
            counts = {
                state: count
                for state, count in conn.execute(
                    "SELECT json_extract(value,'$.state'),count(*) FROM records WHERE section='service_work' AND owner=? GROUP BY json_extract(value,'$.state')",
                    ("service:" + self.id,),
                )
            }
        return {
            "id": self.id,
            "profile": self.spec.profile,
            "state": meta["state"],
            "scope": meta["scope"],
            "revision": meta["revision"],
            "generation": meta["generation"],
            "resources_closed": meta["resources_closed"],
            "live_owner": self.leases.held("service") and not self.finished.is_set(),
            "heartbeat_at": meta["heartbeat_at"],
            "error": meta.get("error"),
            "runtime_failures": meta.get("runtime_failures", {}),
            "work_counts": counts,
            "maintenance": (
                {
                    "running": not self.maintenance.finished.is_set(),
                    "error": self.maintenance.error,
                    "delivery": (
                        {
                            "running": not self.maintenance.delivery.finished.is_set(),
                            "error": self.maintenance.delivery.error,
                        }
                        if self.maintenance.delivery
                        else None
                    ),
                }
                if self.maintenance is not None
                else None
            ),
            "active_work": meta.get("active_work"),
            "active_run": meta.get("active_run"),
            "active_works": meta.get("active_works", []),
            "launch": meta.get("launch"),
            "binding": meta["binding"],
        }

    def report_failure(self, component, error, *, phase="loop"):
        try:
            self.store.runtime_failure(self.header, component, error, phase=phase)
        except Exception as storage_error:
            self.unpersisted_failure = {
                **failure_fields(error, component=component, phase=phase),
                "persistence_error": failure_fields(
                    storage_error, phase="persist_diagnostic"
                ),
            }
        else:
            if (
                self.unpersisted_failure
                and self.unpersisted_failure["error_info"]["details"].get("component")
                == component
                and self.unpersisted_failure["error_info"]["details"].get("phase")
                == phase
            ):
                self.unpersisted_failure = None

    def phase_succeeded(self, phase, meta):
        fault = meta.get("runtime_failures", {}).get("service:" + phase)
        if fault and not fault.get("resolved_at"):
            self.store.runtime_failure(self.header, "service", phase=phase)
        pending = self.unpersisted_failure
        if (
            pending
            and pending["error_info"]["details"].get("component") == "service"
            and pending["error_info"]["details"].get("phase") == phase
        ):
            self.unpersisted_failure = None

    def loop(self):
        heartbeat = 0
        while not self.finished.wait(self.spec.poll_seconds):
            phase = "observe"
            try:
                meta = self.store.get(self.id)
                self.phase_succeeded(phase, meta)
                if meta["state"] == "stopping":
                    self.closed = True
                    self.work_executions.request_close()
                    if time.monotonic() >= self.next_close_retry:
                        self.shutdown.request(self._finish_close, 0)
                        self.next_close_retry = time.monotonic() + 2
                    continue
                if (
                    meta.get("operations_phase", "active") == "active"
                    and self.maintenance is not None
                    and self.maintenance.finished.is_set()
                ):
                    self.store.update(
                        self.header,
                        state="paused",
                        scope="all",
                        error="maintenance_restart_required",
                    )
                if (
                    meta.get("operations_phase", "active") == "active"
                    and self.maintenance
                    and self.maintenance.delivery
                    and self.maintenance.delivery.finished.is_set()
                ):
                    self.store.update(
                        self.header,
                        state="paused",
                        scope="all",
                        error="delivery_restart_required",
                    )
                with self.lock:
                    meta = self.store.get(self.id)
                    if meta["state"] == "stopping":
                        continue
                    if meta.get("operations_phase", "active") == "active":
                        phase = "recover_commands"
                        self.recover_commands()
                        self.phase_succeeded(phase, meta)
                    if time.time() < meta.get("last_clock", meta["created_at"]) - 1:
                        self.store.update(
                            self.header,
                            state="paused",
                            scope="all",
                            error="clock_changed",
                            revision=meta["revision"] + 1,
                        )
                    elif meta.get("operations_phase", "active") == "active":
                        phase = "tick"
                if phase == "tick":
                    self.tick()
                    self.phase_succeeded(phase, meta)
                if time.monotonic() - heartbeat >= 1:
                    phase = "heartbeat"
                    self.store.update(self.header, heartbeat_at=time.time())
                    self.store.update(self.header, last_clock=time.time())
                    self.phase_succeeded(phase, meta)
                    heartbeat = time.monotonic()
                    if self.spec.workspace_mode == "isolated" and meta.get("operations_phase", "active") == "active":
                        phase = "release_workspaces"
                        with self.lock:
                            self._release_finished_children()
                        self.phase_succeeded(phase, meta)
                self.error = None
            except Exception as error:
                self.error = type(error).__name__
                try:
                    self.report_failure("service", error, phase=phase)
                except Exception:
                    pass

    def recover_commands(self):
        with self.store.db.connection() as conn:
            rows = conn.execute(
                "SELECT value FROM records WHERE section='service_commands' AND owner=? AND json_extract(value,'$.result') IS NULL ORDER BY rowid LIMIT 16",
                ("service:" + self.id,),
            ).fetchall()
        for (raw,) in rows:
            value = json.loads(raw)
            try:
                self._external(value["method"], value["arguments"], value["request_id"])
            except Exception as error:
                key = request_key("command", self.id, value["request_id"])
                with self.store.db.write() as conn:
                    self.store.guard(conn, self.header)
                    current = self.store.db._get(conn, "service_commands", key)
                    self.store.db._put(
                        conn,
                        "service_commands",
                        key,
                        {
                            **current,
                            "result": {
                                **failure_fields(
                                    error,
                                    phase="command_recovery",
                                    operation=value["method"],
                                ),
                                "code": getattr(error, "code", "command_failed"),
                            },
                        },
                    )

    def child_for(self, work):
        workspace = Path(work.get("run_workspace") or self.spec.workspace)
        if workspace != Path(self.spec.workspace) and not is_owned_workspace(self.store.root, workspace):
            raise ValueError("Run workspace is outside its owner or is missing.")
        with self.lock:
            if str(workspace) not in self.children:
                if self.children_closing:
                    raise ValueError("Service Run workspaces are closing.")
                from homebrew_harness.api.core import Harness

                config = saved_config(self.store.get(self.id)["config"])
                with run_storage(self, work):
                    self.children[str(workspace)] = Harness(workdir=workspace, config=config)
            return self.children[str(workspace)]

    def _release_finished_children(self):
        # Called under the coordinator lock. Only inspect currently cached private
        # workspaces, including ones reopened by an offline query.
        root = self.store.root / ISOLATED_ROOT
        delivery = self.maintenance and self.maintenance.delivery
        for child in tuple(self.retiring_children):
            try:
                closed = child.close(0).resources_closed
            except Exception:
                continue  # Keep ownership and retry the close on the next heartbeat.
            if closed:
                self.retiring_children.remove(child)
        if len(self.children) <= 1 or (delivery and delivery.preparing):
            return
        terminal = {"cancelled", "completed", "delivered", "failed", "rejected"}
        if not delivery:
            terminal.add("review")
        for path, child in list(self.children.items()):
            workspace = Path(path)
            if not workspace.is_relative_to(root):
                continue
            try:
                identity = workspace.relative_to(root).parts[0]
                work = self.store.work(identity, self.id)
                if (work["state"] not in terminal
                        or (work.get("workspace_sync") or {}).get("state") in {"pending", "conflict"}):
                    continue
                if self.work_executions.pending_for(identity):
                    continue
                if any(not handle.workers.wait(0) for handle in child.runs.owned.values()):
                    continue
                if work.get("run_id") and work.get("run_workspace") == path:
                    run = child.run_store.get(work["run_id"])
                    if run["status"] not in TERMINAL or not run.get("finalized_at") or not run["cleanup_complete"]:
                        continue
                    handle = self.handles.get(run["id"])
                    if handle and not handle.workers.wait(0):
                        continue
                    self._forget_handle(run["id"])
                closed = child.close(0).resources_closed
            except Exception:
                continue  # Retry this workspace without delaying its siblings.
            if not closed:
                self.retiring_children.add(child)
            del self.children[path]

    def _handle(self, work):
        with self.lock:
            run_id = work["run_id"]
            handle = self.handles.get(run_id)
            if handle is None:
                handle = self.child_for(work).runs.get(run_id, control=True)
                self.handles[run_id] = handle
            self.current = handle
            return handle

    def _forget_handle(self, run_id):
        with self.lock:
            self.handles.pop(run_id, None)
            if self.current is not None and self.current.id == run_id:
                self.current = None

    def tick(self):
        # The coordinator is the only admitter. A concurrent tick must not
        # wait while holding the control lock during isolated preparation.
        if not self.tick_lock.acquire(blocking=False):
            return
        try:
            with self.lock:
                self._tick()
        finally:
            self.tick_lock.release()

    def _tick(self):
        meta = self.store.get(self.id)
        if meta["state"] in {"stopping", "stopped"} or meta.get("operations_phase", "active") != "active":
            return
        try:
            self.approval_review.tick()
            self.phase_succeeded("approval_review", meta)
        except Exception as error:
            self.report_failure("service", error, phase="approval_review")
        if meta["state"] == "running":
            self.store.poll_schedules(self.header)
        pending = self._pending_recovery(meta)
        from . import supervisor_coordination as coordination

        if self.spec.workspace_mode == "shared":
            work = pending or self.store.next_work(self.id)
            if not pending and work and work["state"] == "approved" and coordination.enabled(self):
                work = next(iter(coordination.ready(self)), None)
            if work is None:
                if meta.get("active_work"):
                    self.store.update(self.header, active_work=None, active_run=None, active_works=[])
            elif pending:
                self._prepare_recovery(pending)
            else:
                self._tick_work(meta, work)
            return

        if pending:
            self._prepare_recovery(pending)
        failures = {}

        def note_failure(work, error):
            failures[work["id"]] = error
            self.store.update_work(
                self.header, work["id"], **failure_fields(error, phase="work_tick", work_id=work["id"])
            )

        def advance(work, *, start_new=True):
            if work["id"] in failures:
                return False
            try:
                return self._tick_work(meta, work, start_new=start_new)
            except Exception as error:
                note_failure(work, error)
                return False

        for work in self.store.active_works(self.id):
            advance(work, start_new=False)

        live_works = self.store.active_works(self.id)
        if meta["state"] == "running":
            actively_running = self._active_slots(live_works, failures=failures, on_failure=note_failure)
            if actively_running < self.spec.max_concurrent_works:
                # A crash may leave the Work marked in_progress before its Run
                # ID was saved. Replay that launch before admitting new Work.
                for work in live_works:
                    if actively_running >= self.spec.max_concurrent_works:
                        break
                    if not work.get("run_id") and work["id"] not in failures:
                        started = advance(work)
                        if started or work["id"] in failures:
                            actively_running += 1
                live_works = self.store.active_works(self.id)

            # The Work queue limit already bounds outstanding Work. Waiting
            # Runs must not consume an additional admission quota.
            if actively_running < self.spec.max_concurrent_works:
                for work in coordination.ready(self):
                    if advance(work) or (
                        work["id"] in failures
                        and self.store.work(work["id"], self.id)["state"] == "in_progress"
                    ):
                        actively_running += 1
                    if actively_running >= self.spec.max_concurrent_works or not self._launching_allowed(self.store.get(self.id)):
                        break
        observed = self.store.get(self.id)
        if observed["state"] not in {"stopping", "stopped"} and observed.get("operations_phase", "active") == "active":
            self._publish_active_works(observed, self.store.active_works(self.id)[:self._active_summary_limit()])
        if failures:
            raise next(iter(failures.values()))

    def _active_slots(self, works, *, failures=(), on_failure=None):
        inactive = TERMINAL | {"waiting", "paused", "blocked"}
        occupied = 0
        for work in works:
            if work["id"] in failures:
                occupied += 1
            elif work.get("run_id"):
                try:
                    status = self.child_for(work).run_store.get(work["run_id"])["status"]
                    occupied += status not in inactive
                except Exception as error:
                    # Unknown native ownership is not a free execution slot.
                    if on_failure is not None:
                        on_failure(work, error)
                    occupied += 1
        return occupied

    def _active_summary_limit(self):
        # Keep the persisted status projection bounded independently of admission.
        return min(self.spec.queue_limit, max(self.spec.max_concurrent_works * 4, 8))

    @staticmethod
    def _launching_allowed(meta):
        return meta["state"] == "running" and meta.get("operations_phase", "active") == "active"

    def _publish_active_works(self, meta, works):
        active = [{"work_id": w["id"], "run_id": w["run_id"], "state": w["state"]} for w in works]
        primary = active[0] if active else {}
        changes = dict(active_works=active, active_work=primary.get("work_id"), active_run=primary.get("run_id"))
        if any(meta.get(key) != value for key, value in changes.items()):
            self.store.update(self.header, **changes)

    def _pending_recovery(self, meta):
        # Applying an explicitly requested recovery is preparation, not normal
        # development admission. Paused/reviewed Work must still be reachable.
        if not self.maintenance or not self.maintenance.delivery or not self._launching_allowed(meta):
            return None
        from .job_contracts import work_context

        with self.store.db.connection() as conn:
            rows = conn.execute(
                "SELECT work.value FROM records AS work WHERE work.section='service_work' AND work.owner=? "
                "AND json_extract(work.value,'$.pause_requested')=1 "
                "AND coalesce(json_extract(work.value,'$.cancel_requested'),0)=0 "
                "AND json_extract(work.value,'$.recovery_plan.execute_requested')=1 "
                "AND json_extract(work.value,'$.recovery_plan.action') IS NOT NULL "
                "AND NOT EXISTS (SELECT 1 FROM records AS receipt WHERE receipt.section='executions' "
                "AND receipt.key=json_extract(work.value,'$.recovery_plan.execution_id')) ORDER BY work.rowid",
                ("service:" + self.id,),
            )
            for raw, in rows:
                work = json.loads(raw)
                plan = work["recovery_plan"]
                if (plan.get("execution_revision", work["revision"]) == work["revision"]
                        and plan["job_id"] == (work.get("recovery_request") or {}).get("job_id")
                        and self.maintenance.store.valid_authority(work)
                        and plan["basis"] == fingerprint(work_context(self.maintenance.store, work, conn))):
                    return work
        return None

    def _prepare_recovery(self, work):
        from .work_control import command

        plan = work["recovery_plan"]
        request_id = "apply-recovery-" + plan["job_id"]
        execution_id = self.work_executions.identity(work["id"], request_id)
        with self.store.db.write() as conn:
            meta = self.store.guard(conn, self.header)
            current = self.store.db._get(conn, "service_work", work["id"])
            if (not self._launching_allowed(meta) or current["revision"] != work["revision"]
                    or current["recovery_plan"] != plan or current.get("cancel_requested")
                    or not current.get("pause_requested") or not self.maintenance.store.valid_authority(current)
                    or plan.get("execution_id") not in (None, execution_id)
                    or self.store.db._get(conn, "executions", execution_id) is not None):
                return
            current["recovery_plan"].update(execution_id=execution_id, execution_revision=work["revision"])
            self.store.db._put(conn, "service_work", work["id"], current)
        command(
            self, "work_apply_recovery",
            {"id": work["id"], "revision": work["revision"], "job_id": plan["job_id"],
             "start": plan["action"].get("start", False),
             "execution": {"mode": "interactive", "wait_seconds": 0}},
            request_id,
        )

    def _bind_run(self, work, child, run_id):
        return self.store.update_work(
            self.header,
            work["id"],
            run_id=run_id,
            run_locations={**work.get("run_locations", {}), run_id: str(child.workdir)},
            error=None,
        )

    def _recover_run_link(self, work):
        if work.get("run_id") or work["state"] != "in_progress":
            return work
        from homebrew_harness.storage.api_state import stable_id

        child = self.child_for(work)
        key = stable_id("run", str(child.workdir), work["launch_id"])
        submission = child.store.get("api_submissions", key)
        # Native acceptance commits its own receipt before we can link the Run.
        # Recover that receipt even when paused, cancelled, or stopping; callers
        # apply the saved intent rather than starting a second Run.
        return self._bind_run(work, child, submission["id"]) if submission else work

    def _request_work_authority(self, conn, work):
        triage = work.get("triage")
        if triage and work.get("triage_revision") == work["requirements_revision"] and triage.get("scope"):
            self.maintenance.store.work_request(conn, work, triage)

    def _launch_state(self, meta, work):
        if work.get("cancel_requested"):
            return "cancelled"
        if not self._launching_allowed(meta) or work.get("pause_requested"):
            return "approved"
        if self.maintenance and not self.maintenance.store.valid_authority(work):
            return "proposed"
        return "in_progress"

    def _set_launch_state(self, conn, work, state):
        changes = {"state": state}
        if state == "proposed":
            self._request_work_authority(conn, work)
            changes["error"] = "authority_required"
        if any(work.get(key) != value for key, value in changes.items()):
            work.update(changes, revision=work["revision"] + 1)
            self.store.db._put(conn, "service_work", work["id"], work)

    def _admit_run(self, work, *, child=None):
        """Validate the prepared revision and slot immediately before submission."""
        with self.store.db.write() as conn:
            meta = self.store.guard(conn, self.header)
            current = self.store.db._get(conn, "service_work", work["id"])
            if current["revision"] != work["revision"] or current.get("run_id"):
                return None
            if current["state"] not in {"approved", "in_progress"}:
                return None
            if child is not None and str(child.workdir) != (current.get("run_workspace") or self.spec.workspace):
                return None
            # The isolated checkout can release the control lock between
            # ready-list selection and native admission.
            from .supervisor_coordination import directive
            if (directive(self, conn, current) or {}).get("kind") == "defer":
                return None
            state = self._launch_state(meta, current)
            if state == "in_progress" and self.spec.workspace_mode == "isolated":
                # A paused Run can be resumed while isolated checkout releases
                # the control lock. The ready-list count cannot admit this Run.
                active = self.store.active_works(self.id, connection=conn)
                if self._active_slots(active) >= self.spec.max_concurrent_works:
                    return None
            self._set_launch_state(conn, current, state)
            return current if state == "in_progress" else None

    def _prepare_isolated_launch(self, work):
        # The tick lock keeps admission serial, while controls can interleave
        # with the slow checkout. Provisioning publishes only its input revision.
        self.lock.release()
        try:
            return prepare_work_workspace(self, work)
        finally:
            self.lock.acquire()

    def _start_prepared_run(self, meta, work, child):
        from homebrew_harness.execution.providers.backends import backend_scope
        from homebrew_harness.runs.spec import RunSpec

        with self.transition_lock:
            work = self._admit_run(work, child=child)
            if work is None:
                return None

            def accept_guard():
                latest = self.store.get(self.id)
                current = self.store.work(work["id"], self.id)
                if (
                    current["revision"] != work["revision"]
                    or current.get("run_id")
                    or self._launch_state(latest, current) != "in_progress"
                ):
                    raise _RunAdmissionChanged()

            try:
                with backend_scope(meta["binding"]):
                    handle = child.runs.start(
                        RunSpec(**work["run_spec"]),
                        request_id=work["launch_id"],
                        _accept_guard=accept_guard,
                        **({"_coding_resources": meta["binding"]["coding_resources"]}
                           if self.spec.preset == "self_maintenance" else {}),
                    )
            except _RunAdmissionChanged:
                # The native transaction did not accept a Run. Release our
                # admission, without replacing a newer launch or Work state.
                with self.store.db.write() as conn:
                    latest = self.store.guard(conn, self.header)
                    current = self.store.db._get(conn, "service_work", work["id"])
                    if (
                        current["launch_id"] == work["launch_id"]
                        and current["state"] == "in_progress"
                        and not current.get("run_id")
                    ):
                        state = self._launch_state(latest, current)
                        self._set_launch_state(conn, current, "approved" if state == "in_progress" else state)
                return None
            except Exception as error:
                # Native acceptance might have persisted before raising. Bind
                # only our exact submission, never an unrelated workspace Run.
                work = self._recover_run_link(work)
                if work.get("run_id"):
                    return work
                busy = False
                db = child.store.backend()
                if db.exists():
                    with db.connection() as conn:
                        busy = conn.execute(
                            "SELECT 1 FROM records WHERE section='runs' AND "
                            "(json_extract(value,'$.status') NOT IN ('completed','failed','cancelled') "
                            "OR json_extract(value,'$.finalized_at') IS NULL) LIMIT 1"
                        ).fetchone() is not None
                failure = failure_fields(error, phase="run_start")
                if busy:
                    failure["error"] = "workspace_busy"
                self.store.update_work(
                    self.header, work["id"], state="approved" if busy else "failed", **failure,
                )
                return None
            return self._bind_run(work, child, handle.id)

    def _tick_work(self, meta, work, *, start_new=True):
        """Supervise one Work; return True only when this tick starts its Run."""
        work = self.store.work(work["id"], self.id)
        if start_new and not work.get("run_id") and work["state"] not in {"approved", "in_progress"}:
            return False
        work = self._recover_run_link(work)
        if not work.get("run_id") and work.get("cancel_requested"):
            self.store.update_work(self.header, work["id"], state="cancelled")
            return False
        started = False
        if self.maintenance is not None:
            from .work_progress import import_run, route, install_context

            if work.get("run_id"):
                native = self.child_for(work).run_store.get(work["run_id"])
                import_run(self, work, native)
                work = self.store.work(work["id"], self.id)
            if not (work.get("run_id") and work.get("cancel_requested")) and route(self, work):
                if work.get("run_id"):
                    latest = self.store.work(work["id"], self.id)
                    if latest["state"] != "in_progress":
                        self._forget_handle(work["run_id"])
                return False
            install_context(self, work)
        if (self.maintenance is not None and not work.get("cancel_requested")
                and not self.maintenance.store.valid_authority(work)):
            with self.store.db.write() as conn:
                self.store.guard(conn, self.header)
                self._request_work_authority(conn, work)
            if work["run_id"] and work["state"] == "in_progress":
                work = self.store.update_work(
                    self.header,
                    work["id"],
                    pause_requested=True,
                    error="authority_required",
                )
            else:
                self.store.update_work(
                    self.header,
                    work["id"],
                    state="proposed",
                    error="authority_required",
                )
                return False
        if not work["run_id"]:
            if (
                not start_new
                or not self._launching_allowed(self.store.get(self.id))
                or work.get("pause_requested")
                or work.get("cancel_requested")
            ):
                return False
            shared_mode = self.spec.workspace_mode == "shared"
            fresh_isolated = not shared_mode and not work.get("run_workspace")
            uses_shared = not fresh_isolated and Path(
                work.get("run_workspace") or self.spec.workspace
            ) == Path(self.spec.workspace)
            if uses_shared and self.audit_preparing:
                return False
            delivery = self.maintenance and self.maintenance.delivery
            if uses_shared and delivery and delivery.has_pending_sync():
                return False
            if meta["binding"]["runtime"] != runtime_binding():
                raise ValueError(
                    "Installed service runtime changed; restart with its pinned version."
                )
            if (shared_mode or uses_shared) and delivery and delivery.preparing:
                return False
            if fresh_isolated:
                try:
                    work = self._prepare_isolated_launch(work)
                except Exception:
                    current = self.store.work(work["id"], self.id)
                    if current["revision"] != work["revision"] or not self._launching_allowed(self.store.get(self.id)):
                        return False
                    raise
            current = self.store.work(work["id"], self.id)
            if current["revision"] != work["revision"] or not self._launching_allowed(self.store.get(self.id)):
                return False
            work = current
            child = self.child_for(work)
            if delivery:
                try:
                    work = delivery.baseline(work, child)
                except ValueError:
                    if self.store.work(work["id"], self.id)["revision"] != work["revision"]:
                        return False
                    raise
            if self.maintenance:
                from .requirements import install

                install(self.maintenance.store, work, child.workdir)
            work = self._start_prepared_run(meta, work, child)
            if work is None:
                return False
            started = True
        else:
            child = self.child_for(work)
        handle = self._handle(work)
        state = child.run_store.get(handle.id)
        if self.spec.workspace_mode == "shared":
            self._publish_active_works(meta, [work])
        controls = child.store.get("run_controls", handle.id, {})
        status = state["status"]
        if work.get("cancel_requested") and status not in TERMINAL:
            self._cancel_run(child, handle)
        elif meta["state"] == "paused" or work.get("pause_requested"):
            if status not in TERMINAL | {"paused", "blocked"}:
                self._pause_run(work, child, handle, service_paused=meta["state"] == "paused")
                # A recovered waiting Run can have persisted pause intent but
                # no live supervisor left to carry it through cleanup.
                if handle.workers.wait(0):
                    handle.supervise()
        elif work.get("service_paused"):
            if status == "paused" and state["cleanup_complete"]:
                handle.resume()
                self.store.update_work(self.header, work["id"], service_paused=False)
            elif status not in TERMINAL | {"paused", "blocked"} and controls.get("action") != "pause":
                self.store.update_work(self.header, work["id"], service_paused=False)
        elif status not in TERMINAL | {"paused", "blocked"}:
            if handle.workers.wait(0):
                handle.supervise()
        snapshot = handle.snapshot()
        if status in TERMINAL:
            latest = child.run_store.get(handle.id)
            if latest["cleanup_complete"] and latest.get("finalized_at"):
                outcome = latest.get("last_outcome") or {}
                stale_requirements = self.maintenance is not None and (
                    work.get("review_required")
                    or (work.get("authority") or {}).get("requirements_revision")
                    != work["requirements_revision"]
                )
                completed_state = (
                    "review" if latest["status"] == "completed" else latest["status"]
                )
                verification = {}
                if self.maintenance is not None:
                    from .evidence import collect

                    verification = {"verification": collect(self, work)}
                    if latest["status"] == "completed" and not stale_requirements:
                        from .work_progress import import_run

                        import_run(self, work, latest)
                        work = self.store.work(work["id"], self.id)
                if stale_requirements:
                    disposition = (
                        (work.get("triage") or {}).get("disposition")
                        if work.get("triage_revision") == work["requirements_revision"]
                        else None
                    )
                    completed_state = {
                        "accept": "proposed",
                        "decide": "proposed",
                        "needs_info": "needs_info",
                        "defer": "deferred",
                        "reject": "rejected",
                        "merge": "merged",
                    }.get(disposition, "new")
                self.store.update_work(
                    self.header,
                    work["id"],
                    state=completed_state,
                    error=(
                        "requirements_changed"
                        if stale_requirements
                        else (
                            outcome.get("reason_code")
                            if latest["status"] != "completed"
                            else None
                        )
                    ),
                    result=outcome,
                    clear_result=bool(stale_requirements),
                    **verification,
                )
                if work.get("job"):
                    with self.store.db.write() as conn:
                        self.store.guard(conn, self.header)
                        job = self.store.db._get(conn, "service_jobs", work["job"])
                        job["last_completed"] = time.time()
                        self.store.db._put(conn, "service_jobs", work["job"], job)
                if self.maintenance is not None:
                    with self.store.db.write() as conn:
                        self.maintenance.store.changed(conn, work["id"])
                if (
                    self.maintenance
                    and self.maintenance.delivery
                    and completed_state == "review"
                ):
                    with self.store.db.write() as conn:
                        self.maintenance.delivery.store.create(
                            conn, self.store.work(work["id"], self.id)
                        )
                self._forget_handle(handle.id)
            elif handle.workers.wait(0):
                handle.supervise()
        if snapshot.reason:
            self.store.update(self.header, error=None)
        return started

    def _pause_run(self, work, child, handle, *, service_paused):
        if service_paused and not work.get("pause_requested"):
            self.store.update_work(self.header, work["id"], service_paused=True)
        if child.store.get("run_controls", handle.id, {}).get("action") != "pause":
            try:
                handle.pause()
            except ValueError:
                # The native worker can complete between our read and the pause.
                if child.run_store.get(handle.id)["status"] not in TERMINAL:
                    raise

    def _cancel_run(self, child, handle):
        if child.store.get("run_controls", handle.id, {}).get("action") != "cancel":
            try:
                handle.cancel()
            except ValueError:
                if child.run_store.get(handle.id)["status"] not in TERMINAL:
                    raise
        if not handle.owned:
            # cancel() may start cleanup on a recovered handle without
            # registering it among the child Harness's owned handles.
            handle.supervise()

    def _drain_run(self, work):
        work = self._recover_run_link(work)
        if not work.get("run_id"):
            if work.get("cancel_requested"):
                self.store.update_work(self.header, work["id"], state="cancelled")
            return
        child = self.child_for(work)
        handle = self._handle(work)
        native = child.run_store.get(handle.id)
        if native["status"] not in TERMINAL:
            if work.get("cancel_requested"):
                self._cancel_run(child, handle)
            elif native["status"] not in {"paused", "blocked"}:
                self._pause_run(work, child, handle, service_paused=True)
            native = child.run_store.get(handle.id)
        needs_supervision = (
            native["status"] not in TERMINAL | {"paused", "blocked"}
            or not native.get("cleanup_complete")
            or (native["status"] in TERMINAL and not native.get("finalized_at"))
        )
        if needs_supervision and handle.workers.wait(0):
            handle.supervise()

    def _pause_active_runs(self):
        """Signal every Work even if one workspace cannot be drained safely."""
        first_error = None
        for work in self.store.active_works(self.id):
            try:
                self._drain_run(work)
            except Exception as error:
                if first_error is None:
                    first_error = error
                self.store.update_work(
                    self.header, work["id"], **failure_fields(error, phase="run_drain"),
                )
        if first_error is not None:
            raise first_error

    def _settle_drained_runs(self):
        """Publish completed outcomes without starting another native writer."""
        meta = self.store.get(self.id)
        for work in self.store.active_works(self.id):
            if work.get("run_id"):
                native = self.child_for(work).run_store.get(work["run_id"])
                if native["status"] in TERMINAL and native.get("finalized_at") and native["cleanup_complete"]:
                    self._tick_work(meta, work, start_new=False)
        works = self.store.active_works(self.id)
        self._publish_active_works(self.store.get(self.id), works[:self._active_summary_limit()])

    def work_snapshot(self, identity):
        work = self.store.work(identity, self.id)
        work = self.store.summary(work)
        if self.maintenance:
            from .work_progress import view

            work["progress"] = view(self, self.store.work(identity, self.id))
        if work["run_id"] and work.get("run_workspace") not in work.get("retired_workspaces", ()):
            work = {
                **work,
                "execution": self.child_for(work)
                .runs.get(work["run_id"])
                .snapshot()
                .data(),
            }
        return work

    def requests(self, work_id=None):
        return self.requests_with_work(work_id)[0]

    def requests_with_work(self, work_id=None):
        native, run_works = self.native_requests(work_id)
        business = self.maintenance.requests(work_id) if self.maintenance else []
        return [*business, *native], run_works

    def native_requests(self, work_id=None, *, unavailable=None, timestamps=None,
                        active_works=None, run_states=None):
        if active_works is not None:
            works = active_works
        elif work_id is not None:
            works = [self.store.work(work_id, self.id)]
        elif self.spec.workspace_mode == "isolated":
            works = self.store.active_works(self.id)
        else:
            work = self.store.next_work(self.id)
            works = [work] if work else []
        requests = []
        run_works = {}
        for work in works:
            run_id = work.get("run_id")
            if (
                not run_id
                or work.get("run_workspace") in work.get("retired_workspaces", ())
            ):
                continue
            try:
                child = self.child_for(work)
                if run_states is not None:
                    run = child.run_store.get(run_id)
                    run_states[run_id] = {k: run.get(k) for k in ("status", "model_blocker", "cleanup_complete")}
                rows = child.requests.list(target=ExecutionRef("run", run_id))
                if timestamps is not None:
                    for row in rows:
                        raw = child.run_store.runtime.get("run_requests", row.ref.id) or {}
                        timestamps[row.ref.id] = raw.get("created_at")
                requests.extend(row.data() for row in rows)
                run_works[run_id] = work
            except Exception:
                if work_id is not None or (unavailable is None and self.spec.workspace_mode != "isolated"):
                    raise
                if unavailable is not None:
                    unavailable.append(work["id"])
        return requests, run_works

    def _local(self, method, payload, request_id):
        def apply(conn):
            meta = self.store.guard(conn, self.header)
            if method == "submit":
                if meta["state"] in {"stopped", "stopping"}:
                    raise ValueError("Service is stopping; no new work is accepted.")
                work = self.store.enqueue(
                    conn,
                    self.id,
                    payload["text"],
                    request_id,
                    payload.get("goal"),
                    payload.get("priority", 0),
                )
                if self.maintenance is not None:
                    work.update(
                        state="new",
                        events=[],
                        run_history=[],
                        triage=None,
                        authority=None,
                    )
                    self.store.db._put(conn, "service_work", work["id"], work)
                    self.maintenance.store.job(
                        conn, "triage", work["id"], 0, {}, work["id"] + ":0"
                    )
                    self.maintenance.store.changed(conn, work["id"])
                return {"id": work["id"], "accepted": True, "request_id": request_id}
            if method == "focus":
                from .spec import NAME

                context = payload["context"]
                if not isinstance(context, str) or not NAME.fullmatch(context):
                    raise ValueError("Invalid control context.")
                work = (
                    self.store.db._get(conn, "service_work", payload["id"])
                    if payload.get("id")
                    else None
                )
                if payload.get("id") and (
                    not work
                    or work["service_id"] != self.id
                    or work["revision"] != payload["revision"]
                ):
                    raise ValueError("Work focus changed; refresh its snapshot.")
                focus = {
                    "work_id": work["id"] if work else None,
                    "revision": work["revision"] if work else None,
                    "requirements_revision": (
                        work["requirements_revision"] if work else None
                    ),
                    "checkpoint": "service:" + self.id,
                }
                self.store.db._put(
                    conn, "service_focus", self.id + ":" + context, focus
                )
                return focus
            expected = payload.get("revision")
            if type(expected) is not int or expected != meta["revision"]:
                raise ValueError("Service revision changed; refresh its snapshot.")
            if method == "pause":
                if payload.get("scope") not in {"all", "execution"}:
                    raise ValueError("Pause scope must be all or execution.")
                meta.update(state="paused", scope=payload["scope"])
                if payload["scope"] == "all" and self.maintenance:
                    rows = conn.execute(
                        "SELECT value FROM records WHERE section='service_jobs_model' AND owner=? AND json_extract(value,'$.state')='running'",
                        ("service:" + self.id,),
                    ).fetchall()
                    for (raw,) in rows:
                        job = json.loads(raw)
                        job.update(pause_requested=True, paused_by_service=True)
                        self.store.db._put(conn, "service_jobs_model", job["id"], job)
            elif method == "resume":
                if self.maintenance is not None and self.maintenance.finished.is_set():
                    raise ValueError(
                        "Maintenance worker stopped; stop and restart the service to recover it."
                    )
                if meta["state"] == "stopping":
                    raise ValueError("Service is still closing.")
                meta.update(
                    state="running",
                    scope="execution",
                    last_clock=time.time(),
                    error=None,
                )
                rows = conn.execute(
                    "SELECT value FROM records WHERE section='service_jobs_model' AND owner=? AND json_extract(value,'$.paused_by_service')=1 AND json_extract(value,'$.state')='paused'",
                    ("service:" + self.id,),
                ).fetchall()
                for (raw,) in rows:
                    job = json.loads(raw)
                    job.update(
                        pause_requested=False,
                        paused_by_service=False,
                        state="queued",
                        next_attempt=0,
                    )
                    self.store.db._put(conn, "service_jobs_model", job["id"], job)
            elif method == "stop":
                meta.update(state="stopping", scope="all")
            else:
                raise ValueError("Unknown local service command.")
            meta["revision"] += 1
            self.store.db._put(conn, "service_meta", self.id, meta)
            return {
                "id": self.id,
                "accepted": True,
                "revision": meta["revision"],
                "request_id": request_id,
            }

        with self.transition_lock if method == "stop" else nullcontext():
            result = self.store.command(self.header, method, payload, request_id, apply)
        # Do not acquire execution-manager locks while holding a database write:
        # a concurrently recovering manager may need the same database.
        if method == "pause" and payload.get("scope") == "all" and self.maintenance:
            for manager in self.work_executions.manager_snapshot():
                for event in tuple(manager.cancel.values()):
                    event.set()
        return result

    def _external(self, method, payload, request_id):
        key = request_key("command", self.id, request_id)
        signature = fingerprint([method, payload])
        with self.store.db.write() as conn:
            meta = self.store.guard(conn, self.header)
            prior = self.store.db._get(conn, "service_commands", key)
            if prior:
                if prior["payload"] != signature:
                    raise ValueError("Control request_id has another payload.")
                if prior.get("result") is not None:
                    if "error" in prior["result"]:
                        raise SDKError(
                            "Saved command failed (" + prior["result"]["error"] + ").",
                            code=prior["result"].get("code", "command_failed"),
                        )
                    return prior["result"]
                target = prior["target"]
            else:
                if meta["state"] == "stopping":
                    raise ValueError("Service is stopping.")
                if method == "decide":
                    ref = payload["ref"]
                    rid = ref["target"]["id"]
                    row = conn.execute(
                        "SELECT value FROM records WHERE section='service_work' AND owner=? AND json_extract(value,'$.run_id')=? LIMIT 1",
                        ("service:" + self.id, rid),
                    ).fetchone()
                    if not row or ref["target"]["kind"] != "run" or not ref["durable"]:
                        raise ValueError("Request belongs to another service.")
                    target = json.loads(row[0])
                else:
                    target = self.store.db._get(conn, "service_work", payload["id"])
                    if not target or target["service_id"] != self.id:
                        raise ValueError("Work item belongs to another service.")
                    if (
                        type(payload.get("revision")) is not int
                        or target["revision"] != payload["revision"]
                    ):
                        raise ValueError("Work revision changed; refresh its snapshot.")
                prior = {
                    "service_id": self.id,
                    "method": method,
                    "payload": signature,
                    "arguments": payload,
                    "request_id": request_id,
                    "target": target,
                    "result": None,
                    "checkpoint": "service:" + self.id,
                }
                self.store.db._put(conn, "service_commands", key, prior)
        target = self._recover_run_link(self.store.work(target["id"], self.id))
        if not target["run_id"]:
            if method not in {
                "work_cancel",
                "work_pause",
                "work_resume",
                "work_context",
            }:
                raise ValueError("Work has no native execution yet.")
            changes = (
                {
                    "execution_context": [
                        *target.get("execution_context", []),
                        payload["text"],
                    ]
                }
                if method == "work_context"
                else (
                    {"cancel_requested": True, "state": "cancelled"}
                    if method == "work_cancel"
                    else {"pause_requested": method == "work_pause"}
                )
            )
            result = {"id": target["id"], "accepted": True, "request_id": request_id}
        else:
            handle = self._handle(target)
            state = handle.snapshot().state
            changes = {}
            if method == "work_cancel":
                if state not in TERMINAL:
                    self._cancel_run(self.child_for(target), handle)
                changes = {"cancel_requested": True}
            elif method == "work_pause":
                if state not in {"completed", "cancelled", "failed", "paused"}:
                    handle.pause()
                changes = {"pause_requested": True}
            elif method == "work_retry":
                if (
                    self.maintenance is not None
                    and not self.maintenance.store.valid_authority(target)
                ):
                    raise ValueError(
                        "Renew current work authority before retrying execution."
                    )
                if self.store.get(self.id)["state"] != "running":
                    raise ValueError("Resume the service before retrying a Run.")
                authority = target.get("authority") or {}
                handle.retry(
                    seconds=payload.get("seconds"),
                    expires_at=authority.get("expires_at"),
                    request_id="service-retry-" + key,
                )
                changes = {
                    "pause_requested": False,
                    "service_paused": False,
                    "error": None,
                }
            elif method == "work_resume":
                from .work_progress import current, route

                progress = current(self, target) if self.maintenance else None
                candidate = (
                    self.maintenance.store.get("changesets", target["changeset_id"])
                    if self.maintenance and target.get("changeset_id")
                    else None
                )
                delivery_stage = bool(
                    candidate
                    and candidate.get("run_id") == target.get("run_id")
                    and candidate["requirements_revision"]
                    == target["requirements_revision"]
                    and self.maintenance.delivery.store.policy_matches(candidate)
                    or progress
                    and progress["complete"]
                )
                if self.store.get(self.id)["state"] != "running":
                    raise ValueError("Resume the service before resuming Work.")
                if delivery_stage:
                    if (target.get("authority") or {}).get("revoked"):
                        raise ValueError("Work authority was explicitly revoked.")
                    route(self, {**target, "pause_requested": False})
                else:
                    if self.maintenance and not self.maintenance.store.valid_authority(
                        target
                    ):
                        raise ValueError(
                            "Renew current work authority before resuming execution."
                        )
                    if state not in TERMINAL:
                        controls = self.child_for(target).store.get("run_controls", handle.id, {})
                        if state in {"paused", "blocked"} or controls.get("action") == "pause":
                            # A recovered waiting Run may still have the old
                            # pause intent even though it never became paused.
                            handle.resume()
                        else:
                            handle.supervise()
                changes = {"pause_requested": False, "service_paused": False}
            elif method in {"steer", "interrupt", "work_context"}:
                if method == "work_context":
                    if state not in {"completed", "cancelled", "failed"}:
                        handle.steer(
                            payload["text"], request_id="service-context-" + key
                        )
                    changes = {
                        "execution_context": [
                            *target.get("execution_context", []),
                            payload["text"],
                        ]
                    }
                else:
                    getattr(handle, method)(
                        payload["text"], request_id="service-control-" + key
                    )
                    changes = {
                        "amendments": [*target.get("amendments", []), payload["text"]],
                        "requirements_revision": target["requirements_revision"] + 1,
                    }
                if method != "work_context" and self.maintenance is not None:
                    authority = dict(target.get("authority") or {})
                    if authority:
                        authority["requirements_revision"] = changes[
                            "requirements_revision"
                        ]
                        changes["authority"] = authority
                    changes["triage_revision"] = changes["requirements_revision"]
            elif method == "decide":
                ref = payload["ref"]
                reference = RequestRef(
                    ref["id"],
                    ref["revision"],
                    ExecutionRef(**ref["target"]),
                    ref["durable"],
                )
                if reference.target.owner_id not in {None, self.id}:
                    raise ValueError("Request belongs to another service owner.")
                reference = RequestRef(
                    ref["id"],
                    ref["revision"],
                    ExecutionRef("run", ref["target"]["id"]),
                    ref["durable"],
                )
                action = payload["decision"]
                if action not in {"approve", "deny", "answer", "renew_tests"}:
                    raise ValueError("Invalid decision type.")
                arguments = {
                    k: payload[k] for k in ("text", "runs", "seconds") if k in payload
                }
                result = getattr(self.child_for(target).requests, action)(
                    reference, decision_id="service-control-" + key, **arguments
                )
            else:
                raise ValueError("Unknown work command.")
            if method != "decide":
                result = {
                    "id": target["id"],
                    "accepted": True,
                    "request_id": request_id,
                }
        with self.store.db.write() as conn:
            self.store.guard(conn, self.header)
            if changes:
                current = self.store.db._get(conn, "service_work", target["id"])
                self.store.db._put(
                    conn,
                    "service_work",
                    target["id"],
                    {**current, **changes, "revision": current["revision"] + 1},
                )
            if method == "work_cancel" and self.maintenance:
                self.maintenance.store.cancel_decisions(conn, target["id"])
            current = self.store.db._get(conn, "service_commands", key)
            self.store.db._put(
                conn, "service_commands", key, {**current, "result": result}
            )
        return result

    def dispatch(self, identity, method, payload, request_id=None):
        if identity != self.id:
            raise ValueError("Control command targets another service.")
        validate_method(method, payload)
        from .protocol import QUERY_METHODS

        if method not in QUERY_METHODS and self.operations.restoring:
            raise ValueError(
                "Restore commit is in progress; query its operation before retrying controls."
            )
        from .protocol import OPERATIONS_QUERIES, OPERATIONS_COMMANDS, QUERY_METHODS

        if method in OPERATIONS_QUERIES or method in OPERATIONS_COMMANDS:
            from .operations.controls import dispatch

            if method in OPERATIONS_QUERIES:
                return dispatch(self.operations, method, payload, request_id)
            with self.lock:
                if self.operations.restoring:
                    raise ValueError(
                        "Restore commit is in progress; retry controls after its receipt."
                    )
                return dispatch(self.operations, method, payload, request_id)
        if method == "notification_send":
            # Notification admission checks the phase after looking for a replay.
            return self.notifications.send(
                payload.get("force", False), request_id or "command_" + uuid.uuid4().hex
            )
        if (
            method not in QUERY_METHODS
            and method not in {"stop", "work_execution_stop", "service_execution_stop"}
            and self.store.get(self.id).get("operations_phase", "active") != "active"
        ):
            raise ValueError("Service is parked or draining; use operations controls.")
        if method == "notification_status":
            return self.notifications.status()
        if method in MAINTENANCE_COMMANDS or method in MAINTENANCE_QUERIES:
            if self.maintenance is None:
                raise ValueError("This service has no maintenance profile.")
            from .protocol import QUERY_METHODS

            from .slow_controls import METHODS

            if method in {"work_sources", "work_source_read", "work_source_compare"}:
                return self.maintenance.query(method, payload)
            if method in METHODS:
                return self.maintenance.command(method, payload, request_id)
            with self.lock:
                if (
                    method not in QUERY_METHODS
                    and self.store.get(self.id).get("operations_phase", "active")
                    != "active"
                ):
                    raise ValueError(
                        "Service is parked or draining; use operations controls."
                    )
                return (
                    self.maintenance.query(method, payload)
                    if method in QUERY_METHODS
                    else self.maintenance.command(method, payload, request_id)
                )
        from .protocol import SERVICE_EXECUTION_QUERIES, SERVICE_EXECUTION_COMMANDS

        if (
            method in SERVICE_EXECUTION_QUERIES
            or method in SERVICE_EXECUTION_COMMANDS
            or method.startswith("work_execution")
        ):
            from .work_executions import dispatch

            return dispatch(self, method, payload, request_id)
        with self.lock:
            if (
                method not in QUERY_METHODS
                and method not in {"stop", "work_execution_stop"}
                and self.store.get(self.id).get("operations_phase", "active")
                != "active"
            ):
                raise ValueError(
                    "Service is parked or draining; use operations controls."
                )
            if method == "snapshot":
                return self.snapshot()
            if method == "focus_get":
                return self.store.runtime.get(
                    "service_focus", self.id + ":" + payload["context"]
                )
            if method == "work_get":
                return self.work_snapshot(payload["id"])
            if method == "work_progress":
                from .work_progress import view

                return view(self, self.store.work(payload["id"], self.id))
            if method == "work_input":
                return self.store.input_page(
                    self.id,
                    payload["id"],
                    **{k: v for k, v in payload.items() if k != "id"},
                )
            if method == "work_list":
                return self.store.page(self.id, **payload)
            if method == "schedules":
                return self.store.page(self.id, section="service_jobs", **payload)
            if method == "requests":
                from .inbox import bounded_requests

                return bounded_requests(self.id, self.requests(payload.get("work_id")))
            if method == "service_inbox":
                from .inbox import build_inbox

                return build_inbox(self, **payload)
            if method == "receipt":
                receipt = self.store.receipt(self.id, payload["request_id"])
                if receipt and receipt["method"] == "inbox_decide":
                    from .inbox import fit_decision_receipt

                    return fit_decision_receipt(self.id, receipt)
                return receipt
            request_id = request_id or "command_" + uuid.uuid4().hex
            if method == "tick":
                return self.store.command(
                    self.header,
                    method,
                    payload,
                    request_id,
                    lambda conn: {
                        "accepted": True,
                        "request_id": request_id,
                        "triggers": self.store.poll_schedules(
                            self.header, connection=conn
                        ),
                    },
                )
            if method in {"submit", "pause", "resume", "stop", "focus"}:
                return self._local(method, payload, request_id)
            return self._external(method, payload, request_id)

    def close(self, timeout=0):
        with self.transition_lock:
            if self.finished.is_set():
                return self.snapshot()
            meta = self.store.get(self.id)
            if meta["state"] not in {"stopping", "stopped"}:
                self.store.update(
                    self.header,
                    state="stopping",
                    scope="all",
                    revision=meta["revision"] + 1,
                )
        self.closed = True
        self.approval_review.request_close()
        self.work_executions.request_close()
        self.next_close_retry = 0
        self.shutdown.request(self._finish_close, timeout)
        return self.snapshot()

    def _finish_close(self):
        meta = self.store.get(self.id)
        if (
            meta["state"] == "stopped"
            and meta["generation"] == self.header["generation"]
        ):
            self.workspace_lease.close()
            self.leases.close()
            self.finished.set()
            return
        self.notifications.close()
        self.operations.close()
        if self.approval_review.running:
            from homebrew_harness.runtime.runtime_control import ClosePending

            raise ClosePending("Approval review is still finishing.")
        self.approval_review.close()
        if self.maintenance is not None:
            self.maintenance.close()
        if not self.work_executions.wait_closed(1):
            from homebrew_harness.runtime.runtime_control import ClosePending

            raise ClosePending("Owned Work operations still need cleanup.")
        # Do not publish stopped while an isolated checkout can still write.
        with self.tick_lock, self.lock:
            if not self.children_closing:
                self._pause_active_runs()
                self.children_closing = True
            children = [*self.children.values(), *self.retiring_children]
            reports = [child.close(self.spec.shutdown_seconds) for child in children]
        for child, report in zip(children, reports):
            while not report.resources_closed:
                report = child.wait_closed(0.1)
                if child.shutdown.error:
                    raise SDKError(
                        "Native Run cleanup requires inspection or retry.",
                        code="cleanup_pending",
                    )
        if self.server_started:
            self.server.close()
        else:
            self.server.server_close()
            self.server.remove_descriptor()
        self.store.update(
            self.header,
            state="stopped",
            resources_closed=True,
            owner=None,
            pid=None,
            launch={
                "token": (self.store.get(self.id).get("launch") or {}).get("token"),
                "phase": "ended",
            },
            error=(
                self.start_error
                if all(report.persistence_ok for report in reports)
                else "persistence_failed"
            ),
        )
        self.workspace_lease.close()
        self.leases.close()
        self.finished.set()

    def wait_closed(self, timeout=5):
        return self.finished.wait(timeout)
