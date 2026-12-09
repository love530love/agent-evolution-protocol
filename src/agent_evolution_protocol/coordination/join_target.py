"""Answer exactly one question: where does this project join the collaboration?

The failure this exists to prevent was measured on 2026-12-09, in a *second*
project that had adopted this protocol:

* ``aep route`` reported ``coord_root = E:\\Downloads\\...\\coordination`` with
  ``confidence: high``.  That path did not exist.  It was the *computed default*
  (``<workspace>/coordination``), not a discovered fact, and nothing in the
  packet said so -- while ``confidence`` referred to intent classification and
  read as "this route is trustworthy".
* The teammates' actual traces lived in a different root on another drive,
  owned by another agent.
* ``configured_root`` refuses a ``coord_root`` outside the workspace, so an agent
  that trusted the router would have created a *second* root for the same task
  id -- the one thing that reliably produces two agents doing the same work.

So the protocol had two answers that both looked authoritative and one of them
was empty.  This module collapses them into one answer with its provenance
attached, and makes "no root" a loud, actionable state instead of an invented
path.

The rule: a coordination root is usable only when it is either the project's own
existing layout, or explicitly *declared by this machine* and still verifiable.
Everything else is reported absent.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path

__all__ = [
    "JOIN_FILE", "SCHEMA", "resolve", "declare", "read_declared",
    "declared_root", "has_layout", "task_present", "audit",
]

JOIN_FILE = Path(".aep") / "join.json"
SCHEMA = "aep.join-target-v1"

# A coordination root is not a directory name, it is a layout.  Testing for the
# directory alone is how an empty folder created by a typo gets treated as a
# working collaboration area.
LAYOUT_MARKERS = ("messages", "sessions", "task_states")


def has_layout(root: Path) -> bool:
    """True when *root* already looks like a coordination root."""
    try:
        return any((Path(root) / marker).is_dir() for marker in LAYOUT_MARKERS)
    except OSError:
        return False


def task_present(root: Path, task: str) -> bool:
    """True when *task* already has state in *root*.

    This is the fact that decides "join here" versus "you are about to create a
    second home for someone else's task".
    """
    if not task:
        return False
    try:
        return (Path(root) / "task_states" / f"{task}.json").is_file()
    except OSError:
        return False


def read_declared(workspace: Path) -> dict:
    """Read ``.aep/join.json``; an unreadable declaration is not a declaration.

    Returning ``{}`` for a corrupt file is deliberate.  A half-written pointer
    must never be interpreted as permission to use whatever path it names.
    """
    path = Path(workspace) / JOIN_FILE
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        return {}
    coord_root = data.get("coord_root")
    if not isinstance(coord_root, str) or not coord_root.strip():
        return {}
    return data


def declared_root(workspace: Path) -> tuple[Path | None, str]:
    """Return ``(root, state)`` for this machine's declaration.

    ``state`` is one of:

    ``NONE``
        No declaration.  Callers must fall through to their own defaults.
    ``READY``
        Declared *and* the target still has a coordination layout.
    ``UNREACHABLE``
        Declared but the target lost its layout (unmounted drive, moved
        folder).  This is deliberately **not** a fall-through state: silently
        using a local default here is exactly the split this module exists to
        prevent, so callers raise instead.
    """
    declared = read_declared(workspace)
    if not declared:
        return None, "NONE"
    root = Path(declared["coord_root"]).resolve()
    return root, ("READY" if has_layout(root) else "UNREACHABLE")


def _verdict(source: str, layout: bool, outside: bool = False) -> str:
    if outside:
        # A path that escapes the workspace is reported, never used.  This is
        # the v0.6.16 anti-copy rule; it is not relaxed for declared roots.
        return "OUTSIDE_WORKSPACE"
    if source == "declared_join" and not layout:
        # Declared but unreachable is its own state: the project *intends* to
        # share a root and that root is gone (unmounted drive, moved folder).
        # Falling back to a local default here is what creates the split.
        return "DECLARED_UNREACHABLE"
    return "READY" if layout else "ABSENT"


def resolve(workspace: Path, *, explicit: str | os.PathLike[str] | None = None,
            task: str = "", env: dict | None = None) -> dict:
    """Return the single join answer, with the provenance that produced it.

    Precedence, and why:

    1. ``explicit`` -- the caller named it; nothing else may override that.
    2. ``AEP_COORD_ROOT`` -- a deliberate per-shell override.
    3. ``.aep/join.json`` -- this machine declared "this project joins there".
       Only honoured while the target still has a layout.
    4. ``.aep/workspace.json`` ``coord_root`` -- the project's own root.  An
       absolute value outside the workspace is reported, never used: that is
       the v0.6.16 anti-copy rule and it stays intact.
    5. ``<workspace>/coordination`` -- a *default*, reported as such.  A default
       is never presented as a discovered root.
    """
    environment = env if env is not None else os.environ
    workspace = Path(workspace).resolve()
    default_root = workspace / "coordination"
    declared = read_declared(workspace)
    config = _workspace_config(workspace)

    # (source, root, outside_workspace)
    candidates: list[tuple[str, Path, bool]] = []
    if explicit is not None:
        candidates.append(("explicit", Path(explicit).resolve(), False))
    elif environment.get("AEP_COORD_ROOT"):
        candidates.append(("env", Path(environment["AEP_COORD_ROOT"]).resolve(), False))
    else:
        if declared:
            candidates.append(("declared_join", Path(declared["coord_root"]).resolve(), False))
        configured, outside = _configured_coord_root(workspace, config)
        if configured is not None:
            candidates.append(("workspace_config", configured, outside))
        candidates.append(("default", default_root, False))

    # "Layout beats no layout": a configured path that is merely empty must not
    # outrank a declared root that actually holds the team's state.  A root that
    # escapes the workspace never competes at all.
    usable = [entry for entry in candidates if not entry[2]]
    chosen = usable[0]
    for entry in usable:
        if has_layout(entry[1]):
            chosen = entry
            break
    else:
        # Nothing has a layout.  Report the strongest *intent* so the operator
        # sees what the project meant, and let the verdict say it is not there.
        for entry in usable:
            if entry[0] == "declared_join":
                chosen = entry
                break
        else:
            for entry in candidates:
                if entry[2]:
                    chosen = entry
                    break

    chosen_source, chosen_root, chosen_outside = chosen
    layout = has_layout(chosen_root)
    verdict = _verdict(chosen_source, layout, chosen_outside)
    present = task_present(chosen_root, task)
    return {
        "schema": SCHEMA,
        "workspace": str(workspace),
        "coord_root": str(chosen_root),
        "source": chosen_source,
        "exists": chosen_root.is_dir(),
        "layout": layout,
        "outside_workspace": chosen_outside,
        "verdict": verdict,
        # The one boolean a caller should branch on.  ``coord_root`` always
        # names the candidate under discussion, including an unusable one, so
        # that the operator can see what was rejected; ``usable`` says whether
        # writing there is allowed.
        "usable": verdict == "READY",
        "task": task,
        "task_present": present,
        "declared": {
            "present": bool(declared),
            "coord_root": declared.get("coord_root", ""),
            "task": declared.get("task", ""),
            "declared_by": declared.get("declared_by", ""),
            "declared_at": declared.get("declared_at", ""),
        },
        "candidates": [{"source": source, "coord_root": str(root),
                        "exists": root.is_dir(), "layout": has_layout(root),
                        "outside_workspace": outside}
                       for source, root, outside in candidates],
        "next": _next_step(verdict, chosen_root, workspace, task, present),
    }


def _next_step(verdict: str, coord_root: Path, workspace: Path, task: str,
               present: bool) -> str:
    if verdict == "READY" and present:
        return (f"aep --coord-root {coord_root} coord-digest --agent <you>"
                "  (task state already exists here; read it before writing)")
    if verdict == "READY":
        return f"aep --coord-root {coord_root} inspect --markdown"
    if verdict == "DECLARED_UNREACHABLE":
        return (f"declared root is gone: {coord_root}.  Restore the drive/path, or "
                f"re-declare with: aep coord-join-declare --coord-root <path> --task "
                f"{task or '<TASK>'} --apply")
    if verdict == "OUTSIDE_WORKSPACE":
        return (f"the configured coord_root ({coord_root}) points outside this "
                f"workspace and is ignored; pass --coord-root explicitly, or "
                f"declare a verified root with: aep coord-join-declare "
                f"--coord-root <existing root> --task {task or '<TASK>'} --apply")
    return (f"no coordination root here yet.  Either start one "
            f"(aep workspace-init --workspace {workspace}) or join an existing "
            f"shared one (aep coord-join-declare --coord-root <existing root> "
            f"--task {task or '<TASK>'} --apply)")


def _workspace_config(workspace: Path) -> dict:
    path = Path(workspace) / ".aep" / "workspace.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _configured_coord_root(workspace: Path, config: dict) -> tuple[Path | None, bool]:
    """Return ``(resolved, outside_workspace)`` for ``workspace.json``.

    An escaping path is returned with ``outside_workspace=True`` so the caller
    can *report* it.  It is never offered as a usable candidate.
    """
    raw = config.get("coord_root")
    if not isinstance(raw, str) or not raw.strip():
        return None, False
    path = Path(raw)
    resolved = (path if path.is_absolute() else workspace / path).resolve()
    try:
        resolved.relative_to(workspace)
    except ValueError:
        return resolved, True
    return resolved, False


def declare(workspace: Path, coord_root: Path, *, task: str = "", actor: str = "",
            note: str = "", apply: bool = False) -> dict:
    """Record "this project joins that root", but only for a root that exists.

    Refusing to declare an absent root is the whole point.  The failure being
    designed out is a pointer written first and never verified: it then reads as
    authoritative forever, and the next agent joins an empty folder.
    """
    workspace = Path(workspace).resolve()
    coord_root = Path(coord_root).resolve()
    if not actor.strip():
        raise ValueError("actor required: a declaration without an author is anonymous authority")
    if not note.strip():
        raise ValueError("note required: say why this project shares that root")
    if not coord_root.is_dir():
        raise ValueError(f"refusing to declare a root that does not exist: {coord_root}")
    if not has_layout(coord_root):
        raise ValueError(
            f"refusing to declare {coord_root}: it has no coordination layout "
            f"({'/'.join(LAYOUT_MARKERS)}).  Run workspace-init there, or point at "
            f"the root that actually holds the team's state.")
    if task and not task_present(coord_root, task):
        raise ValueError(
            f"refusing to declare {coord_root} for {task}: that task has no state "
            f"there (task_states/{task}.json).  If the task lives elsewhere, declare "
            f"that root; if it does not exist yet, omit --task and create it after joining.")
    record = {
        "schema": SCHEMA,
        "workspace": str(workspace),
        "coord_root": str(coord_root),
        "task": task,
        "declared_by": actor,
        "declared_at": datetime.now(timezone.utc).isoformat(),
        "note": note,
    }
    if not apply:
        return {"status": "PLAN_ONLY", "path": str(workspace / JOIN_FILE), "record": record}
    path = workspace / JOIN_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(temporary, path)
    return {"status": "DECLARED", "path": str(path), "record": record}


def _read_json(path: Path) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _survey(root: Path) -> dict:
    """Read one root's task states, claims and sessions.  Read-only."""
    root = Path(root)
    survey = {"coord_root": str(root), "exists": root.is_dir(),
              "layout": has_layout(root), "tasks": {}, "claims": {},
              "sessions": [], "errors": []}
    if not survey["layout"]:
        return survey
    for path in sorted((root / "task_states").glob("*.json")):
        if path.name.endswith(".superseded.json"):
            continue
        record = _read_json(path)
        if record:
            survey["tasks"][path.stem] = {
                "owner": str(record.get("owner", "")),
                "phase": str(record.get("phase", "")),
                "at": str(record.get("at", "")),
                "path": str(path),
            }
    for path in sorted((root / "claims").glob("*/owner.json")):
        record = _read_json(path)
        if record:
            survey["claims"][path.parent.name] = {
                "agent": str(record.get("agent", "")),
                "expires_at": str(record.get("expires_at", "")),
                "path": str(path),
            }
    for path in sorted((root / "sessions").glob("*.json")):
        survey["sessions"].append(path.stem)
    return survey


