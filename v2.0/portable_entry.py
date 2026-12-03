# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
# Modified for the AC-only V2.0 release.
"""Start the desktop or the packaged multi-car radio process."""
import sys
import traceback

from runtime_paths import app_root


def main() -> int:
    if getattr(sys, "frozen", False) and len(sys.argv) == 3 and sys.argv[1] == "--desktop-child":
        import runpy

        viewer = app_root() / "V2.0_多车独立验证" / "查看数据.py"
        sys.path.insert(0, str(viewer.parent))
        try:
            runpy.run_path(str(viewer), run_name="__main__")
        except Exception:
            traceback.print_exc()
            return 1
        return 0
    from desktop_app import main as desktop_main
    return desktop_main(sys.argv[1:])


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception:
        path = app_root() / "startup_error.txt"
        try:
            path.write_text(traceback.format_exc(), encoding="utf-8")
        except OSError:
            pass
        if "--smoke-test" in sys.argv:
            raise SystemExit(1)
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, f"程序未能启动，请查看：\n{path}", "Milyun Racing Coach", 16)
        raise SystemExit(1)
