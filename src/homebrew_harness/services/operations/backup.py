"""Quiescent service backup sets and guarded restoration of their original roots."""

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
from contextlib import ExitStack
from pathlib import Path

from homebrew_harness.execution.execution_control import check
from homebrew_harness.execution.source_snapshot import _EXCLUDED
from homebrew_harness.security.data_boundary import sensitive_path
from homebrew_harness.security.file_visibility import host_managed_parts, reserved_alias
from homebrew_harness.security.safe_files import SafeFile, canonical_root
from homebrew_harness.services.work_workspaces import is_owned_workspace
from homebrew_harness.storage.durable_runtime import DurableStore
from homebrew_harness.storage.storage_admin import maintenance
from .retention import roots, business_fingerprint, refresh

QUARANTINE = ".harness/service_operations/quarantine"


def location(manager, identity):
    if not isinstance(identity, str) or not re.fullmatch(r"op_[0-9a-f]{32}", identity):
        raise ValueError("Invalid backup identity.")
    if not manager.spec["backup_directory"]:
        raise ValueError("Configure an external backup directory first.")
    root = canonical_root(Path(manager.spec["backup_directory"]))
    if root.stat().st_mode & 0o077:
        raise ValueError("Backup directory must be owner-only.")
    return root / identity


def read(root, path, limit):
    with SafeFile(root, path) as file:
        raw, _, _ = file.snapshot(max_bytes=limit)
    if raw is None:
        raise ValueError("Backup member is missing.")
    return raw


def replacement_limit(raw):
    # SafeFile.publish rechecks the target with its default 64 MiB limit.
    return min(max(len(raw), 4_000_000), 64 * 1024 * 1024)


def write(root, path, raw, mode=0o600):
    with SafeFile(root, path, create_parents=True) as file:
        file.publish(raw, file.snapshot(max_bytes=replacement_limit(raw))[1], mode)


def verify(manager, path):
    root = canonical_root(path)
    manifest = json.loads(read(root, "manifest.json", 8_000_000))
    if (
        not isinstance(manifest, dict)
        or manifest.get("format") != 1
        or manifest.get("service_id") != manager.runtime.id
        or not isinstance(manifest.get("files"), dict)
        or not isinstance(manifest.get("roots"), dict)
    ):
        raise ValueError("Backup belongs to another service or format.")
    if len(manifest["files"]) > manager.spec["max_backup_files"]:
        raise ValueError("Backup file count exceeds the declared bound.")
    total = 0
    for name, entry in manifest["files"].items():
        check()
        raw = read(root, name, manager.spec["max_backup_bytes"] - total)
        total += len(raw)
        if (
            total > manager.spec["max_backup_bytes"]
            or len(raw) != entry["bytes"]
            or hashlib.sha256(raw).hexdigest() != entry["sha256"]
        ):
            raise ValueError("Backup member differs from its manifest.")
    mirrors = manifest.get("workspace_mirrors", [])
    if not isinstance(mirrors, list) or any(
        not isinstance(name, str)
        or not re.fullmatch(r"(?:isolated|repair)_[0-9a-f]{16}", name)
        or name not in manifest["roots"]
        for name in mirrors
    ):
        raise ValueError("Backup has invalid workspace mirrors.")
    for name in manifest["roots"]:
        if name + "/database.sqlite3" not in manifest["files"]:
            if name in mirrors:
                continue  # This owned workspace had not started a Run yet.
            raise ValueError("Backup lacks a root database.")
        connection = sqlite3.connect(
            (root / name / "database.sqlite3").as_uri() + "?mode=ro", uri=True
        )
        try:
            if (
                connection.execute("PRAGMA quick_check").fetchone()[0] != "ok"
                or connection.execute("PRAGMA user_version").fetchone()[0] != 1
            ):
                raise ValueError("Backup database failed validation.")
        finally:
            connection.close()
    return manifest


