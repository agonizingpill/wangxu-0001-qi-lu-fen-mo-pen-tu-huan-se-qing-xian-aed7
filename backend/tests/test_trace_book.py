"""trace_book 的事务编排测试：用内存假连接替代 PostgreSQL，验证业务约束与状态落库。"""
from datetime import datetime, timedelta, timezone

import pytest

from core.errors import DomainError
from domain import trace_book, trace_rules
from domain.trace_book import DispatchEntry, ReinspectionEntry
from psycopg.types.json import Jsonb

BASE = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)
LINE = "LINE-V7"
TRACE = "TR-001"
SNAPSHOT = trace_rules.build_reference_snapshot([])  # 空语料：重估一律 unknown，便于断言排队


class FakeResult:
    def __init__(self, rows):
        self._rows = rows

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return self._rows


class FakeConn:
    """最小化的 psycopg 连接替身，按 SQL 关键字分派到内存表。"""

    def __init__(self):
        self.changeovers = {}
        self.releases = []
        self.cases = {}
        self.items = {}
        self.dispatches = {}
        self.events = []
        self._event_id = 0

    def transaction(self):
        class _Tx:
            def __enter__(self_inner):
                return self_inner

            def __exit__(self_inner, *exc):
                return False
        return _Tx()

    def execute(self, sql, params=None):
        params = params or ()
        # 解开 Jsonb 包装，让假库存的是普通 dict/list，便于测试断言。
        params = tuple(p.obj if isinstance(p, Jsonb) else p for p in params)
        compact = " ".join(sql.split())

        if "FOR UPDATE" in compact and "FROM color_changeovers" in compact:
            return FakeResult([self.changeovers[params[0]]])
        if "FROM first_article_releases r" in compact and "WHERE v.line_code=%s" in compact:
            return FakeResult([r for r in self.releases if r["line_code"] == params[0]])
        if "FROM first_article_releases r" in compact and "r.changeover_code=%s" in compact:
            return FakeResult([r for r in self.releases
                               if r["changeover_code"] == params[0] and r["coupon_serial"] == params[1]])
        if "FROM first_article_releases WHERE changeover_code=%s" in compact:
            release = next(r for r in self.releases if r["changeover_code"] == params[0])
            return FakeResult([{"released_at": release["released_at"]}])
        if "FROM coating_lines WHERE code=%s FOR UPDATE" in compact:
            return FakeResult([{"code": LINE}])
        if "FROM contamination_investigations WHERE line_code=%s AND status='open'" in compact:
            return FakeResult([c for c in self.cases.values() if c["line_code"] == params[0]
                               and c["status"] == "open"])
        if "FROM pigment_history" in compact:
            return FakeResult([])
        if "INSERT INTO contamination_investigations" in compact:
            case = {
                "code": params[0], "line_code": params[1],
                "origin_changeover_code": params[2], "origin_coupon_serial": params[3],
                "reference_snapshot": params[4], "reference_count": params[5],
                "reference_digest": params[6], "opened_by": params[7], "status": "open",
                "opened_at": BASE, "closed_at": None,
            }
            self.cases[case["code"]] = case
            return FakeResult([case])
        if "INSERT INTO retained_sample_items" in compact:
            # SQL 为 VALUES (%s,%s,%s,true,%s,%s,%s,now())，共 6 个占位参数。
            self.items[(params[0], params[1])] = {
                "investigation_code": params[0], "changeover_code": params[1],
                "coupon_serial": params[2], "in_scope": True,
                "risk_probability": params[3], "risk_decision": params[4],
                "risk_training_digest": params[5], "scored_at": BASE,
                "reinspection_result": None, "reinspected_by": None,
                "reinspected_at": None, "reinspection_note": None, "included_at": BASE,
            }
            return FakeResult([self.items[(params[0], params[1])]])
        if "FROM contamination_investigations WHERE code=%s" in compact:
            return FakeResult([self.cases.get(params[0])])
        if "FROM retained_sample_items WHERE investigation_code=%s AND changeover_code=%s" in compact:
            return FakeResult([self.items.get((params[0], params[1]))])
        if "FROM retained_sample_items WHERE investigation_code=%s" in compact:
            return FakeResult([row for row in self.items.values()
                               if row["investigation_code"] == params[0]])
        if "SELECT changeover_code FROM retained_sample_items" in compact:
            return FakeResult([{"changeover_code": key[1]} for key in self.items
                               if key[0] == params[0]])
        if compact.startswith("UPDATE retained_sample_items SET in_scope=%s"):
            # SET in_scope=%s WHERE investigation_code=%s AND changeover_code=%s
            self.items[(params[1], params[2])]["in_scope"] = params[0]
            return FakeResult([])
        if compact.startswith("UPDATE retained_sample_items SET reinspection_result=%s"):
            item = self.items[(params[3], params[4])]
            item.update(reinspection_result=params[0], reinspected_by=params[1],
                        reinspected_at=BASE, reinspection_note=params[2])
            return FakeResult([])
        if "FROM retained_sample_dispatches WHERE investigation_code=%s AND changeover_code=%s" in compact:
            return FakeResult([self.dispatches.get((params[0], params[1]))])
        if "FROM retained_sample_dispatches WHERE receipt_serial=%s" in compact:
            return FakeResult([1] if any(d["receipt_serial"] == params[0]
                                         for d in self.dispatches.values()) else [])
        if "INSERT INTO retained_sample_dispatches" in compact:
            dispatch = {
                "investigation_code": params[0], "changeover_code": params[1],
                "receipt_serial": params[2], "dispatched_by": params[3], "dispatched_at": BASE,
            }
            self.dispatches[(params[0], params[1])] = dispatch
            return FakeResult([dispatch])
        if "UPDATE contamination_investigations SET status='closed'" in compact:
            self.cases[params[0]]["status"] = "closed"
            self.cases[params[0]]["closed_at"] = BASE
            return FakeResult([self.cases[params[0]]])
        if "INSERT INTO investigation_events" in compact:
            self._event_id += 1
            self.events.append({
                "id": self._event_id, "event_type": params[1],
                "changeover_code": params[2], "detail": params[3], "actor": params[4],
            })
            return FakeResult([])
        if "FROM investigation_events" in compact:
            return FakeResult(list(self.events))
        raise AssertionError(f"Unhandled SQL: {compact}")


