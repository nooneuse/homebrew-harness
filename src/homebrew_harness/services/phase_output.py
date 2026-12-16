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


def evidence_update(overview, evidence, project, observed, *, drafting=False):
    """Describe newer observations both during a phase and when resuming its history."""
    changed = [
        {"path": path, "previous": value, "current": observed[path]}
        for path, value in evidence.items()
        if value != observed[path]
    ]
    overview_changed = overview != overview_signature(project)
    if not overview_changed and not changed:
        return None
    if drafting:
        instruction = (
            "Use the updated observations to revise the public reply. Preserve the Lead assessment "
            "and submit only communication."
        )
    else:
        instruction = (
            "Re-read relevant changed files, exclude irrelevant evidence with evidence_paths, "
            "and submit a current candidate."
        )
    return {
        **({"project_evidence_update": project} if overview_changed else {}),
        "changed_files": changed,
        "instruction": (
            "These repository observations supersede earlier evidence. User requirements are unchanged. "
            + instruction
        ),
    }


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
