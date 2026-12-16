"""Provision a private Run workspace before publishing its location on a Work."""

import os
import shutil
import sqlite3
import stat
from contextlib import contextmanager, nullcontext
from pathlib import Path

from homebrew_harness.execution.source_snapshot import snapshot
from homebrew_harness.runtime.errors import boundary_error
from homebrew_harness.runtime.limits import current_limits
from homebrew_harness.runtime.runtime_state import RecoveryRequired
from homebrew_harness.security.file_visibility import host_managed_parts, reserved_alias
from homebrew_harness.security.safe_files import SafeFile, canonical_root
from .spec import WORK_ID

ISOLATED_ROOT = Path(".harness/workspaces")
REPAIR_ROOT = Path(".harness/delivery/repairs")


class PrivateRunUnavailable(RecoveryRequired):
    """Recovery is confined to one Work's private Run storage."""


@contextmanager
def run_storage(runtime, work):
    """Scope only child DB operations, keeping service reads and writes outside."""
    try:
        yield
    except (RecoveryRequired, sqlite3.DatabaseError) as error:
        # child_for validates private paths, including repairs in shared mode.
        workspace = work.get("run_workspace")
        if not workspace or Path(workspace) == Path(runtime.spec.workspace):
            raise
        raise boundary_error(PrivateRunUnavailable, "isolated_run_unavailable",
                             "Isolated Run storage is unavailable.") from error


def _is_owned(store_root, path, prefixes):
    try:
        store = Path(store_root).absolute()
        control = canonical_root(store)
        path = Path(path).absolute()
        # Accept the configured spelling of the store (e.g. /tmp on macOS),
        # but not traversal or symlinks under it, even to the same owner.
        relative = path.relative_to(store if path.is_relative_to(store) else control)
        if ".." in relative.parts or not any(
            relative != prefix and relative.is_relative_to(prefix) for prefix in prefixes
        ):
            return False
        selected = control / relative
        if canonical_root(selected) != selected:
            return False
        with SafeFile(control, str(relative)) as entry:
            return stat.S_ISDIR(
                os.stat(entry.parts[-1], dir_fd=entry.fds[-1], follow_symlinks=False).st_mode
            )
    except (OSError, ValueError, RuntimeError):
        return False


def is_isolated_workspace(store_root, path):
    return _is_owned(store_root, path, (ISOLATED_ROOT,))


def is_owned_workspace(store_root, path):
    return _is_owned(store_root, path, (REPAIR_ROOT, ISOLATED_ROOT))


def workspace_in_use(runtime, workspace, *, connection=None):
    with runtime.store.db.connection() if connection is None else nullcontext(connection) as conn:
        return any(
            Path(location or runtime.spec.workspace) == workspace
            for (location,) in conn.execute(
                "SELECT json_extract(value,'$.run_workspace') FROM records "
                "WHERE section='service_work' AND owner=? AND json_extract(value,'$.state')='in_progress'",
                ("service:" + runtime.id,),
            )
        )


def _create_revision(control, relative, work):
    with SafeFile(control, str(relative), create_parents=True) as entry:
        fd, name = entry.fds[-1], entry.parts[-1]
        root = control / relative
        if os.path.lexists(root):
            if (
                work.get("run_id")
                or not is_isolated_workspace(control, root)
                or (root / "workspace").is_symlink()
                or os.path.lexists(root / "workspace/.harness")
                or not shutil.rmtree.avoids_symlink_attacks
            ):
                raise ValueError("Refusing to replace an existing Work workspace.")
            # No Run could have started here; discard any partial fetch/copy.
            entry.verify_binding()
            shutil.rmtree(name, dir_fd=fd)
        os.mkdir(name, 0o700, dir_fd=fd)
        os.fsync(fd)
    with SafeFile(control, str(relative / "workspace")) as entry:
        os.mkdir(entry.parts[-1], 0o700, dir_fd=entry.fds[-1])
        os.fsync(entry.fds[-1])
    return root / "workspace"


def _copy_visible(source, workspace, limits):
    files = snapshot(source, skip_symlinks=True, **limits)
    remaining = limits["max_bytes"]
    for name, metadata in files.items():
        parts = Path(name).parts
        if host_managed_parts(parts) or reserved_alias(parts):
            continue
        with SafeFile(source, name) as entry:
            raw, version, _ = entry.snapshot(max_bytes=remaining)
        if raw is None or list(version[:-1]) != metadata["version"] or version[-1].hex() != metadata["sha256"]:
            raise ValueError("Workspace input changed during isolated copy.")
        remaining -= len(raw)
        with SafeFile(workspace, name, create_parents=True) as entry:
            entry.publish(raw, None, 0o755 if metadata["executable"] else 0o644)


def _checkout(delivery, base, workspace, limits):
    git = delivery.git
    repo = workspace.parent / "repo.git"
    git_dir = "--git-dir=" + str(repo)
    git.run(["init", "--bare", "--template=", str(repo)])
    git.run(
        [git_dir, "fetch", "--no-tags", "--no-recurse-submodules", git.values["remote"], base],
        credentials=True,
    )
    tree = git.tree(repo, base)
    paths = {p for name in tree for p in (Path(name), *Path(name).parents) if p.parts}
    if len(tree) > limits["max_files"] or len(paths) > limits["max_paths"]:
        raise ValueError("Isolated Work file inventory exceeds its snapshot limits.")
    remaining = limits["max_bytes"]
    for name, item in tree.items():
        raw = git.run(
            [git_dir, "cat-file", "blob", item["oid"]],
            max_output=min(remaining, current_limits().git_output_bytes),
        )
        remaining -= len(raw)
        with SafeFile(workspace, name, create_parents=True) as entry:
            entry.publish(raw, None, 0o755 if item["mode"] == "100755" else 0o644)
    git.run([git_dir, "update-ref", "refs/heads/work", base])
    git.run([git_dir, "symbolic-ref", "HEAD", "refs/heads/work"])
    git.run([git_dir, "config", "core.bare", "false"])
    git.run([git_dir, "config", "core.worktree", str(workspace)])
    with SafeFile(workspace, ".git") as entry:
        entry.publish(("gitdir: " + str(repo) + "\n").encode(), None, 0o644)
    git.run([git_dir, "read-tree", base])


def prepare_work_workspace(runtime, work):
    if work.get("run_workspace"):
        if not is_owned_workspace(runtime.store.root, Path(work["run_workspace"])):
            raise ValueError("Run workspace is outside its owner or is missing.")
        return work

    control = canonical_root(runtime.store.root)
    identity, revision = work["id"], work["requirements_revision"]
    if not WORK_ID.fullmatch(identity) or type(revision) is not int or revision < 0:
        raise ValueError("Invalid isolated Work workspace identity.")
    if work.get("run_id"):
        raise ValueError("Cannot provision a workspace after a Run has started.")
    limits = work["run_spec"]["snapshot_limits"]
    delivery = runtime.maintenance and runtime.maintenance.delivery
    if delivery:
        base = delivery.git.ref(delivery.spec["target_branch"])
        if not base:
            raise ValueError("Delivery target branch is missing.")
    workspace = _create_revision(control, ISOLATED_ROOT / identity / f"rev_{revision}", work)
    if delivery:
        _checkout(delivery, base, workspace, limits)
        baseline = {"files": snapshot(workspace, **limits), "head": base}
    else:
        _copy_visible(Path(runtime.spec.workspace), workspace, limits)
        baseline = None
    return runtime.store.update_work(
        runtime.header, identity, expected_revision=work["revision"],
        run_workspace=str(workspace), isolated_workspace=True, baseline=baseline,
    )
