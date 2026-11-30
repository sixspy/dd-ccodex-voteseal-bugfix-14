"""审计查询。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(limit: int = 100, user=Depends(current_user)):
    limit = max(1, min(limit, 500))
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        )


@router.get("/cancel-trace/{queue_id}")
def cancel_trace(queue_id: int, user=Depends(current_user)):
    """取消痕迹与提案离队联检：两条审计必须成对，且双表正式态一致。"""
    with connect() as conn:
        q = conn.execute(
            "SELECT q.id, q.code, q.proposal_id, q.status AS queue_status, "
            "p.code AS proposal_code, p.status AS proposal_status "
            "FROM timelock_queue q JOIN proposals p ON p.id=q.proposal_id "
            "WHERE q.id=?",
            (queue_id,),
        ).fetchone()
        if q is None:
            raise HTTPException(404, "时锁条目不存在")
        queue_logs = rows_to_list(
            conn.execute(
                "SELECT code, actor, action, target, detail, created_at FROM audit_logs "
                "WHERE action='timelock.cancel' AND target=? ORDER BY id",
                (q["code"],),
            ).fetchall()
        )
        prop_logs = rows_to_list(
            conn.execute(
                "SELECT code, actor, action, target, detail, created_at FROM audit_logs "
                "WHERE action='proposal.cancel-queue' AND target=? ORDER BY id",
                (q["proposal_code"],),
            ).fetchall()
        )
        linked = len(queue_logs) == 1 and len(prop_logs) == 1
        states_aligned = q["queue_status"] == "cancelled" and q["proposal_status"] == "cancelled"
        return {
            "queue_id": q["id"],
            "queue_code": q["code"],
            "proposal_id": q["proposal_id"],
            "proposal_code": q["proposal_code"],
            "queue_status": q["queue_status"],
            "proposal_status": q["proposal_status"],
            "queue_cancel_audit": queue_logs,
            "proposal_leave_audit": prop_logs,
            "linked": linked,
            "states_aligned": states_aligned,
            "ok": linked and states_aligned,
        }
