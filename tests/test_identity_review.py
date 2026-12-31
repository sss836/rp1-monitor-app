"""Disconnected identity repair, using a simulated SSH peer and isolated real archive files."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fakes.fake_ledger import LedgerPlatform
from pydantic import SecretStr
from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication
from test_collector_maintenance import running
from test_ledger_sync import CONTEXT, SN, Robot, entry
from test_ssh_reimage import ROBOT, site  # noqa: F401

from rp1_monitor import collector_runtime as rt
from rp1_monitor import identity_review as review
from rp1_monitor import ledger_evidence, ledger_sync, observer_update
from rp1_monitor.desktop_identity import IdentityDialog
from rp1_monitor.desktop_ledger import SerialReviewDialog
from rp1_monitor.platform_client import NativePlatformError
from rp1_monitor.platform_workspace import NativePlatformService
from rp1_monitor.ssh_transport import fingerprint

LONG = SN + "-test-21"
ACTION = "ledger_identity_review"


def test_station_closes_without_trust_or_receiver(site, monkeypatch):  # noqa: F811
    before = [p.read_bytes() for p in (site.shared, site.scoped)]
    conflict = dict(plan="identity_conflict", robot_id=ROBOT, archive_robot_id=ROBOT, sn=LONG,
                    archive_sn=SN, proof="abc", machine="m", healthy=False)
    monkeypatch.setattr(review.CollectorManager, "request_over_ssh", Mock(return_value=conflict))
    monkeypatch.setattr(site.manager.store.engine.dialect, "name", "postgresql")
    result = site.connect(auto_reconnect=True, **site.approval).json()
    assert result["status"] == "identity_conflict" and result["conflict"] == conflict
    assert result["host_pin"] == fingerprint(site.new) and not result["blocked"]
    assert "sim-only" not in str(result)
    assert not site.manager.connections and not site.manager._start_relay.called
    assert before == [p.read_bytes() for p in (site.shared, site.scoped)]
    with pytest.raises(ValueError, match="冲突"):
        observer_update.probe(Mock(), robot=ROBOT)


@pytest.fixture
def case(tmp_path, monkeypatch):
    peer = Robot(tmp_path / "robot", monkeypatch)
    header = peer.exchange(CONTEXT, dict(op="bind", sn=SN, expected_archive_id=None))["header"]
    event = ledger_sync.from_v1(entry("SYS-002", "measured", "通过"), SN + "#1")
    peer.exchange(CONTEXT, dict(op="append", sn=SN, expected_archive_id=header["archive_id"], events=[event]))
    root = peer.home / rt.MANAGED
    archive = peer.home / rt._LATEST_DIRECTORY
    rt.main(dict(action="set_sample_sn", **CONTEXT, expected_sample_sn=SN, sample_sn=LONG), _home=peer.home)
    api = running(monkeypatch)
    monkeypatch.setattr(rt, "_owns_listener", lambda _: True)
    calls, tunnels = [], []

    def send(transport, body):
        calls.append(body)
        return rt.main(body, _home=peer.home)

    def connect(address, secret, path, **kwargs):
        assert kwargs["required_key"] == kwargs["confirmed_fingerprint"] == "pinned"
        assert address == "user@mock" and secret == "test-only"
        tunnel = SimpleNamespace(transport=Mock(), url="http://127.0.0.1:" + str(12000 + len(tunnels)), close=Mock())
        tunnels.append(tunnel)
        return tunnel

    monkeypatch.setattr(review.CollectorManager, "request_over_ssh", send)
    monkeypatch.setattr(review.SshTunnel, "connect", connect)
    monkeypatch.setattr(ledger_evidence, "collect_robot", Mock(return_value=[]))
    report = review.probe(Mock())
    assert report["plan"] == "identity_conflict"
    assert report["archive_sn"] == SN and report["sn"] == LONG
    old = LedgerPlatform()
    platform = LedgerPlatform()
    platform.base_url = "https://mfg.invalid"
    platform.identity = {k: header[k] for k in ("robot_id", "archive_id", "hw_fingerprint", "os_instance_id")}
    platform.cycle["state"] = "OPEN"
    original = platform.call
    posts = []

    def call(method, path, **kw):
        if method == "POST":
            posts.append(path)
        if path.endswith("/sn-correction"):
            assert kw["payload"]["source_sn"] == SN and kw["payload"]["nameplate"] == LONG
            return dict(kw["payload"], sn=LONG)
        getter = old.call if path.startswith(ledger_sync.BASE + SN + "?") else original
        result = getter(method, path, **kw)
        if "cycle" in result:
            result.update(correction_contract=1, model="28轴")
        return result

    platform.call = call
    svc = NativePlatformService(tmp_path / "pc")
    auth = dict(authenticated=True, generation=2, system="MFG", user={"id": "operator"}, can_submit_factory=True)
    platform.session = lambda: auth
    svc.client = platform
    payload = dict(sn=LONG, conflict=report, target="user@mock", host_pin="pinned",
                   password=SecretStr("test-only"), session_generation=2)
    try:
        yield SimpleNamespace(**locals())
    finally:
        svc.client = None
        svc.close()
        assert all(t.close.called for t in tunnels)


def approve(case):
    check = case.svc.operation(ACTION, case.payload)["identity_check"]
    assert (check["primary"], check["source"], check["device"]) == (LONG, SN, 1)
    assert not case.posts and not list(case.archive.glob("identity-before-*"))
    assert {x.get("op") for x in case.calls} == {None, "read", "review_sn"}
    return dict(case.payload, controller_confirmation=dict(
        token=check["token"], mode="sn_correction", nameplate=LONG, reason="同机铭牌复核"))


def test_round_trip_across_ephemeral_ports_preserves_originals(case):
    original = rt._ledger_path(case.archive, CONTEXT["robot_id"], SN)
    installation = case.root / "installation.json"
    before = original.read_bytes(), installation.read_bytes()
    request = approve(case)
    assert case.svc.operation(ACTION, request)["corrected_sn"] == LONG
    assert len(case.tunnels) == 2 and case.tunnels[0].url != case.tunnels[1].url
    assert before == (original.read_bytes(), installation.read_bytes())
    backup, = case.archive.glob("identity-before-*")
    assert rt._json(backup)["header"] == case.header
    assert not backup.stat().st_mode & 0o077
    new = rt._json(case.archive / "identity.json")
    assert new["sn"] == LONG and new["archive_id"] == case.header["archive_id"]
    assert new["corrected_from"] == SN and case.posts[0].endswith("/sn-correction")
    assert not case.platform.submissions
    assert any(x["summary"]["sn_source"]["event_id"] == case.event["event_id"]
               for x in case.platform.events.values())
    with pytest.raises(NativePlatformError):
        case.svc.operation(ACTION, request)
    assert len([x for x in case.posts if x.endswith("/sn-correction")]) == 1


@pytest.mark.parametrize("change", ["active", "hw", "metadata", "permission", "typed", "record", "mtbf",
                                    "source_ledger", "closed", "wrong_target", "robot_id", "generation"])
def test_conflict_fails_closed(case, change):
    payload = approve(case)
    if change == "active":
        case.api["/api/v1/factory/segments"]["active_segment_id"] = "running"
    elif change == "hw":
        case.peer.machine["hw"] = "changed"
    elif change == "metadata":
        rt._write(case.archive / "identity.json", dict(case.header, sn_bound_by="other"))
    elif change == "permission":
        case.auth["can_submit_factory"] = False
    elif change == "typed":
        payload["controller_confirmation"]["nameplate"] = SN
    elif change == "record":
        rt._ledger_path(case.archive, CONTEXT["robot_id"], SN).unlink()
    elif change == "mtbf":
        case.api["/api/v1/mtbf/runs"]["offline_task"] = True
    elif change == "source_ledger":
        case.old.identity = case.platform.identity
    elif change == "closed":
        case.platform.cycle["state"] = "CLOSED"
    elif change == "wrong_target":
        payload["sn"] = SN
    elif change == "robot_id":
        payload["conflict"]["archive_robot_id"] = "another"
    else:
        case.auth["generation"] += 1
    with pytest.raises(NativePlatformError):
        case.svc.operation(ACTION, payload)
    assert not case.posts
    assert rt._json(case.archive / "identity.json")["sn"] == SN
    assert not any(x.get("op") == "correct_sn" for x in case.calls)


def test_conflict_dialog(case):
    app = QApplication.instance() or QApplication([])
    dialog = IdentityDialog(case.report)
    assert not dialog.proceed.isEnabled()
    for key, cell in dialog.cells.items():
        assert cell.textFormat() == Qt.TextFormat.PlainText
        assert ("#b42318" in cell.styleSheet()) == key.endswith("sn")
    dialog.choice.setCurrentIndex(2)
    assert dialog.proceed.isEnabled() and dialog.choice.currentData() == LONG
    other = IdentityDialog(dict(case.report, archive_robot_id="another"))
    assert other.proceed.isHidden() and "#b42318" in other.cells["robot_id"].styleSheet()
    review_dialog = SerialReviewDialog(case.svc.operation(ACTION, case.payload)["identity_check"])
    review_dialog.confirm.setChecked(True)
    review_dialog.reason.setText("核对铭牌")
    review_dialog.nameplate.setText(SN)
    assert not review_dialog.proceed.isEnabled()
    review_dialog.nameplate.setText(LONG)
    assert review_dialog.proceed.isEnabled()
    for widget in (dialog, other, review_dialog):
        widget.deleteLater()
    app.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def test_archive_correct_changes_only_wrong_registration(case):
    archive = case.archive / "identity.json"
    rt._write(archive, dict(case.header, sn=LONG))
    path = case.root / "installation.json"
    rt._write(path, dict(rt._json(path), sample_sn=SN))
    before = archive.read_bytes()
    case.payload["conflict"] = review.probe(Mock())
    result = case.svc.operation(ACTION, approve(case))
    assert result["corrected_sn"] == LONG
    assert archive.read_bytes() == before
    assert rt._json(path)["sample_sn"] == LONG


def test_platform_history_and_failed_ack(case, monkeypatch):
    sample = entry("SYS-003", "previous", "通过")
    sample["row"]["sample_id"] = LONG
    event = ledger_sync.from_v1(sample, LONG + "#1")
    case.platform.events[event["event_id"]] = event
    payload = approve(case)
    before = (case.archive / "identity.json").read_bytes()
    send = review.CollectorManager.request_over_ssh

    def interrupted(transport, body):
        if body.get("op") == "correct_sn":
            raise OSError("simulated disconnect")
        return send(transport, body)

    monkeypatch.setattr(review.CollectorManager, "request_over_ssh", interrupted)
    with pytest.raises(NativePlatformError):
        case.svc.operation(ACTION, payload)
    assert case.posts[0].endswith("/sn-correction")
    assert before == (case.archive / "identity.json").read_bytes()
    assert case.platform.events == {event["event_id"]: event}
    assert len(case.posts) == 1


def test_ssh_context_standalone(tmp_path):
    import json
    import shlex
    import subprocess

    from rp1_monitor.collector_manager import _runtime_command

    command = _runtime_command(helpers=("wifi_archive", "collector_maintenance"))
    assert len(command) < 100000
    result = subprocess.run(shlex.split(command), cwd=tmp_path, text=True, check=True, timeout=10,
                            env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}, capture_output=True,
                            input=json.dumps(dict(action="factory-ledger", op="read", **CONTEXT)))
    assert json.loads(result.stdout)["header"] is None


@pytest.mark.parametrize("choice", ["approve", "cancel", "changed", "peer"])
def test_window_review_worker_lifecycle(case, tmp_path, monkeypatch, choice):
    from test_desktop_platform import MockPlatform, session, wait_for

    from rp1_monitor.desktop_identity import show_conflict
    from rp1_monitor.desktop_platform import PlatformMonitorWindow

    # Simulate both a single station and a second desktop without depending on
    # any real workbench running on the computer executing this test.
    proc = tmp_path / "proc"
    proc.mkdir()
    monkeypatch.setattr("rp1_monitor.workbench_activity.PROCFS", proc)
    if choice == "peer":
        peer = proc / "1999999999"
        peer.mkdir()
        (peer / "cmdline").write_bytes(b"python3\0-m\0rp1_monitor.pc_cli\0desktop\0")
    app = QApplication.instance() or QApplication([])
    service = MockPlatform()
    service.current_session = dict(session(), system="MFG", generation=2)
    service.replies[ACTION] = {"identity_check": case.svc.operation(ACTION, case.payload)["identity_check"]}
    w = PlatformMonitorWindow("http://127.0.0.1:1", platform_service=service,
                              platform_state_directory=tmp_path / "station-platform",
                              factory_directory=tmp_path / "factory")
    w._set_session(service.current_session)
    w.ssh_target.setText(case.payload["target"])
    w.ssh_password.setText("test-only")
    confirmed = []

    def choose(dialog):
        dialog.choice.setCurrentIndex(2)
        return dialog.DialogCode.Accepted

    def confirm(dialog):
        assert w.platform_worker is None
        confirmed.append(True)
        if choice == "cancel":
            return dialog.DialogCode.Rejected
        if choice == "changed":
            w.ssh_password.setText("changed")
        dialog.nameplate.setText(LONG)
        dialog.confirm.setChecked(True)
        dialog.reason.setText("实机核对")
        service.replies[ACTION] = {"corrected_sn": LONG}
        return dialog.DialogCode.Accepted

    monkeypatch.setattr(IdentityDialog, "exec", choose)
    monkeypatch.setattr(SerialReviewDialog, "exec", confirm)
    try:
        show_conflict(w, dict(conflict=case.report, host_pin="pinned"), lambda: True)
        if choice == "peer":
            assert "其他整机工作台" in w.connection_label.text()
            assert not confirmed and not any(action == ACTION for action, _ in service.calls)
            return
        wait_for(app, lambda: confirmed and w.platform_worker is None and
                 ("已更正为" in w.connection_label.text() if choice == "approve" else True))
        calls = [p for action, p in service.calls if action == ACTION]
        assert len(calls) == (2 if choice == "approve" else 1)
        assert "controller_confirmation" not in calls[0] and "test-only" not in str(calls)
        if choice == "approve":
            assert calls[1]["controller_confirmation"]["nameplate"] == LONG
            assert not w.ssh_password.text()
    finally:
        w.close()
        w.deleteLater()
        app.processEvents()


def test_preserve_existing_formal_facts(case):
    sample = entry("SYS-003", "previous", "通过")
    sample["row"]["sample_id"] = LONG
    event = ledger_sync.from_v1(sample, LONG + "#1")
    case.platform.events[event["event_id"]] = event
    assert case.svc.operation(ACTION, approve(case))["corrected_sn"] == LONG
    assert case.platform.events[event["event_id"]] == event
    assert len(case.platform.events) == 2


def test_existing_correction_contradicts_selection(case):
    from contextlib import closing

    with closing(case.svc._records_store()) as store, store.db:
        store.db.execute("INSERT INTO sn_corrections VALUES(?,?,?,?)", (SN, "OTHER", CONTEXT["robot_id"], "past"))
    with pytest.raises(NativePlatformError):
        case.svc.operation(ACTION, case.payload)
    assert not case.posts and not case.tunnels
