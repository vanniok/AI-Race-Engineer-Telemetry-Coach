# Copyright 2026 vanniok
# SPDX-License-Identifier: Apache-2.0
"""Simulated checks only: no Assetto Corsa or CSP APIs are present here."""
import errno
import importlib.util
import json
import os
import tempfile
import threading
import time
import unittest
import urllib.request
from urllib.error import HTTPError
from pathlib import Path
from queue import SimpleQueue
from unittest.mock import Mock, patch

from v2_radio import Call, Radio
from pit_subtitle_overlay import _NativeOverlayWindow

ROOT = Path(__file__).resolve().parent

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj

class Checks(unittest.TestCase):
    @unittest.skipUnless(os.name == "nt", "requires Win32 overlay")
    def test_pit_overlay_finds_game_when_coach_has_focus(self):
        desktop_pid = os.getpid()
        with _NativeOverlayWindow(desktop_pid) as overlay:
            user = overlay.user
            # Real Win32 windows off screen, with synthetic game and coach identities.
            def window(title):
                hwnd = user.CreateWindowExW(0, "Static", title, 0x80000000,
                                            -24000, -24000, 1280, 720, None, None, None, None)
                self.assertTrue(hwnd)
                self.addCleanup(user.DestroyWindow, hwnd)
                return hwnd

            game, coach, other = window("Game"), window("Coach"), window("Other")
            before = user.GetForegroundWindow()
            user.ShowWindow(game, 4)  # SW_SHOWNOACTIVATE
            pids = {game: desktop_pid + 1, coach: desktop_pid, other: desktop_pid + 2}
            foreground = coach
            processes = frozenset({"acs.exe"})
            with (patch.object(user, "GetForegroundWindow", side_effect=lambda: foreground),
                  patch.object(overlay, "_window_pid", side_effect=pids.get),
                  patch.object(overlay, "_process_name", side_effect=lambda hwnd: "acs.exe" if hwnd == game else None)):
                overlay.refresh("维修区欢迎", processes)
                self.assertEqual(overlay.background_game, game)
                self.assertTrue(overlay.visible)
                foreground = other
                overlay.refresh("维修区欢迎", processes)
                self.assertFalse(overlay.visible)
                foreground = coach
                user.ShowWindow(game, 0)
                overlay.refresh("维修区欢迎", processes)
                self.assertFalse(overlay.visible)
            self.assertEqual(user.GetForegroundWindow(), before)

    def test_pit_welcome_overlay_tracks_playback_and_hud_switch(self):
        radio = object.__new__(Radio)
        radio.hud_enabled = radio.monitoring = radio.pit_menu = True
        radio.csp_pit_hud_ready = False
        radio.csp_hud_ready = False
        radio.rules = Mock(welcome_in_pit=True)
        radio.pit_overlay_notify = Mock()
        radio.pit_overlay_text = ''
        radio.current = {'event': 'pit.welcome', 'text': '欢迎', 'speaking': True}
        radio.update_pit_overlay()
        radio.pit_overlay_notify.assert_called_once_with('start', '欢迎')
        radio.csp_pit_hud_ready = True
        radio.update_pit_overlay()
        radio.pit_overlay_notify.assert_called_with('end', '欢迎')
        radio.csp_pit_hud_ready = False
        radio.update_pit_overlay()
        radio.pit_overlay_notify.assert_called_with('start', '欢迎')
        radio.hud_enabled = False
        radio.update_pit_overlay()
        self.assertEqual(radio.pit_overlay_notify.call_args_list[-1].args, ('end', '欢迎'))
        radio.current = {'event': 'spotter.left', 'text': '左侧有车', 'speaking': True}
        radio.hud_enabled = True
        radio.update_pit_overlay()
        self.assertEqual(radio.pit_overlay_text, '')

    def test_pit_overlay_covers_driving_view_until_csp_hud_is_ready(self):
        radio = object.__new__(Radio)
        radio.hud_enabled = radio.monitoring = True
        radio.pit_menu = radio.csp_hud_ready = False
        radio.rules = Mock(welcome_in_pit=True)
        radio.pit_overlay_notify = Mock()
        radio.pit_overlay_text = ''
        radio.current = {'event': 'pit.welcome', 'text': '维修区欢迎', 'speaking': True}
        radio.update_pit_overlay()
        radio.pit_overlay_notify.assert_called_once_with('start', '维修区欢迎')
        radio.csp_hud_ready = True
        radio.update_pit_overlay()
        radio.pit_overlay_notify.assert_called_with('end', '维修区欢迎')
        radio.csp_hud_ready = False
        radio.rules.welcome_in_pit = False
        radio.pit_overlay_notify.reset_mock()
        radio.update_pit_overlay()
        radio.pit_overlay_notify.assert_not_called()

    def test_viewer_reopens_its_page_when_ports_are_in_use(self):
        viewer = load('busy_viewer', ROOT / '查看数据.py')
        cases = ((viewer.PAGE.encode('utf-8'), 0), (b'<h1>Other service</h1>', 1))
        for page, exit_code in cases:
            with self.subTest(exit_code=exit_code):
                with (
                    patch.object(viewer, 'ThreadingHTTPServer') as server,
                    patch.object(viewer, 'urlopen') as request,
                    patch.object(viewer.webbrowser, 'open') as browser,
                    patch('builtins.print'),
                ):
                    server.side_effect = OSError(errno.EADDRINUSE, 'busy port')
                    request.return_value.__enter__.return_value.read.return_value = page
                    self.assertEqual(viewer.main(), exit_code)
                    if exit_code == 0:
                        browser.assert_called_once_with(viewer.VIEWER_URL)
                    else:
                        browser.assert_not_called()

    def test_viewer_keeps_race_and_three_wide_calls_in_regular_logs(self):
        viewer = load('race_viewer', ROOT / '查看数据.py')
        with tempfile.TemporaryDirectory() as tmp:
            viewer.OUT = Path(tmp)
            with patch('v2_radio.WindowsVoice'), patch('v2_radio.threading.Thread'):
                viewer.radio = Radio(viewer.OUT / 'radio.jsonl')
            radio = viewer.radio
            with patch('v2_radio.time') as clock:
                for sequence in range(1, 6):
                    clock.monotonic.return_value = 100 + sequence / 10
                    cars = [dict(id=i, active=True, connected=True, speed_kmh=20,
                                 position_xyz=[x, 0, z], look_xyz=[0, 0, 1])
                            for i, x, z in ((0, 0, 0), (1, 5.5, 8), (2, -5.5, -8))]
                    viewer.accept(dict(source='csp', schema_version=3, sequence=sequence, cars=cars,
                                              session=dict(type=3, started=True, total_laps=5, flag=1)))
            self.assertEqual([i['event'] for i in radio.waiting], ['race.start', 'spotter.both'])
            three_wide = radio.waiting[1]
            self.assertTrue(radio.valid(three_wide, 100.5))
            radio.rules.invalidate()
            self.assertFalse(radio.valid(three_wide, 100.5))
            self.assertEqual({p.name for p in viewer.OUT.glob('*.jsonl')},
                             {'radio.jsonl', f'csp_{viewer.session}.jsonl'})
            self.assertNotIn('three_wide_test', radio.snapshot())

    def test_front_and_rear_gap_calls_take_priority_over_rejoin(self):
        for event in ('pace.gap_ahead_closing', 'pace.gap_behind_closing'):
            with self.subTest(event=event), tempfile.TemporaryDirectory() as tmp:
                with patch('v2_radio.WindowsVoice'), patch('v2_radio.threading.Thread'):
                    radio = Radio(Path(tmp) / 'radio.jsonl')
                radio.closed = Mock()
                radio.voice.messages = SimpleQueue()
                radio.voice.send.return_value = True
                radio.voice_ready = radio.monitoring = True
                now = radio.last_frame = time.monotonic()

                radio.enqueue(Call('hazard.rejoin'), now)
                radio.enqueue(Call(event, {'gap_seconds': '0.5'}), now)
                radio.closed.wait.side_effect = (False, True)
                radio.run()
                self.assertEqual(radio.current['event'], event)

                radio.closed.wait.side_effect = (False, True)
                radio.run()
                self.assertNotIn('cancel_at', radio.current)

                radio.voice.messages.put(f"ENDED {radio.current['id']}")
                radio.closed.wait.side_effect = (False, True)
                radio.run()
                self.assertEqual(radio.current['event'], 'hazard.rejoin')

                radio.enqueue(Call(event, {'gap_seconds': '0.4'}), now)
                radio.closed.wait.side_effect = (False, True)
                radio.run()
                radio.voice.send.assert_called_with('STOP')
                self.assertEqual(radio.recent[-1]['reason'], 'preempted')

    def test_phrase_variants_and_single_phrase(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('v2_radio.WindowsVoice'), patch('v2_radio.threading.Thread'):
                radio = Radio(Path(tmp) / 'radio.jsonl')
            radio.phrases['spotter.left'] = ['左一', '左二']
            radio.phrases['spotter.right'] = '右侧'
            with patch('v2_radio.random.choice', return_value='左二') as choice:
                radio.enqueue(Call('spotter.left'), 10)
            choice.assert_called_once_with(['左一', '左二'])
            radio.enqueue(Call('spotter.right'), 10)
            self.assertEqual([item['text'] for item in radio.waiting], ['左二', '右侧'])
            radio.phrases['spotter.left'] = ['', '左二']
            radio.enqueue(Call('spotter.left'), 10)
            self.assertEqual(radio.recent[-1]['stage'], 'config_error')
            self.assertEqual(len(radio.waiting), 2)

    def test_spin_preempts_side_call_and_records_details(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch('v2_radio.WindowsVoice'), patch('v2_radio.threading.Thread'):
                radio = Radio(Path(tmp) / 'radio.jsonl')
            radio.closed = Mock()
            radio.voice.messages = SimpleQueue()
            radio.voice.send.return_value = True
            radio.voice_ready = radio.monitoring = True
            now = radio.last_frame = time.monotonic()
            radio.enqueue(Call('spotter.right'), now, manual=True)
            radio.closed.wait.side_effect = (False, True)
            radio.run()
            self.assertEqual(radio.current['event'], 'spotter.right')
            radio.enqueue(Call('hazard.spin', {'turns': 1, 'degrees': 540.0}), now)
            entry = next(e for e in radio.recent if e.get('event') == 'hazard.spin' and e['stage'] == 'detected')
            self.assertEqual(entry['values'], {'turns': 1, 'degrees': 540.0})
            radio.closed.wait.side_effect = (False, True)
            radio.run()
            radio.voice.send.assert_called_with('STOP')
            self.assertEqual(radio.recent[-1]['reason'], 'preempted')
            radio.voice.messages.put(f"ENDED {radio.current['id']}")
            radio.closed.wait.side_effect = (False, True)
            radio.run()
            self.assertEqual(radio.current['event'], 'hazard.spin')

    def test_viewer_http_and_results(self):
        viewer = load('viewer', ROOT / '查看数据.py')
        with tempfile.TemporaryDirectory() as tmp:
            viewer.OUT = Path(tmp)
            server = viewer.ThreadingHTTPServer(('127.0.0.1', 0), viewer.Handler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            url = 'http://127.0.0.1:%s' % server.server_port
            try:
                packet = {'source': 'csp', 'cars': [{'id': 0}, {'id': 1}]}
                req = urllib.request.Request(url + '/csp', data=json.dumps(packet).encode(), method='POST')
                self.assertEqual(urllib.request.urlopen(req, timeout=2).status, 204)
                status = json.load(urllib.request.urlopen(url + '/state', timeout=2))
                self.assertEqual(len(status['csp']['data']['cars']), 2)
                self.assertEqual(status['session_id'], viewer.session)
                self.assertEqual([p.name for p in Path(tmp).glob('csp_*.jsonl')],
                                 [f"csp_{status['session_id']}.jsonl"])
                with urllib.request.urlopen(url + '/', timeout=2) as response:
                    page = response.read().decode()
                self.assertIn('AC 多车数据', page)
                self.assertNotIn('three-wide', page)
                viewer.radio = Mock()
                removed_action = urllib.request.Request(url + '/radio/three-wide', data=b'',
                                                        headers={'Origin': viewer.VIEWER_URL.rstrip('/')})
                with self.assertRaises(HTTPError) as error:
                    urllib.request.urlopen(removed_action, timeout=2)
                self.assertEqual(error.exception.code, 404)
                error.exception.close()
                viewer.radio.control.assert_not_called()
            finally:
                server.shutdown()
                server.server_close()
                thread.join()

if __name__ == '__main__':
    unittest.main(verbosity=2)