def _recommend(task: str, surveys: list[dict]) -> dict:
    """Say which copy is the original, or refuse to guess.

    The rule is deliberately mechanical so the answer can be recomputed by
    anyone: an existing claim outranks everything, then the earliest state.
    Two different claim owners is never resolved here.
    """
    holders = [(s, s["claims"][task]) for s in surveys if task in s["claims"]]
    owners = {claim["agent"] for _, claim in holders if claim["agent"]}
    if len(owners) > 1:
        return {"action": "AMBIGUOUS",
                "reason": ("different agents hold a claim on this task id in "
                           "different roots; a human must decide which is real"),
                "claimants": sorted(owners)}
    if holders:
        keep = holders[0][0]
        return {"action": "KEEP", "coord_root": keep["coord_root"],
                "reason": ("only this root holds the claim"
                           if len(holders) == 1 else
                           "the same agent holds the claim in both roots"),
                "claimed_by": sorted(owners)}
    stamped = [(s, s["tasks"].get(task, {}).get("at", "")) for s in surveys]
    known = [(s, at) for s, at in stamped if at]
    if len(known) < len(stamped):
        return {"action": "AMBIGUOUS",
                "reason": "at least one copy has no timestamp; the original cannot be ordered"}
    known.sort(key=lambda pair: pair[1])
    if len(known) > 1 and known[0][1] == known[1][1]:
        return {"action": "AMBIGUOUS",
                "reason": "both copies carry the same timestamp"}
    return {"action": "KEEP", "coord_root": known[0][0]["coord_root"],
            "reason": "earliest task state is the original"}


