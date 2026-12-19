"""Pull-only read-only federation of remote cockpit snapshots.

An operator may run the cockpit on a Windows workstation and also want to see
remote compute hosts or other workspaces on the same page.  The rule here is
deliberately narrow:

* **Pull only** - this module never pushes, never sends a wake, never writes
  to a remote node.  A source is either a local file / shared folder or an
  ``http(s)://`` URL answered by a remote ``aep coord-cockpit --state-only``.
* **Schema-gated** - the fetched bytes must parse as UTF-8 JSON with
  ``schema == aep-cockpit-state-v1`` and carry ``liveness``, ``feed``,
  ``summary`` and an ``at`` timestamp; anything else is refused before a byte
  is written locally.
* **Hash-receipted** - the exact bytes fetched are hashed (SHA-256) and the
  digest is stored in the peer record and appended to
  ``federation/pull_receipts.jsonl``.
* **Local ledgers untouched** - the only path ever written is
  ``federation/peers/<peer_name>.json`` (atomically) plus the receipt log;
  ``messages/``, ``task_states/``, ``claims/``, ``approvals/`` and the event
  journal are never modified.
* **Read-only rendering** - :func:`peer_summaries` feeds the cockpit's
  "Remote Peers" fold-out panel without changing the local ``summary`` block.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import urllib.request
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

SCHEMA = "aep-federation-sync-v1"
PEER_SCHEMA = "aep-federation-peer-v1"
LIST_SCHEMA = "aep-federation-peers-v1"
RECEIPT_SCHEMA = "aep-federation-pull-receipt-v1"
#: Same value as ``cockpit_server.STATE_SCHEMA``; duplicated to avoid an import
#: cycle because ``cockpit_server`` reads peer summaries from this module.
SNAPSHOT_SCHEMA = "aep-cockpit-state-v1"
FEDERATION_DIR = "federation"
PEERS_DIR = "peers"
RECEIPTS_NAME = "pull_receipts.jsonl"
PEER_NAME = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,63}$")
DIR_CANDIDATES = ("cockpit-state.json", "state.json", "snapshot.json")
DEFAULT_TIMEOUT = 10.0
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
DEFAULT_STALE_SECONDS = 6 * 3600.0
FEED_EVENT_LIMIT = 20
RECEIPT_LIMIT = 20


class FederationError(ValueError):
    """Raised when a peer name, source or remote snapshot is refused."""


# --------------------------------------------------------------------------- #
# paths / time helpers
# --------------------------------------------------------------------------- #
def _root(root: str | os.PathLike) -> Path:
    return Path(root)


def federation_dir(root: str | os.PathLike) -> Path:
    return _root(root) / FEDERATION_DIR


def peers_dir(root: str | os.PathLike) -> Path:
    return federation_dir(root) / PEERS_DIR


def receipts_path(root: str | os.PathLike) -> Path:
    return federation_dir(root) / RECEIPTS_NAME


def validate_peer_name(peer_name: Any) -> str:
    """Normalise and validate a peer name (lowercase; no separators or dots-only)."""
    name = str(peer_name or "").strip().lower()
    if not PEER_NAME.fullmatch(name) or set(name) <= {".", "-", "_"}:
        raise FederationError(
            "peer_name must match [a-z0-9][a-z0-9_.-]{0,63} and not be punctuation only")
    return name


def peer_path(root: str | os.PathLike, peer_name: Any) -> Path:
    return peers_dir(root) / f"{validate_peer_name(peer_name)}.json"


def _iso(now: object = None) -> str:
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.isoformat()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return datetime.fromtimestamp(float(now), timezone.utc).isoformat()
    return str(now)


def _epoch(now: object = None) -> float:
    if now is None:
        return datetime.now(timezone.utc).timestamp()
    if isinstance(now, datetime):
        moment = now if now.tzinfo else now.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    if isinstance(now, (int, float)) and not isinstance(now, bool):
        return float(now)
    parsed = _parse_stamp(str(now))
    return parsed if parsed is not None else datetime.now(timezone.utc).timestamp()


def _parse_stamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def _atomic_write(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid4().hex + ".tmp")
    try:
        with temporary.open("x", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _append_receipt(root: str | os.PathLike, receipt: dict) -> None:
    path = receipts_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(json.dumps(receipt, ensure_ascii=False, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def read_receipts(root: str | os.PathLike, *, limit: int = 50) -> list[dict]:
    path = receipts_path(root)
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    rows: list[dict] = []
    for line in lines[-max(1, int(limit)):]:
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


# --------------------------------------------------------------------------- #
# source fetching (strictly read-only)
# --------------------------------------------------------------------------- #
def _is_http(source: str) -> bool:
    parsed = urlparse(source)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _fetch_http(url: str, *, timeout: float, max_bytes: int) -> bytes:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise FederationError("only http(s) snapshot sources are accepted")
    request = urllib.request.Request(
        url, method="GET",
        headers={"Accept": "application/json", "User-Agent": "aep-federation-sync/1"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - scheme checked
            status = getattr(response, "status", 200)
            if status != 200:
                raise FederationError(f"remote snapshot returned HTTP {status}")
            headers = getattr(response, "headers", None)
            declared = headers.get("Content-Length") if headers is not None else None
            if declared and str(declared).isdigit() and int(declared) > max_bytes:
                raise FederationError("remote snapshot exceeds the size limit")
            raw = response.read(max_bytes + 1)
    except FederationError:
        raise
    except Exception as exc:  # noqa: BLE001 - network errors become a clean refusal
        raise FederationError(f"cannot fetch remote snapshot: {type(exc).__name__}: {exc}") from exc
    if len(raw) > max_bytes:
        raise FederationError("remote snapshot exceeds the size limit")
    return raw


def _resolve_local(source: str, peer_name: str) -> tuple[Path, str]:
    path = Path(source).expanduser()
    if path.is_dir():
        for name in (*DIR_CANDIDATES, f"{peer_name}.json"):
            candidate = path / name
            if candidate.is_file():
                return candidate, "directory"
        candidates = sorted(p for p in path.glob("*.json") if p.is_file())
        if len(candidates) == 1:
            return candidates[0], "directory"
        raise FederationError("source directory holds no unambiguous snapshot json")
    if path.is_file():
        return path, "file"
    raise FederationError("source snapshot not found")


def _parse_snapshot(raw: bytes, *, max_bytes: int = MAX_SNAPSHOT_BYTES) -> dict:
    if len(raw) > max_bytes:
        raise FederationError("snapshot exceeds the size limit")
    if not raw.strip():
        raise FederationError("snapshot is empty")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FederationError(f"snapshot is not valid UTF-8 JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise FederationError("snapshot must be a JSON object")
    schema = data.get("schema")
    if schema != SNAPSHOT_SCHEMA:
        raise FederationError(
            f"unsupported snapshot schema: {schema!r} (expected {SNAPSHOT_SCHEMA})")
    for key in ("liveness", "feed", "summary"):
        if not isinstance(data.get(key), dict):
            raise FederationError(f"snapshot missing object field: {key}")
    moment = data.get("at")
    if not isinstance(moment, str) or not moment.strip():
        raise FederationError("snapshot missing at timestamp")
    return data


# --------------------------------------------------------------------------- #
# snapshot slimming
# --------------------------------------------------------------------------- #
def _slim_liveness(liveness: dict) -> dict:
    agents: list[dict] = []
    for row in liveness.get("agents") or []:
        if not isinstance(row, dict):
            continue
        agents.append({
            "agent": str(row.get("agent") or ""),
            "state": str(row.get("state") or ""),
            "reason": str(row.get("reason") or ""),
            "commander": bool(row.get("commander")),
            "active_claims": [str(item) for item in (row.get("active_claims") or [])][:10],
        })
    return {"summary": dict(liveness.get("summary") or {}), "agents": agents}


def _slim_feed(feed: dict, *, limit: int = FEED_EVENT_LIMIT) -> dict:
    events: list[dict] = []
    for row in feed.get("events") or []:
        if not isinstance(row, dict):
            continue
        events.append({
            "id": row.get("id"),
            "at": str(row.get("at") or ""),
            "category": str(row.get("category") or ""),
            "actor": str(row.get("actor") or ""),
            "text": str(row.get("text") or "")[:400],
        })
    return {"counts": dict(feed.get("counts") or {}), "events": events[-limit:]}


def _verify_receipts(feed: dict, *, limit: int = RECEIPT_LIMIT) -> list[dict]:
    receipts: list[dict] = []
    for row in feed.get("events") or []:
        if not isinstance(row, dict):
            continue
        hook = row.get("raw_hook")
        if not isinstance(hook, dict):
            continue
        if hook.get("type") == "agent_result" or "verified" in hook:
            receipts.append({
                "event_id": row.get("id"),
                "at": str(row.get("at") or ""),
                "actor": str(row.get("actor") or ""),
                "task": str(hook.get("task") or ""),
                "verified": bool(hook.get("verified")),
                "outcome": str(hook.get("outcome") or ""),
                "evidence_count": len([item for item in (hook.get("evidence") or [])
                                       if str(item).strip()]),
            })
    return receipts[-limit:]


# --------------------------------------------------------------------------- #
# pull / list
# --------------------------------------------------------------------------- #
def pull(root: str | os.PathLike, *, peer_name: Any, source: Any,
         now: object = None, timeout: float = DEFAULT_TIMEOUT,
         max_bytes: int = MAX_SNAPSHOT_BYTES) -> dict:
    """Fetch, validate and store one remote cockpit snapshot read-only.

    Raises :class:`FederationError` without writing anything when the peer
    name is unsafe, the source is unreachable or the snapshot fails the
    schema gate.
    """
    base = _root(root)
    name = validate_peer_name(peer_name)
    source_text = str(source or "").strip()
    if not source_text:
        raise FederationError("source is required")
    moment = _iso(now)
    if _is_http(source_text):
        raw = _fetch_http(source_text, timeout=float(timeout), max_bytes=int(max_bytes))
        kind = "http"
        resolved = source_text
    else:
        path, kind = _resolve_local(source_text, name)
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise FederationError(f"cannot read source snapshot: {exc}") from exc
        if len(raw) > int(max_bytes):
            raise FederationError("snapshot exceeds the size limit")
        resolved = str(path.resolve())
    snapshot = _parse_snapshot(raw, max_bytes=int(max_bytes))
    digest = hashlib.sha256(raw).hexdigest()
    hold_raw = snapshot.get("hold") if isinstance(snapshot.get("hold"), dict) else {}
    record = {
        "schema": PEER_SCHEMA,
        "peer_name": name,
        "source": source_text,
        "source_kind": kind,
        "source_resolved": resolved,
        "source_sha256": digest,
        "fetched_at": moment,
        "snapshot_at": snapshot["at"],
        "snapshot_schema": SNAPSHOT_SCHEMA,
        "remote": {
            "coord_root": str(snapshot.get("coord_root") or ""),
            "workspace": snapshot.get("workspace"),
            "liveness": _slim_liveness(snapshot.get("liveness") or {}),
            "feed": _slim_feed(snapshot.get("feed") or {}),
            "summary": dict(snapshot.get("summary") or {}),
            "approvals": len(snapshot.get("approvals") or []),
            "approval_count": int(snapshot.get("approval_count") or 0),
            "tasks": len(snapshot.get("tasks") or []),
            "claims": len(snapshot.get("claims") or []),
            "hold": {
                "held": bool(hold_raw.get("held")),
                "reason": str(hold_raw.get("reason") or ""),
                "at": str(hold_raw.get("at") or ""),
            },
        },
        "verify_receipts": _verify_receipts(snapshot.get("feed") or {}),
        "receipt": {
            "schema": RECEIPT_SCHEMA,
            "peer_name": name,
            "source": source_text,
            "source_kind": kind,
            "source_sha256": digest,
            "snapshot_schema_ok": True,
            "fetched_at": moment,
        },
        "read_only": True,
        "note": "remote snapshot copied read-only into federation/peers; local ledgers are never touched",
    }
    _atomic_write(peer_path(base, name), record)
    _append_receipt(base, record["receipt"])
    return record


def peer_summaries(root: str | os.PathLike, *, now: object = None,
                   stale_seconds: float = DEFAULT_STALE_SECONDS) -> list[dict]:
    """Read-only compact view of every stored peer (used by the cockpit)."""
    base = _root(root)
    folder = peers_dir(base)
    if not folder.is_dir():
        return []
    current = _epoch(now)
    rows: list[dict] = []
    for path in sorted(folder.glob("*.json")):
        data = _read_json(path)
        if not isinstance(data, dict) or data.get("schema") != PEER_SCHEMA:
            continue
        remote = data.get("remote") if isinstance(data.get("remote"), dict) else {}
        summary = remote.get("summary") if isinstance(remote.get("summary"), dict) else {}
        liveness = remote.get("liveness") if isinstance(remote.get("liveness"), dict) else {}
        feed = remote.get("feed") if isinstance(remote.get("feed"), dict) else {}
        hold = remote.get("hold") if isinstance(remote.get("hold"), dict) else {}
        stamp = _parse_stamp(data.get("snapshot_at") or data.get("fetched_at"))
        age = None if stamp is None else max(0.0, current - stamp)
        rows.append({
            "peer_name": str(data.get("peer_name") or path.stem),
            "fetched_at": str(data.get("fetched_at") or ""),
            "snapshot_at": str(data.get("snapshot_at") or ""),
            "source_kind": str(data.get("source_kind") or ""),
            "source": str(data.get("source") or ""),
            "source_sha256": str(data.get("source_sha256") or ""),
            "stale": bool(age is not None and age > float(stale_seconds)),
            "age_seconds": None if age is None else round(age, 3),
            "summary": dict(summary),
            "liveness": {
                "summary": dict(liveness.get("summary") or {}),
                "agents": list(liveness.get("agents") or []),
            },
            "feed_counts": dict(feed.get("counts") or {}),
            "approvals": int(remote.get("approval_count") or remote.get("approvals") or 0),
            "tasks": int(remote.get("tasks") or 0),
            "claims": int(remote.get("claims") or 0),
            "hold": {"held": bool(hold.get("held")), "reason": str(hold.get("reason") or "")},
            "verify_receipts": list(data.get("verify_receipts") or []),
        })
    return rows


def list_peers(root: str | os.PathLike, *, now: object = None,
               stale_seconds: float = DEFAULT_STALE_SECONDS) -> dict:
    """Read-only listing of stored peers with staleness flags."""
    rows = peer_summaries(root, now=now, stale_seconds=stale_seconds)
    return {"schema": LIST_SCHEMA, "count": len(rows), "peers": rows}


__all__ = [
    "SCHEMA", "PEER_SCHEMA", "LIST_SCHEMA", "RECEIPT_SCHEMA", "SNAPSHOT_SCHEMA",
    "FEDERATION_DIR", "PEERS_DIR", "RECEIPTS_NAME", "MAX_SNAPSHOT_BYTES",
    "DEFAULT_TIMEOUT", "DEFAULT_STALE_SECONDS", "FederationError",
    "federation_dir", "peers_dir", "receipts_path", "validate_peer_name",
    "peer_path", "read_receipts", "pull", "peer_summaries", "list_peers",
]