def _release(code, minutes, *, previous="graphite", target="ivory"):
    return {
        "changeover_code": code,
        "coupon_serial": f"CT-{code}",
        "first_article_serial": f"FA-{code}",
        "released_at": BASE + timedelta(minutes=minutes),
        "line_code": LINE,
        "previous_color": previous,
        "target_color": target,
        "round": 1, "specks": 0, "color_delta": 0.2, "residue_mg": 5.0, "purge_seconds": 180,
    }


@pytest.fixture
def conn():
    fake = FakeConn()
    fake.changeovers["CO-2"] = {"code": "CO-2", "line_code": LINE, "phase": "released",
                                "previous_color": "graphite", "target_color": "ivory"}
    fake.releases = [_release("CO-1", 1), _release("CO-2", 2),
                     _release("CO-3", 3), _release("CO-4", 4)]
    case = {
        "code": TRACE, "line_code": LINE, "origin_changeover_code": "CO-2",
        "origin_coupon_serial": "CT-CO-2", "reference_snapshot": SNAPSHOT,
        "reference_count": 0, "reference_digest": "a" * 64, "opened_by": "admin",
        "status": "open", "opened_at": BASE, "closed_at": None,
    }
    fake.cases[TRACE] = case
    # 从涉事首件 CO-2 起的三条留样，空语料下风险均为 unknown。
    for code in ("CO-2", "CO-3", "CO-4"):
        fake.items[(TRACE, code)] = {
            "investigation_code": TRACE, "changeover_code": code, "coupon_serial": f"CT-{code}",
            "in_scope": True, "risk_probability": None, "risk_decision": "unknown",
            "risk_training_digest": None, "scored_at": BASE,
            "reinspection_result": None, "reinspected_by": None,
            "reinspected_at": None, "reinspection_note": None, "included_at": BASE,
        }
    return fake


def test_open_trace_includes_only_releases_from_origin(conn):
    from domain.trace_book import TraceOpen
    conn.cases.clear()
    result = trace_book.open_trace(
        conn, TraceOpen(code=TRACE, origin_changeover_code="CO-2", origin_coupon_serial="CT-CO-2"),
        "admin",
    )
    codes = [item["changeover_code"] for item in result["items"]]
    # CO-1 在涉事首件之前，不纳入；CO-2 起的同喷房放行全部纳入。
    assert codes == ["CO-2", "CO-3", "CO-4"]
    assert result["investigation"]["reference_snapshot"]["reference_count"] == 0
    assert all(item["risk_decision"] == "unknown" for item in result["items"])
    # 空语料算不出：队列按放行顺序保留，且全部参与排队。
    assert result["worklist_order"] == ["CO-2", "CO-3", "CO-4"]
    assert conn.events[0]["event_type"] == "opened"


def test_open_trace_rejects_second_open_case_for_same_booth(conn):
    from domain.trace_book import TraceOpen
    with pytest.raises(DomainError) as exc:
        trace_book.open_trace(
            conn, TraceOpen(code="TR-002", origin_changeover_code="CO-2",
                            origin_coupon_serial="CT-CO-2"),
            "admin",
        )
    assert exc.value.status == 409


