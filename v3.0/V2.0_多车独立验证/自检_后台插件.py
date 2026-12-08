# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Exercise deployment, speech acknowledgements and the Lua app with CSP interface doubles."""
from configparser import ConfigParser
import os
import json
import runpy
from pathlib import Path
from queue import SimpleQueue
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from lupa.luajit21 import LuaRuntime

import probe_setup
from race_archive import RaceArchive, list_races, read_summary
from v2_radio import Radio


class ExportTests(unittest.TestCase):
    def test_desktop_exports_matching_complete_logs_and_optional_lua(self):
        export = runpy.run_path(str(probe_setup.PACKAGE.parent / 'race_desktop_page.py'))['export_session']
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp)
            v2 = project / 'V2'
            source = v2 / '测试结果'
            source.mkdir(parents=True)
            dest = project / 'logs' / 'AI多车竞赛'
            session = '20000102_211519'
            radio_names = {f'radio_{session}.jsonl', f'three_wide_radio_{session}.jsonl'}
            lua_names = {f'csp_{session}.jsonl', f'three_wide_csp_{session}.jsonl'}
            complete = b'{"stage":"speech_ended"}\n'
            for name in radio_names:
                (source / name).write_bytes(complete + b'{"unfinished":')
            (source / 'radio_20000101_222222.jsonl').write_bytes(complete)

            self.assertIn('本次未收到 Lua 数据', export(v2, session, True))
            missing_lua, = dest.iterdir()
            self.assertEqual({p.name for p in missing_lua.iterdir()}, radio_names)
            for name in radio_names:
                self.assertEqual((missing_lua / name).read_bytes(), complete)

            for name in lua_names:
                (source / name).write_bytes(b'{"source":"csp"}\n')
            export(v2, session, False)
            logs_only, = set(dest.iterdir()) - {missing_lua}
            self.assertEqual({p.name for p in logs_only.iterdir()}, radio_names)

            export(v2, session, True)
            with_lua, = set(dest.iterdir()) - {missing_lua, logs_only}
            self.assertEqual({p.name for p in with_lua.iterdir()}, radio_names | lua_names)
            for name in lua_names:
                self.assertEqual((with_lua / name).read_bytes(), (source / name).read_bytes())


class CustomerArchiveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.project = Path(temp.name)
        self.logs = self.project / "V2" / "测试结果"
        self.customer = "a" * 32
        self.sid = "20000103_110000"
        self.archive = RaceArchive(self.project, self.customer, "同名车手", self.sid, self.logs)

    def frame(self, seq, laps=0, *, finished=False, rank=2, **session):
        return {"source": "csp", "schema_version": 3, "sequence": seq, "sim_ms": seq * 100,
                "received_at": "2000-01-03T11:00:01.100", "session": {
                    "type": 3, "started": True, "track_id": "monza", "index": 0,
                    "online": False, "replay": False, **session},
                "cars": [{"id": 0, "active": True, "connected": True, "race_finished": finished,
                          "race_position": rank, "lap_count": laps},
                         {"id": 1, "active": True, "connected": True, "ai": True}]}

    def test_two_customers_same_nickname_and_export_scope(self):
        second = "b" * 32
        sid2 = "20000103_120000"
        other = RaceArchive(self.project, second, "同名车手", sid2, self.logs)
        self.logs.mkdir(parents=True)
        from race_desktop_page import export_session
        for archive, sid, track in ((self.archive, self.sid, "monza"), (other, sid2, "zolder")):
            archive.observe(self.frame(1, track_id=track))
            for key in ("radio", "csp"):
                (self.logs / f"{key}_{sid}.jsonl").write_text('{"seq":1}\n', encoding="utf-8")
        for owner, sid, track in ((self.customer, self.sid, "monza"), (second, sid2, "zolder")):
            row, = list_races(self.project, owner)
            self.assertEqual((row["track_id"], row["session_id"]), (track, sid))
            data = read_summary(self.project, owner, sid)
            export_session(self.logs.parent, sid, True, summary=data)
            dest, = (self.project / "logs" / "AI多车竞赛").glob(f"{sid}_*")
            self.assertEqual({f.name for f in dest.iterdir()}, {"比赛摘要.json", f"radio_{sid}.jsonl", f"csp_{sid}.jsonl"})
            self.assertEqual(json.loads((dest / "比赛摘要.json").read_text(encoding="utf-8")), data)
        with self.assertRaises(FileNotFoundError):
            read_summary(self.project, second, self.sid)
        with self.assertRaises(ValueError):
            list_races(self.project, "../a")
        self.assertFalse(list(self.project.rglob("*.db")))

    def test_ignores_non_races_and_splits_restarts_without_false_results(self):
        for flag in ("paused", "replay", "menu", "online"):
            self.archive.observe(self.frame(1, **{flag: True}))
        self.archive.observe(self.frame(2, type=1))
        self.archive.observe(self.frame(3, started=False))
        solo = self.frame(4)
        solo["cars"].pop()
        self.archive.observe(solo)
        self.assertFalse(self.archive.path.exists())
        self.archive.observe(self.frame(5, 1))
        self.archive.observe(self.frame(6, 1, started=False))
        self.archive.observe(self.frame(7))
        self.archive.observe(self.frame(8, 3, finished=True, rank=None))
        self.archive.observe(self.frame(8, 3, finished=True, rank=1))
        self.archive.observe(self.frame(9, replay=True))
        rows = list_races(self.project, self.customer)
        self.assertEqual([(r["number"], r["finished"], r["finish_position"], r["laps"]) for r in rows],
                         [(2, True, 1, 3), (1, False, None, 1)])

    def test_failed_write_retries_from_memory_and_keeps_last_complete_file(self):
        self.archive.observe(self.frame(1))
        with patch("race_archive.os.replace", side_effect=PermissionError("locked")):
            self.archive.observe(self.frame(2, 3, finished=True))
        self.assertIn("写入失败", self.archive.error)
        self.assertFalse(read_summary(self.project, self.customer, self.sid)["races"][0]["finished"])
        self.archive.flush()
        self.assertTrue(read_summary(self.project, self.customer, self.sid)["races"][0]["finished"])
        self.assertFalse(self.archive.error)

    def test_archived_race_ignores_post_finish_replay(self):
        # Synthetic grid restart, race, and replay of an earlier lap.
        for frame in (self.frame(1), self.frame(2, started=False), self.frame(3),
                      self.frame(4, 2), self.frame(5, 3, finished=True, rank=1),
                      self.frame(6, 1, replay=True)):
            self.archive.observe(frame)
        finish, restart = list_races(self.project, self.customer)
        self.assertEqual((finish["track_id"], finish["laps"], finish["finished"], finish["finish_position"]),
                         ("monza", 3, True, 1))
        self.assertEqual((restart["laps"], restart["finished"], restart["finish_position"]), (0, False, None))


    def test_official_times_with_and_without_player_channels(self):
        # Start mid-lap. The next two laps have complete synthetic samples.
        durations = (60000, 61000, 59000)
        for controls in (False, True):
            saved = []
            archive = RaceArchive(self.project, self.customer, "车手", self.sid, self.logs, saved.append)
            for count in range(4):
                samples = range(50, 100) if count == 0 else range(100)
                if count == 3:
                    samples = range(1)
                for index in samples:
                    frame = self.frame(count * 100 + index, count, finished=count == 3, rank=1)
                    player = frame["cars"][0]
                    player.update(spline=index / 100, lap_ms=index * durations[min(count, 2)] // 100,
                                  last_lap_ms=durations[count - 1] if count else 0, speed_kmh=120,
                                  physics=True, lap_valid=True, in_pit=False, in_pit_lane=False)
                    if controls:
                        player.update(car_model="fixture", throttle=0.7, brake=0.1,
                                      steer_deg=30, last_lap_valid=True)
                    archive.observe(frame)
            race = list_races(self.project, self.customer)[0]
            self.assertEqual([(r["lap"], r["ms"]) for r in race["lap_times"]],
                             list(enumerate(durations, start=1)))
            self.assertEqual([r["full"] for r in race["lap_times"]], [False, controls, controls])
            self.assertEqual([r["lap_number"] for r in saved], [2, 3] if controls else [])
            if controls:
                point = saved[0]["points"][10]
                self.assertAlmostEqual(point["steering"], 0.5235987756)
                self.assertEqual((point["throttle"], point["brake"]), (0.7, 0.1))

    def test_partial_missing_invalid_pit_and_discontinuous_laps_remain_timing_only(self):
        from race_laps import PlayerLap
        for override in ({"brake": None}, {"lap_valid": False}, {"physics": False},
                         {"in_pit_lane": True}, {"in_pit": True}, {"spline": 0.1},
                         {"lap_ms": 90000}, {"car_model": "another_car"}):
            lap = PlayerLap()
            for n in range(101):
                car = dict(lap_count=n // 100, car_model="car", spline=(n % 100) / 100,
                           lap_ms=(n % 100) * 900, speed_kmh=60, throttle=1, brake=0, steer_deg=0,
                           lap_valid=True, physics=True, in_pit=False, in_pit_lane=False,
                           last_lap_ms=90000, last_lap_valid=True)
                if n == 50:
                    car.update(override)
                self.assertIsNone(lap.observe(self.sid, "monza", car, {}), override)

    def test_lap_write_failure_preserves_official_summary_and_retries_once(self):
        from unittest.mock import Mock
        save = Mock(side_effect=[OSError("locked"), None])
        archive = RaceArchive(self.project, self.customer, "车手", self.sid, self.logs, save)
        archive.observe(self.frame(1))
        with patch.object(archive.collector, "observe", return_value={"lap_number": 1}):
            finish = self.frame(2, 1, finished=True)
            finish["cars"][0]["last_lap_ms"] = 90000
            archive.observe(finish)
        self.assertIn("曲线写入失败", archive.error)
        self.assertFalse(list_races(self.project, self.customer)[0]["lap_times"][0]["full"])
        archive.flush()
        archive.flush()
        self.assertEqual(save.call_count, 2)
        self.assertTrue(list_races(self.project, self.customer)[0]["lap_times"][0]["full"])
        self.assertFalse(archive.error)

    def test_archive_writer_preserves_packet_order_without_blocking_the_radio(self):
        from race_archive import ArchiveWriter
        from threading import Event
        started, release = Event(), Event()
        order = []
        def slow_disk(frame):
            started.set()
            if not release.wait(3):
                raise RuntimeError("Test timed out")
            order.append(frame)
        with patch.object(self.archive, "observe", side_effect=slow_disk), patch.object(self.archive, "flush") as flush:
            writer = ArchiveWriter(self.archive)
            try:
                writer.observe(1)
                self.assertTrue(started.wait(3))
                writer.observe(2)
                self.assertFalse(order)
            finally:
                release.set()
                writer.close()
            self.assertEqual(order, [1, 2])
            flush.assert_called_once()


