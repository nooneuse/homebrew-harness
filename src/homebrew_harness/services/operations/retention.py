"""Service references extend the existing GC roots across owned Run workspaces."""

import hashlib
import json
import os
import re
import shutil
import stat
import time
from contextlib import nullcontext
from pathlib import Path

from homebrew_harness.execution.execution_control import check
from homebrew_harness.security.safe_files import SafeFile, canonical_root
from homebrew_harness.services.protocol import fingerprint
from homebrew_harness.services.spec import WORK_ID
from homebrew_harness.services.work_workspaces import (
    ISOLATED_ROOT,
    is_isolated_workspace,
    is_owned_workspace,
)

TERMINAL = {"delivered", "cancelled", "rejected", "merged", "failed", "deferred"}
RETAINED_CHANGESETS = {"delivered", "superseded", "failed", "quality_failed", "blocked", "repairing"}


def _locations(work):
    return {location for location in [work.get("run_workspace"), *work.get("run_locations", {}).values()] if location}


def _revision_path(control, work_id, workspace):
    if not WORK_ID.fullmatch(work_id):
        return None
    parent = control / ISOLATED_ROOT / work_id
    if (workspace.parent.parent == parent and workspace.name == "workspace"
            and re.fullmatch(r"rev_(0|[1-9][0-9]*)", workspace.parent.name)):
        return workspace.parent
    return None


def records(manager, section, *, connection=None):
    context = manager.store.db.connection() if connection is None else nullcontext(connection)
    with context as conn:
        return [
            json.loads(r[0])
            for r in conn.execute(
                "SELECT value FROM records WHERE section=? AND owner=?",
                ("service_" + section, "service:" + manager.runtime.id),
            )
        ]


def _workspace_label(control, root):
    prefix = "isolated_" if root.is_relative_to(control / ISOLATED_ROOT) else "repair_"
    return prefix + hashlib.sha256(str(root).encode()).hexdigest()[:16]


def roots(manager, *, connection=None):
    values = {
        "control": manager.store.root,
        "workspace": Path(manager.runtime.spec.workspace),
    }
    for work in records(manager, "work", connection=connection):
        for location in _locations(work):
            path = Path(location)
            if path == values["workspace"]:
                continue
            if (
                location in work.get("retired_workspaces", ())
                and _revision_path(manager.store.root, work["id"], path)
                and not os.path.lexists(path)
                and path.resolve() == path
            ):
                continue
            if not is_owned_workspace(manager.store.root, path):
                raise ValueError("Service execution location escapes its owner or is missing.")
            root = canonical_root(path)
            values[_workspace_label(manager.store.root, root)] = root
    return values


def business_fingerprint(manager):
    return fingerprint(_business_fingerprints(manager))


def _business_fingerprints(manager, *, connection=None):
    from homebrew_harness.storage.durable_runtime import DurableStore

    result = {}
    for name, root in roots(manager, connection=connection).items():
        db = DurableStore(root).backend()
        rows = []
        if db.exists():
            context = (
                nullcontext(connection) if name == "control" and connection is not None
                else db.connection()
            )
            with context as conn:
                for section, key, raw in conn.execute(
                    "SELECT section,key,value FROM records ORDER BY section,key"
                ):
                    if section in {
                        "service_meta",
                        "service_operations",
                        "service_incidents",
                        "service_backups",
                        "service_retention_plans",
                        "service_upgrade_plans",
                        "service_commands",
                        "service_health",
                    }:
                        continue
                    if section == "service_audits":
                        continue
                    rows.append([section, key, raw])
                if name == "control":
                    for key, raw in conn.execute(
                        "SELECT key,value FROM records WHERE section='service_commands' ORDER BY key"
                    ):
                        value = json.loads(raw)
                        if not value.get("method", "").startswith("ops_") and value.get(
                            "method"
                        ) not in {"stop", "pause", "resume"}:
                            rows.append(["service_commands", key, raw])
                for table in ("metadata", "inbox", "recipients"):
                    rows.append(
                        [
                            table,
                            conn.execute(
                                "SELECT * FROM " + table + " ORDER BY 1,2"
                                if table != "recipients"
                                else "SELECT * FROM recipients ORDER BY name"
                            ).fetchall(),
                        ]
                    )
                rows.append(
                    [
                        "inc_heads",
                        conn.execute(
                            "SELECT doc,revision FROM inc_heads WHERE root=1 ORDER BY doc"
                        ).fetchall(),
                    ]
                )
        result[name] = fingerprint(rows)
    return result


