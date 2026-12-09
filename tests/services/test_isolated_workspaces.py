"""Opt-in workspace provisioning, delivery, restart, and service operations."""

import json
import os
import signal
import subprocess
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from examples.delivery_fixture import completion
from homebrew_harness import ServiceSpec
from homebrew_harness.contracts import SDKError
from homebrew_harness.configuration import DEFAULT_SHUTDOWN_SECONDS
from homebrew_harness.services.launcher import live
from homebrew_harness.services.operations.retention import roots
from homebrew_harness.services.operations.spec import validate as operations_spec
from homebrew_harness.services.spec import fingerprint, request_key
from homebrew_harness.services.work_workspaces import (
    is_isolated_workspace,
    is_owned_workspace,
    prepare_work_workspace,
)
from tests.runtime.test_interaction import eventually
from tests.services import test_operations as operations_fixture
from tests.services import test_runtime as runtime_fixture
from tests.services.delivery import test_flow as delivery_fixture
from tests.support.clients import call, reply
from tests.support.services import ready_service


def location(service, work):
    return Path(service.store.work(work.id)["run_workspace"])


def tool(name, arguments):
    return reply(calls=[call(name, name=name, arguments=json.dumps(arguments))])


def write(text, path="draft.txt"):
    return tool("write_file", {"path": path, "content": text})


ATTENTION = {"question": "Is the draft ready?", "reason": "Confirm", "impact": "Next step"}


class Gate:
    """Hold a background stage until the test has observed an overlap."""

    def __init__(self, label, seconds):
        self.label = label
        self.seconds = seconds
        self.entered = threading.Event()
        self.release = threading.Event()

    def hold(self):
        self.entered.set()
        if not self.release.wait(self.seconds):
            raise AssertionError(f"Test did not release {self.label}")