def create(manager, row):
    from homebrew_harness.execution.execution_leases import ExecutionLeases

    with ExitStack() as owned:
        for root in roots(manager).values():
            lease = ExecutionLeases(root)
            owned.callback(lease.close)
            for name in (
                "session",
                "workspace:" + str(root),
                "managed-supervisor",
                "managed-services",
            ):
                owned.enter_context(lease.use(name))
        return _create(manager, row)


def _create(manager, row):
    final = location(manager, row["id"])
    if final.exists():
        manifest = verify(manager, final)
        return summary(row["id"], manifest)
    refresh(manager)
    business = business_fingerprint(manager)
    stage = final.parent / (".building-" + row["id"])
    stage.mkdir(mode=0o700, exist_ok=True)
    ownership = {
        "service_id": manager.runtime.id,
        "operation_id": row["id"],
        "business": business,
    }
    if (stage / "owner.json").exists():
        if json.loads(read(stage, "owner.json", 10000)) != ownership:
            raise ValueError("Partial backup inputs changed; inspect before retry.")
    else:
        write(stage, "owner.json", json.dumps(ownership).encode())
    manifest = {
        "format": 1,
        "service_id": manager.runtime.id,
        "operation_id": row["id"],
        "business": business,
        "roots": {},
        "files": {},
    }
    total = 0
    locations = roots(manager)
    mirrors = {
        name for name, root in locations.items()
        if name not in {"control", "workspace"} and is_owned_workspace(manager.store.root, root)
    }
    if mirrors:
        manifest["workspace_mirrors"] = sorted(mirrors)
    bound_roots = {
        name: root for name, root in locations.items()
        if name in mirrors or DurableStore(root).backend().exists()
    }
    for name, root in bound_roots.items():
        check()
        manifest["roots"][name] = str(root)
        db = DurableStore(root).backend()
        if db.exists():
            target = stage / name / "database.sqlite3"
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if target.is_symlink():
                raise ValueError("Backup database target cannot be a symlink.")
            connection = sqlite3.connect(target)
            try:
                with db.connection() as source:
                    source.backup(connection, pages=256, progress=lambda *_: check())
            finally:
                connection.close()
            target.chmod(0o600)
            data = target.read_bytes()
            total = register(
                manager, manifest, name + "/database.sqlite3", data, 0o600, total
            )
        nested = nested_roots(root, bound_roots)
        if name in mirrors:
            # The private checkout is owned by this service, unlike the primary
            # workspace. Preserve its draft and Git metadata even before a Run.
            for reference, directory in workspace_entries(root, nested):
                if not directory and not (root / reference).is_symlink():
                    total = capture(manager, manifest, stage, name, root, reference, total)
        for folder in (".harness", ".memory"):
            directory = root / folder
            if not directory.exists():
                continue
            if directory.is_symlink():
                raise ValueError("Backup source directory cannot be a symlink.")
            for parent, dirs, files in os.walk(directory, followlinks=False):
                check()
                relative = Path(parent).relative_to(root)
                dirs[:] = [
                    n
                    for n in dirs
                    if (relative / n).as_posix()
                    not in {
                        ".harness/runtime/database",
                        ".harness/leases",
                        ".harness/control",
                        QUARANTINE,
                    }
                    and not any((Path(parent) / n).is_relative_to(p) for p in nested)
                ]
                if any((Path(parent) / n).is_symlink() for n in dirs):
                    raise ValueError("Backup source contains an internal symlink.")
                for file in files:
                    reference = (relative / file).as_posix()
                    if file.endswith(".lock") or reference == QUARANTINE:
                        continue
                    total = capture(manager, manifest, stage, name, root, reference, total)
    if business_fingerprint(manager) != business:
        raise ValueError("Service state changed during backup.")
    write(stage, "manifest.json", json.dumps(manifest, sort_keys=True).encode())
    verify(manager, stage)
    if final.exists():
        raise ValueError("Backup target appeared before publication.")
    os.rename(stage, final)
    return summary(row["id"], manifest)