def test_normal_reinspection_moves_boundary_and_blocks_later_dispatch(conn):
    trace_book.record_reinspection(
        conn, TRACE, "CO-3", ReinspectionEntry(result="normal", note="回单正常"), "admin",
    )
    assert conn.items[(TRACE, "CO-3")]["in_scope"] is False
    assert conn.items[(TRACE, "CO-4")]["in_scope"] is False
    assert conn.items[(TRACE, "CO-2")]["in_scope"] is True

    # 界外留样停止发出。
    with pytest.raises(DomainError) as exc:
        trace_book.dispatch_sample(
            conn, TRACE, "CO-4", DispatchEntry(receipt_serial="RC-4"), "operator",
        )
    assert exc.value.status == 409
    assert (TRACE, "CO-4") not in conn.dispatches

    # 界内留样可以发出，且留下 boundary_moved 事件。
    response = trace_book.dispatch_sample(
        conn, TRACE, "CO-2", DispatchEntry(receipt_serial="RC-2"), "operator",
    )
    assert response["idempotent"] is False
    assert conn.dispatches[(TRACE, "CO-2")]["receipt_serial"] == "RC-2"
    assert any(event["event_type"] == "boundary_moved" for event in conn.events)


def test_dispatch_is_idempotent_when_receipt_is_lost(conn):
    first = trace_book.dispatch_sample(
        conn, TRACE, "CO-2", DispatchEntry(receipt_serial="RC-2"), "operator",
    )
    # 领样回执丢了，重试不重复发样：返回同一回执，不新增发样记录。
    retry = trace_book.dispatch_sample(
        conn, TRACE, "CO-2", DispatchEntry(receipt_serial="RC-2"), "operator",
    )
    assert retry["idempotent"] is True
    assert retry["dispatch"] == first["dispatch"]
    assert len(conn.dispatches) == 1


def test_receipt_serial_cannot_be_reused_across_samples(conn):
    trace_book.dispatch_sample(
        conn, TRACE, "CO-2", DispatchEntry(receipt_serial="RC-SHARED"), "operator",
    )
    with pytest.raises(DomainError) as exc:
        trace_book.dispatch_sample(
            conn, TRACE, "CO-3", DispatchEntry(receipt_serial="RC-SHARED"), "operator",
        )
    assert exc.value.status == 409


def test_duplicate_reinspection_is_rejected_but_collected_sample_keeps_accepting(conn):
    # CO-2 已被领走；即使后来划到界外，已领走的留样照常收复检结果。
    trace_book.dispatch_sample(
        conn, TRACE, "CO-2", DispatchEntry(receipt_serial="RC-2"), "operator",
    )
    trace_book.record_reinspection(
        conn, TRACE, "CO-3", ReinspectionEntry(result="normal"), "admin",
    )
    # CO-2 现在在界内（界点 CO-3），先登记一次异常复检。
    trace_book.record_reinspection(
        conn, TRACE, "CO-2", ReinspectionEntry(result="abnormal"), "admin",
    )
    with pytest.raises(DomainError) as exc:
        trace_book.record_reinspection(
            conn, TRACE, "CO-2", ReinspectionEntry(result="normal"), "admin",
        )
    assert exc.value.status == 409
    assert conn.items[(TRACE, "CO-2")]["reinspection_result"] == "abnormal"


def test_late_normal_receipt_redraws_boundary_earlier(conn):
    # CO-3 先回正常，界点在 CO-3。
    trace_book.record_reinspection(
        conn, TRACE, "CO-3", ReinspectionEntry(result="normal"), "admin",
    )
    assert conn.items[(TRACE, "CO-2")]["in_scope"] is True
    # 晚到的 CO-2 正常回单：界点按放行顺序前移，CO-2 也出界。
    trace_book.record_reinspection(
        conn, TRACE, "CO-2", ReinspectionEntry(result="normal"), "admin",
    )
    assert conn.items[(TRACE, "CO-2")]["in_scope"] is False
    detail = get_boundary_event(conn)
    assert detail["stopped"] == ["CO-2", "CO-3", "CO-4"]


def test_include_new_releases_adds_fresh_release_and_then_boundary_excludes_it(conn):
    # 立案后新增一条放行 CO-5，刷新后纳入追查并完成风险重估。
    conn.releases.append(_release("CO-5", 5))
    added = trace_book.include_new_releases(conn, TRACE, "admin")
    assert added["added"] == ["CO-5"]
    assert conn.items[(TRACE, "CO-5")]["risk_decision"] == "unknown"
    # CO-3 正常回单后重新划界，新纳入的 CO-5 也在界外、停止发出。
    trace_book.record_reinspection(
        conn, TRACE, "CO-3", ReinspectionEntry(result="normal"), "admin",
    )
    assert conn.items[(TRACE, "CO-5")]["in_scope"] is False
    with pytest.raises(DomainError):
        trace_book.dispatch_sample(
            conn, TRACE, "CO-5", DispatchEntry(receipt_serial="RC-5"), "operator",
        )


def test_close_blocks_further_mutations(conn):
    trace_book.close_trace(conn, TRACE, "admin")
    with pytest.raises(DomainError) as exc:
        trace_book.dispatch_sample(
            conn, TRACE, "CO-2", DispatchEntry(receipt_serial="RC-2"), "operator",
        )
    assert exc.value.status == 409
    assert conn.events[-1]["event_type"] == "closed"


def get_boundary_event(conn):
    boundary_events = [event["detail"] for event in conn.events
                       if event["event_type"] == "boundary_moved"]
    return boundary_events[-1]
