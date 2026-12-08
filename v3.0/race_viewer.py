# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Launch the independent AC race radio from the desktop."""

from functools import cached_property
import importlib.util
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from urllib.error import URLError
from urllib.request import Request, urlopen

_INHERIT_VOICE = object()

class RaceViewer:
    url = "http://127.0.0.1:18740/"
    token_header = "X-Race-Viewer-Token"

    def __init__(self, project):
        self.folder = project / "V2.0_多车独立验证"
        self.process = None
        self.token = None
        self.customer_id = None

    @cached_property
    def page(self):
        return self._load_module("race_desktop_page")

    @cached_property
    def archive(self):
        return self._load_module("race_archive")

    def _load_module(self, name):
        spec = importlib.util.spec_from_file_location(name, self.folder / (name + ".py"))
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def prepare_probe(self):
        try:
            return self._load_module("probe_setup").prepare()
        except (ImportError, OSError) as exc:
            return {"ok": False, "message": f"无法准备 CSP 路面插件：{exc}"}

    @property
    def running(self):
        return self.process is not None and self.process.poll() is None

    def snapshot(self):
        if not self.running:
            raise ConnectionError("多车电台已退出")
        request = Request(self.url + "state", headers={self.token_header: self.token})
        with urlopen(request, timeout=0.6) as response:
            if response.headers.get(self.token_header) != self.token:
                raise ConnectionError("本次多车电台已断开")
            return json.load(response)

    def control(self, action):
        if not self.running:
            raise ConnectionError("多车电台已退出")
        request = Request(self.url + "radio/" + action, data=b"",
                          headers={"Origin": self.url.rstrip("/")})
        with urlopen(request, timeout=0.6):
            pass
        return self.snapshot()

    def start(self, *, voice_id=_INHERIT_VOICE, voice_label=None, gain_db=None,
              customer_id=None, customer_name=None):
        try:
            connection = socket.create_connection(("127.0.0.1", 18740), timeout=0.3)
        except (ConnectionRefusedError, TimeoutError):
            pass
        else:
            connection.close()
            raise RuntimeError("18740 端口已被占用。请先退出独立运行的多车查看器，再点「AI多车竞赛」。")

        if getattr(sys, "frozen", False):
            radio = self.folder.parent / "_internal" / "MilyunRaceRadio.exe"
            if not radio.is_file():
                raise RuntimeError("找不到多车电台组件，请复制完整便携文件夹。")
            command = [str(radio)]
        else:
            python = self.folder / ".venv" / "Scripts" / "python.exe"
            if not python.is_file():
                raise RuntimeError("找不到多车电台的 Python 环境，请按 README.md 安装多车依赖。")
            command = [str(python), "-B", "-X", "utf8", "viewer_start.py"]
        log_dir = self.folder / "测试结果"
        log_dir.mkdir(exist_ok=True)
        token = secrets.token_hex(16)
        # Only the child receives this race's applied settings. Starting without
        # a customer selection preserves the independent viewer/trial behavior.
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["RACING_COACH_V2_DESKTOP_PID"] = str(os.getpid())
        env.pop("RACING_COACH_V2_CUSTOMER", None)
        if customer_id is not None:
            self.archive.customer_folder(self.folder.parent, customer_id)
            env["RACING_COACH_V2_CUSTOMER"] = json.dumps([customer_id, customer_name], ensure_ascii=True)
        if gain_db is not None:
            from customer_profiles import validate_voice_gain_db
            env["RACING_COACH_V2_GAIN_DB"] = str(validate_voice_gain_db(gain_db))
        if voice_id is not _INHERIT_VOICE:
            env.pop("RACING_COACH_V2_TEST_VOICE_ID", None)
            env["RACING_COACH_V2_VOICE_ID"] = voice_id or ""
            env["RACING_COACH_V2_VOICE_LABEL"] = voice_label or ""
        with (log_dir / "桌面启动.log").open("a", encoding="utf-8") as log:
            self.process = subprocess.Popen(
                [*command, "--desktop-child", token],
                cwd=self.folder, env=env, stdin=subprocess.PIPE, stdout=log, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )

        request = Request(self.url + "state", headers={self.token_header: token})
        try:
            deadline = time.monotonic() + 8
            while self.running and time.monotonic() < deadline:
                try:
                    with urlopen(request, timeout=0.4) as response:
                        ready = response.headers.get(self.token_header) == token
                except (URLError, TimeoutError, ConnectionError):
                    ready = False
                if ready:
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("多车查看器未能启动，请查看 V2.0 测试结果中的桌面启动日志。")
        except Exception:
            self.close()
            raise
        self.token = token
        self.customer_id = customer_id

    def export_records(self, customer_id, session_id, include_lua, *, live=False):
        summary = None
        if customer_id is not None:
            try:
                summary = self.archive.read_summary(self.folder.parent, customer_id, session_id)
            except FileNotFoundError:
                if not live or customer_id != self.customer_id or self.snapshot()["session_id"] != session_id:
                    raise
        elif not live:
            raise ValueError("请先选择客户。")
        return self.page.export_session(self.folder, session_id, include_lua, summary=summary)

    def close(self):
        process = self.process
        if process is None:
            return
        process.stdin.close()
        try:
            process.wait(timeout=8)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        self.process = None
        self.token = None
        self.customer_id = None