def audit(roots: list, task: str = "") -> dict:
    """Find one task id living in more than one coordination root.

    Read-only, and it never resolves an ambiguity: two roots that both look
    authoritative is precisely the state a human has to see.  What it does add
    is the *recomputation* -- claim first, then earliest timestamp -- so the
    answer is not a matter of taste.

    The convergence this supports is deliberately non-destructive: declare the
    surviving root, then rename the losing state to ``*.superseded.json``
    (which this module already ignores when surveying).  Nothing is deleted.
    """
    # Resolve and de-duplicate before surveying.  On Windows the same directory
    # can be spelled ``C:\Users\RUNNER~1\...`` or ``C:\Users\runneradmin\...``,
    # and one root passed twice must not be reported as a split with itself.
    seen: dict[str, Path] = {}
    for root in roots:
        try:
            resolved = Path(root).resolve()
        except OSError:
            resolved = Path(root)
        seen.setdefault(str(resolved).casefold(), resolved)
    surveys = [_survey(root) for root in seen.values()]
    live = [s for s in surveys if s["layout"]]
    everywhere: dict[str, list[dict]] = {}
    for survey in live:
        for name in survey["tasks"]:
            everywhere.setdefault(name, []).append(survey)

    duplicates = []
    for name in sorted(everywhere):
        holders = everywhere[name]
        if len(holders) < 2:
            continue
        if task and name != task:
            continue
        duplicates.append({
            "task": name,
            "roots": [s["coord_root"] for s in holders],
            "recommend": _recommend(name, holders),
            "copies": [{"coord_root": s["coord_root"],
                        "task_state": s["tasks"][name],
                        "claim": s["claims"].get(name)} for s in holders],
        })

    if not live:
        verdict = "NO_LAYOUT"
    elif duplicates:
        verdict = "SPLIT"
    else:
        verdict = "SINGLE"
    if task and not duplicates and verdict == "SINGLE":
        verdict = "SINGLE"

    return {
        "schema": "aep.join-audit-v1",
        "verdict": verdict,
        "task": task,
        "roots": surveys,
        "duplicates": duplicates,
        "unique_tasks": {s["coord_root"]: sorted(set(s["tasks"]) - {d["task"] for d in duplicates})
                         for s in live},
        "next": _audit_next(verdict, duplicates),
    }


def _audit_next(verdict: str, duplicates: list[dict]) -> str:
    if verdict == "NO_LAYOUT":
        return ("none of these paths is a coordination root; check the paths before "
                "concluding anything about who joined where")
    if verdict == "SINGLE":
        return "no task id lives in two roots; nothing to converge"
    decided = [d for d in duplicates if d["recommend"]["action"] == "KEEP"]
    undecided = [d for d in duplicates if d["recommend"]["action"] != "KEEP"]
    parts = []
    if decided:
        first = decided[0]
        parts.append(
            f"declare the surviving root: aep coord-join-declare --coord-root "
            f"{first['recommend']['coord_root']} --task {first['task']} "
            f"--actor <you> --note '<why>' --apply")
        parts.append(
            "then rename the losing copy to <task>.superseded.json -- do not delete it")
    if undecided:
        parts.append(f"{len(undecided)} task id(s) need a human decision; this command "
                     f"will not pick one")
    return "; ".join(parts)
