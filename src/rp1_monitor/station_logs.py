"""Viewer-authenticated loopback diagnostic history and subscription."""
import asyncio
import hmac

from fastapi import Depends, Query, WebSocket, WebSocketDisconnect

from .logging_setup import hub


def register_logs(app, reader, viewer, port):
    @app.get("/api/v1/station/logs", dependencies=[Depends(reader)])
    def logs(since: int = 0, level: str = "INFO", robot_id: str = "", source: str = "",
             q: str = "", limit: int = Query(500, ge=1, le=5000)):
        items = hub.since(since, level, robot_id, source, q, limit)
        return {"items": items, "next_seq": items[-1]["seq"] if items else since}

    @app.websocket("/api/v1/station/logs/stream")
    async def stream(ws: WebSocket):
        if "origin" in ws.headers or ws.headers.get("host") != f"127.0.0.1:{port}":
            await ws.close(code=1008)
            return
        await ws.accept()
        queue = None
        disconnected = pending = None
        try:
            auth = await asyncio.wait_for(ws.receive_json(), timeout=5)
            if not isinstance(auth, dict) or not isinstance(auth.get("token"), str) or not hmac.compare_digest(
                auth["token"].encode(), viewer.encode()
            ):
                await ws.close(code=1008)
                return
            last = int(auth.get("since", 0))
            queue = hub.subscribe()
            if last > hub.seq:
                last = 0
            for row in hub.since(last, level="DEBUG", limit=5000):
                await ws.send_json(row)
                last = row["seq"]
            disconnected = asyncio.create_task(ws.receive())
            while True:
                pending = asyncio.create_task(queue.get())
                done, _ = await asyncio.wait((disconnected, pending), return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done:
                    return
                row = pending.result()
                if row["seq"] > last:
                    await ws.send_json(row)
                    last = row["seq"]
        except (WebSocketDisconnect, TimeoutError, TypeError, ValueError):
            return
        finally:
            for task in (pending, disconnected):
                if task and not task.done():
                    task.cancel()
            if queue is not None:
                hub.unsubscribe(queue)
