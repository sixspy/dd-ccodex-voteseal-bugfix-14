"""voteseal-bugfix-14 失败测甲（红测 · 独占文件一）。

复现夹具起笔：时锁 cancelled、提案仍 queued 的双态分裂。
- test_cancel_moves_proposal_out_of_queued：
  取消时锁后，正式提案必须离开 queued（回写 cancelled），且审计联检可证。
- test_rollback_when_proposal_writeback_fails：
  甲路径口径——提案回写失败则整笔回滚，时锁正式状态零改、提案正式状态零改。

本文件只验取消漏改提案，不并入任何邻题路径。
"""
from __future__ import annotations

import os
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_PATH = ROOT / "data" / "bug_can_prop_red.db"
if DB_PATH.exists():
    DB_PATH.unlink()
dbmod.DB_PATH = DB_PATH

from app import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.DB_PATH = DB_PATH
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def auth(client, user="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _make_passed(client, h):
    pcode = f"PROP-RED-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": pcode,
            "council_id": 1,
            "title": "失败测甲夹具提案",
            "body": "取消漏改提案专用",
            "calldata_digest": f"cd-{pcode}",
        },
    )
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    with dbmod.connect() as conn:
        conn.execute("UPDATE proposals SET status='passed' WHERE id=?", (pid,))
        conn.commit()
    return pid


def _enqueue_passed_proposal(client, h):
    pid = _make_passed(client, h)
    code = f"TL-RED-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": code, "proposal_id": pid, "note": "失败测甲夹具"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"]


def test_cancel_moves_proposal_out_of_queued(client):
    """时锁 cancelled 后，提案不得仍停在 queued。"""
    h = auth(client)
    queue_id = _enqueue_passed_proposal(client, h)

    before_q = client.get(f"/api/timelock/{queue_id}", headers=h).json()
    before_pid = before_q["proposal_id"]
    before_prop = client.get(f"/api/proposals/{before_pid}", headers=h).json()
    assert before_q["status"] == "queued"
    assert before_prop["status"] == "queued"

    r = client.post(f"/api/timelock/{queue_id}/cancel", headers=h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"

    queue_row = client.get(f"/api/timelock/{queue_id}", headers=h).json()
    prop_row = client.get(f"/api/proposals/{before_pid}", headers=h).json()

    # 核心断言：提案必须离开 queued（取消漏改提案埋雷在此见红）
    assert queue_row["status"] == "cancelled"
    assert prop_row["status"] != "queued", "取消时锁后提案仍排队：双态分裂未消缺"
    assert prop_row["status"] == "cancelled"

    # 跨表账实联检：正式区不得再出现时锁已取消而提案仍排队的分裂行
    with dbmod.connect() as conn:
        split = conn.execute(
            "SELECT COUNT(*) c FROM timelock_queue q JOIN proposals p ON p.id=q.proposal_id "
            "WHERE q.id=? AND q.status='cancelled' AND p.status='queued'",
            (queue_id,),
        ).fetchone()["c"]
        assert split == 0, "跨表账实不符：取消时锁与提案离队未原子落账"

        cancel_audits = conn.execute(
            "SELECT action, target FROM audit_logs WHERE action='timelock.cancel'"
        ).fetchall()
        assert any(r["target"] == queue_row["code"] for r in cancel_audits), "取消痕迹缺失"

        prop_cancel_audits = conn.execute(
            "SELECT action, target FROM audit_logs WHERE action='proposal.cancel-queue'"
        ).fetchall()
        assert any(r["target"] == prop_row["code"] for r in prop_cancel_audits), (
            "提案离队审计联检缺失：取消痕迹与提案离队须埋点联检"
        )


def test_rollback_when_proposal_writeback_fails(client):
    """甲路径：提案回写失败 → 整笔回滚，时锁与提案正式状态零改。"""
    h = auth(client)
    queue_id = _enqueue_passed_proposal(client, h)
    queue_before = client.get(f"/api/timelock/{queue_id}", headers=h).json()
    pid = queue_before["proposal_id"]
    prop_before = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert queue_before["status"] == "queued"
    assert prop_before["status"] == "queued"

    # 以触发器模拟提案回写落库失败（独立连接安装，仅作用于本用例）
    with dbmod.connect() as conn:
        conn.execute(
            "CREATE TRIGGER fail_proposal_writeback "
            "BEFORE UPDATE ON proposals "
            "WHEN NEW.status='cancelled' AND OLD.status='queued' "
            "BEGIN SELECT RAISE(ABORT, 'injected writeback failure'); END"
        )
        conn.commit()

    # 关闭 raise_server_exceptions，断言服务端把回滚后的失败显式报出而非假成功
    with TestClient(app, raise_server_exceptions=False) as raw:
        rr = raw.post(f"/api/timelock/{queue_id}/cancel", headers=h)
    assert rr.status_code >= 400, "回写失败必须显式失败，禁止假绿"

    with dbmod.connect() as conn:
        conn.execute("DROP TRIGGER IF EXISTS fail_proposal_writeback")
        conn.commit()

    queue_after = client.get(f"/api/timelock/{queue_id}", headers=h).json()
    prop_after = client.get(f"/api/proposals/{pid}", headers=h).json()

    # 甲路径零改口径：时锁正式状态零改、提案正式状态零改
    assert queue_after["status"] == "queued", "回写失败却改了时锁正式状态：违反整笔回滚"
    assert prop_after["status"] == "queued", "回写失败却改了提案正式状态：违反整笔回滚"

    with dbmod.connect() as conn:
        split = conn.execute(
            "SELECT COUNT(*) c FROM timelock_queue q JOIN proposals p ON p.id=q.proposal_id "
            "WHERE q.id=? AND q.status='cancelled' AND p.status='queued'",
            (queue_id,),
        ).fetchone()["c"]
        assert split == 0
        leftover_locks = conn.execute(
            "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
            (f"timelock-cancel:{queue_id}",),
        ).fetchone()["c"]
        assert leftover_locks == 0, "失败回滚后争用锁未释放"
        cancel_logs = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='timelock.cancel' AND target=?",
            (queue_before["code"],),
        ).fetchone()["c"]
        assert cancel_logs == 0, "回滚的取消不得留下正式审计痕迹"
