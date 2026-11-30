"""时锁队列。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import cancel_queue_key, release, try_acquire
from policies import assert_proposal_status, assert_queue_status
from proposals_svc import leave_queue_on_cancel

router = APIRouter(prefix="/api/timelock", tags=["timelock"])


class QueueIn(BaseModel):
    code: str
    proposal_id: int
    note: str = ""


@router.get("")
def list_queue(user=Depends(current_user)):
    with connect() as conn:
        rows = conn.execute(
            "SELECT q.*, p.status AS proposal_status, "
            "CASE WHEN (q.status IN ('queued','ready')) = (p.status='queued') "
            "THEN 1 ELSE 0 END AS states_aligned "
            "FROM timelock_queue q JOIN proposals p ON p.id=q.proposal_id "
            "ORDER BY q.id DESC"
        ).fetchall()
        return rows_to_list(rows)


@router.get("/{queue_id}")
def get_queue(queue_id: int, user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM timelock_queue WHERE id=?", (queue_id,)).fetchone()
        if not row:
            raise HTTPException(404, "时锁条目不存在")
        return row_to_dict(row)


@router.post("/enqueue")
def enqueue(body: QueueIn, user=Depends(require_roles("admin", "delegate"))):
    key = f"timelock-enqueue:{body.proposal_id}"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "enqueue"):
            raise HTTPException(409, "入队争用中")
        try:
            prop = conn.execute("SELECT * FROM proposals WHERE id=?", (body.proposal_id,)).fetchone()
            assert_proposal_status(prop, "passed")
            if conn.execute(
                "SELECT 1 FROM timelock_queue WHERE proposal_id=? AND status IN ('queued','ready')",
                (body.proposal_id,),
            ).fetchone():
                raise HTTPException(409, "提案已在时锁队列")
            if conn.execute("SELECT 1 FROM timelock_queue WHERE code=?", (body.code,)).fetchone():
                raise HTTPException(409, "时锁编号已存在")
            council = conn.execute(
                "SELECT * FROM councils WHERE id=?", (prop["council_id"],)
            ).fetchone()
            now = time.time()
            eta = now + council["timelock_secs"]
            cur = conn.execute(
                "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
                "VALUES(?,?,?,?,?,?,?)",
                (body.code, body.proposal_id, prop["council_id"], "queued", eta, now, body.note),
            )
            conn.execute("UPDATE proposals SET status='queued' WHERE id=?", (body.proposal_id,))
            audit(conn, user["username"], "timelock.enqueue", body.code, f"eta={eta}")
            conn.commit()
            qid = cur.lastrowid
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_queue(qid, user)


@router.post("/{queue_id}/mark-ready")
def mark_ready(queue_id: int, user=Depends(require_roles("admin", "delegate"))):
    with connect() as conn:
        row = conn.execute("SELECT * FROM timelock_queue WHERE id=?", (queue_id,)).fetchone()
        assert_queue_status(row, "queued")
        if time.time() < row["eta_at"]:
            raise HTTPException(409, "时锁未到期")
        conn.execute("UPDATE timelock_queue SET status='ready' WHERE id=?", (queue_id,))
        audit(conn, user["username"], "timelock.ready", row["code"], "到期可执行")
        conn.commit()
        return get_queue(queue_id, user)


@router.post("/{queue_id}/cancel")
def cancel_queue(queue_id: int, user=Depends(require_roles("admin", "guardian"))):
    # 取消回写提案互斥：时锁 cancelled 与提案离队在同一把锁、同一事务内原子落账
    key = cancel_queue_key(queue_id)
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "cancel"):
            raise HTTPException(409, "取消回写提案互斥：该时锁取消争用中")
        try:
            row = conn.execute(
                "SELECT * FROM timelock_queue WHERE id=?", (queue_id,)
            ).fetchone()
            assert_queue_status(row, "queued", "ready")
            # 甲路径：先落时锁取消，再回写提案离队；任一步失败整笔回滚，正式态零改
            conn.execute(
                "UPDATE timelock_queue SET status='cancelled' WHERE id=? AND status IN ('queued','ready')",
                (queue_id,),
            )
            leave_queue_on_cancel(conn, row["proposal_id"], user["username"])
            audit(conn, user["username"], "timelock.cancel", row["code"], "取消时锁并联动提案离队")
            # 争用核销单独成段：成功路在同一事务内释放锁并提交
            release(conn, key, user["username"])
            conn.commit()
        except Exception:
            # 失败路整笔回滚（含锁插入与全部审计痕迹），正式态零改、零留痕
            conn.rollback()
            raise
        return get_queue(queue_id, user)