class DeploymentTests(unittest.TestCase):
    def test_first_click_update_and_repeat_on_different_version(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, V2_AC_ROOT=tmp):
            game = Path(tmp)
            (game / 'acs.exe').touch()
            self.assertFalse(probe_setup.prepare()['ok'])
            (game / 'extension').mkdir()
            (game / 'dwrite.dll').touch()
            (game / 'extension/installed.log').write_text('version: fixture-version\n')
            result = probe_setup.prepare()
            self.assertEqual(result['version'], 'fixture-version')
            self.assertTrue(result['changed'])
            folder = game / 'apps/lua/V2LuaProbe'
            for name in probe_setup.PREVIOUS:
                self.assertEqual((folder/name).read_bytes(), (probe_setup.PACKAGE/name).read_bytes())
            with patch.object(probe_setup, 'atomic_write') as write:
                self.assertFalse(probe_setup.prepare()['changed'])
                write.assert_not_called()
            (folder / 'manifest.ini').write_text('shop edit')
            self.assertFalse(probe_setup.prepare()['ok'])
            self.assertEqual((folder / 'manifest.ini').read_text(), 'shop edit')

    def test_second_write_failure_restores_first(self):
        original = probe_setup.atomic_write
        def fail_manifest(path, data):
            if path.name == 'manifest.ini':
                raise PermissionError('test')
            return original(path, data)
        with tempfile.TemporaryDirectory() as tmp:
            game = Path(tmp)
            (game / 'extension').mkdir()
            (game / 'dwrite.dll').touch()
            with patch.object(probe_setup, 'atomic_write', side_effect=fail_manifest):
                with self.assertRaises(PermissionError):
                    probe_setup.deploy(game)
            self.assertEqual(list((game/'apps/lua/V2LuaProbe').iterdir()), [])
            self.assertTrue(probe_setup.deploy(game)['changed'])


