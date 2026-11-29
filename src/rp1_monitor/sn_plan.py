"""Persist the plan actually checked for a local sample and destination."""

from datetime import datetime, timezone
from urllib.parse import urlencode

from .platform_client import NativePlatformError

PATH = "/api/v1/factory/sn-plan"


def query_plan(client, sn, model):
    row = client.call("GET", PATH + "?" + urlencode({"sn": sn}))
    if not isinstance(row, dict) or row.get("sn") != sn or type(row.get("in_plan")) is not bool:
        raise NativePlatformError("sn_plan_invalid")
    if row["in_plan"]:
        if row.get("model") not in ("24轴", "28轴") or not (row.get("work_order") or {}).get("order_no"):
            raise NativePlatformError("sn_plan_invalid")
        if model and row["model"] != model:
            raise NativePlatformError("sn_plan_model_mismatch")
    return row


def remember_plan(store, client, row, model, *, exception=False):
    with store.lock, store.db:
        values = (row["sn"], client.base_url, (row.get("work_order") or {}).get("order_no"), model,
                  datetime.now(timezone.utc).isoformat(), client.session()["user"]["id"], int(exception))
        store.db.execute("""INSERT INTO sn_plan_snapshot VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(sn,platform_url) DO UPDATE SET work_order_no=excluded.work_order_no,
            model=excluded.model, checked_at=excluded.checked_at, checked_by=excluded.checked_by,
            exception=excluded.exception""", values)


def verify_upload(store, client, sn, model):
    row = query_plan(client, sn, model)
    if not row["in_plan"]:
        with store.lock:
            ready = store.db.execute("""SELECT 1 FROM sn_plan_snapshot
                WHERE sn=? AND platform_url=? AND model=? AND exception=1""",
                                     (sn, client.base_url, model)).fetchone()
        if not ready:
            raise NativePlatformError("sn_plan_exception_required")
    else:
        remember_plan(store, client, row, model)
