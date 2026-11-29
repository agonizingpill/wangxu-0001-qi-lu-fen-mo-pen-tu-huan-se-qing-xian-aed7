"""留样追查的纯业务规则：开案标样、夹色重估、放行顺序划界、复验排队。

本模块不触碰数据库，所有输入都是普通 dict，便于在没有 PostgreSQL 的环境下测试。
"""
from hashlib import sha256
import json

from core.errors import DomainError
from domain import risk_model
from domain.grade_policy import CONTAMINATION_THRESHOLD

REFERENCE_FEATURES = risk_model.FEATURES
# 概率缺失（算不出）时参与排序的兜底值：必须高于任何有效概率，
# 这样 unknown 项在风险降序段内仍排最前，最终再由放行顺序稳定兜底。
UNKNOWN_RISK_RANK = 2.0


def build_reference_snapshot(history_rows):
    """冻结开案时的标样语料：完整标样、条数与 SHA-256，重估只许用这一份。"""
    references = [dict(row) for row in history_rows]
    digest = sha256(
        json.dumps(references, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return {
        "references": references,
        "reference_count": len(references),
        "reference_digest": digest,
    }


def evaluate_coupon(snapshot, coupon):
    """用开案标样重估一张试片的夹色风险；算不出时由调用方排到队首。

    返回 (probability, decision, digest)；标样不足、类别缺失等情况返回
    (None, 'unknown', None)，对应业务规则“算不出的排最前”。
    """
    history = snapshot["references"]
    try:
        probability, digest = risk_model.score(history, coupon)
    except DomainError:
        return None, "unknown", None
    decision = "hold" if probability >= CONTAMINATION_THRESHOLD else "inspect"
    return probability, decision, digest


def release_order_key(release):
    """同一喷房内的放行顺序：先按放行时间，再按换色单编号兜底。"""
    return (release["released_at"], release["changeover_code"])


def reinspection_boundary(items, releases):
    """晚到的复检记录按放行顺序重新划界。

    界点是最早“复检正常”的留样；它及之后的留样都在界外。没有正常回单时
    返回 None，表示全部在界内（新放行的留样也纳入）。
    """
    order = {r["changeover_code"]: release_order_key(r) for r in releases}
    normal_keys = [
        order[item["changeover_code"]]
        for item in items
        if item.get("reinspection_result") == "normal"
        and item["changeover_code"] in order
    ]
    return min(normal_keys, default=None)


def apply_boundary(items, releases):
    """按当前界点重算每条留样是否在追查范围内。界点本身及之后都在界外。"""
    boundary = reinspection_boundary(items, releases)
    order = {r["changeover_code"]: release_order_key(r) for r in releases}
    rescoped = []
    for item in items:
        key = order.get(item["changeover_code"])
        out_of_scope = boundary is not None and key is not None and key >= boundary
        updated = dict(item)
        updated["in_scope"] = not out_of_scope
        rescoped.append(updated)
    return rescoped, boundary


def worklist_priority(item):
    """复验排队：算不出的排最前，随后风险高的先验，最后按放行顺序。"""
    unknown = 0 if (item.get("risk_decision") == "unknown"
                    or item.get("risk_probability") is None) else 1
    probability = item.get("risk_probability")
    risk_rank = 1.0 - probability if probability is not None else UNKNOWN_RISK_RANK
    return unknown, risk_rank, item["order_key"]


def order_worklist(items, releases):
    """返回在界内留样的复验顺序（风险高的先验，算不出的排最前）。"""
    order = {r["changeover_code"]: release_order_key(r) for r in releases}
    queued = []
    for item in items:
        if not item.get("in_scope"):
            continue
        enriched = dict(item)
        enriched["order_key"] = order[item["changeover_code"]]
        queued.append(enriched)
    queued.sort(key=worklist_priority)
    return queued