class VoiceTests(unittest.TestCase):
    def test_customer_voice_requires_playback_acknowledgement(self):
        requested = {"RACING_COACH_V2_VOICE_ID": "local-test-voice",
                     "RACING_COACH_V2_VOICE_LABEL": "客户声线"}
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, requested),
              patch("v2_radio.WindowsVoice"), patch("v2_radio.threading.Thread")):
            for acknowledgement in ("READY Microsoft Xiaoxiao", "READY_FALLBACK Microsoft Huihui Desktop", "NO_VOICE"):
                with self.subTest(ack=acknowledgement):
                    radio = Radio(Path(tmp) / "radio.jsonl")
                    self.assertFalse(radio.snapshot()["voice_ready"])
                    radio.voice.messages = SimpleQueue()
                    radio.voice.messages.put(acknowledgement)
                    radio.process_acks()
                    state = radio.snapshot()
                    entry = state["events"][-1]
                    self.assertEqual(entry["requested_voice_id"], requested["RACING_COACH_V2_VOICE_ID"])
                    if acknowledgement.startswith("READY_FALLBACK"):
                        self.assertTrue(state["voice_ready"])
                        self.assertTrue(entry["language_fallback"])
                        self.assertIn("Microsoft Huihui Desktop", state["voice"])
                        self.assertIn("自动中文", state["voice"])
                    elif acknowledgement.startswith("READY"):
                        self.assertTrue(state["voice_ready"])
                        self.assertEqual((entry["stage"], state["voice"]), ("voice_ready", "Microsoft Xiaoxiao"))
                    else:
                        self.assertFalse(state["voice_ready"])
                        self.assertEqual(entry["stage"], "voice_unavailable")
                        self.assertIn(requested["RACING_COACH_V2_VOICE_LABEL"], state["voice"])
                        self.assertIn("失败", state["voice"])


class SubtitleTests(unittest.TestCase):
    def test_probe_http_hud_switch_is_separate_from_browser_and_voice(self):
        viewer = runpy.run_path(str(probe_setup.PACKAGE.parent/'查看数据.py'))
        handler = viewer['Handler']
        context = handler.do_POST.__globals__
        with tempfile.TemporaryDirectory() as tmp, patch('v2_radio.WindowsVoice'):
            with patch('v2_radio.threading.Thread'):
                radio = Radio(Path(tmp)/'radio.jsonl')
            radio.subtitle = '原网页字幕'
            radio.subtitle_until = time.monotonic() + 4
            radio.current = {'event': 'pit.welcome', 'speaking': True, 'text': '当前发声'}
            origin = 'http://127.0.0.1:18740'
            with patch.dict(context, radio=radio, OUT=Path(tmp)):
                server = viewer['ThreadingHTTPServer'](('127.0.0.1', 0), handler)
                worker = threading.Thread(target=server.serve_forever, daemon=True)
                worker.start()
                url = f'http://127.0.0.1:{server.server_port}'
                def post(path, payload=b'', source=origin):
                    return urlopen(Request(url+path, data=payload, headers={'Origin': source}), timeout=2)
                def sample():
                    data = {'source':'csp', 'cars':[]}
                    with patch.object(radio, 'accept'), post('/csp', json.dumps(data).encode()) as reply:
                        return json.load(reply)
                try:
                    self.assertEqual(sample()['hud_subtitle'], '当前发声')
                    self.assertEqual(sample()['pit_hud_subtitle'], '')
                    radio.pit_menu = True
                    self.assertEqual(sample()['pit_hud_subtitle'], '当前发声')
                    with self.assertRaises(HTTPError) as denied:
                        post('/radio/hud-off', source='http://other.invalid')
                    self.assertEqual(denied.exception.code, 403)
                    denied.exception.close()
                    with post('/radio/hud-off') as reply:
                        self.assertEqual(reply.status, 204)
                    self.assertEqual(sample(), {'subtitle':'原网页字幕', 'hud_subtitle':'', 'pit_hud_subtitle':''})
                    self.assertFalse(radio.muted)
                    with post('/radio/hud-on') as reply:
                        self.assertEqual(reply.status, 204)
                    self.assertEqual(sample()['hud_subtitle'], '当前发声')
                finally:
                    server.shutdown()
                    server.server_close()
                    worker.join()

    def test_playback_hud_follows_voice_and_remembers_its_own_setting(self):
        with tempfile.TemporaryDirectory() as tmp, patch('v2_radio.WindowsVoice'), patch('v2_radio.threading.Thread'):
            log = Path(tmp) / 'radio.jsonl'
            r = Radio(log)
            r.voice.messages = SimpleQueue()
            def item(n, text):
                return dict(id=n, event='test', text=text, sequence=1, created=time.monotonic(),
                            detection_at='test')
            def ack(message):
                r.voice.messages.put(message)
                r.process_acks()
            self.assertTrue(r.hud_enabled)
            r.current = item(1, '右侧有车')
            self.assertEqual(r.snapshot()['hud_subtitle'], '')
            ack('STARTED 1')
            r.subtitle_until = 0
            self.assertEqual(r.snapshot()['hud_subtitle'], '右侧有车')
            r.control('hud-off')
            self.assertEqual(r.snapshot()['hud_subtitle'], '')
            self.assertFalse(Radio(log).hud_enabled)
            r.control('hud-on')
            self.assertEqual(r.snapshot()['hud_subtitle'], '右侧有车')
            r.cancel('preempted')
            self.assertEqual(r.snapshot()['hud_subtitle'], '')
            ack('CANCELLED 1')
            r.current = item(2, '两侧都空了')
            ack('STARTED 2')
            ack('ENDED 1')
            self.assertEqual(r.snapshot()['hud_subtitle'], '两侧都空了')
            ack('ENDED 2')
            self.assertEqual(r.snapshot()['hud_subtitle'], '')
            r.show(item(3, '静音文字'))
            self.assertEqual(r.snapshot()['hud_subtitle'], '静音文字')
            r.subtitle_until = 0
            self.assertEqual(r.snapshot()['hud_subtitle'], '')


