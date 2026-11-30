#!/usr/bin/env python3
"""锁压脚本 duel_can_skip_prop（voteseal-bugfix-14）。

双会话并发取消同一条时锁，逐轮核验「取消回写提案互斥」：
- 每轮恰一成（200）一败（409），败方零正式；
- 时锁 cancelled 与提案 cancelled 原子成对，跨表零分裂；
- 取消/离队审计各恰好一条，争用锁全部核销。

用法：
  python -I scripts/duel_can_skip_prop.py [轮数，默认 20]
"""
from __future__ import annotations

import os
import site
import sys
import threading
import uuid
from pathlib import Path

# -I 隔离模式下 user-site 不在 sys.path；依赖装在用户目录，显式补回（不恢复 CWD 隐式导入）
for _p in site.getusersitepackages(), *site.getsitepackages():
    if _p and _p not in sys.path:
        sys.path.insert(0, _p)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "backend"))
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

STRESS_DB = ROOT / "data" / "duel_can_skip_prop.db"
if STRESS_DB.exists():
    STRESS_DB.unlink()
dbmod.DB_PATH = STRESS_DB

from fastapi.testclient import TestClient  # noqa: E402

from app import app  # noqa: E402

CANCEL_KEY = "timelock-cancel"


def login(client: TestClient, username: str, password: str) -> dict:
    r = client.post(
        "/api/auth/login", json={"username": username, "password": password}
    )
    r.raise_for_status()
    return {"Authorization": f"Bearer {r.json()['token']}"}


def make_queued(client: TestClient, h: dict) -> tuple[int, int, str]:
    pcode = f"PROP-DUEL-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/proposals",
        headers=h,
        json={
            "code": pcode,
            "council_id": 1,
            "title": "锁压夹具提案",
            "body": "取消回写互斥压测",
            "calldata_digest": f"cd-{pcode}",
        },
    )
    r.raise_for_status()
    pid = r.json()["id"]
    with dbmod.connect() as conn:
        conn.execute("UPDATE proposals SET status='passed' WHERE id=?", (pid,))
        conn.commit()
    qcode = f"TL-DUEL-{uuid.uuid4().hex[:10]}"
    r = client.post(
        "/api/timelock/enqueue",
        headers=h,
        json={"code": qcode, "proposal_id": pid, "note": "锁压夹具"},
    )
    r.raise_for_status()
    return r.json()["id"], pid, qcode


def duel_round(round_idx: int) -> list[str]:
    problems: list[str] = []
    with TestClient(app) as client:
        h_admin = login(client, "admin", "admin123")
        h_guard = login(client, "guardian", "guardian123")
        qid, pid, qcode = make_queued(client, h_admin)
        barrier = threading.Barrier(2)
        outcomes: list[tuple[int, str]] = []

        def fire(headers: dict, holder: str) -> None:
            c = TestClient(app)
            barrier.wait(timeout=15)
            rr = c.post(f"/api/timelock/{qid}/cancel", headers=headers)
            outcomes.append((rr.status_code, holder))

        threads = [
            threading.Thread(target=fire, args=(h_admin, "admin")),
            threading.Thread(target=fire, args=(h_guard, "guardian")),
        ]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        statuses = sorted(code for code, _ in outcomes)
        if statuses != [200, 409]:
            problems.append(f"round {round_idx}: 成败分布异常 {statuses}（要求 [200,409]）")

        q = client.get(f"/api/timelock/{qid}", headers=h_admin).json()
        p = client.get(f"/api/proposals/{pid}", headers=h_admin).json()
        if q["status"] != "cancelled" or p["status"] != "cancelled":
            problems.append(
                f"round {round_idx}: 正式态不对齐 q={q['status']} p={p['status']}"
            )

        with dbmod.connect() as conn:
            split = conn.execute(
                "SELECT COUNT(*) c FROM timelock_queue q JOIN proposals p ON p.id=q.proposal_id "
                "WHERE q.id=? AND q.status='cancelled' AND p.status='queued'",
                (qid,),
            ).fetchone()["c"]
            q_logs = conn.execute(
                "SELECT COUNT(*) c FROM audit_logs WHERE action='timelock.cancel' AND target=?",
                (qcode,),
            ).fetchone()["c"]
            p_logs = conn.execute(
                "SELECT COUNT(*) c FROM audit_logs WHERE action='proposal.cancel-queue' AND target=?",
                (p["code"],),
            ).fetchone()["c"]
            locks = conn.execute(
                "SELECT COUNT(*) c FROM resource_locks WHERE resource_key=?",
                (f"{CANCEL_KEY}:{qid}",),
            ).fetchone()["c"]
        if split:
            problems.append(f"round {round_idx}: 跨表分裂残留 {split}")
        if q_logs != 1 or p_logs != 1:
            problems.append(
                f"round {round_idx}: 审计不成对 q_logs={q_logs} p_logs={p_logs}"
            )
        if locks:
            problems.append(f"round {round_idx}: 争用锁未核销 {locks}")
    return problems


def main() -> int:
    rounds = int(sys.argv[1]) if len(sys.argv) > 1 else 20
    dbmod.init_db()
    all_problems: list[str] = []
    for i in range(rounds):
        all_problems.extend(duel_round(i))
    print(f"duel_can_skip_prop: {rounds} 轮并发取消对决完成")
    if all_problems:
        for line in all_problems:
            print(f"FAIL {line}")
        print(f"结论：不合格，{len(all_problems)} 处异常")
        return 1
    print("结论：全部轮次一成一败、败方零正式、跨表零分裂、锁全核销")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