class WorkspaceTests(unittest.TestCase):
    setUp = runtime_fixture.ServiceRuntimeTests.setUp
    host = runtime_fixture.ServiceRuntimeTests.host
    spec = runtime_fixture.ServiceRuntimeTests.spec
    wait_operation = operations_fixture.OperationTests.wait_operation

    def start(self, host, **options):
        run_defaults = {"heartbeat_timeout": 60, "total_seconds": 180, **options.pop("run_defaults", {})}
        service = host.services.start(self.spec(workspace_mode="isolated", run_defaults=run_defaults, **options))
        self.addCleanup(lambda: (service.close(), self.assertTrue(service.wait_closed(45))))
        return service

    def pending_attention(self, work):
        def waiting():
            snapshot = work.snapshot()
            if snapshot.state == "waiting" and not snapshot.execution_pending:
                return next((r for r in work.requests() if r.kind == "attention" and r.state == "pending"), None)

        return self.wait_for_work(work, waiting)

    def wait_for_work(self, work, check=None):
        try:
            return eventually(check or (lambda: work.snapshot().state == "review"), 75)
        except AssertionError:
            self.fail(work.snapshot().data())

    def launch_detached(self, host, *args, **kwargs):
        # The detached launcher uses Python -I and ignores the test's PYTHONPATH.
        source = Path(__file__).resolve().parents[2] / "src"
        module = "homebrew_harness.services.launcher"
        bootstrap = (
            "import sys, runpy; "
            f"sys.path.insert(0, {str(source)!r}); "
            f"runpy.run_module({module!r}, run_name='__main__', alter_sys=True)"
        )
        popen = subprocess.Popen

        def from_worktree(argv, *args, **kwargs):
            if argv[1:5] == ["-I", "-B", "-m", module]:
                argv = [*argv[:3], "-c", bootstrap, *argv[5:]]
            return popen(argv, *args, **kwargs)

        with patch("homebrew_harness.services.launcher.subprocess.Popen", side_effect=from_worktree):
            service = host.services.start(*args, lifetime="detached", **kwargs)

        def stop():
            if live(self.control):
                host.services.get(service.id, control=True).stop()
                eventually(lambda: not live(self.control), 15)

        self.addCleanup(stop)
        return ready_service(service)

    def assert_queued_after_tick(self, service, work):
        # Give admission a complete turn while the test still holds every
        # occupied slot; a snapshot immediately after submit would not suffice.
        runtime = service.runtime
        with runtime.tick_lock, runtime.lock:
            runtime._tick()
            queued = service.store.work(work.id)
        self.assertEqual(queued["state"], "approved")
        self.assertIsNone(queued["run_id"])

    def test_unreadable_waiting_work_preserves_healthy_inbox_health_and_slot(self):
        host, _ = self.host([tool("request_attention", ATTENTION), tool("request_attention", ATTENTION),
                             reply("Healthy Work completed")])
        service = self.start(host, max_concurrent_works=2)
        broken = service.work.submit("Wait for the first answer")
        self.pending_attention(broken)
        healthy = service.work.submit("Wait for the second answer")
        request = self.pending_attention(healthy)
        runtime = service.runtime
        child_for = runtime.child_for

        def read(work):
            if work["id"] == broken.id:
                raise OSError("Workspace temporarily unavailable")
            return child_for(work)

        with patch.object(runtime, "child_for", side_effect=read):
            listing = service.inbox(limit=1)
            self.assertEqual([item["ref"]["id"] for item in listing["items"]], [request.ref.id])
            observed = service.health()
            self.assertTrue(observed["waiting_for_operator"])
            self.assertIn({"code": "native_requests_unavailable", "target": broken.id}, observed["issues"])
            self.assertEqual(runtime._active_slots(service.store.active_works(service.id)), 1)
            service.decide(request.ref, "answer", text="Continue", decision_id="healthy-answer")
            self.wait_for_work(healthy)
        self.assertEqual([item["work_id"] for item in service.inbox()["items"]], [broken.id])
        self.assertNotIn("native_requests_unavailable", [issue["code"] for issue in service.health()["issues"]])

    def test_finished_child_closes_sqlite_anchor_and_reopens_for_history(self):
        host, _ = self.host([tool("request_attention", ATTENTION), reply("Finished")])
        service = self.start(host)
        work = service.work.submit("Pause before completion")
        request = self.pending_attention(work)
        runtime = service.runtime
        row = service.store.work(work.id)
        path = row["run_workspace"]
        old = runtime.children[path]
        self.assertIsNotNone(old.run_store._anchor)
        with runtime.lock:
            runtime._release_finished_children()
            self.assertIs(runtime.children[path], old)
        host.requests.answer(request.ref, text="Finish", decision_id="finish-child")
        eventually(lambda: service.store.work(work.id)["state"] == "review" and path not in runtime.children, 30)
        self.assertTrue(old.wait_closed(5).resources_closed)
        self.assertIsNone(old.run_store._anchor)
        with runtime.lock:
            self.assertEqual(work.result().text, "Finished")
            self.assertIsNot(runtime.child_for(row), old)
            self.assertIs(runtime.children[str(runtime.child.workdir)], runtime.child)

    def test_unreadable_finished_child_does_not_block_sibling_release(self):
        host, _ = self.host([reply("First"), reply("Second")])
        service = self.start(host)
        runtime = service.runtime
        works = [service.work.submit(prompt) for prompt in ("First", "Second")]
        for work in works:
            self.wait_for_work(work)
        eventually(lambda: len(runtime.children) == 1, 15)
        with runtime.lock:
            broken, healthy = [runtime.child_for(service.store.work(w.id)) for w in works]
            with patch.object(broken.run_store, "get", side_effect=OSError("Unreadable Run")):
                runtime._release_finished_children()
                self.assertIn(str(broken.workdir), runtime.children)
                self.assertNotIn(str(healthy.workdir), runtime.children)
            runtime._release_finished_children()
            self.assertNotIn(str(broken.workdir), runtime.children)

    def test_waiting_shared_work_keeps_the_next_work_queued(self):
        host, _ = self.host([
            tool("request_attention", ATTENTION), reply("First completed"), reply("Second completed"),
        ])
        service = host.services.start(self.spec(run_defaults={
            "total_seconds": 150, "episode_model_calls": 5, "heartbeat_timeout": 30,
        }))
        self.addCleanup(lambda: (service.close(), service.wait_closed(15)))
        first = service.work.submit("Ask before continuing in the shared workspace")
        request = self.pending_attention(first)
        eventually(lambda: first.snapshot().state == "waiting", 20)
        second = service.work.submit("Run in the shared workspace after the first Work")
        self.assert_queued_after_tick(service, second)
        self.assertEqual([r.ref for r in service.requests()], [request.ref])

        host.requests.answer(request.ref, text="Continue the first Work", decision_id="finish-first")
        self.wait_for_work(first)
        self.wait_for_work(second)
        self.assertEqual(first.result().text, "First completed")
        self.assertEqual(second.result().text, "Second completed")
        for work in (first, second):
            self.assertIsNone(service.store.work(work.id).get("run_workspace"))

    def test_isolated_concurrency_cap_queues_the_third_work(self):
        host, model = self.host([])
        service = self.start(host, max_concurrent_works=2, run_defaults={
            "total_seconds": 120, "request_seconds": 60,
        })

        def gated_reply(text):
            gate = Gate(text, 60)
            self.addCleanup(gate.release.set)

            def respond(_request):
                gate.hold()
                return reply(text).model_dump(exclude_none=True)

            model.responses.append(respond)
            return gate

        first_gate = gated_reply("First completed")
        second_gate = gated_reply("Second completed")
        model.responses.append(reply("Third completed").model_dump(exclude_none=True))
        first = service.work.submit("Run the first Work")
        self.assertTrue(first_gate.entered.wait(20), "first Work did not call the model")
        second = service.work.submit("Run the second Work")
        self.assertTrue(second_gate.entered.wait(20), "second Work did not overlap the first")
        third = service.work.submit("Run the third Work once a slot opens")
        self.assert_queued_after_tick(service, third)

        first_gate.release.set()
        eventually(lambda: first.snapshot().state == "review", 20)
        eventually(lambda: third.snapshot().state == "review", 20)
        self.assertEqual(third.result().text, "Third completed")
        self.assertEqual(second.snapshot().state, "running")

        second_gate.release.set()
        eventually(lambda: second.snapshot().state == "review", 20)
        self.assertEqual(second.result().text, "Second completed")

    def test_failed_workspace_preparation_does_not_block_ready_work(self):
        host, _ = self.host([reply("Healthy Work completed")])
        service = self.start(host, run_defaults={"total_seconds": 120})

        def fail_first(runtime, work):
            if work["prompt"] == "Unavailable workspace":
                raise ValueError("Test checkout is unavailable.")
            return prepare_work_workspace(runtime, work)

        with patch("homebrew_harness.services.runtime.prepare_work_workspace", side_effect=fail_first):
            with service.runtime.lock:
                first = service.work.submit("Unavailable workspace", priority=100)
                second = service.work.submit("Healthy workspace")
            self.wait_for_work(second)
            self.assertEqual(second.result().text, "Healthy Work completed")
            self.assertEqual(first.snapshot().state, "approved")
            failure = service.store.work(first.id)["error_info"]
            self.assertEqual(failure["type"], "ValueError")
            self.assertEqual(failure["details"]["phase"], "work_tick")
            first.cancel()

    def test_native_start_failure_without_run_db_frees_slot(self):
        from homebrew_harness.api.runs import Runs

        host, _ = self.host([reply("The next Work completed")])
        service = self.start(host)
        start = Runs.start
        failed_workspaces = []

        def fail_before_db(runs, spec, **options):
            if spec.prompt == "Cannot start the Run":
                self.assertFalse(runs.core.store.backend().exists())
                failed_workspaces.append(runs.core.workdir)
                raise RuntimeError("Native start failed before database creation")
            return start(runs, spec, **options)

        with patch.object(Runs, "start", autospec=True, side_effect=fail_before_db):
            failed = service.work.submit("Cannot start the Run")
            self.wait_for_work(failed, lambda: failed.snapshot().state == "failed")
            following = service.work.submit("Can start")
            self.wait_for_work(following)
        row = service.store.work(failed.id)
        self.assertEqual(failed_workspaces, [Path(row["run_workspace"])])
        self.assertIsNone(row["run_id"])
        self.assertEqual(row["error"], "RuntimeError")
        self.assertEqual(row["error_info"]["details"]["phase"], "run_start")

    def test_controls_can_cancel_or_stop_during_isolated_preparation(self):
        from homebrew_harness.api.runs import Runs

        host, _ = self.host([])
        service = self.start(host)
        gates = {text: Gate(text, 30) for text in ("Cancel this checkout", "Stop during checkout")}

        def prepare(runtime, work):
            gates[work["prompt"]].hold()
            return prepare_work_workspace(runtime, work)

        with patch("homebrew_harness.services.runtime.prepare_work_workspace", side_effect=prepare), \
                patch.object(Runs, "start", side_effect=AssertionError("Run started after admission closed")) as start:
            try:
                cancelled = service.work.submit("Cancel this checkout")
                gate = gates["Cancel this checkout"]
                self.assertTrue(gate.entered.wait(10))
                cancelled.cancel()
                self.assertFalse(gate.release.is_set())
                gate.release.set()
                self.wait_for_work(cancelled, lambda: cancelled.snapshot().state == "cancelled")

                stopped = service.work.submit("Stop during checkout")
                gate = gates["Stop during checkout"]
                self.assertTrue(gate.entered.wait(10))
                service.stop()
                self.assertEqual(service.store.get(service.id)["state"], "stopping")
                gate.release.set()
                self.assertTrue(service.wait_closed(20))
            finally:
                for gate in gates.values():
                    gate.release.set()
            start.assert_not_called()
        for work in (cancelled, stopped):
            row = service.store.work(work.id)
            self.assertIsNone(row["run_id"])
            self.assertNotEqual(row["state"], "in_progress")

    def test_authority_is_rechecked_after_isolated_preparation(self):
        from homebrew_harness.api.runs import Runs

        proposal = {"disposition": "accept", "category": "bug", "scope": "code",
                    "reason": "Fixture defect", "plan": "Edit src/value.txt", "priority": 10}
        host, _ = self.host([tool("service_propose", {"proposal": json.dumps(proposal)}), reply("Recorded")])
        service = self.start(host, profile="repository_maintenance", maintenance={
            "auto_categories": ["bug"], "report_seconds": 3600, "authority_seconds": 120,
            "scopes": {"code": {"write_paths": ["src"], "tools": ["write_file"]}},
        })
        store = service.runtime.maintenance.store
        valid = store.valid_authority
        provisioned = threading.Event()

        def prepare(runtime, work):
            self.assertTrue(valid(work))
            prepared = prepare_work_workspace(runtime, work)
            provisioned.set()
            return prepared

        def authority(work):
            if provisioned.is_set() and work.get("authority"):
                work = {**work, "authority": {**work["authority"], "expires_at": time.time() - 1}}
            return valid(work)

        with patch.object(store, "valid_authority", side_effect=authority), \
                patch("homebrew_harness.services.runtime.prepare_work_workspace", side_effect=prepare), \
                patch.object(Runs, "start", side_effect=AssertionError("Expired authority launched a Run")) as start:
            work = service.work.submit("Fix the scoped value")
            self.wait_for_work(work, lambda: work.snapshot().state == "proposed" and provisioned.is_set())
            start.assert_not_called()
            row = service.store.work(work.id)
            self.assertIsNone(row["run_id"])
            self.assertEqual(row["error"], "authority_required")
            self.assertTrue(any(request.kind == "work_authority" for request in work.requests()))

    def test_authority_expiring_during_native_prepare_prevents_run_acceptance(self):
        from homebrew_harness.api.runs import Runs

        proposal = {"disposition": "accept", "category": "bug", "scope": "code",
                    "reason": "Fixture defect", "plan": "Edit src/value.txt", "priority": 10}
        host, _ = self.host([tool("service_propose", {"proposal": json.dumps(proposal)}), reply("Recorded")])
        service = self.start(host, profile="repository_maintenance", maintenance={
            "auto_categories": ["bug"], "report_seconds": 3600, "authority_seconds": 120,
            "scopes": {"code": {"write_paths": ["src"], "tools": ["write_file"]}},
        })
        runtime = service.runtime
        store = runtime.maintenance.store
        valid = store.valid_authority
        prepare = Runs.prepare
        expired = threading.Event()
        prompt = "Expire authority during native preflight"

        def preflight(runs, spec):
            if not spec.prompt.startswith(prompt):
                return prepare(runs, spec)
            row = service.store.active_works(service.id)[0]
            self.assertEqual(row["run_workspace"], str(runs.core.workdir))
            self.assertIsNone(row["run_id"])
            self.assertTrue(valid(row))
            result = prepare(runs, spec)
            expired.set()
            return result

        def authority(row):
            if expired.is_set() and row.get("authority"):
                row = {**row, "authority": {**row["authority"], "expires_at": time.time() - 1}}
            return valid(row)

        with patch.object(store, "valid_authority", side_effect=authority), \
                patch.object(Runs, "prepare", autospec=True, side_effect=preflight):
            work = service.work.submit(prompt)
            self.wait_for_work(work, lambda: expired.is_set() and work.snapshot().state == "proposed")
            row = service.store.work(work.id)
            self.assertIsNone(row["run_id"])
            self.assertEqual(row["error"], "authority_required")
            child = runtime.child_for(row)
            self.assertEqual(child.store.items("runs"), {})
            self.assertEqual(child.store.items("api_submissions"), {})
            self.assertTrue(any(r.kind == "work_authority" for r in work.requests()))

    def test_resume_during_checkout_fills_the_only_execution_slot(self):
        from homebrew_harness.api.runs import RunHandle

        host, _ = self.host([tool("request_attention", ATTENTION), reply("Second completed")])
        service = self.start(host, max_concurrent_works=1)
        first = service.work.submit("Wait, then resume in the only slot")
        run_id = self.pending_attention(first).ref.target.id
        first.pause()
        self.wait_for_work(first, lambda: first.snapshot().state == "paused" and not first.snapshot().execution_pending)

        gate = Gate("second Work checkout", 30)
        ensure_started = RunHandle._ensure_started

        def prepare(runtime, work):
            gate.hold()
            return prepare_work_workspace(runtime, work)

        def defer_supervision(handle):
            # Leave the resumed Run queued so native supervision can't yield the
            # execution slot again before the scheduler finishes this tick.
            if handle.id != run_id:
                return ensure_started(handle)

        with patch("homebrew_harness.services.runtime.prepare_work_workspace", side_effect=prepare), \
                patch.object(RunHandle, "_ensure_started", autospec=True, side_effect=defer_supervision):
            try:
                second = service.work.submit("Start after the resumed Run yields its slot")
                self.assertTrue(gate.entered.wait(20))
                first.resume()
                self.assertEqual(first.snapshot().state, "queued")
            finally:
                gate.release.set()
            self.assert_queued_after_tick(service, second)
            self.assertIsNotNone(service.store.work(second.id)["run_workspace"])

        first.cancel()
        self.wait_for_work(second)
        self.assertEqual(second.result().text, "Second completed")

    def test_native_running_status_keeps_slot_after_pause_intent(self):
        host, model = self.host([])
        service = self.start(host, run_defaults={
            "total_seconds": 150, "request_seconds": 45, "heartbeat_timeout": 30,
        })
        running = Gate("first Run still executing", 45)
        self.addCleanup(running.release.set)

        def respond(_request):
            running.hold()
            return reply("First completed").model_dump(exclude_none=True)

        model.responses.append(respond)
        model.responses.append(reply("Second completed").model_dump(exclude_none=True))
        first = service.work.submit("Hold the only execution slot")
        self.assertTrue(running.entered.wait(60))
        runtime = service.runtime
        try:
            # Model the gap between accepting pause and native acknowledgment.
            with patch.object(runtime, "_pause_run"):
                with runtime.tick_lock, runtime.lock:
                    runtime.store.update_work(runtime.header, first.id, pause_requested=True)
                    second = service.work.submit("Require the same slot")
                    self.assertEqual(first.snapshot().state, "running")
                    runtime._tick()
                    self.assertIsNone(service.store.work(second.id)["run_id"])
                    runtime.store.update_work(runtime.header, first.id, pause_requested=False)
                running.release.set()
                self.wait_for_work(first)
                self.wait_for_work(second)
        finally:
            running.release.set()

    def test_waiting_runs_beyond_old_live_limit_do_not_block_admission(self):
        from homebrew_harness.api.runs import RunHandle
        from homebrew_harness.runs.spec import RunSpec

        count = 9
        host, _ = self.host([reply("Queued Work completed")])
        service = self.start(host, queue_limit=count + 1)
        runtime = service.runtime
        waiting = {}
        supervise = RunHandle.supervise

        def observe_only(handle):
            if handle.id not in waiting.values():
                return supervise(handle)

        # Seed settled native waiting checkpoints without starting nine model
        # workers; the coordinator still reads actual native state for each slot.
        with patch.object(RunHandle, "supervise", autospec=True, side_effect=observe_only):
            with runtime.tick_lock, runtime.lock:
                for i in range(count):
                    work = service.work.submit(f"Wait for variant {i}")
                    row = prepare_work_workspace(runtime, service.store.work(work.id))
                    child = runtime.child_for(row)
                    native = child.run_store.create(RunSpec(**row["run_spec"]))
                    db = child.store.backend()
                    with db.write() as conn:
                        db._put(conn, "runs", native["id"], {**native, "status": "waiting", "cleanup_complete": True})
                    service.store.update_work(runtime.header, work.id, state="in_progress", run_id=native["id"])
                    waiting[work.id] = native["id"]
                final = service.work.submit("Complete without waiting")
            self.wait_for_work(final)
            self.assertEqual(final.result().text, "Queued Work completed")
            self.assertEqual(len(service.store.active_works(service.id)), count)
            self.assertTrue(all(service.work.get(work_id).snapshot().state == "waiting" for work_id in waiting))
            service.close()
            self.assertTrue(service.wait_closed(45))

    def test_recovered_waiting_runs_honor_cancel_and_pause(self):
        host, _ = self.host([tool("request_attention", ATTENTION), tool("request_attention", ATTENTION)])
        service = self.launch_detached(host, self.spec(workspace_mode="isolated", run_defaults={
            "total_seconds": 150, "request_seconds": 20, "heartbeat_timeout": 30,
        }))
        cancelled = service.work.submit("Wait before the lost launch receipt")
        cancel_id = self.pending_attention(cancelled).ref.target.id
        paused = service.work.submit("Wait before losing supervision")
        pause_id = self.pending_attention(paused).ref.target.id

        meta = service.store.get(service.id)
        os.kill(meta["pid"], signal.SIGKILL)
        eventually(lambda: not live(self.control), 15)
        service.store.update_work(meta, cancelled.id, run_id=None, cancel_requested=True)
        service.store.update_work(meta, paused.id, pause_requested=True)
        resumed = self.launch_detached(host, identity=service.id)
        cancelled, paused = resumed.work.get(cancelled.id), resumed.work.get(paused.id)
        self.wait_for_work(cancelled, lambda: cancelled.snapshot().state == "cancelled")
        self.wait_for_work(paused, lambda: paused.snapshot().state == "paused" and not paused.snapshot().execution_pending)
        self.assertEqual(cancelled.snapshot().details["run_id"], cancel_id)
        self.assertEqual(cancelled.snapshot().details["native_execution"]["state"], "cancelled")
        self.assertEqual(paused.snapshot().details["run_id"], pause_id)

    def test_work_resume_clears_unapplied_native_pause_after_recovery(self):
        host, _ = self.host([tool("request_attention", ATTENTION)])
        service = self.start(host)
        work = service.work.submit("Wait through the saved pause intent")
        self.pending_attention(work)
        work.pause()
        self.wait_for_work(work, lambda: work.snapshot().state == "paused" and not work.snapshot().execution_pending)
        runtime = service.runtime
        with runtime.tick_lock, runtime.lock:
            row = service.store.work(work.id)
            child = runtime.child_for(row)
            run_id = row["run_id"]
            self.assertTrue(runtime._handle(row).workers.wait(10))
            # Recreate the crash boundary: native pause intent was saved, but
            # the Run was still at its waiting checkpoint with no supervisor.
            db = child.store.backend()
            with db.write() as conn:
                native = db._get(conn, "runs", run_id)
                db._put(conn, "runs", run_id, {**native, "status": "waiting", "last_outcome": None})
            self.assertEqual(child.store.get("run_controls", run_id)["action"], "pause")
            handle = runtime._handle(row)

            def check_control_before_supervision():
                self.assertEqual(child.store.get("run_controls", run_id)["action"], "run")

            with patch.object(handle, "_ensure_started", side_effect=check_control_before_supervision) as start:
                work.resume(revision=row["revision"])
                start.assert_called_once_with()
            self.assertFalse(service.store.work(work.id)["pause_requested"])

    def test_drain_signals_other_runs_when_one_workspace_is_invalid(self):
        host, _ = self.host([tool("request_attention", ATTENTION), tool("request_attention", ATTENTION)])
        service = self.start(host, run_defaults={"total_seconds": 120})
        first = service.work.submit("Wait in the first workspace")
        self.pending_attention(first)
        second = service.work.submit("Wait in the second workspace")
        self.pending_attention(second)
        first_root = str(location(service, first))
        runtime = service.runtime
        with runtime.lock:
            service.store.update_work(runtime.header, first.id, run_workspace=str(self.base / "missing"))
            try:
                with self.assertRaisesRegex(ValueError, "outside its owner or is missing"):
                    runtime._pause_active_runs()
                self.assertEqual(service.store.work(first.id)["error_info"]["details"]["phase"], "run_drain")
                self.assertTrue(service.store.work(second.id)["service_paused"])
            finally:
                service.store.update_work(runtime.header, first.id, run_workspace=first_root)

    def test_two_native_questions_keep_their_work_owners_live_and_offline(self):
        questions = ["Which value belongs to the first Work?", "Which value belongs to the second Work?"]
        host, _ = self.host([
            *(tool("request_attention", {**ATTENTION, "question": question}) for question in questions),
            reply("Second answered"), reply("First answered"),
        ])
        service = self.launch_detached(host, self.spec(
            workspace_mode="isolated", max_concurrent_works=2, run_defaults={
                "episode_model_calls": 6, "total_seconds": 180,
                "request_seconds": 20, "heartbeat_timeout": 30,
            },
        ))
        first = service.work.submit("Ask about the first Work")
        first_request = self.pending_attention(first)
        second = service.work.submit("Ask about the second Work")
        second_request = self.pending_attention(second)
        pairs = [(first, first_request), (second, second_request)]
        refs = {first_request.ref, second_request.ref}
        self.assertNotEqual(first_request.ref.id, second_request.ref.id)
        self.assertNotEqual(first_request.ref.target.id, second_request.ref.target.id)
        self.assertCountEqual([r.ref for r in host.requests.list(target=service.ref)], refs)

        listing = service.inbox()
        items = {item["ref"]["id"]: item for item in listing["items"]}
        self.assertEqual(set(items), {ref.id for ref in refs})
        self.assertEqual(listing["counts"]["questions"], 2)
        for (work, request), question in zip(pairs, questions):
            with self.subTest(work=work.id):
                item = items[request.ref.id]
                self.assertEqual(request.ref.target.owner_id, service.id)
                self.assertEqual(item["ref"]["target"]["id"], request.ref.target.id)
                self.assertEqual(item["group_key"], "work:" + work.id)
                self.assertEqual(item["preview"], question)
                self.assertIsNotNone(item["created_at"])
                self.assertEqual([i["ref"]["id"] for i in service.inbox(work.id)["items"]], [request.ref.id])

        # An abrupt stop leaves the exact requests pending on disk. A graceful
        # pause changes their input epoch and can invalidate those requests.
        os.kill(service.store.get(service.id)["pid"], signal.SIGKILL)
        eventually(lambda: not live(self.control), 15)
        self.assertCountEqual([r.ref for r in service.requests()], refs)
        for work, request in pairs:
            self.assertEqual([r.ref for r in service.requests(work.id)], [request.ref])

        resumed = self.launch_detached(host, identity=service.id)
        first, second = resumed.work.get(first.id), resumed.work.get(second.id)
        # The later Work must be reachable before the head of the queue settles.
        host.requests.answer(second_request.ref, text="Use the second value", decision_id="answer-second")
        self.wait_for_work(second)
        self.assertEqual(second.result().text, "Second answered")
        self.assertEqual([r.ref for r in resumed.requests()], [first_request.ref])
        host.requests.answer(first_request.ref, text="Use the first value", decision_id="answer-first")
        self.wait_for_work(first)
        self.assertEqual(first.result().text, "First answered")
        self.assertEqual(resumed.requests(), ())

    def test_quiesce_and_resume_park_both_isolated_runs(self):
        host, _ = self.host([
            write("first draft"), tool("request_attention", ATTENTION),
            write("second draft"), tool("request_attention", ATTENTION),
            reply("First resumed"), reply("Second resumed"),
        ])
        service = self.start(host, max_concurrent_works=2, run_defaults={
            "episode_model_calls": 5, "total_seconds": 120,
        })
        first = service.work.submit("Write the first draft, then ask")
        first_request = self.pending_attention(first)
        second = service.work.submit("Write the second draft, then ask")
        second_request = self.pending_attention(second)
        drafts = [(first, first_request, "first draft"), (second, second_request, "second draft")]
        locations = {work.id: location(service, work) for work, _, _ in drafts}

        with service.runtime.lock:
            # Simulate an interruption after native acceptance but before the
            # second Work's launch receipt was linked in the service store.
            service.store.update_work(service.runtime.header, second.id, run_id=None, run_locations={})
            park = service.quiesce()
        parked_operation = self.wait_operation(service, park)
        self.assertTrue(parked_operation["result"]["parked"])
        self.assertEqual(parked_operation["result"]["native_runs"], 2)
        self.assertEqual(service.health()["operations_phase"], "parked")
        for work, request, text in drafts:
            with self.subTest(parked=work.id):
                parked = work.snapshot()
                self.assertEqual(parked.state, "paused")
                self.assertFalse(parked.execution_pending)
                self.assertTrue(parked.details["native_execution"]["cleanup"]["complete"])
                self.assertEqual(parked.details["run_id"], request.ref.target.id)
                self.assertEqual((locations[work.id] / "draft.txt").read_text(), text)

        self.wait_operation(service, service.resume_operations())
        self.assertEqual(service.health()["operations_phase"], "active")
        for work, request, text in drafts:
            with self.subTest(resumed=work.id):
                self.wait_for_work(work)
                self.assertEqual(work.snapshot().details["run_id"], request.ref.target.id)
                self.assertEqual(location(service, work), locations[work.id])
                self.assertEqual((locations[work.id] / "draft.txt").read_text(), text)
        self.assertFalse((self.workspace / "draft.txt").exists())
        service.close()
        self.assertTrue(service.wait_closed(15), service.snapshot().data())
        self.assertTrue(service.snapshot().cleanup["resources_closed"])

    def test_spec_defaults_preserve_saved_shape_and_fingerprint(self):
        legacy = {
            "workspace": str(self.workspace), "run_defaults": {}, "schedules": [],
            "profile": "manual", "poll_seconds": 0.1, "shutdown_seconds": DEFAULT_SHUTDOWN_SECONDS,
            "queue_limit": 1024, "control_port": 0, "sources": [], "maintenance": {},
            "delivery": {}, "operations": operations_spec({}), "communication": {},
        }
        default = ServiceSpec(**legacy, workspace_mode="shared", max_concurrent_works=1)
        self.assertEqual(default.data(), legacy)
        self.assertEqual(fingerprint(default.data()), fingerprint(legacy))
        isolated = ServiceSpec(**legacy, workspace_mode="isolated")
        self.assertEqual(isolated.data(), {**legacy, "workspace_mode": "isolated"})
        parallel = ServiceSpec(**legacy, workspace_mode="isolated", max_concurrent_works=8)
        self.assertEqual(ServiceSpec(**parallel.data()), parallel)
        for invalid in [0, 9, True, "2", 2.0]:
            with self.subTest(invalid=invalid), self.assertRaisesRegex(ValueError, "integer in 1..8"):
                ServiceSpec(**legacy, workspace_mode="isolated", max_concurrent_works=invalid)
        with self.assertRaisesRegex(ValueError, "workspace_mode"):
            ServiceSpec(**legacy, workspace_mode="unknown")
        with self.assertRaisesRegex(ValueError, "requires workspace_mode"):
            ServiceSpec(**legacy, max_concurrent_works=2)

    def test_owned_roots_reject_symlinks_and_the_owner_directory(self):
        owner = self.control / ".harness/workspaces"
        root = owner / "work/rev_0/workspace"
        root.mkdir(parents=True)
        self.assertTrue(is_isolated_workspace(self.control, root))
        self.assertTrue(is_owned_workspace(self.control, root))
        self.assertFalse(is_isolated_workspace(self.control, owner))
        repair = self.control / ".harness/delivery/repairs/fix/workspace"
        repair.mkdir(parents=True)
        self.assertTrue(is_owned_workspace(self.control, repair))
        self.assertFalse(is_isolated_workspace(self.control, repair))
        (owner / "link").symlink_to(root.parent, target_is_directory=True)
        (root.parent / "leaf").symlink_to(root, target_is_directory=True)
        for invalid in (owner / "link/workspace", root.parent / "leaf", root / "..", self.workspace):
            with self.subTest(path=invalid):
                self.assertFalse(is_owned_workspace(self.control, invalid))

    def test_manual_copy_skips_runtime_and_links_and_recovers_partial_staging(self):
        (self.workspace / "draft.txt").write_text("shared")
        (self.workspace / "script").write_text("script")
        (self.workspace / "script").chmod(0o755)
        hidden = self.workspace / ".harness"
        hidden.mkdir()
        (hidden / "host-only").write_text("private")
        (self.workspace / "linked-file").symlink_to(self.workspace / "draft.txt")
        (self.workspace / "linked-dir").symlink_to(hidden, target_is_directory=True)
        host, _ = self.host([write("private draft"), reply("Done")])
        service = self.start(host)
        identity = "work_" + request_key("work", service.id, "partial-copy")
        expected = self.control / ".harness/workspaces" / identity / "rev_0/workspace"
        expected.mkdir(parents=True)
        (expected / "stale.txt").write_text("interrupted copy")
        work = service.work.submit("Edit draft.txt", request_id="partial-copy")
        eventually(lambda: work.snapshot().state == "review", 20)
        self.assertEqual(location(service, work), expected)
        self.assertEqual((expected / "draft.txt").read_text(), "private draft")
        self.assertEqual((self.workspace / "draft.txt").read_text(), "shared")
        self.assertEqual((expected / "script").stat().st_mode & 0o777, 0o755)
        for name in (".harness/host-only", "linked-file", "linked-dir", "stale.txt", ".git"):
            self.assertFalse((expected / name).exists(), name)
        stored = service.store.work(work.id)
        self.assertIs(prepare_work_workspace(service.runtime, stored), stored)
        with self.assertRaisesRegex(ValueError, "outside its owner"):
            prepare_work_workspace(service.runtime, {**stored, "run_workspace": str(self.workspace)})

    def test_maintenance_without_delivery_keeps_edits_in_private_copy(self):
        path = self.workspace / "src/value.txt"
        path.parent.mkdir()
        path.write_text("shared")
        proposal = {"disposition": "accept", "category": "bug", "scope": "code", "reason": "Fixture defect", "plan": "Edit src/value.txt", "priority": 10}
        host, _ = self.host([
            tool("service_propose", {"proposal": json.dumps(proposal)}),
            write("isolated", "src/value.txt"), reply("Done"),
        ])
        service = self.start(host, profile="repository_maintenance", maintenance={
            "auto_categories": ["bug"], "report_seconds": 3600,
            "scopes": {"code": {"write_paths": ["src"], "tools": ["write_file"]}},
        })
        work = service.work.submit("Update src/value.txt")
        eventually(lambda: work.snapshot().state == "review", 25)
        root = location(service, work)
        row = service.store.work(work.id)
        self.assertEqual(root, self.control / ".harness/workspaces" / work.id / "rev_0/workspace")
        self.assertEqual((root / "src/value.txt").read_text(), "isolated")
        self.assertEqual(path.read_text(), "shared")
        self.assertEqual(row["authority"]["origin"], "host_policy")
        self.assertIsNone(row["baseline"])
        self.assertIsNone(service.runtime.maintenance.delivery)

    def test_restart_uses_existing_workspace_and_native_run(self):
        host, _ = self.host([write("retained"), tool("request_attention", ATTENTION), reply("Done")])
        service = self.launch_detached(host, self.spec(workspace_mode="isolated", run_defaults={
            "episode_model_calls": 5, "total_seconds": 120,
            "request_seconds": 20, "heartbeat_timeout": 30,
        }))
        work = service.work.submit("Edit draft.txt, then ask")
        request = self.pending_attention(work)
        bound = service.store.work(work.id)
        os.kill(service.store.get(service.id)["pid"], signal.SIGKILL)
        eventually(lambda: not live(self.control), 10)
        resumed = self.launch_detached(host, identity=service.id)
        again = resumed.work.get(work.id)
        recovered = eventually(lambda: next(iter(resumed.requests()), None), 20)
        self.assertEqual(recovered.ref.id, request.ref.id)
        self.assertEqual(again.snapshot().details["run_id"], bound["run_id"])
        self.assertEqual(str(location(resumed, again)), bound["run_workspace"])
        self.assertEqual((location(resumed, again) / "draft.txt").read_text(), "retained")
        host.requests.answer(recovered.ref, text="Yes", decision_id="answer-after-restart")
        eventually(lambda: again.snapshot().state == "review", 20)

    def test_backup_restore_and_retirement_keep_active_isolated_root(self):
        folder = self.base / "backups"
        folder.mkdir(mode=0o700)
        host, _ = self.host([
            write("expired draft"), tool("request_attention", ATTENTION),
            write("active draft"), tool("request_attention", ATTENTION),
        ])
        service = self.start(host, run_defaults={"episode_model_calls": 5, "total_seconds": 90},
                             operations={"mode": "local", "backup_directory": str(folder), "candidate_retention_days": 1})
        expired = service.work.submit("First draft")
        self.pending_attention(expired)
        expired.cancel()
        self.wait_for_work(expired, lambda: expired.snapshot().state == "cancelled")
        active = service.work.submit("Keep second draft")
        self.pending_attention(active)
        self.wait_operation(service, service.quiesce())
        old_root, active_root = location(service, expired), location(service, active)
        for work in (active, expired):
            service.store.update_work(service.runtime.header, work.id, created_at=time.time() - 2 * 86400)
        backup = self.wait_operation(service, service.backup())
        manifest = json.loads((folder / backup["id"] / "manifest.json").read_text())
        for root in (old_root, active_root):
            label = next(name for name, path in manifest["roots"].items() if path == str(root))
            self.assertIn(label + "/database.sqlite3", manifest["files"])
            self.assertIn(label + "/attachments/draft.txt", manifest["files"])
        self.wait_operation(service, service.verify_backup(backup["id"]))
        (active_root / "draft.txt").unlink()
        self.wait_operation(service, service.restore_backup(backup["id"]))
        self.assertEqual((active_root / "draft.txt").read_text(), "active draft")
        preview = self.wait_operation(service, service.retention_preview())
        plan = preview["result"]
        self.assertIn(active.id, plan["pins"]["work_ids"])
        self.assertEqual([w["workspace"] for w in plan["workspaces"]], [str(old_root)])
        self.wait_operation(service, service.retention_apply(preview["id"]))
        self.assertFalse(old_root.parent.exists())
        self.assertTrue(active_root.exists())
        self.assertEqual(expired.snapshot().state, "cancelled")
        self.assertEqual(service.store.work(expired.id)["retired_workspaces"], [str(old_root)])
        self.assertNotIn(old_root, roots(service.runtime.operations).values())
        self.assertIn(active_root, roots(service.runtime.operations).values())
        self.assertEqual(self.wait_operation(service, service.retention_preview())["result"]["workspaces"], [])
        missing = active_root.with_name("temporarily-hidden")
        with service.runtime.operations.observation_lock:
            active_root.rename(missing)
            try:
                with self.assertRaisesRegex(ValueError, "is missing"):
                    roots(service.runtime.operations)
            finally:
                missing.rename(active_root)


