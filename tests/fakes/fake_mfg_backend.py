"""Loopback-only contract fixture with no external Feishu or production services."""

import asyncio
import base64
import csv
import hashlib
import io
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

ARCHIVES = "/api/v1/factory/robot-result-archives"
PLAN = "/api/v1/factory/sn-plan"


def fake_mfg_backend():
    app = FastAPI()
    state = app.state
    state.calls, state.failures, state.plans, state.exceptions = [], {}, {}, []
    state.archives, state.keys, state.challenges, state.codes = {}, {}, {}, {}
    state.sessions = set()
    state.csv_bytes, state.trace_bytes = {}, {}
    state.accept_simulated = False
    state.user = {"kind": "HUMAN", "id": str(uuid4()), "name": "工位测试员", "role": "TEST_EXECUTOR",
                  "system": "MFG", "mfg_roles": ["MFG_OPERATOR"], "must_change_password": False}

    def login_result():
        return {"data": {"user": state.user, "expires_at": (datetime.now(timezone.utc) + timedelta(hours=12)).isoformat()}}

    def error(status, code):
        return JSONResponse({"error": {"code": code, "incident": "00000000", "message": "测试服务"}}, status_code=status)

    @app.middleware("http")
    async def guard(request: Request, call_next):
        path = request.url.path
        state.calls.append((request.method, path, request.headers.get("X-RP1-Client-Version")))
        if failure := state.failures.get(path):
            if failure == "timeout":
                await asyncio.sleep(2)
            else:
                return error(*failure)
        if path in ("/api/v1/auth/feishu/desktop/start", "/api/v1/auth/feishu/callback", "/api/v1/auth/desktop/token"):
            return await call_next(request)
        if request.cookies.get("rp1_session") not in state.sessions:
            return error(401, "login_required")
        if request.method != "GET" and not (
                request.cookies.get("rp1_csrf") and request.cookies["rp1_csrf"] == request.headers.get("X-CSRF-Token")):
            return error(403, "csrf_invalid")
        return await call_next(request)

    @app.get("/api/v1/auth/feishu/desktop/start")
    def start(redirect: str, state: str, code_challenge: str, code_challenge_method: str, workstation: str):
        if code_challenge_method != "S256":
            return error(400, "invalid_challenge")
        app.state.challenges[state] = (redirect, code_challenge)
        return RedirectResponse("/api/v1/auth/feishu/callback?" + urlencode({"state": state}))

    @app.get("/api/v1/auth/feishu/callback")
    def callback(state: str):
        redirect, challenge = app.state.challenges.pop(state)
        code = secrets.token_urlsafe()
        app.state.codes[code] = challenge
        return RedirectResponse(redirect + "?" + urlencode({"code": code, "state": state}))

    @app.post("/api/v1/auth/desktop/token")
    def token(body: dict):
        expected = state.codes.pop(body["code"], None)
        actual = base64.urlsafe_b64encode(hashlib.sha256(body["code_verifier"].encode()).digest()).decode().rstrip("=")
        if actual != expected:
            return error(401, "invalid_login_response")
        session = secrets.token_urlsafe()
        state.sessions.add(session)
        response = JSONResponse(login_result())
        response.set_cookie("rp1_session", session, httponly=True)
        response.set_cookie("rp1_csrf", secrets.token_urlsafe())
        return response

    @app.get("/api/v1/auth/me")
    def me():
        return login_result()

    @app.post("/api/v1/auth/logout")
    def logout(request: Request):
        state.sessions.discard(request.cookies["rp1_session"])
        return Response(status_code=204)

    @app.get(PLAN)
    def plan(sn: str):
        return {"data": state.plans.get(sn, {"sn": sn, "in_plan": False})}

    @app.post(PLAN + "/exceptions")
    def exception(body: dict):
        state.exceptions.append(body)
        return {"data": body}

    @app.post(ARCHIVES + "/partial")
    @app.post(ARCHIVES)
    async def archive(request: Request):
        meta = dict(request.query_params)
        if set(meta) != {"source_id", "robot_id", "source_kind", "filename", "size_bytes", "sha256", "verified", "completed", "reason"}:
            return error(422, "invalid_request")
        raw = await request.body()
        if meta["source_kind"] == "simulated" and not state.accept_simulated:
            return error(422, "simulated_not_accepted")
        assert hashlib.sha256(raw).hexdigest() == meta["sha256"]
        key = request.headers["idempotency-key"]
        if key in state.keys and state.keys[key]["sha256"] != meta["sha256"]:
            return error(409, "idempotency_conflict")
        rows = csv.reader(io.StringIO(raw.decode("utf-8-sig")))
        next(rows)
        item = state.keys.setdefault(key, {**meta, "id": str(uuid4()), "serial_number": next(rows)[2],
                                    "size_bytes": len(raw), "status": "PENDING", "revision": 1,
                                    "formal_statistics_eligible": False})
        state.archives[item["id"]] = item
        state.csv_bytes[item["id"]] = raw
        return {"data": item}

    @app.post(ARCHIVES + "/{archive_id}/trace")
    async def trace(archive_id: str, request: Request):
        assert archive_id in state.archives
        state.trace_bytes[archive_id] = await request.body()
        digest = hashlib.sha256(state.trace_bytes[archive_id]).hexdigest()
        return {"data": {"id": archive_id, "trace_sha256": digest, "formal_statistics_eligible": False}}

    @app.get(ARCHIVES + "/{archive_id}")
    def detail(archive_id: str):
        return {"data": state.archives[archive_id]}

    @app.put("/api/v1/whole-machine/presence/{installation}")
    def presence(installation: str, body: dict):
        state.presence = body
        return {"data": {"installation_id": installation}}

    return app


