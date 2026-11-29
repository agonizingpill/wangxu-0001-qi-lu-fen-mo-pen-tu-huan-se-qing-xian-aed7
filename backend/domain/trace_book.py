"""夹色退回追查的事务逻辑：立案、纳入新放行、复检划界、发样回执、结案。"""
from datetime import datetime, timezone
import json

from psycopg.types.json import Jsonb

from core.errors import DomainError
from domain import trace_rules
from domain.changeover_book import find_changeover
from domain.grade_policy import ShopCode
from pydantic import BaseModel, Field, model_validator

RELEASE_SELECT = """
    SELECT r.changeover_code, r.coupon_serial, r.first_article_serial, r.released_at,
        v.line_code, v.previous_color, v.target_color,
        c.round, c.specks, c.color_delta, c.residue_mg, c.purge_seconds
    FROM first_article_releases r
    JOIN color_changeovers v ON v.code = r.changeover_code
    JOIN (
        SELECT c.serial, c.changeover_code, c.round, c.specks, c.color_delta,
            c.residue_mg, i.purge_seconds
        FROM check_coupons c JOIN powder_isolations i
            ON (i.changeover_code, i.round) = (c.changeover_code, c.round)
    ) c ON c.serial = r.coupon_serial
"""


class TraceOpen(BaseModel):
    code: ShopCode
    origin_changeover_code: ShopCode
    origin_coupon_serial: ShopCode


class ReinspectionEntry(BaseModel):
    result: str = Field(pattern=r"^(normal|abnormal)$")
    note: str = Field(default="", max_length=500)


class DispatchEntry(BaseModel):
    receipt_serial: ShopCode


def _event(conn, investigation_code, event_type, actor, *, changeover_code=None, detail=None):
    conn.execute(
        """
        INSERT INTO investigation_events(investigation_code, event_type, changeover_code, detail, actor)
        VALUES (%s,%s,%s,%s,%s)
        """,
        (investigation_code, event_type, changeover_code,
         Jsonb(detail or {}), actor),
    )


def _load_case(conn, code, *, lock=False):
    clause = " FOR UPDATE" if lock else ""
    case = conn.execute(
        "SELECT * FROM contamination_investigations WHERE code=%s" + clause, (code,),
    ).fetchone()
    if case is None:
        raise DomainError(404, "Contamination trace not found")
    if case["status"] != "open" and lock:
        raise DomainError(409, "The contamination trace is already closed")
    return case


def _line_releases(conn, line_code):
    return conn.execute(
        RELEASE_SELECT + " WHERE v.line_code=%s ORDER BY r.released_at, r.changeover_code",
        (line_code,),
    ).fetchall()


def _case_items(conn, investigation_code):
    return conn.execute(
        "SELECT * FROM retained_sample_items WHERE investigation_code=%s",
        (investigation_code,),
    ).fetchall()


def _rescope(conn, case):
    """按当前所有复检回单重新划界，并把界外留样标记停止发出。"""
    items = _case_items(conn, case["code"])
    releases = _line_releases(conn, case["line_code"])
    rescoped, boundary = trace_rules.apply_boundary(items, releases)
    for item in rescoped:
        conn.execute(
            "UPDATE retained_sample_items SET in_scope=%s "
            "WHERE investigation_code=%s AND changeover_code=%s",
            (item["in_scope"], case["code"], item["changeover_code"]),
        )
    return rescoped, boundary


def _insert_item(conn, case, release, snapshot):
    probability, decision, digest = trace_rules.evaluate_coupon(snapshot, release)
    conn.execute(
        """
        INSERT INTO retained_sample_items(investigation_code, changeover_code, coupon_serial,
            in_scope, risk_probability, risk_decision, risk_training_digest, scored_at)
        VALUES (%s,%s,%s,true,%s,%s,%s,now())
        """,
        (case["code"], release["changeover_code"], release["coupon_serial"],
         probability, decision, digest),
    )


