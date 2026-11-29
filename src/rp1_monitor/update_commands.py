"""Render the local, manually executed installation command."""

import shlex

from .software_update import ordinary_path


def install_command(staged):
    path = ordinary_path(staged.path)
    root = ordinary_path(staged.cache_root)
    if (path.suffix != ".deb" or not path.is_relative_to(root / "releases") or not path.is_file()
            or any(ord(c) < 32 or ord(c) == 127 for c in str(path))):
        raise ValueError("请选择缓存目录内已校验的 DEB 安装包")
    return "sudo apt install " + shlex.quote(str(path))
