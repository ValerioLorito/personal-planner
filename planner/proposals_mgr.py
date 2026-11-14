"""
proposals_mgr.py — manager for reviewing and applying schedule change proposals.
"""
from __future__ import annotations

import json

from . import tasks_mgr
from .db import now_iso


def validate_actions(app, actions: list) -> list:
    """Validate proposal actions against existing tasks/blocks in DB."""
    valid = []
    for a in (actions or []):
        if not isinstance(a, dict):
            continue
        atype = (a.get("type") or "").strip().lower()
        if atype in ("move_block", "remove_block"):
            try:
                bid = int(a.get("block_id"))
            except (TypeError, ValueError):
                continue
            b = app.db.one("SELECT id, status FROM blocks WHERE id=?", (bid,))
            if not b or b.get("status") in ("done", "removed"):
                continue
            if atype == "move_block" and (not a.get("new_start") or not a.get("new_end")):
                continue
            a = dict(a)
            a["type"] = atype
            a["block_id"] = bid
            valid.append(a)
        elif atype in ("reschedule_task", "delete_task"):
            try:
                tid = int(a.get("task_id"))
            except (TypeError, ValueError):
                continue
            t = app.db.one("SELECT id, status FROM tasks WHERE id=?", (tid,))
            if not t or (atype == "reschedule_task" and t.get("status") in ("done", "cancelled")):
                continue
            a = dict(a)
            a["type"] = atype
            a["task_id"] = tid
            valid.append(a)
    return valid


def create_proposal(app, source: str, title: str, rationale: str, actions: list) -> int | None:
    """Validates and creates a deduplicated pending proposal."""
    valid_actions = validate_actions(app, actions)
    if not valid_actions:
        return None
    norm_key = json.dumps(sorted(
        (a.get("type"), a.get("block_id") or a.get("task_id"), a.get("new_start") or "")
        for a in valid_actions
    ))
    existing = app.db.q(
        "SELECT id, actions_json, status FROM proposals WHERE status IN ('pending', 'rejected') ORDER BY id DESC LIMIT 30"
    )
    for row in existing:
        try:
            prev_actions = json.loads(row.get("actions_json") or "[]")
            prev_key = json.dumps(sorted(
                (a.get("type"), a.get("block_id") or a.get("task_id"), a.get("new_start") or "")
                for a in prev_actions if isinstance(a, dict)
            ))
            if prev_key == norm_key:
                return None
            # For watcher/missed pending proposals on the same target block/task, avoid duplicate pending items
            if row["status"] == "pending":
                prev_targets = {(a.get("type"), a.get("block_id") or a.get("task_id")) for a in prev_actions if isinstance(a, dict)}
                cur_targets = {(a.get("type"), a.get("block_id") or a.get("task_id")) for a in valid_actions}
                if prev_targets and prev_targets == cur_targets:
                    return None
        except Exception:
            continue

    return app.db.insert("proposals", {
        "created_at": now_iso(),
        "source": source,
        "title": title[:200],
        "rationale": (rationale or "")[:600],
        "actions_json": json.dumps(valid_actions),
        "status": "pending"
    })


def list_proposals(app, status: str = "pending") -> list:
    if status == "all":
        rows = app.db.q("SELECT * FROM proposals ORDER BY id DESC LIMIT 50")
    else:
        rows = app.db.q("SELECT * FROM proposals WHERE status=? ORDER BY id DESC", (status,))
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["actions"] = json.loads(r.get("actions_json") or "[]")
        except ValueError:
            d["actions"] = []
        out.append(d)
    return out


def apply_proposal(app, proposal_id: int) -> dict:
    with app.db.lock:
        p = app.db.one("SELECT * FROM proposals WHERE id=?", (proposal_id,))
        if not p:
            raise ValueError(f"Proposal #{proposal_id} not found")
        if p["status"] != "pending":
            raise ValueError(f"Proposal #{proposal_id} is already {p['status']}")
        cur = app.db.conn.execute(
            "UPDATE proposals SET status='applying' WHERE id=? AND status='pending'",
            (proposal_id,)
        )
        if cur.rowcount == 0:
            raise ValueError(f"Proposal #{proposal_id} is already being processed")

    actions = json.loads(p.get("actions_json") or "[]")
    results = []
    ok_count = 0
    err_count = 0

    for a in actions:
        if not isinstance(a, dict):
            continue
        atype = a.get("type")
        if atype == "move_block":
            bid = a["block_id"]
            n_start = a["new_start"]
            n_end = a["new_end"]
            try:
                tasks_mgr.move_block(app, bid, n_start, n_end)
                results.append(f"Moved block #{bid} to {n_start}–{n_end}")
                ok_count += 1
            except Exception as e:
                results.append(f"Failed to move block #{bid}: {e}")
                err_count += 1
        elif atype == "remove_block":
            bid = a["block_id"]
            try:
                if tasks_mgr.remove_block(app, bid):
                    results.append(f"Removed block #{bid}")
                    ok_count += 1
                else:
                    results.append(f"Block #{bid} not found")
                    err_count += 1
            except Exception as e:
                results.append(f"Failed to remove block #{bid}: {e}")
                err_count += 1
        elif atype == "reschedule_task":
            tid = a["task_id"]
            try:
                tasks_mgr.reschedule_task_blocks(app, tid, earliest=a.get("earliest"))
                results.append(f"Rescheduled task #{tid}")
                ok_count += 1
            except Exception as e:
                results.append(f"Failed to reschedule task #{tid}: {e}")
                err_count += 1
        elif atype == "delete_task":
            tid = a["task_id"]
            try:
                if tasks_mgr.delete_task(app, tid):
                    results.append(f"Deleted task #{tid}")
                    ok_count += 1
                else:
                    results.append(f"Task #{tid} not found")
                    err_count += 1
            except Exception as e:
                results.append(f"Failed to delete task #{tid}: {e}")
                err_count += 1

    if ok_count > 0 and err_count == 0:
        final_status = "applied"
        level = "success"
    elif ok_count > 0:
        final_status = "partial"
        level = "warning"
    else:
        final_status = "failed"
        level = "error"

    summary = "; ".join(results) or "No actions executed"
    app.db.update("proposals", proposal_id, {
        "status": final_status,
        "result": summary,
        "resolved_at": now_iso()
    })
    app.toast(f"{'Applied' if ok_count else 'Failed'} proposal: {p['title']}", level)
    app.notify("proposals_changed", {"action": final_status, "id": proposal_id})
    return {"ok": ok_count > 0, "status": final_status, "result": summary}


def reject_proposal(app, proposal_id: int) -> dict:
    p = app.db.one("SELECT * FROM proposals WHERE id=?", (proposal_id,))
    if not p:
        raise ValueError(f"Proposal #{proposal_id} not found")

    app.db.update("proposals", proposal_id, {
        "status": "rejected",
        "resolved_at": now_iso()
    })
    app.toast(f"Dismissed proposal: {p['title']}", "info")
    app.notify("proposals_changed", {"action": "rejected", "id": proposal_id})
    return {"ok": True}