class IsolatedDeliveryTests(unittest.TestCase):
    setUp = delivery_fixture.FlowTests.setUp
    run_git = delivery_fixture.FlowTests.run_git
    start = delivery_fixture.FlowTests.start
    pending_target = delivery_fixture.FlowTests.pending_target
    wait_operation = operations_fixture.OperationTests.wait_operation

    def test_ready_work_forked_during_another_checkout_uses_the_new_workspace(self):
        start = self.host.services.start
        with patch.object(self.host.services, "start", side_effect=lambda spec: start(
            replace(spec, max_concurrent_works=2),
        )):
            service = self.start(workspace_mode="isolated", auto_actions=[])
        service.pause("execution")
        first = service.work.submit("Prepare the first checkout", priority=100)
        second = service.work.submit("Fork the second queued checkout")
        runtime = service.runtime
        for work in (first, second):
            eventually(lambda: service.store.work(work.id)["state"] == "approved", 30)
        with runtime.lock:
            old = prepare_work_workspace(runtime, service.store.work(second.id))
            # CI repair can leave a ready Work with a checkout but no baseline.
            runtime.store.update_work(runtime.header, second.id, baseline=None)

        gate = Gate("first Work checkout", 45)

        def prepare(runtime, work):
            if work["id"] == first.id:
                gate.hold()
            return prepare_work_workspace(runtime, work)

        with patch("homebrew_harness.services.runtime.prepare_work_workspace", side_effect=prepare):
            try:
                service.resume()
                self.assertTrue(gate.entered.wait(20))
                second.pause()
                fork = second.continue_from(
                    {"mode": "fork", "source_ref": "draft:" + second.id,
                     "reason": "Use a separate checkout for the continuation.", "start": True},
                    revision=service.store.work(second.id)["revision"],
                    execution={"mode": "one_shot"},
                    request_id="fork-while-checkout-releases-lock",
                )
                self.assertNotEqual(fork["workspace"], old["run_workspace"])
                self.assertIsNone(service.store.work(second.id)["run_id"])
            finally:
                gate.release.set()
            run_id = eventually(lambda: service.store.work(second.id)["run_id"], 30)
            row = service.store.work(second.id)
            self.assertEqual(row["run_workspace"], fork["workspace"])
            self.assertEqual(row["run_locations"][run_id], fork["workspace"])
            self.assertEqual(runtime.child_for(row).run_store.get(run_id)["id"], run_id)
            self.assertEqual(runtime.child_for(old).store.items("runs"), {})

    def test_isolated_sync_clears_legacy_receipts_instead_of_writing_primary(self):
        service = self.start(workspace_mode="isolated")
        service.pause("all")
        runtime = service.runtime
        delivery = runtime.maintenance.delivery
        primary = self.workspace / "src/value.txt"
        with runtime.lock, patch.object(delivery.store, "get", wraps=delivery.store.get) as get:
            for state in ("pending", "conflict"):
                work = service.work.submit(f"Work with stale {state} sync receipt")
                runtime.store.update_work(runtime.header, work.id, workspace_sync={
                    "state": state, "changeset_id": "stale-receipt",
                })
                self.assertTrue(delivery.sync_pending())
                self.assertNotIn("workspace_sync", service.store.work(work.id))
            get.assert_not_called()
        self.assertEqual(primary.read_text(), "0\n")

    def test_parallel_isolated_work_publishes_separate_candidates_and_prs(self):
        handler = self.peer.server.RequestHandlerClass
        emit = handler.emit
        first_response = Gate("first Work's final model response", 120)
        second_response = Gate("second Work's final model response", 120)

        def hold_after_write(peer, payload, *args, **kwargs):
            choices = payload.get("choices", []) if isinstance(payload, dict) else []
            if choices and choices[0]["message"].get("content") == "Scoped implementation complete.":
                gate = second_response if first_response.entered.is_set() else first_response
                gate.hold()
            return emit(peer, payload, *args, **kwargs)

        def published(work):
            identity = service.store.work(work.id).get("changeset_id")
            if identity:
                row = service.delivery(identity)
                if row["state"] in {"failed", "quality_failed", "superseded"}:
                    raise AssertionError(row)
                if row.get("change_request"):
                    return row
            return None

        with patch.object(handler, "emit", hold_after_write):
            # Reuse the common Git/quality configuration without changing the shared fixture.
            start = self.host.services.start
            with patch.object(self.host.services, "start", side_effect=lambda spec: start(
                replace(spec, max_concurrent_works=2),
            )):
                service = self.start(
                    workspace_mode="isolated", merge={"mode": "manual", "poll_seconds": 0.1},
                    gate_seconds=120, run_defaults={"total_seconds": 240, "request_seconds": 150},
                )
            try:
                first = service.work.submit("Fix the value in the first isolated Work")
                self.assertTrue(first_response.entered.wait(35), "first Work did not write")
                self.peer.coding_value = "2\n"
                second = service.work.submit("Fix the value in the second isolated Work")
                self.assertTrue(second_response.entered.wait(35), "second Work did not overlap the first")
                first_root, second_root = location(service, first), location(service, second)
                for work, root in ((first, first_root), (second, second_root)):
                    self.assertEqual(root, self.control / ".harness/workspaces" / work.id / "rev_0/workspace")
                    self.assertEqual(work.snapshot().state, "running")
                self.assertEqual((first_root / "src/value.txt").read_text(), "1\n")
                self.assertEqual((second_root / "src/value.txt").read_text(), "2\n")
                self.assertEqual((self.workspace / "src/value.txt").read_text(), "0\n")
                self.assertEqual(self.peer.pulls, [])
                active = eventually(lambda: service.health()["active_works"] if
                                    len(service.health()["active_works"]) == 2 else None, 10)
                self.assertEqual(service.snapshot().details["active_works"], active)
                self.assertCountEqual(active, [
                    {"work_id": work.id, "run_id": work.snapshot().details["run_id"], "state": "in_progress"}
                    for work in (first, second)
                ])

                first_response.release.set()
                first_pr = eventually(lambda: published(first), 75)
                self.assertEqual(second.snapshot().state, "running")
                self.assertIsNone(service.store.work(second.id).get("changeset_id"))
                self.assertEqual(len(self.peer.pulls), 1)

                second_response.release.set()
                second_pr = eventually(lambda: published(second), 90)
            finally:
                first_response.release.set()
                second_response.release.set()

        self.assertNotEqual(first_pr["id"], second_pr["id"])
        self.assertNotEqual(first_pr["branch"], second_pr["branch"])
        self.assertNotEqual(first_pr["candidate"]["commit"], second_pr["candidate"]["commit"])
        self.assertEqual(len(self.peer.pulls), 2)
        pulls = {pull["number"]: pull for pull in self.peer.pulls}
        repo = "--git-dir=" + str(self.remote)
        for work, row, text in ((first, first_pr, "1\n"), (second, second_pr, "2\n")):
            self.assertEqual(row["work_id"], work.id)
            branch = pulls[row["change_request"]["number"]]["head"]["ref"]
            self.assertEqual(branch, row["branch"].removeprefix("refs/heads/"))
            self.assertEqual(self.run_git(repo, "rev-parse", branch).decode().strip(), row["candidate"]["commit"])
            self.assertEqual(self.run_git(repo, "show", branch + ":src/value.txt"), text.encode())
            self.assertEqual((location(service, work) / "src/value.txt").read_text(), text)
        self.assertEqual(self.run_git(repo, "show", "main:src/value.txt"), b"0\n")
        self.assertEqual((self.workspace / "src/value.txt").read_text(), "0\n")

    def test_waiting_work_yields_slot_and_inbox_keeps_delivery_decision_separate(self):
        handler = self.peer.server.RequestHandlerClass
        emit = handler.emit
        asked = False

        def ask_after_first_write(peer, payload, *args, **kwargs):
            nonlocal asked
            choices = payload.get("choices", []) if isinstance(payload, dict) else []
            if choices and choices[0]["message"].get("content") == "Scoped implementation complete." and not asked:
                asked = True
                payload = completion(tool="request_attention", arguments={**ATTENTION, "question": "Which variant?"})
                payload["choices"][0]["message"]["tool_calls"][0]["id"] = "variant"
            return emit(peer, payload, *args, **kwargs)

        with patch.object(handler, "emit", ask_after_first_write):
            service = self.start(workspace_mode="isolated", auto_actions=[], run_defaults={
                "total_seconds": 180, "tools": ["read_file", "write_file", "request_attention"],
            })
            first = service.work.submit("Ask about the first patch")
            eventually(lambda: first.snapshot().state == "waiting", 30)
            first_root = location(service, first)
            first_run = first.snapshot().details["run_id"]
            self.peer.coding_value = "2\n"
            second = service.work.submit("Finish the second patch")
            eventually(lambda: second.snapshot().state == "review", 30)
            self.assertEqual(second.snapshot().details["native_execution"]["state"], "completed")
            self.assertNotEqual(location(service, second), first_root)
            eventually(lambda: any(r.kind == "delivery_authority" for r in second.requests()), 60)
            self.assertEqual(first.snapshot().state, "waiting")

            listing = service.inbox()
            question = next(item for item in listing["items"] if item["kind"] == "attention")
            delivery = next(item for item in listing["items"] if item["kind"] == "delivery_authority")
            self.assertEqual(question["preview"], "Which variant?")
            self.assertEqual(question["group_key"], "work:" + first.id)
            self.assertEqual(delivery["group_key"], "work:" + second.id)
            result = service.decide_inbox(
                [{"token": str(question["index"]), "decision": "answer", "text": "Keep the first variant"}],
                snapshot=listing["digest"], request_id="answer-variant",
            )
            self.assertEqual(result["results"][question["ref"]["id"]]["state"], "confirmed")
            eventually(lambda: first.snapshot().state == "review", 30)
            self.assertEqual(first.snapshot().details["run_id"], first_run)
            self.assertEqual(location(service, first), first_root)
            self.assertEqual((first_root / "src/value.txt").read_text(), "1\n")
            self.assertEqual((self.workspace / "src/value.txt").read_text(), "0\n")

    def test_delivery_settings_check_a_running_non_primary_work(self):
        handler = self.peer.server.RequestHandlerClass
        emit = handler.emit
        first_asked = threading.Event()
        second_response = Gate("second Work's active model request", 90)

        def hold_second_response(peer, payload, *args, **kwargs):
            choices = payload.get("choices", []) if isinstance(payload, dict) else []
            if choices and choices[0]["message"].get("content") == "Scoped implementation complete.":
                if first_asked.is_set():
                    # The client closes this request when the Run is paused.
                    second_response.hold()
                    return
                first_asked.set()
                payload = completion(tool="request_attention", arguments=ATTENTION)
                payload["choices"][0]["message"]["tool_calls"][0]["id"] = "pause-guard"
            return emit(peer, payload, *args, **kwargs)

        with patch.object(handler, "emit", hold_second_response):
            service = self.start(workspace_mode="isolated", run_defaults={
                "total_seconds": 150, "request_seconds": 100,
                "tools": ["read_file", "write_file", "request_attention"],
            })
            try:
                first = service.work.submit("Pause the first Work")
                eventually(lambda: first.snapshot().state == "waiting", 30)
                first.pause()
                eventually(lambda: first.snapshot().state == "paused" and not first.snapshot().execution_pending, 30)
                second = service.work.submit("Hold a running second Work")
                self.assertTrue(second_response.entered.wait(30))
                with service.runtime.lock:
                    self.assertEqual(service.snapshot().details["active_work"], first.id)
                    self.assertEqual(second.snapshot().state, "running")
                    service.pause("all")
                    with self.assertRaisesRegex((ValueError, SDKError), "Pause all Service activity"):
                        service.configure_base_updates("periodic")
                eventually(lambda: second.snapshot().state == "paused" and not second.snapshot().execution_pending, 30)
                self.assertEqual(service.configure_base_updates("periodic")["base_update"], "periodic")
            finally:
                second_response.release.set()

    def test_audit_and_delivery_do_not_use_isolated_draft_as_primary(self):
        primary = self.workspace / "src/value.txt"
        primary.write_text("unpublished shared edit\n")
        handler = self.peer.server.RequestHandlerClass
        emit = handler.emit
        asked = False

        def ask_after_write(peer, payload, *args, **kwargs):
            nonlocal asked
            choices = payload.get("choices", []) if isinstance(payload, dict) else []
            if choices and choices[0]["message"].get("content") == "Scoped implementation complete." and not asked:
                asked = True
                payload = completion(tool="request_attention", arguments=ATTENTION)
                payload["choices"][0]["message"]["tool_calls"][0]["id"] = "ask"
            return emit(peer, payload, *args, **kwargs)

        with patch.object(handler, "emit", ask_after_write):
            service = self.start(workspace_mode="isolated", operations={"mode": "local", "git_executable": self.git},
                                 run_defaults={"tools": ["read_file", "write_file", "request_attention"]})
            work = service.work.submit("Fix the value regression.")
            request = eventually(lambda: next((r for r in service.requests() if r.kind == "attention"), None), 35)
            row = service.store.work(work.id)
            workspace = location(service, work)
            self.assertEqual(row["state"], "in_progress")
            self.assertEqual(workspace, self.control / ".harness/workspaces" / work.id / "rev_0/workspace")
            self.assertEqual((workspace / "src/value.txt").read_text(), "1\n")
            self.assertEqual(row["baseline"]["head"], self.run_git("rev-parse", "HEAD", cwd=workspace).decode().strip())
            self.assertEqual(self.run_git("status", "--porcelain", "-uno", cwd=workspace), b" M src/value.txt\n")
            audit = self.wait_operation(service, service.audit())
            saved = service.runtime.maintenance.store.get("audits", audit["result"]["audit_id"])
            self.assertEqual((Path(saved["workspace"]) / "src/value.txt").read_text(), "unpublished shared edit\n")
            self.assertEqual(service.store.work(work.id)["state"], "in_progress")
            self.host.requests.answer(request.ref, text="Continue", decision_id="continue-after-audit")
            target = eventually(lambda: self.pending_target(service), 90)
            service.decide(target, "approve", decision_id="merge-isolated")
            eventually(lambda: work.snapshot().state == "delivered", 60)
        delivered = service.store.work(work.id)
        changeset = service.delivery(delivered["changeset_id"])
        self.assertEqual(changeset["state"], "delivered")
        self.assertTrue(changeset["quality"])
        self.assertEqual(self.run_git("--git-dir=" + str(self.remote), "show", "main:src/value.txt"), b"1\n")
        self.assertEqual(len(self.peer.pulls), 1)
        self.assertNotIn("workspace_sync", delivered)
        self.assertEqual(primary.read_text(), "unpublished shared edit\n")
