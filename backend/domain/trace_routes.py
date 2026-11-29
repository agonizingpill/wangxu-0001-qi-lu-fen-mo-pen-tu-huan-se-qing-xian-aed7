"""成品夹色退回后的留样追查 API：立案、复验排队、复检划界与发样回执。"""
from fastapi import APIRouter, Depends

from core.access import allow
from core.db import transaction
from domain.trace_book import (
    DispatchEntry,
    ReinspectionEntry,
    TraceOpen,
    close_trace,
    dispatch_sample,
    get_trace,
    include_new_releases,
    open_trace,
    record_reinspection,
)

router = APIRouter(prefix="/traces", tags=["夹色留样追查"])


@router.post("", status_code=201)
def open_case(body: TraceOpen, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return open_trace(conn, body, actor["username"])


@router.get("/{code}")
def case_detail(code: str, _actor=Depends(allow())):
    with transaction() as conn:
        return get_trace(conn, code)


@router.post("/{code}/include")
def include_latest(code: str, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return include_new_releases(conn, code, actor["username"])


@router.post("/{code}/items/{changeover_code}/reinspection", status_code=201)
def reinspect(code: str, changeover_code: str, body: ReinspectionEntry,
              actor=Depends(allow("admin"))):
    with transaction() as conn:
        return record_reinspection(conn, code, changeover_code, body, actor["username"])


@router.post("/{code}/items/{changeover_code}/dispatch", status_code=201)
def dispatch(code: str, changeover_code: str, body: DispatchEntry,
             actor=Depends(allow("operator", "admin"))):
    with transaction() as conn:
        return dispatch_sample(conn, code, changeover_code, body, actor["username"])


@router.post("/{code}/close", status_code=200)
def close(code: str, actor=Depends(allow("admin"))):
    with transaction() as conn:
        return close_trace(conn, code, actor["username"])
