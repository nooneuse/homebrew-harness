"""Freeze native execution facts for a particular service work version."""

import json
from contextlib import closing

from .protocol import request_key
from .work_workspaces import run_storage


def _receipt_pages(runtime, work, child, native):
    # Only the producer touches the source. Exceptions in the consumer's
    # service transaction must never be attributed to the private database.
    from homebrew_harness.runtime.limits import current_limits

    with run_storage(runtime, work), child.store.backend().connection() as source:
        cursor = source.execute(
            "SELECT value FROM records WHERE section='test_receipts' "
            "AND (owner=? OR json_extract(value,'$.scope.run_id')=?) ORDER BY rowid",
            ("lead:" + native["session_id"], native["id"]))
        while rows := cursor.fetchmany(current_limits().evidence_page_rows):
            yield rows


def collect(runtime, work):
    """Collect every owned receipt in bounded, independently readable pages."""
    child = runtime.child_for(work)
    with run_storage(runtime, work):
        native = child.run_store.get(work["run_id"])
    fields = ("run_id", "recipe", "selection", "test_scope", "status", "exit_code",
              "source_stable", "fingerprint", "role", "task_id", "grant_id", "elapsed_seconds",
              "execution_backend", "isolation", "error", "verification_basis", "executed_at")
    identity = "evidence_" + request_key("evidence", runtime.id, native["id"])
    store = runtime.maintenance.store
    authority_revision = (work.get("authority") or {}).get("requirements_revision", work["requirements_revision"])
    pages, count, passed, failed = [], 0, 0, 0
    with closing(_receipt_pages(runtime, work, child, native)) as batches:
        # Open the Run and fetch the first page before taking the shared write lock.
        rows = next(batches, None)
        with store.db.write() as conn:
            runtime.store.guard(conn, runtime.header)
            while rows:
                receipts = [{k: v for k, v in json.loads(raw).items() if k in fields} for (raw,) in rows]
                page_id = identity + "_page_" + str(len(pages))
                store.put(conn, "evidence", {"id": page_id, "page_of": identity,
                    "work_id": work["id"], "run_id": native["id"], "requirements_revision": authority_revision,
                    "test_receipts": receipts, "receipts_complete": True})
                pages.append(page_id)
                count += len(receipts)
                passed += sum(r['status'] == 'passed' for r in receipts)
                failed += sum(r['status'] == 'failed' for r in receipts)
                rows = next(batches, None)
            evidence = {"id": identity, "work_id": work["id"], "run_id": native["id"],
                "requirements_revision": authority_revision, "state": native["status"],
                "finalized_at": native["finalized_at"], "test_receipts": [], "receipt_pages": pages,
                "receipt_count": count, "receipts_complete": True, "result": native.get("last_outcome")}
            store.put(conn, "evidence", evidence)
    return {"id": identity, "run_id": native["id"], "requirements_revision": authority_revision,
            "receipt_count": count, "receipts_complete": True, "passed": passed, "failed": failed}


def receipts(runtime, work, *, recipe=None, basis=None, contracts=None):
    """Read owned pages, optionally retaining only relevant current evidence."""
    from homebrew_harness.execution.verification import receipt_bucket
    from homebrew_harness.runtime.limits import current_limits
    store = runtime.maintenance.store
    allowed = set(work.get("run_history", [])) | {work.get("run_id")}
    values = {}

    def accept(receipt):
        if recipe is not None and receipt.get("recipe") != recipe:
            return
        if basis is None:
            values[receipt["run_id"]] = receipt
            return
        key = receipt_bucket(receipt, basis, contracts)
        if key is None:
            return
        if key not in values or receipt["executed_at"] > values[key]["executed_at"]:
            values[key] = receipt
    with store.db.connection() as conn:
        cursor = conn.execute(
            "SELECT value FROM records WHERE section='service_evidence' AND owner=? "
            "AND json_extract(value,'$.work_id')=? AND json_extract(value,'$.page_of') IS NULL",
            ("service:" + runtime.id, work["id"]))
        while rows := cursor.fetchmany(current_limits().evidence_page_rows):
            for (raw,) in rows:
                record = json.loads(raw)
                if record.get("run_id") not in allowed or not record.get("receipts_complete"):
                    continue
                for receipt in record.get("test_receipts", []):
                    accept(receipt)
                for identity in record.get("receipt_pages", []):
                    row = conn.execute("SELECT value FROM records WHERE section='service_evidence' AND owner=? AND key=?",
                                       ("service:" + runtime.id, identity)).fetchone()
                    page = json.loads(row[0]) if row else None
                    if (not page or page.get("page_of") != record["id"] or page.get("work_id") != work["id"]
                            or page.get("run_id") != record["run_id"] or not page.get("receipts_complete")):
                        raise ValueError("Owned receipt evidence page is missing or changed.")
                    for receipt in page.get("test_receipts", []):
                        accept(receipt)
    return list(values.values())
