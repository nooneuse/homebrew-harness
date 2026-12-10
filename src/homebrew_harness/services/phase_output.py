"""Prepared Service phase outputs and the knowledge actually used to produce them."""

import copy

from .protocol import fingerprint
from .project_context import file_version


def overview_signature(project):
    if project is None:
        return None
    data = copy.deepcopy(project)
    data.pop("version", None)  # The full source inventory is navigation, not a dependency.
    for document in data.get("documents", []):
        document.pop("sha256", None)  # Unshown text does not invalidate an unchanged excerpt.
    return fingerprint(data)


def has_pr_snapshot(job):
    return bool(job and job["kind"] == "discussion" and job["input"].get("review_id"))


def evidence_file(root, path, *, pr_snapshot):
    if path.startswith("@base/"):
        if not pr_snapshot:
            raise ValueError("Base files require a fixed PR snapshot.")
        return root.parent / "base", path.removeprefix("@base/")
    return root, path


def versions(root, paths, *, pr_snapshot=False):
    if root is None:
        return {path: None for path in paths}
    values = {}
    for path in paths:
        try:
            source, relative = evidence_file(root, path, pr_snapshot=pr_snapshot)
            values[path] = file_version(source, relative)
        except (OSError, ValueError):
            values[path] = None
    return values


def identity(job, phase, binding, prompts, plan=None):
    return {
        "input": fingerprint(job["input"]), "phase": phase,
        "model": binding.identity(), "prompts": (prompts or {}).get("signature"),
        "plan": fingerprint(plan) if plan is not None else None,
        # Older PR phases recorded base reads under head paths.
        **({"evidence_paths": "head_and_base"} if has_pr_snapshot(job) else {}),
    }


def valid(output, signature, project, root):
    return bool(output and output["signature"] == signature
                and output["overview"] == overview_signature(project)
                and output["evidence"] == versions(root, output["evidence"], pr_snapshot="evidence_paths" in signature))
