"""夹色留样追查规则的单元测试：只依赖纯函数与合成标样，不需要 PostgreSQL。"""
from datetime import datetime, timedelta, timezone

import pytest

from core.errors import DomainError
from domain import trace_rules
from domain.calibration_history import samples
from domain.grade_policy import CONTAMINATION_THRESHOLD

BASE = datetime(2026, 11, 29, 8, 0, tzinfo=timezone.utc)


def _history():
    rows = []
    for sample_id, previous, target, purge, specks, delta, residue, contaminated in samples():
        rows.append({
            "sample_id": sample_id,
            "previous_color": previous,
            "target_color": target,
            "purge_seconds": purge,
            "specks": specks,
            "color_delta": delta,
            "residue_mg": residue,
            "contaminated": contaminated,
        })
    return rows


def _release(code, minutes, previous="graphite", target="ivory", **overrides):
    row = {
        "changeover_code": code,
        "coupon_serial": f"CT-{code}",
        "released_at": BASE + timedelta(minutes=minutes),
        "previous_color": previous,
        "target_color": target,
        "purge_seconds": 180,
        "specks": 0,
        "color_delta": 0.2,
        "residue_mg": 5.0,
    }
    row.update(overrides)
    return row


def _item(code, *, result=None, decision="inspect", probability=0.1, in_scope=True):
    return {
        "changeover_code": code,
        "reinspection_result": result,
        "risk_decision": decision,
        "risk_probability": probability,
        "in_scope": in_scope,
    }


def test_snapshot_freezes_corpus_and_digest_is_stable():
    history = _history()
    snapshot = trace_rules.build_reference_snapshot(history)
    assert snapshot["reference_count"] == len(history)
    assert len(snapshot["reference_digest"]) == 64
    # 同一语料重放得到同一指纹，重估必须绑定开案标样。
    assert trace_rules.build_reference_snapshot(history)["reference_digest"] == snapshot["reference_digest"]
    tampered = _history()
    tampered[0]["residue_mg"] += 1
    assert trace_rules.build_reference_snapshot(tampered)["reference_digest"] != snapshot["reference_digest"]


def test_evaluate_coupon_returns_hold_above_threshold():
    snapshot = trace_rules.build_reference_snapshot(_history())
    # 高残粉、高异色点、短清线：石墨黑到象牙白最容易夹色的组合。
    dirty = _release("CO-DIRTY", 1, purge_seconds=30, specks=20, color_delta=4.0, residue_mg=90)
    probability, decision, digest = trace_rules.evaluate_coupon(snapshot, dirty)
    assert probability >= CONTAMINATION_THRESHOLD
    assert decision == "hold"
    assert digest == snapshot["reference_digest"]
    clean = _release("CO-CLEAN", 2, purge_seconds=240, specks=0, color_delta=0.05, residue_mg=2)
    probability, decision, digest = trace_rules.evaluate_coupon(snapshot, clean)
    assert decision == "inspect"
    assert digest == snapshot["reference_digest"]


def test_evaluate_coupon_unknown_when_corpus_cannot_score():
    # 空语料无法训练：算不出时返回 unknown，由排队逻辑排到最前。
    snapshot = trace_rules.build_reference_snapshot([])
    probability, decision, digest = trace_rules.evaluate_coupon(snapshot, _release("CO-X", 1))
    assert probability is None and decision == "unknown" and digest is None


def test_evaluate_coupon_unknown_for_color_outside_corpus():
    snapshot = trace_rules.build_reference_snapshot(_history())
    # 合成语料只含四种颜色的两两组合，构造一个模型不认识的颜色名。
    coupon = _release("CO-X", 1, previous="crimson")
    probability, decision, digest = trace_rules.evaluate_coupon(snapshot, coupon)
    assert decision == "unknown" and probability is None


def test_no_normal_receipt_keeps_everything_in_scope():
    releases = [_release("CO-1", 1), _release("CO-2", 2), _release("CO-3", 3)]
    items = [_item("CO-1"), _item("CO-2"), _item("CO-3")]
    rescoped, boundary = trace_rules.apply_boundary(items, releases)
    assert boundary is None
    assert all(row["in_scope"] for row in rescoped)


def test_normal_reinspection_sets_boundary_at_earliest_release_order():
    releases = [_release("CO-1", 1), _release("CO-2", 2), _release("CO-3", 3), _release("CO-4", 4)]
    # CO-3 的正常回单先到：界点为 CO-3，CO-3 与 CO-4 出界，CO-1/CO-2 仍在界内。
    items = [_item(c) for c in ("CO-1", "CO-2", "CO-3", "CO-4")]
    items[2]["reinspection_result"] = "normal"
    rescoped, boundary = trace_rules.apply_boundary(items, releases)
    assert boundary == trace_rules.release_order_key(releases[2])
    scope = {row["changeover_code"]: row["in_scope"] for row in rescoped}
    assert scope == {"CO-1": True, "CO-2": True, "CO-3": False, "CO-4": False}