def refresh(manager):
    work = {w["id"]: w for w in records(manager, "work")}
    protected = {
        identity
        for identity, w in work.items()
        if w["state"] not in TERMINAL
        or (w.get("workspace_sync") or {}).get("state") in {"pending", "conflict"}
    }
    actions = records(manager, "actions")
    pending = [
        a
        for a in actions
        if a["state"] in {"queued", "awaiting_approval", "started", "unknown"}
    ]
    protected.update(a["work_id"] for a in pending)
    for request in records(manager, "decisions"):
        if (
            request["state"] == "pending"
            and request["work_id"] in work
            and request["requirements_revision"]
            == work[request["work_id"]]["requirements_revision"]
        ):
            protected.add(request["work_id"])
    with manager.store.db.connection() as conn:
        acknowledged = (
            conn.execute(
                "SELECT min(json_extract(value,'$.activity')) FROM records WHERE section='service_report_reads' AND owner=?",
                ("service:" + manager.runtime.id,),
            ).fetchone()[0]
            or 0
        )
    for report in records(manager, "reports"):
        if report["state"] in {"queued", "ready"} and report["activity"] > acknowledged:
            protected.update(
                f.get("snapshot", {}).get("id") for f in report.get("facts", [])
            )
    changes = {c["id"]: c for c in records(manager, "changesets")}
    protected.update(
        c["work_id"]
        for c in changes.values()
        if c["state"]
        in {
            "merge_ready",
            "merge_pending",
            "merged_verifying",
            "verification_blocked",
            "integration_required",
        }
    )
    runs = {
        w["run_id"]
        for identity, w in work.items()
        if identity in protected and w.get("run_id")
    }
    runs.update(
        r
        for identity, w in work.items()
        if identity in protected
        for r in w.get("run_history", [])
    )
    runs.update(
        changes[a["changeset_id"]]["run_id"]
        for a in pending
        if a["changeset_id"] in changes
    )
    from homebrew_harness.runs.store import RunStore

    for name, root in roots(manager).items():
        if name == "control":
            continue
        store = RunStore(root)
        sessions = set()
        for identity in runs:
            try:
                run = store.get(identity)
            except ValueError:
                continue
            sessions.update(run.get("session_refs", [run["session_id"]]))
        value = {
            "format": 1,
            "service_id": manager.runtime.id,
            "sessions": sorted(sessions),
            "run_ids": sorted(runs),
            "work_ids": sorted(p for p in protected if p),
            "control_identity": fingerprint(str(manager.store.root)),
        }
        reference = ".harness/service-retention.json"
        raw = json.dumps(value, sort_keys=True).encode()
        with SafeFile(root, reference, create_parents=True) as target:
            previous, version, _ = target.snapshot(max_bytes=1_000_000)
            if previous != raw:
                target.publish(raw, version, 0o600)
    return {"work_ids": sorted(p for p in protected if p), "run_ids": sorted(runs)}


def directory_version(manager, path, *, workspace=False):
    if path.is_symlink() or not path.is_dir():
        raise ValueError("Candidate directory is not a regular retained directory.")
    files = {}
    total = 0
    for parent, dirs, names in os.walk(path, followlinks=False):
        check()
        if any((Path(parent) / d).is_symlink() for d in dirs):
            raise ValueError("Retirement refuses internal symlinks.")
        # The business fingerprint binds the SQLite records. Closing a parked
        # child's last connection can checkpoint WAL and rewrite these files.
        if workspace and Path(parent).relative_to(path) == Path("workspace/.harness/runtime"):
            if "database" in dirs:
                dirs.remove("database")
        for name in names:
            ref = (Path(parent) / name).relative_to(manager.store.root).as_posix()
            with SafeFile(manager.store.root, ref) as file:
                raw, version, mode = file.snapshot(
                    max_bytes=manager.spec["max_backup_bytes"] - total
                )
            total += len(raw or b"")
            if (
                total > manager.spec["max_backup_bytes"]
                or len(files) >= manager.spec["max_backup_files"]
            ):
                raise ValueError("Candidate retirement inventory exceeds its limit.")
            files[(Path(parent) / name).relative_to(path).as_posix()] = [
                version[:-1],
                version[-1].hex(),
                mode,
            ]
    info = path.stat()
    return fingerprint([info.st_dev, info.st_ino, files])


def _workspace_quarantine(work_id, revision):
    return Path(".harness/service_operations/quarantine/workspaces") / work_id / revision


def _discussion_pins(manager, *, connection=None):
    return {
        row["work_id"] for row in records(manager, "discussions", connection=connection)
        if row.get("work_id") and row["state"] not in {"settled", "closed"}
    }


