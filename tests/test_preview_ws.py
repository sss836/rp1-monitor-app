import asyncio
import threading
from unittest.mock import AsyncMock, Mock

from fastapi import WebSocketDisconnect

from rp1_monitor.preview_api import create_preview_app


def test_slow_snapshots_leave_event_loop_available(tmp_path):
    gate = threading.Event()
    started = threading.Event()
    def snapshot():
        started.set()
        assert gate.wait(2)
        return Mock()
    runtime = Mock(snapshot=snapshot)
    runtime.settings.state_dir = tmp_path
    endpoint = next(r.endpoint for r in create_preview_app(runtime, "test").routes if r.path.endswith("/telemetry"))
    async def check():
        def socket():
            return Mock(headers={}, accept=AsyncMock(), send_json=AsyncMock(side_effect=WebSocketDisconnect()))
        tasks = [asyncio.create_task(endpoint(socket())) for _ in range(2)]
        assert await asyncio.to_thread(started.wait, 1)
        gate.set()
        await asyncio.gather(*tasks)
    asyncio.run(check())
