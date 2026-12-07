"""Parsing rules for /etc/rp1-monitor/station.toml, using temporary files only."""

import os
from pathlib import Path

import pytest

from rp1_monitor import station_config
from rp1_monitor.station_config import StationConfig, load_station_config, parse_station_config

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def owned(monkeypatch):
    # Temporary files belong to the test user; production requires uid 0.
    monkeypatch.setattr(station_config, "TRUSTED_OWNER_UID", os.getuid())


def write(path, content, mode=0o644):
    path.write_bytes(content.encode() if isinstance(content, str) else content)
    path.chmod(mode)
    return path


def test_default_path_is_isolated_and_missing_file_is_manufacturing():
    assert station_config.STATION_CONFIG_PATH != Path("/etc/rp1-monitor/station.toml")
    config = load_station_config()
    assert config == StationConfig(path=str(station_config.STATION_CONFIG_PATH), status="missing")
    assert config.workstation_type == "MFG" and config.valid
    assert "未找到" in config.describe() and "量产工位（MFG）" in config.describe()


@pytest.mark.parametrize("system", ["MFG", "RD"])
def test_valid_types_and_optional_connection(owned, tmp_path, system):
    ca = write(tmp_path / "ca.crt", "fixture")
    path = write(tmp_path / "station.toml", f'workstation_type = "{system}"\n'
                 f'platform_url = "https://platform.example:8443/"\nca_file = "{ca}"\n')
    config = load_station_config(path)
    assert config.status == "file" and config.valid
    assert (config.workstation_type, config.platform_url, config.ca_file) == (system, "https://platform.example:8443", str(ca))
    assert str(path) in config.describe()
    minimal = load_station_config(write(tmp_path / "minimal.toml", f'workstation_type = "{system}"\n'))
    assert (minimal.workstation_type, minimal.platform_url, minimal.ca_file) == (system, None, None)


@pytest.mark.parametrize("content, reason", [
    ('workstation_type = "rd"\n', "只能是"),
    ('workstation_type = "QA"\n', "只能是"),
    ('workstation_type = 1\n', "只能是"),
    ('workstation_type = ""\n', "只能是"),
    ('platform_url = "https://platform.example"\n', "缺少 workstation_type"),
    ("", "缺少 workstation_type"),
    ('workstation_type = "RD"\nworkstation_typo = "MFG"\n', "未知字段"),
    ('[station]\nworkstation_type = "RD"\n', "未知字段"),
    ('workstation_type = "RD\n', "TOML"),
    ('workstation_type = "RD"\nworkstation_type = "MFG"\n', "TOML"),
    ('workstation_type = "RD"\nplatform_url = "http://platform.example"\n', "https"),
    ('workstation_type = "RD"\nplatform_url = "https://platform.example/path"\n', "主机和可选端口"),
    ('workstation_type = "RD"\nplatform_url = "https://user:pw@platform.example"\n', "主机和可选端口"),
    ('workstation_type = "RD"\nplatform_url = "https://platform.example:99999"\n', "主机和可选端口"),
    ('workstation_type = "RD"\nplatform_url = 8443\n', "platform_url"),
    ('workstation_type = "RD"\nca_file = "relative/ca.crt"\n', "绝对路径"),
    ('workstation_type = "RD"\nca_file = "/nonexistent/rp1/ca.crt"\n', "不存在"),
])
def test_invalid_content_never_selects_research(content, reason):
    config = parse_station_config(content.encode(), "/fixture/station.toml")
    assert not config.valid and config.status == "invalid"
    assert reason in config.error
    # Invalid files keep the restricted local default and are refused at login.
    assert config.workstation_type == "MFG" and config.platform_url is None and config.ca_file is None
    assert "平台登录已停用" in config.describe() and "/fixture/station.toml" in config.describe()


def test_non_utf8_oversized_and_file_shape_are_invalid(owned, tmp_path):
    assert "UTF-8" in load_station_config(write(tmp_path / "latin.toml", b'workstation_type = "\xff"\n')).error
    big = write(tmp_path / "big.toml", 'workstation_type = "RD"\n' + "#" * station_config.MAX_BYTES)
    assert "超过" in load_station_config(big).error
    target = write(tmp_path / "target.toml", 'workstation_type = "RD"\n')
    (tmp_path / "link.toml").symlink_to(target)
    assert "符号链接" in load_station_config(tmp_path / "link.toml").error
    (tmp_path / "dir.toml").mkdir()
    assert "普通文件" in load_station_config(tmp_path / "dir.toml").error
    blocked = tmp_path / "file-as-directory"
    write(blocked, "x")
    assert not load_station_config(blocked / "station.toml").valid


@pytest.mark.parametrize("mode", [0o664, 0o646, 0o666])
def test_group_or_world_writable_file_is_invalid(owned, tmp_path, mode):
    config = load_station_config(write(tmp_path / "station.toml", 'workstation_type = "RD"\n', mode))
    assert not config.valid and config.workstation_type == "MFG" and f"{mode:04o}" in config.error


def test_file_not_owned_by_root_is_invalid(tmp_path):
    # TRUSTED_OWNER_UID stays 0 here, so a user-owned RD file is refused.
    config = load_station_config(write(tmp_path / "station.toml", 'workstation_type = "RD"\n'))
    assert os.getuid() == 0 or (not config.valid and "root" in config.error and config.workstation_type == "MFG")


def test_packaged_example_is_a_valid_manufacturing_file():
    data = (ROOT / "deploy/station.toml.example").read_bytes()
    config = parse_station_config(data)
    assert config.valid and config.workstation_type == "MFG" and config.platform_url is None and config.ca_file is None
    research = parse_station_config(data.replace(b'workstation_type = "MFG"', b'workstation_type = "RD"'))
    assert research.valid and research.workstation_type == "RD"
    uncommented = data.replace(b"# platform_url", b"platform_url")
    assert parse_station_config(uncommented).platform_url == "https://10.43.17.214:8443"
