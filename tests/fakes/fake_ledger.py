"""In-memory stand-in for the manufacturing robot-ledger API; applies the shared ledger rules."""

from urllib.parse import parse_qs, unquote

from fastapi import Request
from fastapi.responses import JSONResponse

from rp1_monitor import factory_ledger as core
from rp1_monitor import ledger_sync
from rp1_monitor.platform_client import NativePlatformError


class LedgerPlatform:
    """Applies the backend rules: union, cycle state, identity compare-and-set, final submission."""

    def __init__(self, model="28轴"):
        self.events, self.identity, self.submissions = {}, None, []
        self.cycle = {"n": 1, "state": "NEW", "opened_at": None}
        self.catalog = core.catalog_for(ledger_sync.PROJECT_ROWS, model)
        self.calls, self.sn = [], None

    def cycle_events(self, cycle_id):
        return [e for e in self.events.values() if e["cycle_id"] == cycle_id]

    def call(self, method, path, *, payload=None, key=None):
        self.calls.append((method, path))
        query = parse_qs(path.partition("?")[2])
        path = path.partition("?")[0]
        assert path.startswith(ledger_sync.BASE)
        sn, *rest = [unquote(part) for part in path[len(ledger_sync.BASE):].split("/")]
        if sn == "lookup":
            return {"items": [dict(self.identity, sn=self.sn)] if self.identity else []}
        cycle_id = core.cycle_id_for(sn, self.cycle["n"])
        if method == "GET":
            if query.get("summary_ids"):
                return {"cycle_id": cycle_id, "events": [e for e in self.cycle_events(cycle_id)
                                                            if e["event_id"] in query["summary_ids"]]}
            return {"cycle": dict(self.cycle, cycle_id=cycle_id), "identity": self.identity,
                    "sn": sn, "event_count": len(self.cycle_events(cycle_id)),
                    "basis_digest": core.basis_digest(self.cycle_events(cycle_id), cycle_id),
                    "events": [dict(e, summary=None) for e in self.cycle_events(cycle_id)],
                    "submissions": self.submissions}
        if rest == ["events"]:
            if self.cycle["state"] == "CLOSED":
                raise NativePlatformError("ledger_cycle_closed", 409)
            before = len(self.events)
            for event in core.merge(payload["events"]).values():
                assert event["cycle_id"] == cycle_id
                self.events.setdefault(event["event_id"], event)
            self.cycle["state"] = "OPEN" if self.cycle["state"] == "NEW" else self.cycle["state"]
            accepted = len(self.events) - before
            return {"basis_digest": core.basis_digest(self.cycle_events(cycle_id), cycle_id),
                    "accepted": accepted, "duplicates": len(payload["events"]) - accepted,
                    "cycle_id": cycle_id, "event_count": len(self.cycle_events(cycle_id))}
        if rest == ["identity"]:
            if (self.identity or {}).get("archive_id") != payload["expected_archive_id"]:
                raise NativePlatformError("ledger_identity_stale", 409)
            self.identity = {k: payload.get(k) for k in ("robot_id", "archive_id", "os_instance_id", "hw_fingerprint")}
            self.sn = sn
            return self.identity
        assert rest[0] == "cycles" and rest[2] == "final-submissions" and key
        events = self.cycle_events(cycle_id)
        try:
            core.check_final_submission(events, cycle_id, basis=payload["basis_digest"], catalog=self.catalog,
                                        acknowledged=payload["acknowledged_rows"])
        except core.LedgerError as error:
            raise NativePlatformError(error.code, 409) from None
        lines, overall = core.report_lines(self.catalog, core.project(events, cycle_id))
        receipt = {"cycle_id": cycle_id, "revision": len(self.submissions) + 1, "overall": overall,
                   "report_id": f"report-{len(self.submissions) + 1}", "report_rows": lines,
                   "submitted_at": "2026-12-10T10:00:00+08:00"}
        receipt["basis_digest"] = payload["basis_digest"]
        self.submissions.append(receipt)
        self.cycle["state"] = "SUBMITTED"
        return receipt


def add_ledger_routes(app, platform):
    """Serve ``platform`` behind the fake backend's session and CSRF guard."""
    base = ledger_sync.BASE.rstrip("/")

    @app.api_route(base + "/{rest:path}", methods=["GET", "POST"])
    async def ledger(rest: str, request: Request):
        payload = await request.json() if request.method == "POST" else None
        query = ("?" + request.url.query) if request.url.query else ""
        try:
            data = platform.call(request.method, base + "/" + rest + query, payload=payload,
                                 key=request.headers.get("Idempotency-Key"))
        except NativePlatformError as error:
            return JSONResponse({"error": {"code": error.code, "incident": "00000000", "message": "测试服务"}},
                                status_code=error.status or 409)
        return {"data": data}