class BackgroundTests(unittest.TestCase):
    def setUp(self):
        config = ConfigParser()
        config.read(probe_setup.PACKAGE/'manifest.ini')
        self.assertEqual(config['CORE']['LAZY'], '0')
        self.callback = config['UI_CALLBACKS']['IN_GAME']
        self.lua = LuaRuntime()
        self.lua.execute("""
          script = {}; now = 0; carReads = 0; draws = 0; gets = 0
          os.preciseClock = function() return now end
          vec2 = function(x,y) return {x=x,y=y} end; rgbm = function(...) return {} end
          ac = {getPatchVersion=function() return 'fixture-version' end,
            getSim=function() return {carsCount=2} end,
            getUI=function() return {windowSize=vec2(1024,768)} end,
            getCar=function(i) carReads=carReads+1; return {position=vec2(0,0)} end}
          ui = {pushDWriteFont=function() end,popDWriteFont=function() end,
            onExclusiveHUD=function(cb) pitHud=cb end,
            Alignment={Center=1},drawRectFilled=function() end,
            measureDWriteText=function() return vec2(100,30) end}
          drawText=function(txt) draws=draws+1; lastDraw=txt end
          JSON = {stringify=function(v) packet=v; return 'data' end, parse=function(v) return v end}
          web = {get=function(url,cb) gets=gets+1; getCB=cb end,
            post=function(url,data,cb) postCB=cb end}
        """)
        self.lua.execute((probe_setup.PACKAGE/'V2LuaProbe.lua').read_text(encoding='utf-8'))

    def run_lua(self, expr):
        self.lua.execute(expr)

    def connect(self):
        self.run_lua("script.update(0.1); assert(carReads==0); getCB(nil,{status=200,body={radio={}}}); now=1; script.update(0.1)")
        self.run_lua("assert(carReads==2 and packet.car_count==2 and packet.probe.csp=='fixture-version')")

    def test_surface_publishes_without_connecting_to_radio_and_gates_disabled_rainfx(self):
        self.run_lua("""
          surface = {}; rain = true; sim = {rainWetness=0, rainWater=0.2}
          ac.writeMemoryMappedFile = function(name, layout)
            assert(name=='MilyunACSurface1' and layout=='uint32_t sequence; float wetness; float water;')
            return surface
          end
          ac.CSPModuleID = {RainFX='RainFX'}
          ac.isModuleActive = function(module) return module=='RainFX' and rain end
          ac.getSim = function() return sim end
        """)
        self.run_lua((probe_setup.PACKAGE/'V2LuaProbe.lua').read_text(encoding='utf-8'))
        self.run_lua("""
          script.update(0.1); assert(carReads==0 and not packet)
          assert(surface.sequence==2 and surface.wetness==0 and surface.water==0.2)
          now=0.3; sim.rainWater=0; script.update(0.3)
          assert(surface.sequence==4 and surface.wetness==0 and surface.water==0)
          now=0.6; rain=false; script.update(0.3)
          assert(surface.sequence==6 and surface.wetness==-1 and surface.water==-1)
          now=0.9; rain=true; sim.isReplayActive=true; script.update(0.3)
          assert(surface.sequence==8 and surface.wetness==-1 and surface.water==-1)
          assert(carReads==0 and not packet)
        """)

    def test_hidden_app_draws_without_ever_opening_a_window(self):
        self.run_lua("ui.dwriteDrawTextClipped=drawText")
        hud = self.lua.globals().script[self.callback]
        hud()
        self.connect()
        self.run_lua("assert(packet.probe.hud=='ready'); postCB(nil,{status=200,body={hud_subtitle='左侧有车'}})")
        hud()
        self.run_lua("assert(draws==1 and lastDraw=='左侧有车'); now=1.2; script.update(0.1); assert(packet.probe.hud=='drawn')")
        self.run_lua("postCB(nil,{status=200,body={hud_subtitle=''}})")
        hud()
        self.run_lua("assert(draws==1)")

    def test_vehicle_contact_is_recorded_between_packets(self):
        self.run_lua("""
          hit=-1
          ac.onCarCollision=function(i, cb) assert(i==0); collisionCB=cb; return {} end
          ac.getCar=function(i)
            carReads=carReads+1; return {position=vec2(0,0),collidedWith=hit}
          end
        """)
        self.run_lua((probe_setup.PACKAGE/'V2LuaProbe.lua').read_text(encoding='utf-8'))
        self.connect()
        self.run_lua("""
          postCB(nil,{status=200,body={}})
          hit=4; collisionCB(0); hit=-1
          now=1.2; script.update(0.1)
          assert(packet.cars[1].collided_with==-1)
          assert(packet.cars[1].vehicle_contact_count==1 and packet.cars[1].vehicle_contact_other==4)
        """)

    def test_single_collision_reports_track_contact_without_radio(self):
        self.run_lua("""
          singleCollisionPage={sequence=0}; sim={raceSessionType=1,carsCount=1}
          car={collidedWith=0}
          ac.getSim=function() return sim end
          ac.getCar=function() return car end
          ac.onCarCollision=function(i,cb) assert(i==0); collisionCB=cb end
          ac.writeMemoryMappedFile=function(name,layout)
            if name=='MilyunACWallCollision1' then return singleCollisionPage end
          end
        """)
        self.run_lua((probe_setup.PACKAGE/'V2LuaProbe.lua').read_text(encoding='utf-8'))
        self.run_lua("""
          collisionCB(0); assert(singleCollisionPage.sequence==1)
          car.collidedWith=2; collisionCB(0); assert(singleCollisionPage.sequence==1)
          car.collidedWith=0; sim.isPaused=true; collisionCB(0); sim.isPaused=false
          sim.carsCount=2; collisionCB(0); sim.carsCount=1
          assert(singleCollisionPage.sequence==1)
          collisionCB(0); assert(singleCollisionPage.sequence==2 and gets==0)
        """)

    def test_garage_draws_welcome_without_suppressing_the_menu(self):
        self.run_lua("ui.dwriteDrawTextClipped=drawText; assert(pitHud('menu')==nil)")
        self.connect()
        self.run_lua("""
          assert(packet.probe.hud=='waiting' and packet.probe.pit_hud=='ready')
          postCB(nil,{status=200,body={pit_hud_subtitle='维修区欢迎',hud_subtitle='维修区欢迎'}})
          assert(pitHud('pause')==nil and draws==0)
          assert(pitHud('menu')==nil and draws==1 and lastDraw=='维修区欢迎')
          script.raceHud(); assert(draws==1)
          now=1.2; script.update(0.1); assert(packet.probe.pit_hud=='drawn')
          postCB(nil,{status=200,body={hud_subtitle='左侧有车'}})
          pitHud('menu'); assert(draws==1)
          script.raceHud(); assert(draws==2 and lastDraw=='左侧有车')
        """)

    def test_single_driver_subtitles_use_both_hud_callbacks_without_the_radio(self):
        self.run_lua("""
          ffi = require('ffi')
          single = ffi.new('struct {uint32_t sequence, caption, length, menuClear; uint8_t text[1024];}')
          painted = ffi.new('struct {uint32_t caption;}')
          ac.readMemoryMappedFile = function(name, layout)
            assert(name=='MilyunACSubtitle1' and layout=='uint32_t sequence; uint32_t caption; uint32_t length; uint32_t menuClear; uint8_t text[1024];')
            return single
          end
          ac.writeMemoryMappedFile = function(name, layout)
            assert(name=='MilyunACSubtitleDrawn1' and layout=='uint32_t caption;')
            return painted
          end
          sim = {isInMainMenu=true}; ac.getSim=function() return sim end
          ui.dwriteDrawTextClipped=drawText
          updateSubtitle = function(sequence, caption, text)
            single.sequence=sequence
            single.caption=caption
            single.length=#text
            ffi.copy(single.text, text, #text)
          end
          updateSubtitle(1, 11, '维修区欢迎')
          assert(pitHud('menu')==nil and draws==0 and painted.caption==0)
          single.sequence=2
          assert(pitHud('menu')==nil and draws==1 and lastDraw=='维修区欢迎' and painted.caption==11)
          script.raceHud(); pitHud('pause'); assert(draws==1)
          updateSubtitle(4, 0, '')
          pitHud('menu'); assert(draws==1)
          sim.isInMainMenu=false
          updateSubtitle(6, 12, '准备刹车')
          script.raceHud()
          assert(draws==2 and lastDraw=='准备刹车' and painted.caption==12)
          now=0.9; script.raceHud(); assert(draws==2)
          assert(gets==0 and carReads==0)
        """)

    def test_driver_controls_model_and_validity_are_player_only(self):
        self.run_lua("""
          ac.getCarID = function(i) assert(i == 0); return 'fixture' end
          ac.getCar = function(i)
            carReads=carReads+1
            return {gas=0, brake=0.7, steer=-35, isLastLapValid=false}
          end
        """)
        self.connect()
        self.run_lua("""
          local p = packet.cars[1]
          assert(p.car_model=='fixture' and p.throttle==0 and p.brake==0.7)
          assert(p.steer_deg==-35 and p.last_lap_valid==false)
          assert(packet.cars[2].throttle==nil and packet.cars[2].car_model==nil)
        """)

    def test_offline_ai_driver_controls_and_physics_availability(self):
        self.run_lua("""
          physics=true; online=false
          ac.getSim=function() return {carsCount=2, isOnlineRace=online} end
          ac.getDriverName=function(i) return 'Driver '..i end
          ac.getCarID=function(i) return 'model_'..i end
          ac.getCar=function(i)
            carReads=carReads+1
            return {isAIControlled=i==1, isConnected=true, isActive=true, gas=0, brake=0.4,
                    steer=-23, isLastLapValid=false, isLapValid=true, physicsAvailable=physics}
          end
        """)
        self.connect()
        self.run_lua("""
          local ai=packet.cars[2]
          assert(ai.driver_name=='Driver 1' and ai.car_model=='model_1' and ai.physics==true)
          assert(ai.last_lap_valid==false and ai.throttle==0 and ai.brake==0.4 and ai.steer_deg==-23)
          physics=false; postCB(nil,{status=200,body={}}); now=1.2; script.update(0.1)
          ai=packet.cars[2]
          assert(ai.physics==false and ai.throttle==nil and ai.brake==nil and ai.steer_deg==nil)
          assert(ai.last_lap_valid==false)
          online=true; postCB(nil,{status=200,body={}}); now=1.4; script.update(0.1)
          assert(packet.cars[2].driver_name==nil)
        """)

    def test_older_draw_api_and_receiver_timeout(self):
        self.run_lua("ui.dwriteDrawText=drawText")
        self.connect()
        self.run_lua("postCB(nil,{status=200,body={hud_subtitle='右侧有车'}})")
        hud = self.lua.globals().script[self.callback]
        hud()
        self.run_lua("assert(draws==1); now=2; script.update(0.1); late=postCB; now=5.1; script.update(0.1)")
        self.run_lua("late(nil,{status=200,body={hud_subtitle='过期'}})")
        hud()
        self.run_lua("assert(draws==1); now=8.2; script.update(0.1); assert(gets==2 and carReads==4)")

    def test_missing_drawing_api_keeps_telemetry_active(self):
        self.lua.globals().script[self.callback]()
        self.connect()
        self.run_lua("assert(packet.probe.hud=='unavailable'); postCB(nil,{status=200,body={}}); now=1.2; script.update(0.1); assert(carReads==4)")


if __name__ == '__main__':
    unittest.main(verbosity=2)