def workspace_plan(manager, pins):
    """Retire only recorded revision roots with no remaining live references."""
    blocked = set(pins["work_ids"]) | _discussion_pins(manager)
    blocked.update(row["work_id"] for row in records(manager, "decisions")
                   if row.get("work_id") and row["state"] == "pending")
    blocked.update(row["work_id"] for row in records(manager, "actions")
                   if row.get("work_id") and row["state"] not in {"confirmed", "superseded", "denied", "failed"})
    for row in records(manager, "changesets"):
        artifacts = [row.get("candidate"), row.get("integration"), *row.get("candidate_history", [])]
        if (row["state"] not in RETAINED_CHANGESETS and not row.get("observation_terminal")) or any(
            item and not item.get("artifacts_retired") for item in artifacts
        ):
            blocked.add(row["work_id"])

    control = manager.store.root
    cutoff = time.time() - manager.spec["candidate_retention_days"] * 86400
    works = records(manager, "work")
    owners = {}
    for work in works:
        for location in _locations(work):
            owners.setdefault(location, set()).add(work["id"])
    result = []
    for work in works:
        identity = work["id"]
        if (identity in blocked or work["state"] not in TERMINAL
                or (work.get("delivered_at") or work["created_at"]) >= cutoff):
            continue
        for location in sorted(_locations(work)):
            workspace = Path(location)
            source = _revision_path(control, identity, workspace)
            if source is None or owners[location] != {identity}:
                continue
            quarantine = control / _workspace_quarantine(identity, source.name)
            if not is_isolated_workspace(control, workspace):
                if location not in work.get("retired_workspaces", ()) or not os.path.lexists(quarantine):
                    continue
                version_path = quarantine
            else:
                version_path = source
            result.append({
                "id": identity + ":" + source.name,
                "work_id": identity,
                "workspace": location,
                "path": str(source.relative_to(control)),
                "version": directory_version(manager, version_path, workspace=True),
            })
    return result


def _require_parked(manager, *, connection=None):
    meta = (
        manager.store.get(manager.runtime.id) if connection is None
        else manager.store.guard(connection, manager.runtime.header)
    )
    if meta.get("operations_phase") != "parked" or meta["state"] in {"stopping", "stopped"}:
        raise ValueError("Retention apply requires parked service writers.")
    check(cancel_events=(manager.stop,))


def _retirement_work(manager, item, connection):
    work = manager.store.db._get(connection, "service_work", item["work_id"])
    if (
        not work or work["service_id"] != manager.runtime.id or work["state"] not in TERMINAL
        or item["workspace"] not in _locations(work)
        or work["id"] in _discussion_pins(manager, connection=connection)
    ):
        raise ValueError("Workspace retirement references changed.")
    return work


def retire_workspace(manager, item, *, row=None, completed=None):
    control = manager.store.root
    workspace = Path(item["workspace"])
    source = _revision_path(control, item["work_id"], workspace)
    if source is None or source != control / item["path"] or not shutil.rmtree.avoids_symlink_attacks:
        raise ValueError("Invalid Workspace retirement target.")
    target_ref = _workspace_quarantine(item["work_id"], source.name)
    target = control / target_ref
    with manager.runtime.lock:
        _require_parked(manager)
        if os.path.lexists(source):
            if not is_isolated_workspace(control, workspace):
                raise ValueError("Workspace retirement preview is stale.")
            child = manager.runtime.children.get(str(workspace))
            if child is not None:
                child.close()
                if not child.wait_closed(0).resources_closed:
                    raise ValueError("Workspace still owns execution resources.")
                del manager.runtime.children[str(workspace)]
            if directory_version(manager, source, workspace=True) != item["version"]:
                raise ValueError("Workspace retirement preview is stale.")
            with (
                SafeFile(control, item["path"]) as src,
                SafeFile(control, str(target_ref), create_parents=True) as dst,
            ):
                if os.path.lexists(target):
                    raise ValueError("Inspect existing Workspace retirement quarantine.")
                # Commit intent and the two expected business states together.
                # Roots honor retirement only after the workspace disappears.
                with manager.store.db.write() as conn:
                    _require_parked(manager, connection=conn)
                    work = _retirement_work(manager, item, conn)
                    retired = set(work.get("retired_workspaces", ()))
                    if str(workspace) not in retired:
                        work.update(retired_workspaces=sorted(retired | {str(workspace)}),
                                    revision=work["revision"] + 1)
                        manager.store.db._put(conn, "service_work", work["id"], work)
                    if row is not None:
                        business = _business_fingerprints(manager, connection=conn)
                        saved = manager.store.db._get(conn, "service_operations", row["id"])
                        saved.update(revision=saved["revision"] + 1, progress={
                            "completed": completed,
                            "business": fingerprint(business),
                            "workspace_retirement": {
                                "id": item["id"],
                                "business": fingerprint({
                                    name: value for name, value in business.items()
                                    if name != _workspace_label(control, workspace)
                                }),
                            },
                        })
                        manager.put(conn, saved)
                _require_parked(manager)
                src.verify_binding()
                dst.verify_binding()
                info = os.stat(src.parts[-1], dir_fd=src.fds[-1], follow_symlinks=False)
                if not stat.S_ISDIR(info.st_mode):
                    raise ValueError("Workspace retirement directory binding changed.")
                os.rename(src.parts[-1], dst.parts[-1], src_dir_fd=src.fds[-1], dst_dir_fd=dst.fds[-1])
                os.fsync(src.fds[-1])
                os.fsync(dst.fds[-1])
        else:
            with manager.store.db.connection() as conn:
                work = _retirement_work(manager, item, conn)
            if str(workspace) not in work.get("retired_workspaces", ()) or workspace.resolve() != workspace:
                raise ValueError("Workspace retirement preview is stale.")
            if not os.path.lexists(target):
                return  # A previous attempt already removed the quarantine.
        with SafeFile(control, str(target_ref)) as dst:
            if directory_version(manager, target, workspace=True) != item["version"]:
                raise ValueError("Workspace retirement quarantine changed; inspect it before recovery.")
            _require_parked(manager)
            dst.verify_binding()
            shutil.rmtree(dst.parts[-1], dir_fd=dst.fds[-1])
            os.fsync(dst.fds[-1])


