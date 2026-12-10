"""Resident local service so any agent can drive the others over HTTP.

This is the "hands and feet" layer: a long-running process that exposes the
existing AEP capabilities (readiness, dispatch queue, order state) on
``127.0.0.1`` so a caller does not need to know CLI flags or file layouts.

Safety properties, all enforced here rather than documented and hoped for:

* Binds loopback only; a non-loopback bind is refused.
* Read endpoints (``/health``, ``/agents``, ``/readiness``, ``/orders/<id>``)
  never write.  Write endpoints (``/dispatch``, ``/tick``) require both
  ``--apply`` and the shared token, and are refused otherwise.
* ``/dispatch`` only *queues* an order (``DEPOSITED``); it never types into a
  client.  Sending still happens through the one existing tick path.
* Dispatch is idempotent on ``event_id``: a repeated request returns the
  existing order instead of creating a second one.
* A fan-out is the same event delivered to several targets: one ``event_id``,
  one order per target, and a ledger that maps the fan-out to those orders.
  Reading a fan-out recomputes live order state and ACK evidence and never
  advances either; a target that cannot be queued is reported, not hidden.
* Every request is appended to ``agentd/requests.jsonl``; failures return JSON
  and do not kill the process.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import signal
import threading
from urllib.parse import parse_qs, urlparse

from . import (ack_protocol, commander, commander_base, delivery_preflight, presence,
               process_census, session_readiness)
from . import transcript_bus as bus

SCHEMA = "aep-agentd-v1"
FANOUT_SCHEMA = "aep-agentd-fanout-v1"
DEFAULT_PORT = 8791
DEFAULT_BIND = "127.0.0.1"
MAX_BODY = 1_048_576
MAX_FANOUT = 16
WRITE_PATHS = {"/dispatch", "/tick"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _read_json(path: Path) -> dict | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _preconditions(payload: dict) -> list[str] | None:
    """Pass-through of the envelope preconditions, including ``capability:``.

    The service does not interpret them: the send path does.  Validating the
    shape here turns a malformed list into one clear 400 instead of a per-target
    error inside a fan-out.
    """
    value = payload.get("preconditions")
    if value is None:
        return None
    if not isinstance(value, list) or not value or any(
            not isinstance(item, str) or not item.strip() for item in value):
        raise ValueError("preconditions must be a non-empty list of strings")
    return [item.strip() for item in value]


def _summarise_fanout(rows: list[dict]) -> dict:
    """Aggregate a fan-out without ever upgrading an order state to delivery.

    ``ALL_ACKED`` means every target produced its own role-attributed
    ``AEP-ACK:<event>`` token.  It still says nothing about the task result,
    which is a separate read-back and is deliberately not claimed here.
    """
    total = len(rows)
    queued = sum(1 for row in rows if row.get("order_id"))
    acked = sum(1 for row in rows if (row.get("ack") or {}).get("accepted"))
    if total == 0:
        overall = "NO_TARGETS"
    elif queued == 0:
        overall = "NONE_QUEUED"
    elif acked == total:
        overall = "ALL_ACKED"
    elif acked:
        overall = "PARTIAL_ACKED"
    elif queued < total:
        overall = "PARTIAL_QUEUED"
    else:
        overall = "ALL_QUEUED"
    return {"summary": {"targets": total, "queued": queued, "acked": acked,
                        "not_queued": total - queued},
            "overall": overall,
            "claim": "AGENT_ACK" if acked else "ORDER_STATE_ONLY",
            "result_claim": "NOT_CHECKED"}


class Agentd:
    """State shared by every request handler."""

    def __init__(self, root: Path, *, apply: bool = False, token: str = "",
                 bind: str = DEFAULT_BIND, port: int = DEFAULT_PORT) -> None:
        if bind not in {"127.0.0.1", "localhost", "::1"}:
            raise ValueError("agentd binds loopback only; refusing non-local bind")
        self.root = Path(root)
        self.apply = bool(apply)
        self.bind = bind
        self.port = int(port)
        self.state_dir = self.root / "agentd"
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.token = token or self._load_or_create_token()

    # -- auth -------------------------------------------------------------
    def _token_path(self) -> Path:
        return self.state_dir / "token.txt"

    def _load_or_create_token(self) -> str:
        path = self._token_path()
        existing = ""
        try:
            existing = path.read_text(encoding="utf-8").strip()
        except OSError:
            existing = ""
        if existing:
            return existing
        fresh = secrets.token_urlsafe(24)
        try:
            # Atomic replace: a caller that reads token.txt while the service is
            # starting must never see a half-written file and then get a 401
            # with a token that looks correct.
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(fresh + "\n", encoding="utf-8")
            os.replace(tmp, path)
        except OSError:
            return fresh
        return fresh

    def token_ok(self, supplied: str) -> bool:
        return bool(supplied) and secrets.compare_digest(supplied, self.token)

    # -- audit ------------------------------------------------------------
    def audit(self, method: str, path: str, status: int, detail: str = "") -> None:
        row = {"at": _now(), "method": method, "path": path,
               "status": int(status), "detail": detail[:300]}
        try:
            with (self.state_dir / "requests.jsonl").open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            pass

    # -- read endpoints ---------------------------------------------------
    def health(self) -> dict:
        runtime = self.root / "runtime"
        beats = {}
        for name in ("core-host", "supervisor", "desktop-guardian"):
            beats[name] = _read_json(runtime / f"aep-{name}.heartbeat.json")
        return {"schema": SCHEMA, "at": _now(), "mode": "apply" if self.apply else "read-only",
                "bind": self.bind, "port": self.port, "heartbeats": beats}

    def agents(self) -> dict:
        readiness = session_readiness.report(self.root)
        try:
            signals = presence.snapshot(self.root)
        except (OSError, ValueError, TypeError):
            signals = {"agents": []}
        return {"schema": SCHEMA, "at": _now(),
                "agents": readiness.get("agents", []),
                "ready": readiness.get("ready", []),
                "presence": signals.get("agents", []),
                "note": readiness.get("note", "")}

    def readiness(self, agent: str) -> dict:
        session = session_readiness.report(self.root, agents=[agent])
        delivery = delivery_preflight.preflight(self.root, agent)
        return {"schema": SCHEMA, "at": _now(), "agent": agent,
                "session": session.get("agents", []),
                "delivery": delivery}

    def order(self, order_id: str) -> dict | None:
        if not order_id or "/" in order_id or "\\" in order_id:
            return None
        return _read_json(self.root / "commander" / "inbox" / f"{order_id}.json")

    # -- write endpoints --------------------------------------------------
    def _find_by_event(self, event_id: str) -> dict | None:
        for path in sorted((self.root / "commander" / "inbox").glob("*.json"), reverse=True):
            row = _read_json(path)
            if row and row.get("event_id") == event_id:
                return row
        return None

    def dispatch(self, payload: dict) -> dict:
        target = str(payload.get("target") or "").strip()
        task = str(payload.get("task") or "GENERAL").strip()
        text = str(payload.get("text") or "").strip()
        sender = str(payload.get("sender") or "agentd").strip()
        if not target or not text:
            raise ValueError("target and text are required")
        event_id = str(payload.get("event_id") or "").strip()
        if event_id:
            existing = self._find_by_event(event_id)
            if existing:
                return {"schema": SCHEMA, "status": "ALREADY_QUEUED",
                        "order_id": existing.get("id"), "event_id": event_id,
                        "state": existing.get("state")}
        order = commander_base.submit_order(
            self.root, target=target, task=task, text=text, sender=sender,
            priority=str(payload.get("priority") or "normal"),
            event_id=event_id,
            allow_launch=bool(payload.get("allow_launch", False)),
            transport=str(payload.get("transport") or "auto"),
            expires_minutes=int(payload.get("expires_minutes") or 120),
            workspace_id=str(payload.get("workspace_id") or ""),
            urgent_interject=bool(payload.get("urgent_interject", False)),
            preconditions=_preconditions(payload),
        )
        return {"schema": SCHEMA, "status": "QUEUED", "order_id": order["id"],
                "event_id": order["event_id"], "state": order["state"],
                "target": order["target"], "dispatch": order.get("dispatch")}

    def tick(self) -> dict:
        result = commander.tick(self.root)
        return {"schema": SCHEMA, "status": "TICKED", "result": result}

    # -- fan-out ----------------------------------------------------------
    def _fanout_path(self, fanout_id: str) -> Path | None:
        if not fanout_id or any(token in fanout_id for token in ("/", "\\", "..")):
            return None
        return self.state_dir / "fanouts" / f"{fanout_id}.json"

    def fanout(self, fanout_id: str) -> dict | None:
        """Live view of one fan-out: order state and ACK evidence, read-only."""
        path = self._fanout_path(fanout_id)
        if path is None:
            return None
        record = _read_json(path)
        return self._live_fanout(record) if record else None

    def _ack_view(self, order: dict) -> dict:
        """Per-target acknowledgement, from every proof the order already owns.

        The transcript bus is one source, not the only one.  A target that was
        driven through a profiled adapter is acknowledged by a challenge-response
        receipt, and the commander records that as ``AGENT_ACK`` with the
        evidence path in ``ack``.  Reading only the bus under-reported a real
        close: measured 2026-12-07 on EVT-337C1E2C10, where workbuddy3 reached
        ``AGENT_ACK`` and the fan-out still answered ``acked: 0``.  Understating
        a verified close is not the safe direction -- it hides the only evidence
        that the delivery worked, and the aggregate exists to answer exactly
        that question.
        """
        recorded = order.get("ack") if isinstance(order.get("ack"), dict) else None
        state_ack = str(order.get("state") or "") == "AGENT_ACK"
        try:
            verdict = ack_protocol.verdict(
                order, events=bus.read_events(self.root, agent=order["target"], limit=500))
            bus_accepted = bool(verdict.get("accepted"))
            token = str(verdict.get("token") or "")
            replies = len(verdict.get("observed_replies") or [])
        except (OSError, ValueError, TypeError, KeyError) as exc:
            # A bus failure must not erase an acknowledgement the order already
            # proves; it only means this source contributed nothing.
            bus_accepted, token, replies = False, "", 0
            error = f"{type(exc).__name__}: {exc}"[:160]
        else:
            error = ""
        accepted = bus_accepted or state_ack or bool(recorded and recorded.get("evidence"))
        view = {"accepted": accepted, "token": token, "observed_replies": replies,
                "source": ("transcript" if bus_accepted
                           else "order_state" if state_ack
                           else "order_evidence" if accepted else "")}
        if recorded:
            view["order_ack"] = recorded
        if error:
            view["error"] = error
        return view

    def _preflight_view(self, target: str) -> dict:
        try:
            result = delivery_preflight.preflight(self.root, target)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            return {"readiness": "UNKNOWN", "reason": f"{type(exc).__name__}: {exc}"[:160]}
        return {"readiness": str(result.get("readiness") or ""),
                "route": str(result.get("route") or ""),
                "missing": list(result.get("missing") or [])[:6]}

    def _live_fanout(self, record: dict) -> dict:
        rows = []
        for row in record.get("targets", []):
            order = self.order(str(row.get("order_id") or "")) if row.get("order_id") else None
            rows.append({**row,
                         "state": (order or {}).get("state", row.get("state", "")),
                         "attempts": len((order or {}).get("attempts") or []),
                         "ack": self._ack_view(order) if order else {"accepted": False}})
        return {**record, "targets": rows, **_summarise_fanout(rows)}

    def _resolve_targets(self, payload: dict) -> tuple[list[str], list[dict]]:
        raw = payload.get("targets")
        if raw is not None and not isinstance(raw, list):
            raise ValueError("targets must be a list of agent names")
        chosen: list[str] = []
        for item in raw or []:
            name = str(item or "").strip()
            if not commander_base.SAFE_AGENT.fullmatch(name):
                raise ValueError(f"invalid agent name: {name!r}")
            if name not in chosen:
                chosen.append(name)
        select = payload.get("select") or {}
        if select and not isinstance(select, dict):
            raise ValueError("select must be an object")
        if select.get("ready_only"):
            ready = session_readiness.report(self.root).get("ready") or []
            for name in ready:
                name = str(name or "").strip()
                if name and name not in chosen and commander_base.SAFE_AGENT.fullmatch(name):
                    chosen.append(name)
        try:
            limit = int(select.get("limit") or payload.get("limit") or MAX_FANOUT)
        except (TypeError, ValueError):
            raise ValueError("limit must be an integer") from None
        if limit < 1:
            raise ValueError("limit must be at least 1")
        limit = min(limit, MAX_FANOUT)
        not_selected = [{"target": name, "reason": "LIMIT"}
                        for name in chosen[limit:]]
        return chosen[:limit], not_selected

    def dispatch_fanout(self, payload: dict) -> dict:
        """Queue the same event for several targets, one order each.

        One shared ``event_id`` is the whole point: every target is asked to
        acknowledge the *same* event, and each order's own transcript is what
        decides whether that acknowledgement happened.  ``submit_order`` appends
        ``[AEP-ACK:<event>]`` to the text, so no per-target placeholder is
        needed and no token is invented here.
        """
        text = str(payload.get("text") or "").strip()
        if not text:
            raise ValueError("text is required")
        if payload.get("target"):
            raise ValueError("use target for one recipient or targets/select for many, not both")
        targets, not_selected = self._resolve_targets(payload)
        if not targets:
            raise ValueError("no target resolved from targets/select")
        base_event = str(payload.get("event_id") or "").strip()
        if base_event:
            existing = self.fanout(base_event)
            if existing is not None:
                return {"schema": FANOUT_SCHEMA, "status": "ALREADY_QUEUED", **existing}
        event = base_event or ("EVT-" + secrets.token_hex(5).upper())
        task = str(payload.get("task") or "GENERAL").strip()
        sender = str(payload.get("sender") or "agentd").strip()
        skip_deferred = bool(payload.get("skip_deferred", False))
        preconditions = _preconditions(payload)
        rows = []
        for target in targets:
            preflight = self._preflight_view(target)
            if skip_deferred and preflight["readiness"] == "DEFERRED":
                rows.append({"target": target, "order_id": "", "event_id": event,
                             "state": "SKIPPED", "preflight": preflight,
                             "error": f"PREFLIGHT_DEFERRED: {preflight.get('missing') or ''}"[:200]})
                continue
            try:
                order = commander_base.submit_order(
                    self.root, target=target, task=task, text=text, sender=sender,
                    priority=str(payload.get("priority") or "normal"),
                    event_id=event,
                    allow_launch=bool(payload.get("allow_launch", False)),
                    transport=str(payload.get("transport") or "auto"),
                    expires_minutes=int(payload.get("expires_minutes") or 120),
                    workspace_id=str(payload.get("workspace_id") or ""),
                    urgent_interject=bool(payload.get("urgent_interject", False)),
                    preconditions=preconditions,
                )
                rows.append({"target": target, "order_id": order["id"],
                             "event_id": order["event_id"], "state": order["state"],
                             "preflight": preflight, "error": ""})
            except (OSError, ValueError, TypeError) as exc:
                # One bad target must not cancel the others: the fan-out
                # degrades per target and says exactly which one failed.
                rows.append({"target": target, "order_id": "", "event_id": event,
                             "state": "NOT_QUEUED", "preflight": preflight,
                             "error": f"{type(exc).__name__}: {exc}"[:200]})
        record = {"schema": FANOUT_SCHEMA, "fanout_id": event, "event_id": event,
                  "created_at": _now(), "task": task, "sender": sender,
                  "text_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
                  "not_selected": not_selected, "targets": rows}
        path = self._fanout_path(event)
        if path is not None:
            _write_atomic(path, record)
        return {"schema": FANOUT_SCHEMA, "status": "QUEUED", **self._live_fanout(record)}


class _Handler(BaseHTTPRequestHandler):
    server_version = "aep-agentd/1"
    agentd: Agentd  # injected by serve()

    def log_message(self, fmt: str, *args) -> None:  # quiet by default
        return

    # -- helpers ----------------------------------------------------------
    def _send(self, status: int, body: dict) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)
        self.agentd.audit(self.command, self.path, status,
                          str(body.get("status") or body.get("error") or ""))

    def _supplied_token(self, query: dict) -> str:
        header = self.headers.get("X-AEP-Token", "")
        if header:
            return header.strip()
        return str((query.get("token") or [""])[0]).strip()

    def _guard_write(self, query: dict) -> dict | None:
        if not self.agentd.apply:
            return {"schema": SCHEMA, "status": "READ_ONLY",
                    "error": "AGENTD_READ_ONLY: start with --apply to allow writes"}
        if not self.agentd.token_ok(self._supplied_token(query)):
            return {"schema": SCHEMA, "status": "UNAUTHORIZED",
                    "error": "AGENTD_TOKEN_REQUIRED: supply X-AEP-Token"}
        return None

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > MAX_BODY:
            raise ValueError("request body missing or too large")
        raw = self.rfile.read(length)
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("request body must be a JSON object")
        return value

    # -- routes -----------------------------------------------------------
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path == "/health":
                self._send(HTTPStatus.OK, self.agentd.health())
            elif parsed.path == "/agents":
                self._send(HTTPStatus.OK, self.agentd.agents())
            elif parsed.path == "/readiness":
                agent = str((query.get("agent") or [""])[0]).strip()
                if not agent:
                    self._send(HTTPStatus.BAD_REQUEST,
                               {"schema": SCHEMA, "error": "agent query parameter required"})
                    return
                self._send(HTTPStatus.OK, self.agentd.readiness(agent))
            elif parsed.path.startswith("/orders/"):
                order = self.agentd.order(parsed.path[len("/orders/"):])
                if order is None:
                    self._send(HTTPStatus.NOT_FOUND,
                               {"schema": SCHEMA, "error": "order not found"})
                else:
                    self._send(HTTPStatus.OK, order)
            elif parsed.path.startswith("/fanout/"):
                record = self.agentd.fanout(parsed.path[len("/fanout/"):])
                if record is None:
                    self._send(HTTPStatus.NOT_FOUND,
                               {"schema": FANOUT_SCHEMA, "error": "fanout not found"})
                else:
                    self._send(HTTPStatus.OK, record)
            else:
                self._send(HTTPStatus.NOT_FOUND, {"schema": SCHEMA, "error": "unknown path"})
        except (OSError, ValueError, TypeError) as exc:
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR,
                       {"schema": SCHEMA, "error": f"{type(exc).__name__}: {exc}"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        query = parse_qs(parsed.query)
        try:
            if parsed.path not in WRITE_PATHS:
                self._send(HTTPStatus.NOT_FOUND, {"schema": SCHEMA, "error": "unknown path"})
                return
            refusal = self._guard_write(query)
            if refusal is not None:
                status = (HTTPStatus.FORBIDDEN if refusal["status"] == "READ_ONLY"
                          else HTTPStatus.UNAUTHORIZED)
                self._send(status, refusal)
                return
            if parsed.path == "/dispatch":
                body = self._body()
                if body.get("targets") is not None or body.get("select"):
                    self._send(HTTPStatus.OK, self.agentd.dispatch_fanout(body))
                else:
                    self._send(HTTPStatus.OK, self.agentd.dispatch(body))
            else:
                self._send(HTTPStatus.OK, self.agentd.tick())
        except ValueError as exc:
            self._send(HTTPStatus.BAD_REQUEST, {"schema": SCHEMA, "error": str(exc)})
        except (OSError, TypeError) as exc:
            self._send(HTTPStatus.INTERNAL_SERVER_ERROR,
                       {"schema": SCHEMA, "error": f"{type(exc).__name__}: {exc}"})


def _write_atomic(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _heartbeat(agentd: Agentd, *, started_at: str) -> dict:
    return {"schema": "aep-agentd-heartbeat-v1", "pid": os.getpid(),
            "port": agentd.port, "mode": "apply" if agentd.apply else "read-only",
            "at": _now(), "started_at": started_at}


def build_server(agentd: Agentd) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (_Handler,), {"agentd": agentd})
    server = ThreadingHTTPServer((agentd.bind, agentd.port), handler)
    agentd.port = server.server_address[1]
    return server


def serve(root, *, apply: bool = False, token: str = "", bind: str = DEFAULT_BIND,
          port: int = DEFAULT_PORT, heartbeat_seconds: float = 30.0) -> dict:
    agentd = Agentd(Path(root), apply=apply, token=token, bind=bind, port=port)
    server = build_server(agentd)
    stop = threading.Event()
    beat_path = agentd.state_dir / "heartbeat.json"
    started_at = _now()
    _write_atomic(beat_path, _heartbeat(agentd, started_at=started_at))

    def _beat_loop() -> None:
        while not stop.wait(max(1.0, heartbeat_seconds)):
            try:
                _write_atomic(beat_path, _heartbeat(agentd, started_at=started_at))
            except OSError:
                pass

    threading.Thread(target=_beat_loop, daemon=True).start()

    def _stop(*_args) -> None:
        stop.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _stop)
        except (ValueError, OSError):
            pass
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop.set()
        server.server_close()
        try:
            _write_atomic(beat_path, {"schema": "aep-agentd-heartbeat-v1",
                                      "pid": os.getpid(), "port": agentd.port,
                                      "mode": "apply" if agentd.apply else "read-only",
                                      "at": _now(), "started_at": started_at,
                                      "status": "STOPPED"})
        except OSError:
            pass
    return {"schema": SCHEMA, "status": "STOPPED", "port": agentd.port}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Resident local AEP service")
    parser.add_argument("--coord-root", type=Path, required=True)
    parser.add_argument("--apply", action="store_true",
                        help="allow /dispatch and /tick; read endpoints always work")
    parser.add_argument("--token", default="", help="shared token; default reads/creates agentd/token.txt")
    parser.add_argument("--bind", default=DEFAULT_BIND)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    process_census.add_owner_argument(parser)
    args = parser.parse_args(argv)
    result = serve(args.coord_root, apply=args.apply, token=args.token,
                   bind=args.bind, port=args.port)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