@contextmanager
def run_fake(app):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="critical", access_log=False))
        worker = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started and time.monotonic() < deadline:
                time.sleep(0.01)
            assert server.started
            yield "http://127.0.0.1:" + str(sock.getsockname()[1])
        finally:
            server.should_exit = True
            worker.join(4)


def add_evidence_routes(app):
    """Independent fake receiver verifies every byte of the completed bundle."""
    import json
    import tarfile

    state = app.state
    state.evidence = {}
    state.offsets = []
    state.drop_evidence_reply = False

    def receipt(row):
        return {"data": {"received_bytes": len(row["bytes"]), "state": row["state"]}}

    @app.post(ARCHIVES + "/{aid}/evidence")
    def create(aid: str, body: dict, request: Request):
        assert aid in state.archives
        key = request.headers["idempotency-key"]
        row = state.evidence.setdefault(key, {"id": str(uuid4()), "archive": aid, "meta": body, "bytes": b"", "state": "OPEN"})
        return {"data": {"evidence_id": row["id"], "chunk_bytes": 4 * 1024**2, "received_bytes": len(row["bytes"])}}

    def by_id(eid):
        return next(row for row in state.evidence.values() if row["id"] == eid)

    base = "/api/v1/factory/evidence/{eid}"
    @app.get(base)
    def status(eid: str):
        return receipt(by_id(eid))

    @app.put(base + "/content")
    async def put(eid: str, offset: int, request: Request):
        row = by_id(eid)
        assert offset == len(row["bytes"])
        state.offsets.append(offset)
        row["bytes"] += await request.body()
        if state.drop_evidence_reply:
            state.drop_evidence_reply = False
            return JSONResponse({"error": {"code": "network_error"}}, status_code=503)
        return receipt(row)

    @app.post(base + "/complete")
    def complete(eid: str):
        row = by_id(eid)
        assert hashlib.sha256(row["bytes"]).hexdigest() == row["meta"]["bundle_sha256"]
        with tarfile.open(fileobj=io.BytesIO(row["bytes"]), mode="r:") as tar:
            manifest = tar.extractfile("manifest.json").read()
            assert hashlib.sha256(manifest).hexdigest() == row["meta"]["manifest_sha256"]
            for entry in json.loads(manifest)["files"]:
                assert hashlib.sha256(tar.extractfile(entry["path"]).read()).hexdigest() == entry["sha256"]
        row["state"] = "READY"
        return receipt(row)
