"""No hardware or live credentials. Exercise the native HTTP worker and real local stores."""

from contextlib import closing

import pytest
from fakes.fake_mfg_backend import fake_mfg_backend, run_fake
from fastapi import Request, Response
from test_motion_sync import SN, begin, capture

from rp1_monitor import ledger_download as dl
from rp1_monitor import ledger_evidence as e
from rp1_monitor import ledger_progress as prog
from rp1_monitor import ledger_sync as sync
from rp1_monitor.factory_store import FactoryStore
from rp1_monitor.motion_sync import MotionSync
from rp1_monitor.platform_client import NativePlatformError, PlatformSessionClient

pytest_plugins = ["test_motion_sync"]


def test_cached_chart_restart_corruption_and_metadata(system, tmp_path, monkeypatch):
    robot, client, store = system
    store.set_model_dof(SN, 24)
    cid = SN + "#1"
    uid = begin(client)["segment_id"]
    capture(robot, 0, 5)
    MotionSync(store).finish(client, client.seal(uid))
    sync.ensure(store)
    real = e.motion_report
    calls = []

    def counted(*args):
        calls.append(1)
        return real(*args)

    monkeypatch.setattr(e, "motion_report", counted)

    def prepare(s):
        manifest, _ = e.prepare(s, SN, cid, tmp_path)
        assert not manifest["missing"]
        return e.digest(e.encode(manifest))

    original = prepare(store)
    with closing(FactoryStore(store.directory)) as reopened:
        assert prepare(reopened) == original
    assert len(calls) == 1
    cache = next((store.directory / "ledger-chart-cache").glob("*.chart"))
    cache.write_bytes(b"corrupt")
    assert prepare(store) == original and len(calls) == 2
    assert prepare(store) == original and len(calls) == 2
    monkeypatch.setenv("RP1_LEDGER_DISABLE_CHART_CACHE", "1")
    assert prepare(store) == original and len(calls) == 3
    monkeypatch.delenv("RP1_LEDGER_DISABLE_CHART_CACHE")
    path = store.packages / uid / "segment.sqlite"
    data = path.read_bytes()
    path.chmod(0o600)
    path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
    manifest, _ = e.prepare(store, SN, cid, tmp_path)
    assert manifest["missing"] and not any(f["kind"] == "chart" for f in manifest["files"])


def test_inventory_changes_are_never_cached_as_decisions():
    class Api:
        generation = 1
        rows = [{"event_id": "first"}]

        def call(self, method, path):
            key = e.digest(e.encode(self.rows))
            hit = path.endswith("inventory_digest=" + key)
            return {
                "inventory_digest": key,
                "identity": self.generation,
                **({"inventory_unchanged": True} if hit else {"events": self.rows}),
            }

    api = Api()
    first = sync.read_inventory(api, SN)
    first["events"][0]["event_id"] = "mutated"
    api.rows = [{"event_id": "first"}]
    second = sync.read_inventory(api, SN)
    assert second["inventory_unchanged"] and second["events"] == api.rows
    api.generation += 1
    assert not sync.read_inventory(api, SN).get("inventory_unchanged")
    api.rows.append({"event_id": "new"})
    assert sync.read_inventory(api, SN)["events"] == api.rows
    assert not sync.read_inventory(api, "other").get("inventory_unchanged")
    api.rows = []
    assert not sync.read_inventory(api, SN)["events"]


def test_incremental_coverage_never_masks_deleted_original_or_changed_source():
    first = {
        "segments": [{"sha256": "a"}],
        "report_edits": [dict(row_key="SYS-003", source_token="s", fields="old")],
    }
    saved = e._coverage(["x"], first)
    first["report_edits"][0]["fields"] = "new"
    first["report_edit_history"] = [{"id": 2}]
    assert e._covered(saved, e._coverage(["x"], first))
    assert not e._covered(saved, e._coverage(["x", "remote"], first))
    first["report_edits"][0]["source_token"] = "another"
    assert not e._covered(saved, e._coverage(["x"], first))
    first["report_edits"][0]["source_token"] = "s"
    first["segments"] = []
    assert not e._covered(saved, e._coverage(["x"], first))