def open_trace(conn, body, actor):
    origin = find_changeover(conn, body.origin_changeover_code, lock=True)
    release = conn.execute(
        RELEASE_SELECT + " WHERE r.changeover_code=%s AND r.coupon_serial=%s",
        (body.origin_changeover_code, body.origin_coupon_serial),
    ).fetchone()
    if release is None:
        raise DomainError(404, "The origin first-article release was not found")
    conn.execute("SELECT code FROM coating_lines WHERE code=%s FOR UPDATE", (origin["line_code"],))
    existing = conn.execute(
        "SELECT code FROM contamination_investigations WHERE line_code=%s AND status='open'",
        (origin["line_code"],),
    ).fetchone()
    if existing:
        raise DomainError(409, "An open contamination trace already exists for this booth")

    history = conn.execute(
        """
        SELECT sample_id,previous_color,target_color,purge_seconds,specks,color_delta,
            residue_mg,contaminated
        FROM pigment_history ORDER BY sample_id
        """
    ).fetchall()
    snapshot = trace_rules.build_reference_snapshot(history)
    case = conn.execute(
        """
        INSERT INTO contamination_investigations(code,line_code,origin_changeover_code,
            origin_coupon_serial,reference_snapshot,reference_count,reference_digest,opened_by)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
        RETURNING *
        """,
        (body.code, origin["line_code"], body.origin_changeover_code, body.origin_coupon_serial,
         Jsonb(snapshot), snapshot["reference_count"], snapshot["reference_digest"], actor),
    ).fetchone()

    # 从涉事首件起，追查同一喷房此后已放行的首件留样。
    origin_key = trace_rules.release_order_key(release)
    included = []
    for candidate in _line_releases(conn, origin["line_code"]):
        if trace_rules.release_order_key(candidate) < origin_key:
            continue
        _insert_item(conn, case, candidate, snapshot)
        included.append(candidate["changeover_code"])
    _event(conn, case["code"], "opened", actor,
           changeover_code=body.origin_changeover_code,
           detail={"included": included, "reference_digest": snapshot["reference_digest"]})
    return get_trace(conn, case["code"])


def include_new_releases(conn, code, actor):
    """还没收到正常回单时，把立案后新放行的留样也纳入追查。"""
    case = _load_case(conn, code, lock=True)
    snapshot = case["reference_snapshot"]
    known = {
        row["changeover_code"]
        for row in conn.execute(
            "SELECT changeover_code FROM retained_sample_items WHERE investigation_code=%s",
            (code,),
        ).fetchall()
    }
    origin = conn.execute(
        "SELECT released_at FROM first_article_releases WHERE changeover_code=%s",
        (case["origin_changeover_code"],),
    ).fetchone()
    added = []
    for release in _line_releases(conn, case["line_code"]):
        if release["changeover_code"] in known:
            continue
        if release["released_at"] < origin["released_at"]:
            continue
        _insert_item(conn, case, release, snapshot)
        added.append(release["changeover_code"])
        _event(conn, code, "included", actor,
               changeover_code=release["changeover_code"], detail={"coupon": release["coupon_serial"]})
    _rescope(conn, case)
    return {"trace": code, "added": added}


def record_reinspection(conn, code, changeover_code, body, actor):
    case = _load_case(conn, code, lock=True)
    item = conn.execute(
        "SELECT * FROM retained_sample_items WHERE investigation_code=%s AND changeover_code=%s",
        (code, changeover_code),
    ).fetchone()
    if item is None:
        raise DomainError(404, "Retained sample is not part of this trace")
    if item["reinspection_result"] is not None:
        raise DomainError(409, "Reinspection result already recorded")

    conn.execute(
        """
        UPDATE retained_sample_items
        SET reinspection_result=%s, reinspected_by=%s, reinspected_at=now(), reinspection_note=%s
        WHERE investigation_code=%s AND changeover_code=%s
        """,
        (body.result, actor, body.note, code, changeover_code),
    )
    _event(conn, code, "reinspected", actor,
           changeover_code=changeover_code, detail={"result": body.result, "note": body.note})
    # 晚到的复检记录按放行顺序重新划界。
    rescoped, boundary = _rescope(conn, case)
    if boundary is not None:
        stopped = [row["changeover_code"] for row in rescoped if not row["in_scope"]]
        _event(conn, code, "boundary_moved", actor,
               detail={"boundary_at": boundary[0].isoformat(), "stopped": stopped})
    return get_trace(conn, code)


