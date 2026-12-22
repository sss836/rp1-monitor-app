"""Robot-side schema 2 test archive: survives collector removal, compare-and-set, no hardware."""

import shutil

import pytest

from rp1_monitor import collector_runtime as remote
from rp1_monitor import factory_ledger as core

SN = "RP1-0001"


def install(home, sn=SN):
    root = home / remote.MANAGED
    name = "f" * 32
    (root / "releases" / name).mkdir(parents=True)
    remote._write(root / remote.MARKER, {"product": remote.PRODUCT, "schema": 1, "robot_id": "RP-1"})
    remote._write(root / "installation.json", {"release": name, "version": "1", "robot_id": "RP-1",
                                               "sample_sn": sn})
    return root


@pytest.fixture
def machine(monkeypatch):
    state = {"os": "os-a", "hw": "hw-1"}
    monkeypatch.setattr(remote, "_fingerprints", lambda: (state["os"], state["hw"]))
    return state


def ledger(home, **request):
    return remote.main(dict({"action": "factory-ledger", "robot_id": "RP-1"}, **request), _home=home)


def event(row, verdict, at, *, cycle=1, summary=None, parents=()):
    entry = None
    if summary == "entry":
        entry = {"row_key": row, "record_id": f"rec-{row}-{at}", "observed_at": "2026-12-10T08:00:00+08:00",
                 "row": {"row_key": row, "sample_id": SN, "robot_id": "RP-1", "source_kind": "human",
                         "verdict": verdict, "actual_result": "记录"}}
        summary = {"entry": entry}
    return core.make_event(sn=SN, cycle_id=core.cycle_id_for(SN, cycle), row_key=row, kind="measurement",
                           verdict=verdict, hlc=[at, 0, "PC-01"], origin="PC-01", parents=list(parents),
                           summary=summary)


def test_bind_append_compare_and_set_and_survive_collector_removal(tmp_path, machine):
    root = install(tmp_path)
    first = ledger(tmp_path, op="read")
    assert first["header"] is None and first["installed_sn"] == SN and first["events"] == []
    with pytest.raises(ValueError, match="尚未建立"):
        ledger(tmp_path, op="append", sn=SN, expected_archive_id=None, events=[event("SYS-001", "通过", 1)])
    bound = ledger(tmp_path, op="bind", sn=SN, expected_archive_id=None, bound_by="PC-01")["header"]
    assert bound["hw_fingerprint"] == "hw-1" and bound["os_instance_id"] == "os-a"
    with pytest.raises(ValueError, match="其他上位机"):
        ledger(tmp_path, op="append", sn=SN, expected_archive_id="stale", events=[event("SYS-001", "通过", 1)])

    one, two = event("SYS-001", "通过", 1, summary="entry"), event("SYS-002", "不通过", 2)
    saved = ledger(tmp_path, op="append", sn=SN, expected_archive_id=bound["archive_id"], events=[one, two],
                   cycle_id=f"{SN}#1")
    assert saved["event_ids"] == sorted([one["event_id"], two["event_id"]])
    # Old desktops still read the schema 1 view written from the event summary.
    assert [e["record_id"] for e in saved["legacy_entries"]] == [one["summary"]["entry"]["record_id"]]
    tampered = dict(two, verdict="通过")
    with pytest.raises(ValueError):
        ledger(tmp_path, op="append", sn=SN, expected_archive_id=bound["archive_id"], events=[tampered])

    shutil.rmtree(root)  # collector uninstalled or replaced by an update
    after = ledger(tmp_path, op="read")
    assert after["installed_sn"] is None and after["header"]["archive_id"] == bound["archive_id"]
    assert after["event_ids"] == saved["event_ids"] and after["sn"] == SN

    machine["os"] = "os-b"  # reimaged, data partition kept
    changed = ledger(tmp_path, op="read")
    assert changed["os_changed"] is True
    rebound = ledger(tmp_path, op="bind", sn=SN, expected_archive_id=bound["archive_id"], bound_by="PC-02")
    assert rebound["header"]["archive_id"] == bound["archive_id"] and rebound["os_changed"] is False

    note = ledger(tmp_path, op="note_submission", expected_archive_id=bound["archive_id"], submission={
        "cycle_id": f"{SN}#1", "revision": 1, "overall": "部分功能待测试", "report_id": "r", "submitted_at": "t",
        "station_id": "PC-02"})
    assert note["header"]["last_submission"]["overall"] == "部分功能待测试"
    reset = ledger(tmp_path, op="bind", sn="RP1-0002", reset=True, expected_archive_id=bound["archive_id"])
    assert reset["header"]["archive_id"] != bound["archive_id"] and reset["header"]["last_submission"] is None
    assert reset["event_ids"] == []


def test_registration_changed_between_read_and_write_blocks_both_formats(tmp_path, machine):
    install(tmp_path)
    old = event("SYS-002", "通过", 1, summary="entry")
    header = ledger(tmp_path, op="bind", sn=SN, expected_archive_id=None)["header"]
    archive = header["archive_id"]
    ledger(tmp_path, op="append", sn=SN, expected_archive_id=archive, events=[old])
    new_sn = "RP1-0002"
    remote.main(dict(action="set_sample_sn", robot_id="RP-1", expected_sample_sn=SN, sample_sn=new_sn),
                _home=tmp_path)
    with pytest.raises(ValueError, match="采集端登记"):
        ledger(tmp_path, op="append", sn=SN, expected_archive_id=archive, events=[event("SYS-003", "通过", 2)])
    with pytest.raises(ValueError, match="采集端登记"):
        ledger(tmp_path, op="bind", sn=SN, expected_archive_id=archive)
    latest = dict(action="factory-latest", robot_id="RP-1", sn=new_sn)
    entry = old["summary"]["entry"]
    changed = dict(entry, row=dict(entry["row"], sample_id=new_sn))
    with pytest.raises(ValueError, match="机器人档案"):
        remote.main(dict(latest, entries=[changed]), _home=tmp_path)
    assert remote.main(latest, _home=tmp_path)["entries"] == []
    after = ledger(tmp_path, op="read")
    assert after["installed_sn"] == new_sn and after["header"] == header
    assert after["event_ids"] == [old["event_id"]]
    assert after["legacy_entries"] == [entry]


def test_capacity_drops_other_cycle_summaries_before_refusing(tmp_path, machine, monkeypatch):
    install(tmp_path)
    header = ledger(tmp_path, op="bind", sn=SN, expected_archive_id=None)["header"]
    big = event("SYS-001", "通过", 1, summary={"text": "x" * 3000})
    ledger(tmp_path, op="append", sn=SN, expected_archive_id=header["archive_id"], events=[big], cycle_id=f"{SN}#1")
    monkeypatch.setattr(remote, "_LEDGER_BYTES", 2500)
    newer = event("SYS-001", "通过", 2, cycle=2)
    saved = ledger(tmp_path, op="append", sn=SN, expected_archive_id=header["archive_id"], events=[newer],
                   cycle_id=f"{SN}#2")
    kept = ledger(tmp_path, op="read", cycle_id=f"{SN}#1")["events"]
    assert big["event_id"] in saved["event_ids"] and kept[0]["summary"] is None
    monkeypatch.setattr(remote, "_LEDGER_BYTES", 600)
    with pytest.raises(ValueError, match="保存上限"):
        ledger(tmp_path, op="append", sn=SN, expected_archive_id=header["archive_id"],
               events=[event("SYS-002", "通过", 3, cycle=2)], cycle_id=f"{SN}#2")
