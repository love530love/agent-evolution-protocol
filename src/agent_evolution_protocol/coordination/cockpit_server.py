"""Zero-dependency local Windows control tower (Cockpit) for the coordination zone.

A human running an unattended Windows fleet should not have to type dozens of
CLI commands to see who is alive, what the feed says, which tasks are claimed
and which desktop steps wait for approval.  This module serves one self-contained
HTML page (inline CSS/JS, no build step, no CDN) plus a small JSON API using
only the Python standard library:

* ``GET /`` and ``GET /api/state`` are strictly read-only aggregates of
  ``liveness_sentinel.probe``, ``shared_feed.read_feed``, task states, claims,
  pending ``approvals``, roles and the global hold switch.
* ``POST /api/approvals/<id>/approve`` and ``.../reject`` call the locked,
  hash-chained :mod:`approvals` API (never bypassing its audit rules).
* ``POST /api/hold`` and ``POST /api/resume`` toggle the global emergency
  breaker; ``wake_daemon.watch_pass`` honours it and wakes nobody while held.

Every POST requires the per-process random ``X-Cockpit-Token`` header (a local
CSRF guard).  The server refuses to bind anything other than ``127.0.0.1``.
"""
from __future__ import annotations

from datetime import datetime, timezone
import hmac
import html
import json
import os
from pathlib import Path
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

from ..federation.locking import workspace_lock
from . import approvals, federation_sync, liveness_sentinel, roles_scaffold, shared_feed

SCHEMA = "aep-cockpit-v1"
HOLD_SCHEMA = "aep-global-hold-v1"
STATE_SCHEMA = "aep-cockpit-state-v1"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8765
COCKPIT_DIR = "cockpit"
HOLD_NAME = "hold.json"
HOLD_AUDIT_NAME = "hold_audit.jsonl"
LOCK_NAME = ".lock"
MAX_BODY_BYTES = 65536


# --------------------------------------------------------------------------- #
# global hold switch
# --------------------------------------------------------------------------- #
def _root(root: str | os.PathLike) -> Path:
    return Path(root)


def hold_path(root: str | os.PathLike) -> Path:
    return _root(root) / COCKPIT_DIR / HOLD_NAME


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


def read_hold(root: str | os.PathLike) -> dict:
    """Read-only view of the emergency breaker state."""
    data = _read_json(hold_path(root))
    if isinstance(data, dict) and data.get("schema") == HOLD_SCHEMA:
        return {
            "schema": HOLD_SCHEMA,
            "held": bool(data.get("held")),
            "actor": str(data.get("actor") or ""),
            "reason": str(data.get("reason") or ""),
            "at": str(data.get("at") or ""),
        }
    return {"schema": HOLD_SCHEMA, "held": False, "actor": "", "reason": "", "at": ""}


def is_held(root: str | os.PathLike) -> bool:
    """True when the global emergency breaker is engaged."""
    return bool(read_hold(root).get("held"))