def dispatch_sample(conn, code, changeover_code, body, actor):
    """界内留样才能发出；回执丢失重试不重复发样（幂等）。"""
    case = _load_case(conn, code, lock=True)
    item = conn.execute(
        "SELECT * FROM retained_sample_items WHERE investigation_code=%s AND changeover_code=%s",
        (code, changeover_code),
    ).fetchone()
    if item is None:
        raise DomainError(404, "Retained sample is not part of this trace")
    if not item["in_scope"]:
        # 界外留样停止发出；已经领走的照常收复检结果。
        raise DomainError(409, "Retained sample is outside the trace boundary and cannot be issued")
    prior = conn.execute(
        "SELECT * FROM retained_sample_dispatches WHERE investigation_code=%s AND changeover_code=%s",
        (code, changeover_code),
    ).fetchone()
    if prior is not None:
        return {"dispatch": prior, "idempotent": True}
    duplicate_receipt = conn.execute(
        "SELECT 1 FROM retained_sample_dispatches WHERE receipt_serial=%s",
        (body.receipt_serial,),
    ).fetchone()
    if duplicate_receipt:
        raise DomainError(409, "Receipt serial already issued for another retained sample")
    dispatch = conn.execute(
        """
        INSERT INTO retained_sample_dispatches(investigation_code, changeover_code,
            receipt_serial, dispatched_by)
        VALUES (%s,%s,%s,%s) RETURNING *
        """,
        (code, changeover_code, body.receipt_serial, actor),
    ).fetchone()
    _event(conn, code, "dispatched", actor,
           changeover_code=changeover_code, detail={"receipt_serial": body.receipt_serial})
    return {"dispatch": dispatch, "idempotent": False}


def close_trace(conn, code, actor):
    case = _load_case(conn, code, lock=True)
    closed = conn.execute(
        "UPDATE contamination_investigations SET status='closed', closed_at=now() "
        "WHERE code=%s RETURNING *",
        (code,),
    ).fetchone()
    _event(conn, code, "closed", actor)
    return closed


def _serialize_item(conn, case, item, releases):
    release = next(r for r in releases if r["changeover_code"] == item["changeover_code"])
    dispatch = conn.execute(
        "SELECT receipt_serial, dispatched_by, dispatched_at FROM retained_sample_dispatches "
        "WHERE investigation_code=%s AND changeover_code=%s",
        (case["code"], item["changeover_code"]),
    ).fetchone()
    return {
        "changeover_code": item["changeover_code"],
        "coupon_serial": item["coupon_serial"],
        "first_article_serial": release["first_article_serial"],
        "released_at": release["released_at"],
        "in_scope": item["in_scope"],
        "risk_probability": item["risk_probability"],
        "risk_decision": item["risk_decision"],
        "risk_training_digest": item["risk_training_digest"],
        "reinspection_result": item["reinspection_result"],
        "reinspected_by": item["reinspected_by"],
        "reinspected_at": item["reinspected_at"],
        "reinspection_note": item["reinspection_note"],
        "dispatch": dispatch,
    }


def get_trace(conn, code):
    case = _load_case(conn, code)
    releases = _line_releases(conn, case["line_code"])
    items = _case_items(conn, code)
    rescoped, boundary = trace_rules.apply_boundary(items, releases)
    serialized = [_serialize_item(conn, case, item, releases) for item in rescoped]
    worklist = trace_rules.order_worklist(rescoped, releases)
    worklist_codes = [item["changeover_code"] for item in worklist]
    events = conn.execute(
        "SELECT id,event_type,changeover_code,detail,actor,happened_at FROM investigation_events "
        "WHERE investigation_code=%s ORDER BY id",
        (code,),
    ).fetchall()
    return {
        "investigation": case,
        "boundary_at": boundary[0] if boundary else None,
        "worklist_order": worklist_codes,
        "items": sorted(serialized, key=lambda row: (row["released_at"], row["changeover_code"])),
        "events": events,
    }