def test_batch_http_reuse_guard_and_resume(tmp_path):
    app = fake_mfg_backend()
    calls = []
    files = []
    parts = {}
    for i in range(11):
        data = bytes([i]) * 111
        sha = e.digest(data)
        files.append(dict(sha256=sha, size=len(data), parts=[sha]))
        parts[sha + ":0"] = data
    route = "/api/v1/factory/robot-ledgers/test/cycles/1/backup"

    @app.get(route + "/batch")
    def batch(request: Request):
        assert request.headers["X-RP1-System"] == "MFG"
        ids = request.query_params.getlist("part")
        calls.append((request.client.port, ids))
        data = b"".join(parts[key] for key in ids)
        if len(calls) == 2:
            data = data[:-1] + b"x"
        return Response(data, media_type="application/octet-stream")

    with run_fake(app) as url:
        client = PlatformSessionClient(url, allow_http=True, system="MFG")
        client.login(**app.state.account)
        with pytest.raises(ValueError, match="分块校验失败"):
            dl.prefetch(client, route, files, tmp_path)
        assert [len(ids) for _, ids in calls] == [8, 3] and calls[0][0] == calls[1][0]
        assert not list(tmp_path.glob("*.chart"))
        events = []
        with prog.track(lambda text, _: events.append(text), lambda: False):
            dl.prefetch(client, route, files, tmp_path)
        assert len(calls) == 3 and len(calls[-1][1]) == 1
        for f in files:
            assert (
                e.fetch(client, route, f, tmp_path, batched=True).read_bytes()
                == parts[f["sha256"] + ":0"]
            )
        assert events and client._deadline is None
        app.state.failures[route + "/batch"] = (403, "forbidden")
        with pytest.raises(NativePlatformError) as exc, client.backup_reader(route) as reader:
            list(reader.read([(files[0]["sha256"], 0, files[0]["sha256"], 111)]))
        assert exc.value.status == 403 and reader.conn is None
        assert len([c for c in app.state.calls if c[1] == route + "/batch"]) == 4


def test_batch_backoff_and_cancellation(monkeypatch):
    client = PlatformSessionClient("http://127.0.0.1", allow_http=True, system="MFG")
    sizes = []
    data = b"abc"
    key = e.digest(data)

    def fail(path, _size):
        count = path.count("part=")
        sizes.append(count)
        if count > 2:
            raise TimeoutError()
        return data * count

    with client.backup_reader("/unused") as reader:
        monkeypatch.setattr(reader, "_request", fail)
        assert len(list(reader.read([(key, i, key, 3) for i in range(8)]))) == 8
        assert sizes == [8, 4, 2, 2, 2, 2]
    with (
        pytest.raises(NativePlatformError, match="cancelled"),
        prog.track(lambda *_: None, lambda: True),
    ):
        prog.stage("download", "下载中")
    assert prog._active.get() is None


def test_prefix_hash_and_session_scope():
    first, second = {"event_id": "one"}, {"event_id": "two"}

    def key(rows):
        return e.digest(e.encode(rows))

    class Api:
        responses = [
            {"events": [first], "inventory_digest": key([first])},
            {"events": [second], "inventory_prefix": 1, "inventory_digest": key([first, second])},
            {"events": [first], "inventory_prefix": 2, "inventory_digest": key([first])},
        ]

        def call(self, method, path):
            if len(self.responses) == 2:
                assert "inventory_count=1" in path
            return self.responses.pop(0)

    client = Api()
    assert sync.read_inventory(client, SN)["events"] == [first]
    assert sync.read_inventory(client, SN)["events"] == [first, second]
    with pytest.raises(sync.LedgerSyncError):
        sync.read_inventory(client, SN)


def test_late_progress_cannot_update_a_different_sample_or_session():
    from types import SimpleNamespace as Stub

    from rp1_monitor.desktop_platform import PlatformMonitorWindow

    messages = []
    panel = Stub(
        sn=SN,
        revision=5,
        pending_count=lambda sn: 0,
        show_sync_progress=lambda message, preview: messages.append(message),
    )
    ticket = (1, 2, "FACTORY", 7)
    win = Stub(
        _platform_closing=False,
        _cancel_requested=False,
        _current_ticket=ticket,
        _identity_epoch=1,
        _source_epoch=2,
        domain="FACTORY",
        _ticket_serial=7,
        _request_action="ledger_sync",
        session={"can_submit_factory": True, "generation": 3},
        _sync_generation=3,
        _syncing_sn=SN,
        _ledger_summary=panel,
        _sync_revision=5,
        platform_notice=Stub(setText=lambda text: None),
    )

    def show():
        PlatformMonitorWindow._sync_progress(win, (ticket, SN, "phase", {}))

    show()
    panel.sn = "OTHER"
    show()
    panel.sn = SN
    panel.revision += 1
    show()
    panel.revision = 5
    win.session["generation"] = 4
    show()
    win.session["generation"] = 3
    win._cancel_requested = True
    show()
    win._cancel_requested = False
    win._current_ticket = None
    show()
    assert messages == ["phase"]