def set_hold(root: str | os.PathLike, held: bool, *, actor: str = "human",
             reason: str = "", now: object = None) -> dict:
    """Engage or release the global breaker under the cockpit lock (audited)."""
    base = _root(root)
    moment = now if isinstance(now, str) and now else datetime.now(timezone.utc).isoformat()
    record = {
        "schema": HOLD_SCHEMA,
        "held": bool(held),
        "actor": str(actor or "human")[:64],
        "reason": str(reason or "")[:300],
        "at": moment,
    }
    with workspace_lock(base / COCKPIT_DIR / LOCK_NAME, timeout=15.0):
        _atomic_write(hold_path(base), record)
        audit_path = base / COCKPIT_DIR / HOLD_AUDIT_NAME
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        with audit_path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(json.dumps({
                "schema": "aep-global-hold-audit-v1",
                "action": "HOLD" if held else "RESUME",
                "at": moment,
                "actor": record["actor"],
                "reason": record["reason"],
            }, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return record


# --------------------------------------------------------------------------- #
# read-only aggregation
# --------------------------------------------------------------------------- #
def _read_tasks(root: Path) -> list[dict]:
    folder = root / "task_states"
    rows: list[dict] = []
    if not folder.is_dir():
        return rows
    for path in sorted(folder.glob("*.json")):
        data = _read_json(path)
        if isinstance(data, dict):
            rows.append({
                "task": str(data.get("task") or path.stem),
                "phase": str(data.get("phase") or ""),
                "owner": str(data.get("owner") or ""),
                "goal": str(data.get("goal") or ""),
                "blocked_reason": str(data.get("blocked_reason") or ""),
                "human_required": bool(data.get("human_required")),
                "next_action": str(data.get("next_action") or ""),
                "approval_id": str(data.get("approval_id") or ""),
                "approval_status": str(data.get("approval_status") or ""),
                "at": str(data.get("at") or ""),
            })
    return rows


def _read_claims(root: Path) -> list[dict]:
    folder = root / "claims"
    rows: list[dict] = []
    if not folder.is_dir():
        return rows
    for owner in sorted(folder.glob("*/owner.json")):
        data = _read_json(owner)
        if isinstance(data, dict):
            rows.append({
                "task": str(data.get("task") or owner.parent.name),
                "agent": str(data.get("agent") or ""),
                "at": str(data.get("at") or ""),
                "expires_at": str(data.get("expires_at") or ""),
                "paths": [p for p in (data.get("paths") or []) if isinstance(p, str)],
            })
    return rows


def collect_state(root: str | os.PathLike, *, workspace: str | os.PathLike | None = None,
                  now: object = None, liveness: dict | None = None) -> dict:
    """Strictly read-only snapshot for the cockpit dashboard."""
    base = _root(root)
    if liveness is None:
        try:
            liveness = liveness_sentinel.probe(base, workspace=workspace, now=now)
        except Exception:  # noqa: BLE001 - a broken probe must not kill the board
            liveness = {"schema": liveness_sentinel.SCHEMA, "agents": [], "summary": {}}
    try:
        feed = shared_feed.read_feed(base, limit=200)
    except Exception:  # noqa: BLE001
        feed = {"events": [], "counts": {}, "unread": None}
    try:
        pending = approvals.list_approvals(base)
    except Exception:  # noqa: BLE001
        pending = {"approvals": [], "count": 0, "pending": []}
    try:
        roles = roles_scaffold.read_roles(base)
        commander_pool = liveness_sentinel.commander_pool(base)
    except Exception:  # noqa: BLE001
        roles = {"roles": {}, "pools": {}, "agents": {}}
        commander_pool = []
    tasks = _read_tasks(base)
    claims = _read_claims(base)
    hold = read_hold(base)
    try:
        peers = federation_sync.peer_summaries(base, now=now)
    except Exception:  # noqa: BLE001 - a broken peer file must not kill the board
        peers = []
    return {
        "schema": STATE_SCHEMA,
        "at": now if isinstance(now, str) and now else datetime.now(timezone.utc).isoformat(),
        "coord_root": str(base),
        "workspace": str(workspace) if workspace else None,
        "liveness": {
            "schema": liveness.get("schema"),
            "agents": liveness.get("agents", []),
            "summary": liveness.get("summary", {}),
            "states": liveness.get("states", list(liveness_sentinel.STATES)),
            "candidates": liveness.get("candidates", []),
        },
        "commander_pool": commander_pool,
        "roles": roles,
        "feed": {
            "events": feed.get("events", []),
            "counts": feed.get("counts", {}),
        },
        "tasks": tasks,
        "claims": claims,
        "approvals": pending.get("approvals", []),
        "approval_count": pending.get("count", len(pending.get("approvals", []))),
        "hold": hold,
        "peers": peers,
        "summary": {
            "agents": len(liveness.get("agents", [])),
            "online_idle": sum(1 for row in liveness.get("agents", [])
                               if row.get("state") == liveness_sentinel.ONLINE_IDLE),
            "quota_exhausted": sum(1 for row in liveness.get("agents", [])
                                   if row.get("state") == liveness_sentinel.QUOTA_EXHAUSTED),
            "tasks": len(tasks),
            "claims": len(claims),
            "pending_approvals": pending.get("count", len(pending.get("approvals", []))),
            "feed_events": len(feed.get("events", [])),
            "held": bool(hold.get("held")),
        },
    }


# --------------------------------------------------------------------------- #
# embedded single-page UI
# --------------------------------------------------------------------------- #
def render_page(token: str) -> str:
    """Return the self-contained HTML page (no external CSS/JS/fonts)."""
    token_json = json.dumps(token)
    return _PAGE.replace("__COCKPIT_TOKEN__", token_json)


_PAGE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AEP Cockpit</title>
<style>
:root{color-scheme:dark}
body{margin:0;font-family:ui-sans-serif,system-ui,"Segoe UI",sans-serif;background:#0f1115;color:#e6e8ee}
header{display:flex;align-items:center;gap:12px;padding:12px 18px;background:#171a21;border-bottom:1px solid #2a2f3a;position:sticky;top:0}
header h1{font-size:16px;margin:0;flex:1}
button{cursor:pointer;border:1px solid #3a4150;background:#222733;color:#e6e8ee;border-radius:6px;padding:6px 10px;font-size:13px}
button:hover{background:#2c3342}
button.approve{background:#14432b;border-color:#1f7a4a}
button.reject{background:#4a1c1c;border-color:#8a2c2c}
button.hold{background:#5a2b00;border-color:#b35c00}
button.resume{background:#14432b;border-color:#1f7a4a}
main{padding:16px 18px;display:grid;gap:16px}
section{background:#171a21;border:1px solid #2a2f3a;border-radius:10px;padding:12px 14px}
section h2{font-size:14px;margin:0 0 10px;color:#aab2c5}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(220px,1fr));gap:10px}
.card{background:#11141a;border:1px solid #2a2f3a;border-radius:8px;padding:10px}
.badge{display:inline-block;font-size:11px;padding:2px 7px;border-radius:999px;border:1px solid #3a4150}
.ONLINE_IDLE{color:#5fd38d;border-color:#1f7a4a}
.BUSY_GENERATING{color:#f0c36a;border-color:#8a6a1f}
.QUOTA_EXHAUSTED{color:#ff7a7a;border-color:#8a2c2c}
.OFFLINE_STALE{color:#8b93a5;border-color:#3a4150}
.feed{max-height:360px;overflow:auto;display:flex;flex-direction:column;gap:6px}
.row{font-size:12px;line-height:1.45;border-bottom:1px solid #222733;padding:6px 0}
.meta{color:#8b93a5;font-size:11px}
table{width:100%;border-collapse:collapse;font-size:12px}
th,td{text-align:left;padding:5px 6px;border-bottom:1px solid #222733;vertical-align:top}
.filters{display:flex;gap:6px;margin-bottom:8px;flex-wrap:wrap}
.filters button.active{background:#2c3342;border-color:#6b7a99}
.approval{border:1px solid #5a4a1f;background:#1b1810;border-radius:8px;padding:10px;margin-bottom:8px}
input,textarea{background:#11141a;color:#e6e8ee;border:1px solid #3a4150;border-radius:6px;padding:5px 8px;font-size:12px}
.actions{display:flex;gap:8px;margin-top:8px;flex-wrap:wrap;align-items:center}
details summary{cursor:pointer;font-size:14px;color:#aab2c5;font-weight:600}
details[open] summary{margin-bottom:10px}
.ok{color:#5fd38d}.err{color:#ff7a7a}.muted{color:#8b93a5}
</style></head><body>
<header>
  <h1>AEP Cockpit · 本地控制塔</h1>
  <span id="holdState" class="badge">…</span>
  <button id="holdBtn" class="hold">HOLD</button>
  <button id="refreshBtn">刷新</button>
  <span id="clock" class="meta"></span>
</header>
<main>
  <section><h2>在线矩阵（coord-liveness）</h2><div id="liveness" class="grid"></div></section>
  <section><h2>待人工审批（coord-approvals）</h2><div id="approvals"></div></section>
  <section><h2>任务与租约</h2><div id="tasks"></div></section>
  <section><h2>共享信息流（shared_feed）</h2>
    <div class="filters">
      <button data-filter="all" class="active">全部</button>
      <button data-filter="user_instruction">用户指令</button>
      <button data-filter="assistant_reply">模型回复</button>
      <button data-filter="announcement">公告/挑战</button>
      <button data-filter="agent_result">结果</button>
    </div>
    <div id="feed" class="feed"></div>
  </section>
  <details id="peersPanel"><summary>联邦节点（Remote Peers）<span id="peerCount" class="meta"></span></summary>
    <div id="peers" class="grid" style="margin-top:10px"></div>
  </details>
</main>
<script>
const TOKEN = __COCKPIT_TOKEN__;
let state = null;
let filter = "all";
const esc = s => String(s ?? "").replace(/[&<>"]/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;"}[c]));
async function post(path, body) {
  const res = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json","X-Cockpit-Token":TOKEN}, body:JSON.stringify(body||{})});
  const data = await res.json().catch(()=>({error:"bad_json"}));
  if (!res.ok) throw new Error(data.error || res.status);
  return data;
}
function renderLiveness(s) {
  const box = document.getElementById("liveness");
  const agents = (s.liveness && s.liveness.agents) || [];
  if (!agents.length) { box.innerHTML = '<div class="muted">暂无 Agent 心跳</div>'; return; }
  box.innerHTML = agents.map(a => `<div class="card">
    <div><b>${esc(a.agent)}</b> ${a.commander ? '<span class="badge">COMMANDER</span>' : ''}</div>
    <div><span class="badge ${esc(a.state)}">${esc(a.state)}</span></div>
    <div class="meta">reason=${esc(a.reason)}</div>
    <div class="meta">claims=${esc((a.active_claims||[]).join(", ") || "-")}</div>
    <div class="meta">pid=${esc(a.process && a.process.pid)} alive=${esc(a.process && a.process.alive)}</div>
  </div>`).join("");
}
function renderApprovals(s) {
  const box = document.getElementById("approvals");
  const rows = s.approvals || [];
  if (!rows.length) { box.innerHTML = '<div class="muted">没有待审批项</div>'; return; }
  box.innerHTML = rows.map(a => `<div class="approval" data-id="${esc(a.id)}">
    <div><b>${esc(a.id)}</b> · task=${esc(a.task_id || "-")} · step=${esc(a.step_index)} · op=${esc(a.operation)}</div>
    <div>问句：${esc(a.question || "(无)")} <span class="muted">允许标签：${esc(a.allow_label || "-")}</span></div>
    <div class="meta">rule=${esc(a.rule)} · reason=${esc(a.reason)} · floor=${esc(a.floor)} · created=${esc(a.created_at)}</div>
    <div class="actions">
      <input class="actor" placeholder="actor (human/commander)" value="human">
      <input class="note" placeholder="理由（可选）">
      <button class="approve" onclick="decide('${esc(a.id)}','approve',this)">Approve</button>
      <button class="reject" onclick="decide('${esc(a.id)}','reject',this)">Reject</button>
    </div>
  </div>`).join("");
}
function renderTasks(s) {
  const box = document.getElementById("tasks");
  const tasks = s.tasks || [], claims = s.claims || [];
  const trows = tasks.length ? tasks.map(t => `<tr><td>${esc(t.task)}</td><td>${esc(t.phase)}</td><td>${esc(t.owner)}</td><td>${esc(t.blocked_reason || "-")}</td><td>${esc(t.human_required)}</td></tr>`).join("") : '<tr><td colspan="5" class="muted">无任务状态</td></tr>';
  const crows = claims.length ? claims.map(c => `<tr><td>${esc(c.task)}</td><td>${esc(c.agent)}</td><td>${esc(c.expires_at)}</td><td>${esc((c.paths||[]).join(", "))}</td></tr>`).join("") : '<tr><td colspan="4" class="muted">无活跃租约</td></tr>';
  box.innerHTML = `<table><thead><tr><th>Task</th><th>Phase</th><th>Owner</th><th>Blocked</th><th>Human</th></tr></thead><tbody>${trows}</tbody></table>
    <h3 style="font-size:12px;color:#aab2c5;margin:12px 0 4px">Claims</h3>
    <table><thead><tr><th>Task</th><th>Agent</th><th>Expires</th><th>Paths</th></tr></thead><tbody>${crows}</tbody></table>`;
}
function renderFeed(s) {
  const box = document.getElementById("feed");
  const rows = ((s.feed && s.feed.events) || []).filter(e => filter === "all" || e.category === filter).slice(-120).reverse();
  if (!rows.length) { box.innerHTML = '<div class="muted">没有匹配的事件</div>'; return; }
  box.innerHTML = rows.map(e => `<div class="row"><div class="meta">${esc(e.at)} · ${esc(e.category)} · ${esc(e.actor)}</div><div>${esc(e.text)}</div></div>`).join("");
}
function renderPeers(s) {
  const box = document.getElementById("peers");
  if (!box) return;
  const rows = s.peers || [];
  const badge = document.getElementById("peerCount");
  if (badge) badge.textContent = rows.length ? ` (${rows.length})` : "";
  if (!rows.length) { box.innerHTML = '<div class="muted">暂无联邦节点：aep coord-federate pull --peer-name &lt;名&gt; --source &lt;快照源&gt;</div>'; return; }
  box.innerHTML = rows.map(p => {
    const live = (p.liveness && p.liveness.summary) || {};
    const agents = (p.liveness && p.liveness.agents) || [];
    const receipts = p.verify_receipts || [];
    const verified = receipts.filter(r => r.verified).length;
    const sha = String(p.source_sha256 || "").slice(0, 12);
    const stateBadge = p.stale ? "QUOTA_EXHAUSTED" : "ONLINE_IDLE";
    const holdBadge = (p.hold && p.hold.held) ? ' <span class="badge QUOTA_EXHAUSTED">HOLD</span>' : '';
    return `<div class="card">
      <div><b>${esc(p.peer_name)}</b> <span class="badge ${stateBadge}">${p.stale ? "STALE" : "FRESH"}</span>${holdBadge}</div>
      <div class="meta">snapshot_at=${esc(p.snapshot_at)} · source=${esc(p.source_kind)} · sha256=${esc(sha)}</div>
      <div class="meta">agents=${esc(live.agents ?? agents.length)} online_idle=${esc(live.online_idle ?? 0)} quota_exhausted=${esc(live.quota_exhausted ?? 0)}</div>
      <div class="meta">tasks=${esc(p.tasks)} claims=${esc(p.claims)} approvals=${esc(p.approvals)}</div>
      <div class="meta">verify_receipts=${receipts.length} verified=${verified}</div>
      ${agents.length ? `<div class="meta">${agents.map(a => esc(a.agent) + ":" + esc(a.state)).join(" · ")}</div>` : ''}
    </div>`;
  }).join("");
}
function render(s) {
  state = s;
  document.getElementById("clock").textContent = s.at || "";
  const held = !!(s.hold && s.hold.held);
  const hs = document.getElementById("holdState");
  hs.textContent = held ? "HOLD · 已熔断" : "运行中";
  hs.className = "badge " + (held ? "QUOTA_EXHAUSTED" : "ONLINE_IDLE");
  const hb = document.getElementById("holdBtn");
  hb.textContent = held ? "Resume" : "HOLD";
  hb.className = held ? "resume" : "hold";
  renderLiveness(s); renderApprovals(s); renderTasks(s); renderFeed(s); renderPeers(s);
}
async function refresh() {
  try { render(await (await fetch("/api/state")).json()); }
  catch (err) { console.error(err); }
}
async function decide(id, action, btn) {
  const card = btn.closest(".approval");
  const actor = card.querySelector(".actor").value || "human";
  const note = card.querySelector(".note").value || "";
  try { await post(`/api/approvals/${encodeURIComponent(id)}/${action}`, {actor, note}); await refresh(); }
  catch (err) { alert("操作失败: " + err.message); }
}
document.getElementById("holdBtn").addEventListener("click", async () => {
  const held = !!(state && state.hold && state.hold.held);
  const reason = prompt(held ? "恢复原因（可选）" : "熔断原因（可选）", "") || "";
  try { await post(held ? "/api/resume" : "/api/hold", {actor:"human", reason}); await refresh(); }
  catch (err) { alert("操作失败: " + err.message); }
});
document.getElementById("refreshBtn").addEventListener("click", refresh);
document.querySelectorAll(".filters button").forEach(b => b.addEventListener("click", () => {
  filter = b.dataset.filter;
  document.querySelectorAll(".filters button").forEach(x => x.classList.toggle("active", x === b));
  if (state) renderFeed(state);
}));
refresh(); setInterval(refresh, 3000);
</script></body></html>"""


# --------------------------------------------------------------------------- #
# HTTP server
# --------------------------------------------------------------------------- #
class CockpitHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def _json_bytes(payload: Any) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


def _make_handler(root: Path, token: str, workspace: str | None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "AEP-Cockpit/1"

        def log_message(self, format, *args):  # noqa: A002 - silence access logs
            return

        def _send(self, status: int, body: bytes, content_type: str) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, status: int, payload: Any) -> None:
            self._send(status, _json_bytes(payload), "application/json; charset=utf-8")

        def _authorised(self) -> bool:
            supplied = str(self.headers.get("X-Cockpit-Token") or "")
            return bool(supplied) and hmac.compare_digest(supplied, token)

        def _read_body(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                raise ValueError("invalid content-length")
            if length < 0 or length > MAX_BODY_BYTES:
                raise ValueError("body too large")
            raw = self.rfile.read(length) if length else b""
            if not raw:
                return {}
            data = json.loads(raw.decode("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("body must be a JSON object")
            return data

        def do_GET(self):  # noqa: N802 - stdlib hook
            path = urlparse(self.path).path
            if path in ("/", "/index.html"):
                self._send(200, render_page(token).encode("utf-8"), "text/html; charset=utf-8")
                return
            if path == "/api/state":
                self._json(200, collect_state(root, workspace=workspace))
                return
            if path == "/api/health":
                self._json(200, {"schema": SCHEMA, "ok": True})
                return
            self._json(404, {"error": "NOT_FOUND", "path": path})

        def do_POST(self):  # noqa: N802 - stdlib hook
            path = urlparse(self.path).path
            if not self._authorised():
                self._json(403, {"error": "FORBIDDEN", "reason": "bad_or_missing_token"})
                return
            try:
                body = self._read_body()
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._json(400, {"error": "BAD_REQUEST", "reason": str(exc)})
                return
            actor = str(body.get("actor") or "human").strip() or "human"
            note = str(body.get("note") or body.get("reason") or "").strip()
            parts = [part for part in path.split("/") if part]
            if len(parts) == 4 and parts[:2] == ["api", "approvals"] and parts[3] in ("approve", "reject"):
                ident = parts[2]
                try:
                    if parts[3] == "approve":
                        result = approvals.approve(root, ident, actor=actor, note=note)
                    else:
                        result = approvals.reject(root, ident, actor=actor, note=note)
                except approvals.ApprovalError as exc:
                    code = "ALREADY_DECIDED" if "ALREADY_DECIDED" in str(exc) else "APPROVAL_ERROR"
                    status = 409 if code == "ALREADY_DECIDED" else 400
                    self._json(status, {"error": code, "reason": str(exc)})
                    return
                self._json(200, result)
                return
            if path == "/api/hold":
                self._json(200, set_hold(root, True, actor=actor, reason=note))
                return
            if path == "/api/resume":
                self._json(200, set_hold(root, False, actor=actor, reason=note))
                return
            self._json(404, {"error": "NOT_FOUND", "path": path})

    return Handler


def create_server(root: str | os.PathLike, *, host: str = DEFAULT_HOST, port: int = 0,
                  token: str | None = None, workspace: str | os.PathLike | None = None) -> CockpitHTTPServer:
    """Build a cockpit server bound to loopback only (``port=0`` picks a free port)."""
    if str(host) != "127.0.0.1":
        raise ValueError("cockpit_server only listens on 127.0.0.1")
    base = _root(root)
    secret = str(token) if token else secrets.token_hex(16)
    handler = _make_handler(base, secret, str(workspace) if workspace else None)
    server = CockpitHTTPServer((host, int(port)), handler)
    server.cockpit_token = secret
    server.coord_root = str(base)
    server.workspace = str(workspace) if workspace else None
    return server


def serve(root: str | os.PathLike, *, host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
          token: str | None = None, workspace: str | os.PathLike | None = None,
          stream=None) -> int:
    """Serve the cockpit until interrupted; returns an exit code."""
    import sys

    stream = stream or sys.stdout
    server = create_server(root, host=host, port=port, token=token, workspace=workspace)
    actual_host, actual_port = server.server_address[:2]
    print(json.dumps({
        "schema": SCHEMA,
        "status": "LISTENING",
        "url": f"http://{actual_host}:{actual_port}/",
        "host": actual_host,
        "port": actual_port,
        "token": server.cockpit_token,
        "coord_root": str(root),
        "note": "local loopback only; POST requests require the X-Cockpit-Token header",
    }, ensure_ascii=False), file=stream, flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        return 0
    finally:
        server.server_close()
    return 0


__all__ = [
    "SCHEMA", "HOLD_SCHEMA", "STATE_SCHEMA", "DEFAULT_HOST", "DEFAULT_PORT",
    "CockpitHTTPServer", "hold_path", "read_hold", "is_held", "set_hold",
    "collect_state", "render_page", "create_server", "serve",
]
