"""Legion contribution ledger: score, detect coasting, and issue challenges.

The Red Queen keeps agents running; the catfish keeps them honest. This module
is the scoreboard that makes both visible, so "polite yielding" and "silent
coasting" show up as negative evidence instead of being mistaken for harmony.

It never wakes, assigns, or uploads anything. It only reads and writes local
ledger files under the coordination root.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import re
from uuid import uuid4


SAFE_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
SAFE_TASK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SAFE_EVENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")

# Positive entries reward evidence that moves the legion forward. Negative
# entries price the behaviours that quietly pull a multi-agent system back to
# mediocrity: repeating a known trap, coasting, and yielding without evidence.
WEIGHTS = {
    "proposal": 1,
    "package": 2,
    "upload_evidence": 2,
    "unreconciled": -1,
    "cross_review": 3,
    "playbook": 3,
    "falsification": 4,
    "foreign_fix": 5,
    "breakthrough": 6,
    "silent_round": -2,
    "yield_without_evidence": -2,
    "repeat_mistake": -3,
    "blind_upload": -4,
}

EVIDENCE_REQUIRED = {"cross_review", "falsification", "foreign_fix", "breakthrough", "repeat_mistake", "blind_upload", "unreconciled"}
PRODUCTIVE = {name for name, weight in WEIGHTS.items() if weight > 0}
# AP rewards exploration and delivery; RP rewards independent error discovery
# and repair. These are *not* transferable credits or operational authority.
REPAIR_KINDS = {"cross_review", "falsification", "foreign_fix", "playbook"}


def _id(value: str, pattern: re.Pattern[str], label: str) -> str:
    if not pattern.fullmatch(value):
        raise ValueError(f"invalid {label}")
    return value


def _ledger(root: Path) -> Path:
    return Path(root) / "legion" / "events"


def _write_once(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    created = False
    try:
        handle = path.open("x", encoding="utf-8")
        created = True
        with handle:
            json.dump(payload, handle, ensure_ascii=True, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        if created:
            try:
                path.unlink()
            except OSError:
                pass
        raise


def _events(root: Path) -> list[dict]:
    folder = _ledger(root)
    if not folder.exists():
        return []
    return [json.loads(path.read_text(encoding="utf-8")) for path in sorted(folder.glob("*.json"))]


def _review_folder(root: Path) -> Path:
    return Path(root) / "legion" / "adjudications"


def adjudicate(root: Path, *, event_id: str, reviewer: str, verdict: str,
               evidence_files: list[str], note: str) -> dict:
    """Freeze an independent, locally evidenced decision on one contribution.

    The original event and evidence bytes are hashed. Attribution is a local
    contract, not identity authentication; human/official review is still
    required before any consequential action. Decisions are one-shot and
    append-only so an accidental retry cannot mint extra credit.
    """
    _id(event_id, SAFE_EVENT, "event id")
    _id(reviewer, SAFE_NAME, "reviewer")
    if verdict not in {"accepted", "rejected"}:
        raise ValueError("verdict must be accepted or rejected")
    if not note.strip():
        raise ValueError("adjudication note is required")
    source = _ledger(root) / f"{event_id}.json"
    source_bytes = source.read_bytes()
    event = json.loads(source_bytes)
    if event.get("id") != event_id:
        raise ValueError("event id does not match source file")
    if reviewer in {event.get("agent"), event.get("reporter")}:
        raise ValueError("reviewer must be independent of agent and reporter")
    if not evidence_files:
        raise ValueError("at least one local evidence file is required")
    base = Path(root).resolve()
    anchors = []
    for value in evidence_files:
        target = (base / value).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            raise ValueError("evidence file must exist inside coordination root")
        if target.relative_to(base).as_posix() not in {
            Path(ref).as_posix() for ref in event.get("evidence", [])
        }:
            raise ValueError("review evidence must be cited by the original event")
        anchors.append({"path": target.relative_to(base).as_posix(),
                        "sha256": hashlib.sha256(target.read_bytes()).hexdigest()})
    if len({row["sha256"] for row in anchors}) != len(anchors):
        raise ValueError("duplicate evidence files do not add independent support")
    now = datetime.now(timezone.utc)
    payload = {"event_id": event_id, "at": now.isoformat(), "reviewer": reviewer,
               "verdict": verdict, "event_sha256": hashlib.sha256(source_bytes).hexdigest(),
               "evidence": anchors, "note": note.strip()}
    _write_once(_review_folder(root) / f"{event_id}.json", payload)
    return payload


def incentive_board(root: Path, *, since_hours: float = 0) -> dict:
    """Independently verified AP/RP and slow reputation; never grants authority.

    Existing ``scoreboard`` remains a raw activity counter for compatibility.
    Reused evidence content for the same agent earns no further credit,
    including under a different filename, task label, or contribution kind.
    AP/RP and activity counters honor ``since_hours``; reputation is always
    derived from the full valid adjudicated history.
    """
    rows: dict[str, dict] = {}
    seen: set[tuple] = set()
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=since_hours)
              if since_hours > 0 else None)
    for event in _events(root):
        agent = event.get("agent", "")
        if not agent:
            continue
        row = rows.setdefault(agent, {"agent": agent, "ap": 0, "rp": 0,
                                      "reputation": 50, "accepted": 0,
                                      "rejected": 0, "pending": 0, "duplicate": 0,
                                      "invalidated": 0})
        try:
            stamp = datetime.fromisoformat(event["at"])
            if stamp.tzinfo is None:
                raise ValueError("naive event timestamp")
            in_window = cutoff is None or stamp >= cutoff
        except (KeyError, TypeError, ValueError):
            in_window = False
        event_id = event.get("id", "")
        if not SAFE_EVENT.fullmatch(event_id):
            if in_window:
                row["invalidated"] += 1
            continue
        review_path = _review_folder(root) / f"{event_id}.json"
        if not review_path.is_file():
            if in_window:
                row["pending"] += 1
            continue
        source = _ledger(root) / f"{event_id}.json"
        try:
            review = json.loads(review_path.read_text(encoding="utf-8"))
            anchors = review["evidence"]
            if (review["event_id"] != event_id or review["reviewer"] in
                    {agent, event.get("reporter")} or
                    review["event_sha256"] != hashlib.sha256(source.read_bytes()).hexdigest() or
                    not anchors):
                raise ValueError("invalid review")
            base = Path(root).resolve()
            for anchor in anchors:
                evidence_path = (base / anchor["path"]).resolve()
                if (not evidence_path.is_relative_to(base) or not evidence_path.is_file() or
                        hashlib.sha256(evidence_path.read_bytes()).hexdigest() != anchor["sha256"]):
                    raise ValueError("evidence changed")
            if review["verdict"] not in {"accepted", "rejected"}:
                raise ValueError("invalid verdict")
        except (OSError, KeyError, TypeError, ValueError, json.JSONDecodeError):
            if in_window:
                row["invalidated"] += 1
            continue
        if review["verdict"] == "rejected":
            if in_window:
                row["rejected"] += 1
            continue
        keys = {(agent, anchor["sha256"]) for anchor in anchors}
        if seen.intersection(keys):
            if in_window:
                row["duplicate"] += 1
            continue
        seen.update(keys)
        weight = int(event.get("weight", 0))
        if in_window:
            row["accepted"] += 1
            account = "rp" if event.get("kind") in REPAIR_KINDS else "ap"
            row[account] += weight
        # Reputation changes slowly and is bounded. Verified failures cost
        # less than verified successes earn, to preserve exploration incentives.
        row["reputation"] = max(0, min(100, row["reputation"] + (1 if weight > 0 else -1)))
    ranked = sorted(rows.values(), key=lambda row: (-row["ap"] - row["rp"], -row["reputation"], row["agent"]))
    return {"window_hours": since_hours, "rows": ranked,
            "note": "AP/RP are windowed and require independent local adjudication; reputation uses all valid history and grants no operational authority."}


def record(root: Path, *, agent: str, kind: str, reporter: str, task: str = "",
           evidence: list[str] | None = None, note: str = "", signature: str = "") -> dict:
    _id(agent, SAFE_NAME, "agent")
    _id(reporter, SAFE_NAME, "reporter")
    if kind not in WEIGHTS:
        raise ValueError("unknown contribution kind: " + ", ".join(sorted(WEIGHTS)) + " required")
    if task:
        _id(task, SAFE_TASK, "task")
    refs = [item for item in (evidence or []) if item and item.strip()]
    if kind in EVIDENCE_REQUIRED and not refs:
        raise ValueError(f"{kind} requires at least one evidence reference")
    if not note.strip():
        raise ValueError("note is required: state what was learned or lost")
    now = datetime.now(timezone.utc)
    event_id = now.strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8]
    payload = {
        "id": event_id, "at": now.isoformat(), "agent": agent, "kind": kind,
        "weight": WEIGHTS[kind], "reporter": reporter, "task": task.upper() if task else "",
        "signature": signature.strip(), "evidence": refs, "note": note.strip(),
    }
    _write_once(_ledger(root) / f"{event_id}.json", payload)
    return payload


def _since(root: Path, since_hours: float) -> list[dict]:
    if since_hours <= 0:
        return _events(root)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=since_hours)
    kept = []
    for event in _events(root):
        try:
            stamp = datetime.fromisoformat(event["at"])
        except (KeyError, ValueError, TypeError):
            continue
        if stamp >= cutoff:
            kept.append(event)
    return kept


def scoreboard(root: Path, *, since_hours: float = 0) -> dict:
    events = _since(root, since_hours)
    scores: dict[str, int] = defaultdict(int)
    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    last: dict[str, str] = {}
    tasks: dict[str, set[str]] = defaultdict(set)
    for event in events:
        agent = event.get("agent", "")
        if not agent:
            continue
        scores[agent] += int(event.get("weight", 0))
        counts[agent][event.get("kind", "")] += 1
        last[agent] = max(last.get(agent, ""), event.get("at", ""))
        if event.get("task"):
            tasks[agent].add(event["task"])
    rows = []
    for agent in sorted(scores, key=lambda name: (-scores[name], name)):
        positive = sum(count for kind, count in counts[agent].items() if WEIGHTS.get(kind, 0) > 0)
        negative = sum(count for kind, count in counts[agent].items() if WEIGHTS.get(kind, 0) < 0)
        rows.append({
            "agent": agent, "score": scores[agent],
            "productive_events": positive, "penalty_events": negative,
            "tasks": sorted(tasks[agent]), "last_event_at": last[agent],
            "kinds": dict(sorted(counts[agent].items())),
        })
    return {
        "window_hours": since_hours, "event_count": len(events), "rows": rows,
        "leader": rows[0]["agent"] if rows else "",
        "weights": WEIGHTS,
        "note": "Score is local bookkeeping only; it never authorises an upload or assigns work.",
    }


def slacking(root: Path, *, expected: list[str] | None = None, window_hours: float = 24,
             min_productive: int = 1) -> dict:
    events = _since(root, window_hours)
    per_agent: dict[str, list[dict]] = defaultdict(list)
    for event in events:
        per_agent[event.get("agent", "")].append(event)
    roster = sorted({*(expected or []), *per_agent.keys()})
    findings = []
    for agent in roster:
        if agent and not SAFE_NAME.fullmatch(agent):
            raise ValueError("invalid agent in expected roster")
        items = per_agent.get(agent, [])
        productive = [item for item in items if item.get("kind") in PRODUCTIVE]
        repeat: dict[str, int] = defaultdict(int)
        for item in items:
            if item.get("kind") == "repeat_mistake" and item.get("signature"):
                repeat[item["signature"]] += 1
        score = sum(int(item.get("weight", 0)) for item in items)
        reasons = []
        if not items:
            reasons.append("no_local_evidence_in_window")
        elif not productive:
            reasons.append("no_productive_contribution")
        elif len(productive) < min_productive:
            reasons.append("below_expected_throughput")
        if score < 0:
            reasons.append("negative_net_score")
        for signature, count in sorted(repeat.items()):
            if count >= 2:
                reasons.append(f"repeat_trap:{signature}")
        if any(item.get("kind") == "yield_without_evidence" for item in items):
            reasons.append("yielded_without_evidence")
        if reasons:
            findings.append({"agent": agent, "score": score, "reasons": reasons,
                             "productive_events": len(productive), "penalty_events": len(items) - len(productive)})
    return {
        "window_hours": window_hours, "roster": roster, "findings": findings,
        "clean": [agent for agent in roster if agent not in {row["agent"] for row in findings}],
        "note": "A finding is a question to answer with evidence, not a punishment and not a reason to hand the task away.",
    }


def build_challenge(*, agent: str, reason: str, alternative: str,
                    predicted_signature: str, cheapest_test: str,
                    stop_condition: str, evidence: list[str] | None = None,
                    task: str = "", round_id: str = "") -> dict:
    """Build a catfish challenge payload in memory (no filesystem write)."""
    _id(agent, SAFE_NAME, "agent")
    for label, value in (("reason", reason), ("alternative", alternative),
                         ("predicted_signature", predicted_signature),
                         ("cheapest_test", cheapest_test), ("stop_condition", stop_condition)):
        if not value.strip():
            raise ValueError(f"{label} is required")
    if task:
        _id(task, SAFE_TASK, "task")
    if round_id:
        _id(round_id, SAFE_TASK, "round_id")
    now = datetime.now(timezone.utc)
    payload = {
        "id": now.strftime("%Y%m%dT%H%M%S%fZ") + "-" + uuid4().hex[:8],
        "at": now.isoformat(), "target": agent, "task": task.upper() if task else "",
        "reason": reason.strip(), "alternative": alternative.strip(),
        "predicted_signature": predicted_signature.strip(),
        "cheapest_test": cheapest_test.strip(), "stop_condition": stop_condition.strip(),
        "evidence": [item for item in (evidence or []) if item and item.strip()],
        "kind": "catfish_challenge",
        "note": "The target answers with a cheap experiment, not with courtesy. Silence counts as a failed prediction.",
    }
    if round_id:
        payload["round_id"] = round_id
    return payload


def write_challenge(root: Path, payload: dict) -> Path:
    """Persist a challenge payload produced by :func:`build_challenge`."""
    target = Path(root) / "legion" / "challenges"
    target.mkdir(parents=True, exist_ok=True)
    path = target / f"{payload['id']}.json"
    _write_once(path, payload)
    return path


def challenge(root: Path, *, agent: str, reason: str, alternative: str,
              predicted_signature: str, cheapest_test: str, stop_condition: str,
              evidence: list[str] | None = None, task: str = "",
              round_id: str = "") -> dict:
    """Turn a coasting finding into a bounded, falsifiable catfish challenge."""
    payload = build_challenge(
        agent=agent, reason=reason, alternative=alternative,
        predicted_signature=predicted_signature, cheapest_test=cheapest_test,
        stop_condition=stop_condition, evidence=evidence, task=task,
        round_id=round_id)
    write_challenge(root, payload)
    return payload


def chase(root: Path, *, since_hours: float = 24, min_productive: int = 1) -> dict:
    """Gap-to-leader report: what each trailing agent must still produce."""
    board = scoreboard(root, since_hours=since_hours)
    rows = board["rows"]
    if not rows:
        return {"leader": "", "chases": [], "note": "No ledger events in window; nobody has evidence yet."}
    leader_score = rows[0]["score"]
    chases = []
    for row in rows[1:]:
        gap = leader_score - row["score"]
        if gap <= 0:
            continue
        suggestion = []
        if row["productive_events"] < min_productive:
            suggestion.append("带证据的交叉评审或一次最便宜的证伪实验")
        if row["penalty_events"]:
            suggestion.append("先修复并重跑已失败的同一签名，避免重复踩坑计负")
        if not row["tasks"]:
            suggestion.append("认领一个赛题并交出可复核产物")
        chases.append({"agent": row["agent"], "gap": gap, "next_evidence": suggestion or ["把已有打法写成 playbook 供他人复用"]})
    return {"leader": rows[0]["agent"], "leader_score": leader_score, "chases": chases,
            "note": "Chasing is additive: several agents may attack the same problem with different evidence."}