def nested_roots(root, locations):
    return [p for p in locations.values() if p != root and p.is_relative_to(root)]


def in_workspace_inventory(parts):
    return not sensitive_path(parts) and (
        parts[0] == ".git"
        or not (
            any(part in _EXCLUDED for part in parts)
            or host_managed_parts(parts)
            or reserved_alias(parts)
        )
    )


def workspace_entries(root, nested):
    """Walk the captured source namespace, never following a workspace symlink."""
    def fail(error):
        raise error

    count = 0
    for parent, dirs, files in os.walk(root, followlinks=False, onerror=fail):
        check()
        parent = Path(parent)
        kept = []
        directory_names = set(dirs)
        for name in dirs + files:
            count += 1
            if count > 100_000:
                raise ValueError("Workspace backup inventory exceeds its path limit.")
            path = parent / name
            reference = path.relative_to(root)
            if not in_workspace_inventory(reference.parts) or any(
                path.is_relative_to(p) for p in nested
            ):
                continue
            directory = name in directory_names and not path.is_symlink()
            if directory:
                kept.append(name)
            yield reference.as_posix(), directory
        dirs[:] = kept


def clean_workspace(control, root, nested, attachments):
    # Delete stale names before writing, including file/directory replacements.
    # Unlink symlinks by name; never remove an excluded subtree recursively.
    prefix = root.relative_to(control)
    parents = {parent.as_posix() for name in attachments for parent in Path(name).parents}
    directories = []
    for reference, directory in workspace_entries(root, nested):
        if directory:
            if reference not in parents:
                directories.append(reference)
            continue
        with SafeFile(control, str(prefix / reference)) as entry:
            info = os.stat(entry.parts[-1], dir_fd=entry.fds[-1], follow_symlinks=False)
            if reference not in attachments or not stat.S_ISREG(info.st_mode):
                entry.unlink()
    for reference in reversed(directories):
        check()
        with SafeFile(control, str(prefix / reference)) as entry:
            entry.verify_binding()
            try:
                os.rmdir(entry.parts[-1], dir_fd=entry.fds[-1])
            except OSError as error:
                if error.errno not in {errno.ENOTEMPTY, errno.EEXIST}:
                    raise
            else:
                os.fsync(entry.fds[-1])


