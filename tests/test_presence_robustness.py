"""边界加固测试：presence 四态语义、TTL、时钟与来源的健壮性。

仅使用临时目录，不写入真实的 coordination/。
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import tempfile

from agent_evolution_protocol.coordination import presence


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _row(root: Path, agent: str) -> dict:
    path = root / "presence" / "agents" / f"{agent}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def test_effective_normalizes_unknown_and_malformed_states():
    """未知/畸形 state 必须归一到四态契约，不能把原值透传出去。"""
    future = (_now() + timedelta(minutes=5)).isoformat()
    assert presence.effective({"state": "online", "expires_at": future}) == "online"
    assert presence.effective({"state": "offline"}) == "offline"
    assert presence.effective({"state": "stale"}) == "stale"
    assert presence.effective({}) == "unknown"
    assert presence.effective({"state": None}) == "unknown"
    assert presence.effective({"state": "ONLINE"}) == "unknown"
    assert presence.effective({"state": ["online"]}) == "unknown"


def test_snapshot_keeps_four_state_contract_for_corrupt_row():
    """外部写入的畸形 agent 行不得污染 snapshot 的状态统计。"""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        agents = root / "presence" / "agents"
        agents.mkdir(parents=True)
        (agents / "ghost.json").write_text(
            json.dumps({"agent": "ghost", "state": "ONLINE"}), encoding="utf-8"
        )
        snap = presence.snapshot(root)
        assert snap["strength"] == {"online": 0, "offline": 0, "stale": 0}
        assert snap["agents"][0]["state"] == "unknown"


def test_reconcile_skips_malformed_agent_rows():
    """损坏的 agent 行不应让整轮 reconcile 崩溃、吞掉正常 Agent 的失联通报。"""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        presence.signal(root, agent="alice", state="online", source="test", ttl_minutes=1)
        due = datetime.fromisoformat(_row(root, "alice")["expires_at"])
        past = (_now() - timedelta(minutes=5)).isoformat()
        (root / "presence" / "agents" / "broken.json").write_text(
            json.dumps({"state": "online", "expires_at": past}), encoding="utf-8"
        )
        result = presence.reconcile(root, at=due + timedelta(seconds=1))
        assert [n["agent"] for n in result["notices"]] == ["alice"]
        assert _row(root, "alice")["state"] == "stale"


def test_ttl_boundary_at_exact_expiry_is_stale():
    """文档约定“在到期点转为 stale”：相等即过期，前一微秒仍在线。"""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        presence.signal(root, agent="bob", state="online", source="test", ttl_minutes=1)
        row = _row(root, "bob")
        due = datetime.fromisoformat(row["expires_at"])
        assert presence.effective(row, at=due - timedelta(microseconds=1)) == "online"
        assert presence.effective(row, at=due) == "stale"
        assert presence.effective(row, at=due + timedelta(seconds=1)) == "stale"


def test_clock_rollback_weakens_existing_evidence(monkeypatch):
    """已确认缺口：无单调性保护，时钟回拨的续报会把在线证据缩短。"""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        base = datetime(2026, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        clock = {"now": base}
        monkeypatch.setattr(presence, "_utc", lambda: clock["now"])
        presence.signal(root, agent="carol", state="online", source="test", ttl_minutes=30)
        first = _row(root, "carol")
        assert presence.effective(first, at=base + timedelta(minutes=5)) == "online"
        clock["now"] = base - timedelta(minutes=20)
        presence.signal(root, agent="carol", state="online", source="test", ttl_minutes=1)
        rolled = _row(root, "carol")
        assert datetime.fromisoformat(rolled["observed_at"]) == base - timedelta(minutes=20)
        assert presence.effective(rolled, at=base + timedelta(minutes=5)) == "stale"


def test_self_report_source_is_not_trust_checked():
    """已确认缺口：同一 session-id 的自报可无校验翻转状态，source 仅被原样记录。"""
    with tempfile.TemporaryDirectory() as folder:
        root = Path(folder)
        presence.signal(root, agent="dave", state="online", source="agent-self-report",
                        session_id="s1", ttl_minutes=30)
        result = presence.signal(root, agent="dave", state="offline",
                                 source="agent-self-report", session_id="s1", reason="stale replay")
        assert result["previous"] == "online"
        row = _row(root, "dave")
        assert row["state"] == "offline"
        assert row["source"] == "agent-self-report"
        assert result["notice"]["transition"] == "left"
