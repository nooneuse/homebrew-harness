"""Exercise retry and storage boundaries with the delivery loop paused."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from homebrew_harness.runtime.runtime_state import RecoveryRequired
from tests.services.delivery import test_flow as fixture


class HandoffRecovery(unittest.TestCase):
    setUp = fixture.FlowTests.setUp
    start = fixture.FlowTests.start
    run_git = fixture.FlowTests.run_git

    def review(self):
        service = self.start(workspace_mode="isolated", auto_actions=[])
        service.pause("all")
        runtime = service.runtime
        delivery = runtime.maintenance.delivery
        handle = service.work.submit("Inspect a recovered handoff.")
        work = service.store.update_work(
            runtime.header, handle.id, state="review", run_id="run_" + "1" * 32,
            isolated_workspace=True, progress_ref="handoff_example",
        )
        with service.store.db.write() as conn:
            delivery.store.create(conn, work)
        return service, delivery, service.store.work(handle.id)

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
        latest = service.store.update_work(service.runtime.header, work["id"], progress_ref="new")
        with patch.object(delivery, "_ensure_handoff") as check:
            self.assertEqual(delivery.ensure_handoffs(), set())
            check.assert_called_once()
        delivery.store.record_handoff(work, OSError())
        current = service.store.work(work["id"])
        self.assertEqual(current["revision"], latest["revision"])
        self.assertNotIn("handoff_failure", current)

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
