"""Open the local test tools with their own store and no platform submission UI."""

import argparse
import sys
from pathlib import Path

from PySide6.QtCore import QProcess
from PySide6.QtWidgets import QApplication


def launch_free_window(factory_dir, dof, context, url, robot_id):
    args = ["-m", "rp1_monitor.desktop_free_test", "--factory-dir", str(factory_dir),
            "--dof", str(dof)]
    if url:
        args.extend(["--url", url])
    if robot_id:
        args.extend(["--robot", robot_id])
    if context.get("station_url") and context.get("station_token_file"):
        args.extend(["--station-url", context["station_url"],
                     "--station-token-file", str(context["station_token_file"])])
    started, _pid = QProcess.startDetached(sys.executable, args)
    return started


def main():
    from .app_shell import AppMonitorWindow
    from .desktop_theme import install_light_theme

    parser = argparse.ArgumentParser()
    parser.add_argument("--factory-dir", type=Path, required=True)
    parser.add_argument("--dof", type=int, choices=(24, 28), required=True)
    parser.add_argument("--url")
    parser.add_argument("--robot")
    parser.add_argument("--station-url")
    parser.add_argument("--station-token-file", type=Path)
    args = parser.parse_args()
    app = QApplication(sys.argv[:1])
    install_light_theme(app)
    window = AppMonitorWindow(args.url or "http://127.0.0.1:8892", factory_directory=args.factory_dir,
                              free_test=True)
    window.setWindowTitle("RP1 自由测试 · 仅保存本机临时结果")
    panel = window.factory_panel
    if hasattr(panel, "store"):
        panel.model.setCurrentIndex(panel.model.findData(args.dof))
        panel.start_free_test()
    window.navigate(9)
    window.show()
    if args.station_url and args.station_token_file:
        window.station_url = args.station_url
        window.station_token_file = args.station_token_file
        window.connection_mode.setCurrentIndex(2)
        window.restore_station_connection(attach=bool(args.robot), preferred=args.robot)
    elif args.url:
        window.begin_preview(args.url, "relay")
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
