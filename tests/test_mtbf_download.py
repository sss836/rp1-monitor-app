"""In-memory HTTP mock and isolated per-test temporary files only."""
import hashlib
from uuid import uuid4

import httpx
import pytest

from rp1_monitor.mtbf_sync import RobotMtbfClient, partial_name

IDENTITY = {"robot_id": "DEMO-1", "source_kind": "ros2"}


@pytest.mark.parametrize("behavior", ["resume", "old_agent", "bad_range", "wrong_hash"])
def test_partial_is_private_identity_bound_and_never_published_early(tmp_path, behavior):
    content = b"a" * 65536 + b"b" * 32768
    digest = hashlib.sha256(content).hexdigest()
    identifier = str(uuid4())
    length = len(content)
    directory = tmp_path / "copies"
    partial = directory / partial_name("DEMO-1", identifier, "incident", digest, length)
    assert partial.name != partial_name("OTHER", identifier, "incident", digest, length)
    assert partial.name != partial_name("DEMO-1", identifier, "incident", "0"*64, length)
    seen = []

    def respond(request):
        if request.url.path == "/api/v1/state":
            return httpx.Response(200, json=IDENTITY)
        assert request.url.path.endswith(identifier+"/data")
        seen.append(request.headers.get("Range"))
        if len(seen) == 1:
            return httpx.Response(200, content=content[:65536])
        if behavior == "old_agent":
            return httpx.Response(200, content=content)
        first = 65530 if behavior == "bad_range" else 65536
        return httpx.Response(206, content=content[65536:] if behavior != "wrong_hash" else b"x"*32768,
                              headers={"Content-Range":f"bytes {first}-{length-1}/{length}"})

    client = RobotMtbfClient("http://127.0.0.1:1", transport=httpx.MockTransport(respond))
    args = ("DEMO-1", identifier, "incident", digest, length, directory)
    with pytest.raises(ValueError, match="不完整"):
        client.save_copy(*args)
    assert list(directory.iterdir()) == [partial]
    assert partial.stat().st_size == 65536 and not partial.stat().st_mode & 0o077
    if behavior in {"resume", "old_agent"}:
        result = client.save_copy(*args)
        assert result["sha256"] == digest
        assert not partial.exists()
        assert next(directory.iterdir()).read_bytes() == content
    else:
        with pytest.raises(ValueError, match="范围|SHA256"):
            client.save_copy(*args)
        assert not list(directory.glob("*.jsonl.gz"))
        assert partial.exists() == (behavior == "bad_range")
    assert seen == [None, "bytes=65536-"]


def test_directory_page_checks_identity_and_offset():
    def respond(request):
        if request.url.path == "/api/v1/state":
            return httpx.Response(200, json=IDENTITY)
        assert request.url.path == "/api/v1/mtbf/incidents"
        assert request.url.params["limit"] == "50"
        first = int(request.url.params["offset"])
        result = [{**IDENTITY, "incident_id":str(uuid4()), "bytes":42, "sha256":"a"*64}
                  for _ in range(first, min(first + 50, 53))]
        return httpx.Response(200, json={**IDENTITY, "total":53, "items":result})

    client = RobotMtbfClient("http://127.0.0.1:1", transport=httpx.MockTransport(respond))
    assert len(client.incident_page("DEMO-1", 0)["items"]) == 50
    page = client.incident_page("DEMO-1", 50)
    assert page["offset"] == 50 and page["total"] == 53 and len(page["items"]) == 3
    with pytest.raises(ValueError, match="身份"):
        client.incident_page("OTHER", 50)


@pytest.mark.parametrize("interruptions", [1, 3])
def test_network_failure_can_continue_from_flushed_bytes(tmp_path, interruptions):
    content = b"x"*65536 + b"END"
    digest = hashlib.sha256(content).hexdigest()
    identifier = str(uuid4())
    directory = tmp_path / "copies"

    class Broken(httpx.SyncByteStream):
        def __iter__(self):
            yield content[:65536]
            raise httpx.ReadTimeout("synthetic")

    ranges = []

    def respond(request):
        if request.url.path == "/api/v1/state":
            return httpx.Response(200, json=IDENTITY)
        ranges.append(request.headers.get("Range"))
        if 1 < len(ranges) <= interruptions:
            raise httpx.ReadTimeout("synthetic")
        if request.headers.get("Range") == "bytes=65536-":
            return httpx.Response(206, content=b"END", headers={"Content-Range":"bytes 65536-65538/65539"})
        return httpx.Response(200, stream=Broken())

    client = RobotMtbfClient("http://127.0.0.1:1", transport=httpx.MockTransport(respond))
    args = ("DEMO-1", identifier, "run", digest, len(content), directory)
    if interruptions == 3:
        with pytest.raises(ValueError, match="连接中断"):
            client.save_copy(*args)
        assert not list(directory.glob("*.sqlite"))
    assert client.save_copy(*args)["sha256"] == digest
    assert ranges == [None] + ["bytes=65536-"] * interruptions
    assert next(directory.iterdir()).read_bytes() == content


def test_short_run_response_resumes_only_after_fresh_identity_check(tmp_path):
    content = b"sample-1" + b"sample-2"
    probes = []
    offsets = []

    def respond(request):
        if request.url.path == "/api/v1/state":
            probes.append(True)
            return httpx.Response(200, json=IDENTITY)
        offsets.append(request.headers.get("Range"))
        assert len(probes) == len(offsets)
        if len(offsets) == 1:
            return httpx.Response(200, content=content[:8])
        return httpx.Response(206, content=content[8:], headers={"Content-Range": "bytes 8-15/16"})

    client = RobotMtbfClient("http://127.0.0.1:1", transport=httpx.MockTransport(respond))
    copy = client.save_copy("DEMO-1", str(uuid4()), "run", hashlib.sha256(content).hexdigest(), len(content),
                            tmp_path / "copies")
    assert offsets == [None, "bytes=8-"]
    assert copy["bytes"] == len(content)


def test_offscreen_evidence_pages_and_pending_size(tmp_path):
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication
    from test_mtbf_sync import CONTEXT

    from rp1_monitor.desktop_mtbf import MtbfPanel

    app = QApplication.instance() or QApplication([])
    context = {**CONTEXT, "station_token_file":str(tmp_path / "viewer-token.txt")}
    received = []

    def row():
        return {"robot_id":context["robot_id"], "incident_id":str(uuid4()),"bytes":32768,"sha256":"a"*64}

    def request(action, payload, callback):
        received.append(action)
        if action == "mtbf_history":
            assert payload["offset"] == 50
            callback({"history":{"offset":50, "total":51,"robot_id":context["robot_id"],"items":[row()]}})
        return True

    panel = MtbfPanel(request,lambda:context,lambda:False)
    panel.view = {"robot_id":context["robot_id"]}
    panel._fill_history([row() for _ in range(50)],51)
    assert panel.history_next.isEnabled() and not panel.history_prev.isEnabled()
    panel.history_next.click()
    assert panel.history.count() == 1 and panel.history_prev.isEnabled() and not panel.history_next.isEnabled()
    assert panel.save_copy(True)
    path = panel._transfer[0]
    path.parent.mkdir()
    path.write_bytes(b"x"*1024)
    panel._copy_progress()
    assert "尚未校验" in panel.receipt.text()
    assert received == ["mtbf_history","mtbf_save"]
    panel.timer.stop()
    panel.deleteLater()
    app.processEvents()
