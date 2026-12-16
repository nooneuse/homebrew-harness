"""Exercise retry and storage boundaries with the delivery loop paused."""

import sqlite3
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from homebrew_harness.runtime.runtime_state import RecoveryRequired
from homebrew_harness.services.protocol import request_key
from tests.services.delivery import test_flow as fixture


class HandoffRecovery(unittest.TestCase):
    setUp = fixture.FlowTests.setUp
    start = fixture.FlowTests.start
    run_git = fixture.FlowTests.run_git

    def review(self, *, repair=False):
        service = self.start(workspace_mode="shared" if repair else "isolated", auto_actions=[])
        service.pause("all")
        runtime = service.runtime
        delivery = runtime.maintenance.delivery
        handle = service.work.submit("Inspect a recovered handoff.")
        root = "delivery/repairs" if repair else "workspaces"
        workspace = self.control / ".harness" / root / handle.id / "workspace"
        workspace.mkdir(parents=True)
        work = service.store.update_work(
            runtime.header, handle.id, state="review", run_id="run_" + "1" * 32,
            run_workspace=str(workspace), isolated_workspace=not repair, progress_ref="handoff_example",
        )
        with service.store.db.write() as conn:
            delivery.ms.put(conn, "work_progress", {
                "id": work["progress_ref"], "work_id": handle.id, "run_id": work["run_id"],
                "requirements_revision": work["requirements_revision"], "complete": True,
                "write_paths": work["run_spec"]["write_paths"],
            })
            delivery.store.create(conn, work)
        return service, delivery, service.store.work(handle.id)

    def test_cold_open_separates_shared_configuration_from_private_storage(self):
        service, delivery, work = self.review()
        with patch("homebrew_harness.services.runtime.saved_config",
                   side_effect=RecoveryRequired("Shared configuration")):
            with self.assertRaisesRegex(RecoveryRequired, "Shared configuration"):
                delivery.ensure_handoffs()
        self.assertNotIn("handoff_failure", service.store.work(work["id"]))
        with patch("homebrew_harness.api.core.Harness", side_effect=RecoveryRequired("Private DB")):
            self.assertEqual(delivery.ensure_handoffs(), {work["changeset_id"]})
        failure = service.store.work(work["id"])["handoff_failure"]
        self.assertEqual(failure["error_info"]["code"], "isolated_run_unavailable")

    def test_private_repair_in_shared_mode_and_shared_run_have_different_boundaries(self):
        service, delivery, work = self.review(repair=True)
        child = service.runtime.child_for(work)
        with patch.object(child.run_store, "get", return_value={"session_id": "example"}), patch.object(
            child.store, "items", side_effect=sqlite3.DatabaseError()
        ):
            self.assertEqual(delivery.ensure_handoffs(), {work["changeset_id"]})
        current = service.store.work(work["id"])
        delivery.store.record_handoff(current)
        shared = service.store.update_work(service.runtime.header, work["id"], run_workspace=None)
        with patch.object(service.runtime.child_for(shared).run_store, "get",
                          side_effect=RecoveryRequired("Shared Run")):
            with self.assertRaisesRegex(RecoveryRequired, "Shared Run"):
                delivery.ensure_handoffs()
        self.assertNotIn("handoff_failure", service.store.work(work["id"]))

    def test_private_receipt_read_rolls_back_pages_but_shared_write_failure_escapes(self):
        service, delivery, work = self.review()
        native = dict(id=work["run_id"], session_id="example", status="completed",
                      cleanup_complete=True, finalized_at=12, spec=work["run_spec"])
        child = SimpleNamespace(run_store=Mock(), store=Mock())
        child.run_store.get.return_value = native
        child.store.items.return_value = {}
        source = Mock()
        child.store.backend.return_value.connection.side_effect = lambda: nullcontext(source)
        cursor = source.execute.return_value
        key = "evidence_" + request_key("evidence", service.id, work["run_id"])
        with patch.object(service.runtime, "child_for", return_value=child):
            cursor.fetchmany.side_effect = [[('{"status":"passed"}',)], sqlite3.DatabaseError()]
            self.assertEqual(delivery.ensure_handoffs(), {work["changeset_id"]})
            self.assertIsNone(delivery.ms.db.get("service_evidence", key + "_page_0"))
            self.assertIsNone(delivery.ms.db.get("service_evidence", key))
            delivery.store.record_handoff(service.store.work(work["id"]))
            cursor.fetchmany.side_effect = [[('{"status":"passed"}',)], []]
            with patch.object(delivery.ms, "put", side_effect=RecoveryRequired("Shared write")):
                with self.assertRaisesRegex(RecoveryRequired, "Shared write"):
                    delivery.ensure_handoffs()
        self.assertNotIn("handoff_failure", service.store.work(work["id"]))

    def test_route_read_failure_defers_the_existing_changeset(self):
        service, delivery, work = self.review()
        delivery.store.update("changesets", work["changeset_id"], handoff_ref="prior")
        child = SimpleNamespace(run_store=Mock(), store=Mock())
        child.store.items.return_value = {}
        native = dict(id=work["run_id"], session_id="example", status="running", spec=work["run_spec"])
        child.run_store.get.side_effect = [native, RecoveryRequired("Rereading Run")]
        with patch.object(service.runtime, "child_for", return_value=child):
            self.assertEqual(delivery.ensure_handoffs(), {work["changeset_id"]})
        self.assertEqual(child.run_store.get.call_count, 2)
        self.assertIn("handoff_failure", service.store.work(work["id"]))

    def test_completion_snapshot_database_is_private(self):
        service, delivery, work = self.review()
        work = service.store.update_work(
            service.runtime.header, work["id"], progress_ref=None,
            authority={"requirements_revision": work["requirements_revision"]},
        )
        child = service.runtime.child_for(work)
        native = dict(id=work["run_id"], session_id="example", status="completed",
                      cleanup_complete=True, finalized_at=12, spec=work["run_spec"])
        with patch.object(child.run_store, "get", return_value=native), patch(
            "homebrew_harness.services.work_progress.freeze", side_effect=RecoveryRequired("Snapshot DB")
        ) as freeze:
            self.assertEqual(delivery.ensure_handoffs(), {work["changeset_id"]})
            freeze.assert_called_once()
        self.assertIn("handoff_failure", service.store.work(work["id"]))

    def test_queued_candidate_waits_for_handoff_and_reuses_existing_identity(self):
        service, delivery, work = self.review()
        child = SimpleNamespace(run_store=Mock())
        child.run_store.get.side_effect = RecoveryRequired("Isolated Run unavailable.")
        with patch.object(service.runtime, "child_for", return_value=child):
            self.assertEqual(delivery.ensure_handoffs(), {work["changeset_id"]})
            self.assertEqual(delivery.ensure_handoffs(), {work["changeset_id"]})
            child.run_store.get.assert_called_once_with(work["run_id"])
            failed = service.store.work(work["id"])
            self.assertEqual(failed["revision"], work["revision"])
            retry = failed["handoff_failure"]["next_attempt"]
            child.run_store.get.side_effect = None
            progress = {"id": work["progress_ref"], "complete": True}
            with patch("time.time", return_value=retry + 1), patch(
                "homebrew_harness.services.work_progress.import_run", return_value=progress
            ), patch("homebrew_harness.services.work_progress.route") as route:
                self.assertEqual(delivery.ensure_handoffs(), set())
                route.assert_not_called()
        self.assertNotIn("handoff_failure", service.store.work(work["id"]))
        self.assertEqual([r["id"] for r in delivery.rows("changesets")], [work["changeset_id"]])

    def test_new_revision_does_not_inherit_old_retry_or_late_failure(self):
        service, delivery, work = self.review()
        delivery.store.record_handoff(work, OSError())
        self.assertIn("handoff_failure", service.work.list()["items"][0])
        latest = service.store.update_work(service.runtime.header, work["id"], progress_ref="new")
        self.assertNotIn("handoff_failure", service.work.list()["items"][0])
        with patch.object(delivery, "_ensure_handoff") as check:
            self.assertEqual(delivery.ensure_handoffs(), set())
            check.assert_called_once()
        delivery.store.record_handoff(work, OSError())
        current = service.store.work(work["id"])
        self.assertEqual(current["revision"], latest["revision"])
        self.assertNotIn("handoff_failure", current)

    def test_cancelled_work_no_longer_reports_a_handoff_failure(self):
        service, delivery, work = self.review()
        delivery.store.record_handoff(work, OSError())
        service.store.update_work(service.runtime.header, work["id"], state="cancelled")
        delivery.ensure_handoffs()
        self.assertNotIn("handoff_failure", service.work.list()["items"][0])
        self.assertNotIn("handoff_failed", [issue["code"] for issue in service.health()["issues"]])

    def test_failed_preparation_skips_only_a_proven_final_handoff(self):
        service, delivery, work = self.review()
        delivery.store.update("changesets", work["changeset_id"], state="failed")
        evidence = {
            "id": "evidence_" + request_key("evidence", service.id, work["run_id"]),
            "work_id": work["id"], "run_id": work["run_id"], "state": "completed",
            "requirements_revision": work["requirements_revision"], "finalized_at": None,
        }
        with patch.object(delivery, "_ensure_handoff") as check:
            with delivery.ms.db.write() as conn:
                delivery.ms.put(conn, "evidence", evidence)
            delivery.ensure_handoffs()
            check.assert_called_once()
            check.reset_mock()
            with delivery.ms.db.write() as conn:
                delivery.ms.put(conn, "evidence", {**evidence, "finalized_at": 12})
            with patch.object(delivery, "_handoff_complete", wraps=delivery._handoff_complete) as proof:
                delivery.ensure_handoffs()
                delivery.ensure_handoffs()
                proof.assert_called_once()
            check.assert_not_called()
            service.store.update_work(service.runtime.header, work["id"], progress_ref="new")
            delivery.ensure_handoffs()
            check.assert_called_once()

    def test_shared_storage_and_ownership_failures_escape_the_work_retry(self):
        service, delivery, work = self.review()
        with patch.object(delivery, "_ensure_handoff", side_effect=RecoveryRequired("Shared store")):
            with self.assertRaises(RecoveryRequired):
                delivery.ensure_handoffs()
        stale = SimpleNamespace(store=service.runtime.store,
                                header={**service.runtime.header, "owner": "old-owner"})
        with patch.object(delivery, "_ensure_handoff", side_effect=OSError()), patch.object(
            delivery.store, "runtime", stale
        ):
            with self.assertRaisesRegex(ValueError, "owner changed"):
                delivery.ensure_handoffs()
        self.assertNotIn("handoff_failure", service.store.work(work["id"]))