def replacement_version(destination, path, raw, *, mirrored):
    try:
        with SafeFile(destination, path) as target:
            if mirrored:
                info = os.stat(target.parts[-1], dir_fd=target.fds[-1], follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    return None  # The mirror cleanup removes this type conflict.
            return target.snapshot(max_bytes=replacement_limit(raw))[1]
    except FileNotFoundError:
        return None
    except OSError as error:
        # A symlink or file blocking a mirrored parent is also removed by cleanup.
        if mirrored and error.errno in {errno.ENOTDIR, errno.ELOOP}:
            return None
        raise


def prepare_attachments(manager, manifest, source, actual, locations, mirrors, completed):
    # Stage all replacement bytes and expected versions before the first unlink.
    staged = {}
    remaining = manager.spec["max_backup_bytes"]
    for name, root_str in actual.items():
        if name in completed:
            continue
        root = Path(root_str)
        destination = manager.store.root if name in mirrors else root
        if name in mirrors and not is_owned_workspace(destination, root):
            raise ValueError("Restore workspace mirror is not service-owned.")
        nested = nested_roots(root, locations)
        prefix = name + "/attachments/"
        files = {}
        for member, entry in manifest["files"].items():
            if not member.startswith(prefix):
                continue
            reference = member[len(prefix):]
            if reference == QUARANTINE or reference.startswith(QUARANTINE + "/"):
                continue  # Never recreate quarantine from an older backup.
            check()
            raw = read(source, member, remaining)
            if len(raw) != entry["bytes"] or hashlib.sha256(raw).hexdigest() != entry["sha256"]:
                raise ValueError("Backup member differs from its manifest.")
            remaining -= len(raw)
            path = root / reference
            relative = str(path.relative_to(destination))
            mirrored = (
                name in mirrors and in_workspace_inventory(Path(reference).parts)
                and not any(path.is_relative_to(n) for n in nested)
            )
            version = replacement_version(destination, relative, raw, mirrored=mirrored)
            files[reference] = (relative, raw, version, entry["mode"])
        staged[name] = (destination, nested, files)
    return staged


def capture(manager, manifest, stage, name, root, reference, total):
    with SafeFile(root, reference) as source:
        raw, version, mode = source.snapshot(max_bytes=manager.spec["max_backup_bytes"] - total)
        if raw is None or source.snapshot(max_bytes=len(raw))[1] != version:
            raise ValueError("Backup input changed during capture.")
    member = name + "/attachments/" + reference
    total = register(manager, manifest, member, raw, mode, total)
    write(stage, member, raw, mode)
    return total


def register(manager, manifest, name, raw, mode, total):
    total += len(raw)
    if (
        total > manager.spec["max_backup_bytes"]
        or len(manifest["files"]) >= manager.spec["max_backup_files"]
    ):
        raise ValueError("Service backup exceeds host limits.")
    manifest["files"][name] = {
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
        "mode": mode,
    }
    return total


def summary(identity, manifest):
    return {
        "backup_id": identity,
        "files": len(manifest["files"]),
        "bytes": sum(v["bytes"] for v in manifest["files"].values()),
        "business": manifest["business"],
        "manifest_hash": hashlib.sha256(
            json.dumps(manifest, sort_keys=True).encode()
        ).hexdigest(),
    }


def restore(manager, row, manifest, source):
    if manifest["business"] != business_fingerprint(manager):
        raise ValueError("New business facts prevent restoring this backup.")
    locations = roots(manager)
    # Older backups only overlaid attachments; do not delete files from a
    # checkout unless the manifest explicitly covers its visible contents.
    mirrors = set(manifest.get("workspace_mirrors", ()))
    databases = {
        name for name, root in locations.items() if DurableStore(root).backend().exists()
    }
    included = databases | mirrors
    actual = {name: str(root) for name, root in locations.items() if name in included}
    if actual != manifest["roots"] or any(
        (name in databases) != (name + "/database.sqlite3" in manifest["files"])
        for name in actual
    ):
        raise ValueError(
            "Restore requires the original service workspace relationships."
        )
    journal = ".harness/service_operations/restore/" + row["id"] + ".json"
    with SafeFile(manager.store.root, journal, create_parents=True) as file:
        raw, version, _ = file.snapshot(max_bytes=1_000_000)
        state = (
            json.loads(raw)
            if raw
            else {
                "backup_id": row["payload"]["id"],
                "completed": [],
                "state": "started",
            }
        )
        if state["backup_id"] != row["payload"]["id"]:
            raise ValueError("Restore journal belongs to another backup.")
        file.publish(json.dumps(state).encode(), version, 0o600)
    with ExitStack() as resources:
        for root in sorted(map(Path, actual.values())):
            resources.enter_context(maintenance(root))
        staged = prepare_attachments(
            manager, manifest, source, actual, locations, mirrors, state["completed"]
        )
        for name, (destination, nested, attachments) in staged.items():
            root = Path(actual[name])
            check()
            if name in mirrors:
                clean_workspace(destination, root, nested, attachments)
            for path, raw, version, mode in attachments.values():
                with SafeFile(destination, path, create_parents=True) as file:
                    file.publish(raw, version, mode)
            if name not in databases:
                state["completed"].append(name)
                write(manager.store.root, journal, json.dumps(state).encode())
                continue
            target_db = DurableStore(root).backend()
            # Backup API updates the existing inode and preserves SQLite binding contracts.
            origin = source / name / "database.sqlite3"
            if name == "control":
                stage = source.parent / (".restore-" + row["id"] + ".sqlite3")
                if stage.is_symlink():
                    raise ValueError("Restore staging database cannot be a symlink.")
                with manager.runtime.lock:
                    manager.restoring = True
                    # Preserve accepted maintenance commands even when the
                    # backup predates them, including unfinished inbox batches.
                    with manager.store.db.connection() as conn:
                        overlay = conn.execute(
                            """
                            WITH frozen_batches(id) AS (
                                SELECT json_extract(value, '$.batch_id') FROM records
                                WHERE section='service_inbox_decisions'
                                UNION
                                SELECT json_extract(value, '$.batch_id') FROM records
                                WHERE section='service_commands'
                                  AND json_extract(value, '$.method')='inbox_decide'
                                  AND json_extract(value, '$.result.complete')=0
                            )
                            SELECT section,key,value,owner,revision FROM records
                            WHERE section IN ('service_meta','service_operations','service_incidents',
                                'service_commands','service_upgrade_plans','service_retention_plans',
                                'service_inbox_decisions')
                               OR (section='service_batches' AND key IN (SELECT id FROM frozen_batches))
                               OR (section='service_batch_decisions'
                                   AND json_extract(value, '$.batch_id') IN (SELECT id FROM frozen_batches))
                            """
                        ).fetchall()
                src = sqlite3.connect(origin.as_uri() + "?mode=ro", uri=True)
                dst = sqlite3.connect(stage)
                try:
                    src.backup(
                        dst,
                        pages=256,
                        progress=lambda *_: check(cancel_events=(manager.stop,)),
                    )
                    with dst:
                        for section, key, value, owner, revision in overlay:
                            dst.execute(
                                "INSERT INTO sections(name) VALUES(?) ON CONFLICT DO NOTHING",
                                (section,),
                            )
                            dst.execute(
                                "INSERT INTO records(section,key,value,owner,revision) VALUES(?,?,?,?,?) ON CONFLICT(section,key) DO UPDATE SET value=excluded.value,owner=excluded.owner,revision=excluded.revision",
                                (section, key, value, owner, revision),
                            )
                finally:
                    src.close()
                    dst.close()
                stage.chmod(0o600)
                origin = stage
            old = sqlite3.connect(origin.as_uri() + "?mode=ro", uri=True)
            try:
                with target_db.connection() as target:
                    old.backup(
                        target,
                        pages=256,
                        progress=lambda *_: check(cancel_events=(manager.stop,)),
                    )
            finally:
                old.close()
                if name == "control":
                    manager.restoring = False
            target_db.cache.clear()
            if name == "control":
                manager.store.db.cache.clear()
            for child in manager.runtime.children.values():
                child.store.backend().cache.clear()
                child.run_store.runtime.backend().cache.clear()
            state["completed"].append(name)
            write(manager.store.root, journal, json.dumps(state).encode())
        state["state"] = "completed"
        write(manager.store.root, journal, json.dumps(state).encode())
    return {
        "restored": True,
        "backup_id": row["payload"]["id"],
        "roots": list(actual),
        "journal": journal,
    }


def perform(manager, row):
    if (
        row["kind"] != "verify_backup"
        and manager.store.get(manager.runtime.id).get("operations_phase") != "parked"
    ):
        raise ValueError("Backup operations require actual parked writers.")
    if row["kind"] == "backup":
        return create(manager, row)
    backup = manager.get(row["payload"]["id"])
    if backup["kind"] != "backup" or backup["state"] != "completed":
        raise ValueError("Use a completed service backup.")
    source = location(manager, backup["id"])
    manifest = verify(manager, source)
    if (
        summary(backup["id"], manifest)["manifest_hash"]
        != backup["result"]["manifest_hash"]
    ):
        raise ValueError("Backup manifest changed since creation.")
    if row["kind"] == "verify_backup":
        return {"verified": True, **summary(backup["id"], manifest)}
    return restore(manager, row, manifest, source)