def test_late_normal_receipt_redraws_boundary_by_release_order():
    releases = [_release("CO-1", 1), _release("CO-2", 2), _release("CO-3", 3), _release("CO-4", 4)]
    items = [_item(c) for c in ("CO-1", "CO-2", "CO-3", "CO-4")]
    # 先收到 CO-3 正常，界点在 CO-3。
    items[2]["reinspection_result"] = "normal"
    rescoped, _ = trace_rules.apply_boundary(items, releases)
    # 晚到的 CO-2 正常回单：界点按放行顺序前移到 CO-2，CO-2/3/4 全部出界。
    items = [{**row, "reinspection_result": None} for row in rescoped]
    items[1]["reinspection_result"] = "normal"
    items[2]["reinspection_result"] = "normal"
    rescoped, boundary = trace_rules.apply_boundary(items, releases)
    assert boundary == trace_rules.release_order_key(releases[1])
    scope = {row["changeover_code"]: row["in_scope"] for row in rescoped}
    assert scope == {"CO-1": True, "CO-2": False, "CO-3": False, "CO-4": False}


def test_abnormal_receipt_does_not_move_boundary():
    releases = [_release("CO-1", 1), _release("CO-2", 2)]
    items = [_item("CO-1", result="abnormal"), _item("CO-2", result="normal")]
    rescoped, boundary = trace_rules.apply_boundary(items, releases)
    assert boundary == trace_rules.release_order_key(releases[1])
    assert rescoped[0]["in_scope"] is True


def test_worklist_unknown_first_then_highest_risk():
    releases = [_release("CO-1", 1), _release("CO-2", 2), _release("CO-3", 3), _release("CO-4", 4)]
    items = [
        _item("CO-1", decision="inspect", probability=0.1),
        _item("CO-2", decision="hold", probability=0.9),
        _item("CO-3", decision="unknown", probability=None),
        _item("CO-4", decision="hold", probability=0.6),
    ]
    order = [row["changeover_code"] for row in trace_rules.order_worklist(items, releases)]
    # 算不出的 CO-3 最前，随后按概率降序 CO-2、CO-4，最后是低风险 CO-1。
    assert order == ["CO-3", "CO-2", "CO-4", "CO-1"]


def test_worklist_multiple_unknown_keep_release_order():
    # 多条都算不出时，组内按放行顺序稳定排列，不依赖当前时间。
    releases = [_release("CO-1", 1), _release("CO-2", 2), _release("CO-3", 3)]
    items = [_item(c, decision="unknown", probability=None) for c in ("CO-1", "CO-2", "CO-3")]
    first = [row["changeover_code"] for row in trace_rules.order_worklist(items, releases)]
    second = [row["changeover_code"] for row in trace_rules.order_worklist(items, releases)]
    assert first == second == ["CO-1", "CO-2", "CO-3"]


def test_worklist_excludes_out_of_scope_samples():
    releases = [_release("CO-1", 1), _release("CO-2", 2), _release("CO-3", 3)]
    items = [_item("CO-1", probability=0.9, decision="hold"),
             _item("CO-2", probability=0.8, decision="hold"),
             _item("CO-3", probability=0.7, decision="hold", result="normal", in_scope=False)]
    order = [row["changeover_code"] for row in trace_rules.order_worklist(items, releases)]
    assert order == ["CO-1", "CO-2"]


def test_full_trace_scenario_from_origin_to_boundary():
    # 端到端规则串演：涉事首件 CO-2 起追查，新放行先纳入，正常回单到达后划界。
    releases = [
        _release("CO-1", 1),  # 涉事首件之前的放行，不在追查范围
        _release("CO-2", 2),
        _release("CO-3", 3),
        _release("CO-4", 4),  # 立案后才放行，先纳入
    ]
    origin_key = trace_rules.release_order_key(releases[1])
    tracked = [r for r in releases if trace_rules.release_order_key(r) >= origin_key]
    assert [r["changeover_code"] for r in tracked] == ["CO-2", "CO-3", "CO-4"]

    snapshot = trace_rules.build_reference_snapshot(_history())
    items = []
    for release in tracked:
        probability, decision, digest = trace_rules.evaluate_coupon(snapshot, release)
        items.append(_item(release["changeover_code"], decision=decision, probability=probability))
    # 还没收到正常回单：全部在界内，队列非空。
    rescoped, boundary = trace_rules.apply_boundary(items, releases)
    assert boundary is None and len(trace_rules.order_worklist(rescoped, releases)) == 3

    # CO-3 复检正常：CO-3、CO-4 出界并停止发出；已领走的 CO-2 仍可收复检结果。
    for row in rescoped:
        if row["changeover_code"] == "CO-3":
            row["reinspection_result"] = "normal"
    rescoped, boundary = trace_rules.apply_boundary(rescoped, releases)
    queued = trace_rules.order_worklist(rescoped, releases)
    assert [row["changeover_code"] for row in queued] == ["CO-2"]
    assert not next(row for row in rescoped if row["changeover_code"] == "CO-4")["in_scope"]