def candidate_plan(manager, pins):
    result = []
    for row in records(manager, "changesets"):
        if (
            row["work_id"] in pins["work_ids"]
            or time.time() - row["created_at"]
            < manager.spec["candidate_retention_days"] * 86400
            or row["state"]
            not in {
                "delivered",
                "superseded",
                "failed",
                "quality_failed",
                "blocked",
                "repairing",
            }
        ):
            continue
        artifacts = [
            ("candidate", None, row.get("candidate")),
            ("integration", None, row.get("integration")),
        ]
        artifacts.extend(
            ("candidate_history", i, value)
            for i, value in enumerate(row.get("candidate_history", []))
        )
        for field, index, candidate in artifacts:
            if not candidate or candidate.get("artifacts_retired"):
                continue
            if field == "integration":
                relative = ".harness/delivery/integrations/" + fingerprint(
                    [row["id"], row["merge"]["head"], row["merge"]["result_commit"]]
                )
            else:
                attempt = (
                    row["attempts"] if field == "candidate" else candidate["attempt"]
                )
                relative = (
                    ".harness/delivery/candidates/" + row["id"] + "/" + str(attempt)
                )
            path = manager.store.root / relative
            if Path(candidate["workspace"]).parent != path:
                raise ValueError("Delivery artifact ownership path changed.")
            if path.exists():
                result.append(
                    {
                        "id": row["id"]
                        if field == "candidate"
                        else field
                        + "_"
                        + fingerprint([row["id"], candidate["commit"], index]),
                        "record_id": row["id"],
                        "field": field,
                        "index": index,
                        "path": relative,
                        "version": directory_version(manager, path),
                    }
                )
    return result


def retire_candidate(manager, row, item, completed):
    source = manager.store.root / item["path"]
    target_ref = (
        ".harness/service_operations/quarantine/" + row["id"] + "/" + item["id"]
    )
    target = manager.store.root / target_ref
    if source.exists():
        if directory_version(manager, source) != item["version"]:
            raise ValueError("Candidate retirement preview is stale.")
        if target.exists():
            raise ValueError("Inspect existing retirement quarantine.")
        with (
            SafeFile(manager.store.root, item["path"]) as src,
            SafeFile(manager.store.root, target_ref, create_parents=True) as dst,
        ):
            info = os.stat(src.parts[-1], dir_fd=src.fds[-1], follow_symlinks=False)
            if not stat.S_ISDIR(info.st_mode):
                raise ValueError("Candidate directory binding changed.")
            _require_parked(manager)
            os.rename(
                src.parts[-1],
                dst.parts[-1],
                src_dir_fd=src.fds[-1],
                dst_dir_fd=dst.fds[-1],
            )
    if target.exists():
        if directory_version(manager, target) != item["version"]:
            raise ValueError(
                "Retirement quarantine changed; inspect it before recovery."
            )
        if not shutil.rmtree.avoids_symlink_attacks:
            raise ValueError("Secure directory removal is unavailable.")
        with SafeFile(manager.store.root, target_ref) as dst:
            _require_parked(manager)
            shutil.rmtree(dst.parts[-1], dir_fd=dst.fds[-1])
    with manager.store.db.write() as conn:
        _require_parked(manager, connection=conn)
        candidate = manager.store.db._get(conn, "service_changesets", item["record_id"])
        artifact = (
            candidate[item["field"]]
            if item["index"] is None
            else candidate[item["field"]][item["index"]]
        )
        if not artifact.get("artifacts_retired"):
            artifact.update(artifacts_retired=True)
            artifact.pop("files", None)
            candidate.pop("primary_expected", None)
            candidate["revision"] += 1
            manager.store.db._put(conn, "service_changesets", item["record_id"], candidate)
        # The retired marker changes the business fingerprint. Advance the
        # operation in the same commit, so replay never sees a stale preview
        # due to its own candidate retirement.
        saved = manager.store.db._get(conn, "service_operations", row["id"])
        saved.update(
            revision=saved["revision"] + 1,
            progress={
                "completed": {**completed, "candidate:" + item["id"]: {"retired": True}},
                "business": fingerprint(_business_fingerprints(manager, connection=conn)),
            },
        )
        manager.put(conn, saved)


