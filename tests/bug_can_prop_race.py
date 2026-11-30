"""voteseal-bugfix-14 争用失败测（红测 · 独占文件三）。

互斥写作「取消回写提案互斥」：两个会话并发取消同一条时锁，
只许一方成功（200），败方必须 409 且正式区零改动（败方零正式）。

争用核销单独成段：成功/失败两路用完锁后，resource_locks 不得残留。
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod

DB_PATH = ROOT / "data" / "bug_can_prop_race.db"
if DB_PATH.exists():
    DB_PATH.unlink()
dbmod.DB_PATH = DB_PATH

from app import app  # noqa: E402

CANCEL_KEY = "timelock-cancel"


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


def _make_queued(client, h):
    """造一条 passed 提案并入队，返回 (queue_id, proposal_id, queue_code)。"""
    pcode = f"PROP-RACE-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": pcode,
            "council_id": 1,
            "title": "争用夹具提案",
            "body": "取消回写互斥专用",
            "calldata_digest": f"cd-{pcode}",
        },
    )
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    with dbmod.connect() as conn:
        conn.execute("UPDATE proposals SET status='passed' WHERE id=?", (pid,))
        conn.commit()
    qcode = f"TL-RACE-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": qcode, "proposal_id": pid, "note": "争用夹具"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"], pid, qcode


def test_concurrent_cancel_duel_has_single_winner(client):
    """双会话并发取消同一时锁：一成一败，败方零正式。"""
    h_admin = auth(client)
    h_guard = auth(client, "guardian", "guardian123")

    for round_idx in range(6):
        qid, pid, qcode = _make_queued(client, h_admin)
        barrier = threading.Barrier(2)
        outcomes: list[tuple[int, str]] = []

        def duel(headers, holder):
            c = TestClient(app)
            barrier.wait(timeout=10)
            rr = c.post(f"/api/timelock/{qid}/cancel", headers=headers)
            outcomes.append((rr.status_code, holder))

        t1 = threading.Thread(target=duel, args=(h_admin, "admin"))
        t2 = threading.Thread(target=duel, args=(h_guard, "guardian"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        assert len(outcomes) == 2
        statuses = sorted(code for code, _ in outcomes)
        assert statuses == [200, 409], (
            f"第 {round_idx} 轮：取消回写提案互斥失效，实际={statuses}，须恰一成一败"
        )

        q = client.get(f"/api/timelock/{qid}", headers=h_admin).json()
        p = client.get(f"/api/proposals/{pid}", headers=h_admin).json()
        assert q["status"] == "cancelled"
        assert p["status"] == "cancelled", "胜方未把提案带出 queued"

        with dbmod.connect() as conn:
            # 跨表账实：不得有分裂残留
            split = conn.execute(
                "SELECT COUNT(*) c FROM timelock_queue q JOIN proposals p ON p.id=q.proposal_id "
                "WHERE q.id=? AND q.status='cancelled' AND p.status='queued'",
                (qid,),
            ).fetchone()["c"]
            assert split == 0
            # 正式痕迹各只允许一条：无锁双成会留下两条
            q_logs = conn.execute(
                "SELECT COUNT(*) c FROM audit_logs WHERE action='timelock.cancel' AND target=?",
                (qcode,),
            ).fetchone()["c"]
            p_logs = conn.execute(
                "SELECT COUNT(*) c FROM audit_logs WHERE action='proposal.cancel-queue' AND target=?",
                (p["code"],),
            ).fetchone()["c"]
            assert q_logs == 1, f"时锁取消审计应为 1 条，实际 {q_logs}"
            assert p_logs == 1, f"提案离队审计应为 1 条，实际 {p_logs}"
            # 争用核销：锁必须被释放，不得残留
            leftover = conn.execute(
                "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
                (f"{CANCEL_KEY}:{qid}",),
            ).fetchone()["c"]
            assert leftover == 0, "取消回写提案互斥锁未核销"


def test_loser_makes_zero_formal_changes(client):
    """锁被占时取消请求直接落败：时锁、提案、审计三处正式态零改。"""
    h_admin = auth(client)
    h_guard = auth(client, "guardian", "guardian123")
    qid, pid, qcode = _make_queued(client, h_admin)

    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO resource_locks(resource_key,holder,reason,created_at) VALUES(?,?,?,?)",
            (f"{CANCEL_KEY}:{qid}", "other-session", "cancel", time.time()),
        )
        conn.commit()

    rr = client.post(f"/api/timelock/{qid}/cancel", headers=h_guard)
    assert rr.status_code == 409, rr.text

    q = client.get(f"/api/timelock/{qid}", headers=h_admin).json()
    p = client.get(f"/api/proposals/{pid}", headers=h_admin).json()
    assert q["status"] == "queued", "败方改动了时锁正式状态"
    assert p["status"] == "queued", "败方改动了提案正式状态"

    with dbmod.connect() as conn:
        q_logs = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='timelock.cancel' AND target=?",
            (qcode,),
        ).fetchone()["c"]
        p_logs = conn.execute(
            "SELECT COUNT(*) c FROM audit_logs WHERE action='proposal.cancel-queue' AND target=?",
            (p["code"],),
        ).fetchone()["c"]
        assert q_logs == 0 and p_logs == 0, "败方在正式审计留痕：违反败方零正式"
        held = conn.execute(
            "SELECT holder FROM resource_locks WHERE resource_key=?",
            (f"{CANCEL_KEY}:{qid}",),
        ).fetchone()
        assert held is not None and held["holder"] == "other-session", "败方不得挪用他人持有的锁"
        # 清场，归还后续轮次环境
        conn.execute(
            "DELETE FROM resource_locks WHERE resource_key=?", (f"{CANCEL_KEY}:{qid}",)
        )
        conn.commit()
