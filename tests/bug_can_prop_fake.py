"""voteseal-bugfix-14 失败测乙（红测 · 独占文件二）。

复现双态假绿：时锁 cancelled 而提案仍 queued 时，治理报表把该提案
继续计入 queued 漏斗，且没有任何跨表对账把分裂暴露出来。
本修只核取消后提案离队态，禁止只改报表页徽章。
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

DB_PATH = ROOT / "data" / "bug_can_prop_fake.db"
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


def _stage_counts(client, h):
    body = client.get("/api/reports/funnel", headers=h).json()
    return {s["status"]: s["count"] for s in body["stages"]}, body["total"]


def _enqueue_fresh(client, h):
    pcode = f"PROP-FAKE-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": pcode,
            "council_id": 1,
            "title": "失败测乙夹具提案",
            "body": "报表假绿专用",
            "calldata_digest": f"cd-{pcode}",
        },
    )
    assert r.status_code == 200, r.text
    pid = r.json()["id"]
    with dbmod.connect() as conn:
        conn.execute("UPDATE proposals SET status='passed' WHERE id=?", (pid,))
        conn.commit()
    code = f"TL-FAKE-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": code, "proposal_id": pid, "note": "失败测乙夹具"},
    )
    assert r.status_code == 200, r.text
    return r.json()["id"], r.json()["proposal_id"]


def test_funnel_must_release_queued_slot_after_cancel(client):
    """取消时锁后，漏斗的 queued 必须减一、cancelled 必须加一，不得双计。"""
    h = auth(client)
    queue_id, pid = _enqueue_fresh(client, h)

    before, total_before = _stage_counts(client, h)
    assert before["queued"] >= 1

    r = client.post(f"/api/timelock/{queue_id}/cancel", headers=h)
    assert r.status_code == 200, r.text

    after, total_after = _stage_counts(client, h)

    # 假绿埋雷在此见红：提案仍 queued 时 queued 不减、cancelled 不增
    assert after["queued"] == before["queued"] - 1, (
        "治理报表把双态当已清队列：取消后 queued 漏斗未释放"
    )
    assert after["cancelled"] == before["cancelled"] + 1, (
        "取消未计入 cancelled 漏斗：报表只改徽章不算合入"
    )
    assert total_after == total_before, "漏斗合计不得因状态迁移而漂移"

    prop = client.get(f"/api/proposals/{pid}", headers=h).json()
    assert prop["status"] == "cancelled"


def test_funnel_reconciliation_rejects_split_duals(client):
    """报表必须内置跨表对账：时锁已取消而提案仍排队的分裂行不得静默假绿。"""
    h = auth(client)
    rec = client.get("/api/reports/funnel", headers=h).json()

    assert "reconciliation" in rec, "漏斗缺少跨表对账口径，双态分裂将静默假绿"
    recon = rec["reconciliation"]
    assert recon["split_duals"] == 0, f"存在双态分裂未被报表识别：{recon}"
    assert recon["consistent"] is True

    # 手工注入一条分裂行，验证对账真能识别（而非恒绿），随后清场
    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT q.id, q.code, q.proposal_id, p.status FROM timelock_queue q "
            "JOIN proposals p ON p.id=q.proposal_id "
            "WHERE q.status='cancelled' ORDER BY q.id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        conn.execute(
            "UPDATE proposals SET status='queued' WHERE id=?", (row["proposal_id"],)
        )
        conn.commit()

    recon2 = client.get("/api/reports/funnel", headers=h).json()["reconciliation"]
    assert recon2["consistent"] is False, "注入分裂行后报表仍报一致：对账是假把式"
    assert recon2["split_duals"] >= 1
    assert any(
        item["queue_code"] == row["code"] and item["proposal_id"] == row["proposal_id"]
        for item in recon2["split_items"]
    ), "对账未点名分裂的时锁号与提案号"

    with dbmod.connect() as conn:
        conn.execute(
            "UPDATE proposals SET status='cancelled' WHERE id=?", (row["proposal_id"],)
        )
        conn.commit()

    recon3 = client.get("/api/reports/funnel", headers=h).json()["reconciliation"]
    assert recon3["consistent"] is True
    assert recon3["split_duals"] == 0