def preview(manager):
    if manager.store.get(manager.runtime.id).get("operations_phase") != "parked":
        raise ValueError("Park service before retention planning.")
    pins = refresh(manager)
    from homebrew_harness.storage.checkpoint_retirement import preview as retire_preview
    from homebrew_harness.storage.history_gc import preview as artifact_preview
    from homebrew_harness.storage.incremental_gc import preview as incremental_preview

    bound_roots = roots(manager)
    workspaces = workspace_plan(manager, pins)
    retiring = {item["workspace"] for item in workspaces}
    plans = {}
    for name, root in bound_roots.items():
        check()
        # The whole revision is retiring; avoid mutating it with per-root GC
        # after taking the retirement inventory.
        if str(root) in retiring:
            continue
        plans[name] = {
            "retirement": retire_preview(
                root,
                days=manager.spec["retention_days"],
                keep_recent=manager.spec["keep_recent"],
            ),
            "artifacts": artifact_preview(
                root, retention_days=manager.spec["retention_days"]
            ),
            "incremental": incremental_preview(root),
        }
    return {
        "business": business_fingerprint(manager),
        "pins": pins,
        "plans": plans,
        "candidates": candidate_plan(manager, pins),
        "workspaces": workspaces,
    }


def perform(manager, row):
    if row["kind"] == "retention_preview":
        return preview(manager)
    _require_parked(manager)
    plan = manager.get(row["payload"]["id"])
    if plan["kind"] != "retention_preview" or plan["state"] != "completed":
        raise ValueError("Use a completed service retention preview.")
    progress = row.get("progress") or {
        "completed": {},
        "business": plan["result"]["business"],
    }
    result = progress["completed"]
    workspaces = plan["result"].get("workspaces", [])
    business = business_fingerprint(manager)
    if progress["business"] != business:
        intent = progress.get("workspace_retirement", {})
        if intent.get("business") != business or not any(
            item["id"] == intent.get("id") and not os.path.lexists(item["workspace"])
            and "workspace:" + item["id"] not in result for item in workspaces
        ):
            raise ValueError("Service retention preview is stale.")
    _require_parked(manager)
    refresh(manager)
    from homebrew_harness.storage.checkpoint_retirement import retire
    from homebrew_harness.storage.history_gc import apply
    from homebrew_harness.storage.incremental_gc import prune

    retiring = {item["workspace"] for item in workspaces}
    for name, root in roots(manager).items():
        if name in result or str(root) in retiring:
            continue
        part = plan["result"]["plans"][name]
        _require_parked(manager)
        retired = retire(root, part["retirement"])
        _require_parked(manager)
        artifacts = apply(root, part["artifacts"])
        _require_parked(manager)
        result[name] = {
            "retirement": retired,
            "artifacts": artifacts,
            "incremental": prune(root, part["incremental"]),
        }
        manager.update(
            row,
            progress={"completed": result, "business": business_fingerprint(manager)},
        )
    for item in plan["result"].get("candidates", []):
        name = "candidate:" + item["id"]
        if name in result:
            continue
        _require_parked(manager)
        retire_candidate(manager, row, item, result)
        result[name] = {"retired": True}
    for item in workspaces:
        name = "workspace:" + item["id"]
        if name in result:
            continue
        retire_workspace(manager, item, row=row, completed=result)
        result[name] = {"retired": True}
        manager.update(
            row,
            progress={"completed": result, "business": business_fingerprint(manager)},
        )
    return result
