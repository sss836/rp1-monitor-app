import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from rp1_monitor.update_commands import install_command


def test_command_argument_integrity(tmp_path):
    root = tmp_path / "cache' $(touch BAD)"
    file = root / "releases" / "candidate 1.deb"
    file.parent.mkdir(parents=True)
    file.touch()
    sudo = tmp_path / "sudo"
    sudo.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\n')
    sudo.chmod(0o700)
    command = install_command(SimpleNamespace(path=file, cache_root=root))
    output = subprocess.run(["/bin/sh", "-c", command], cwd=tmp_path, check=True, env={**os.environ, "PATH": str(tmp_path)},
                            capture_output=True, text=True)
    assert output.stdout.splitlines() == ["apt", "install", str(file)]
    assert not (tmp_path / "BAD").exists()
    for bad in (Path("rel.deb"), tmp_path / "outside.deb", root / "releases/old.txt", root / "releases/x\n.deb"):
        with pytest.raises(ValueError):
            install_command(SimpleNamespace(path=bad, cache_root=root))
