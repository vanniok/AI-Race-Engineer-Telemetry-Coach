"""V2-only speech scheduler, subtitles and timestamped diagnostics."""
import random
import base64
from collections import deque
from datetime import datetime
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import subprocess
import threading
import time

from v2_rules import Call, Rules, running
from probe_setup import atomic_write
from pit_subtitle_overlay import GameSubtitleOverlay

ROOT = Path(__file__).resolve().parent
URGENT = ('spotter.', 'hazard.')
GAP_CALLS = ('pace.gap_ahead_closing', 'pace.gap_behind_closing')
RACE_ALERTS = ('flag.', 'rules.', 'race.start', 'race.resume', 'race.finish',
               'race.win', 'pit.exit_traffic', 'fuel.box_this_lap')


class WindowsVoice:
    def __init__(self):
        self.messages = SimpleQueue()
        self.process = None
        try:
            self.process = subprocess.Popen(
                ['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass',
                 '-File', str(ROOT / 'speak_windows.ps1')],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                text=True, encoding='utf-8', errors='replace', bufsize=1,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        except OSError:
            self.messages.put('NO_VOICE')
        else:
            threading.Thread(target=self.read, daemon=True).start()

    def read(self):
        for line in self.process.stdout:
            message = line.rstrip()
            self.messages.put(message)
            if message.partition(' ')[0] == 'NO_VOICE':
                return
        self.messages.put('NO_VOICE')

    def send(self, line):
        if self.process is None or self.process.poll() is not None:
            return False
        try:
            self.process.stdin.write(line + '\n')
            self.process.stdin.flush()
            return True
        except OSError:
            return False

    def close(self):
        if self.send('QUIT'):
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.terminate()


class Radio:
    def __init__(self, log_file):
        self.phrases = json.loads((ROOT / 'V2.0_语音提示词_zh-CN.json').read_text(encoding='utf-8'))['phrases']
        try:
            owner = json.loads(os.getenv('RACING_COACH_V2_CUSTOMER', 'null'))
            if isinstance(owner, list) and len(owner) == 2 and owner[1]:
                self.customer_name = str(owner[1]).strip()
            else:
                self.customer_name = '车手'
        except (ValueError, TypeError):
            self.customer_name = '车手'
        self.rules = Rules()
        self.log_file = log_file
        self.lock = threading.RLock()
        self.waiting = []
        self.recent = deque(maxlen=18)
        self.subtitle = ''
        self.subtitle_until = 0.0
        self.hud_settings = log_file.parent / 'hud_settings.json'
        try:
            settings = json.loads(self.hud_settings.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            settings = {}
        self.hud_enabled = not (isinstance(settings, dict) and settings.get('enabled') is False)
        self.hud_fallback = False
        self.pit_menu = False
        self.csp_pit_hud_ready = False
        self.csp_hud_ready = False
        self.pit_overlay = GameSubtitleOverlay()
        self.pit_overlay.set_enabled(True)
        self.pit_overlay_notify = self.pit_overlay.begin_session('ac')
        self.pit_overlay_text = ''
        self.last_frame = None
        self.last_session_key = None
        self.sequence = None
        self.serial = 0
        self.current = None
        self.requested_voice = (os.getenv('RACING_COACH_V2_VOICE_ID') or
                                os.getenv('RACING_COACH_V2_TEST_VOICE_ID') or '')
        self.requested_voice_label = (os.getenv('RACING_COACH_V2_VOICE_LABEL') or
                                      self.requested_voice.rsplit('\\', 1)[-1])
        self.voice_status = '正在启动中文语音'
        self.voice = WindowsVoice()
        self.voice_ready = False
        self.voice_gain_db = None
        self.voice_failed = False
        self.muted = False
        self.closed = threading.Event()
        self.schema_version = None
        self.monitoring = False
        self.started = time.monotonic()
        self.record('viewer_started', requested_voice_id=self.requested_voice or None)
        self.thread = threading.Thread(target=self.run, daemon=True)
        self.thread.start()

    def record(self, stage, item=None, **detail):
        entry = {'at': datetime.now().isoformat(timespec='milliseconds'),
                 'stage': stage, 'sequence': self.sequence, **detail}
        if item:
            entry.update(id=item['id'], event=item['event'], text=item['text'],
                         source_sequence=item['sequence'],
                         detection_at=item['detection_at'],
                         elapsed_ms=round((time.monotonic() - item['created']) * 1000))
        self.log_file.parent.mkdir(exist_ok=True)
        with self.log_file.open('a', encoding='utf-8') as output:
            output.write(json.dumps(entry, ensure_ascii=False, allow_nan=False) + '\n')
        self.recent.append(entry)

    def enqueue(self, call, now, manual=False):
        try:
            phrase = self.phrases[call.event]
            if isinstance(phrase, list):
                if not phrase or any(not isinstance(item, str) or not item.strip() for item in phrase):
                    raise ValueError("提示词列表必须包含非空文字")
                phrase = random.choice(phrase)
            if not isinstance(phrase, str):
                raise ValueError("提示词必须是文字或文字列表")
            message = phrase.format(
                customer_name=self.customer_name, **call.values
            )
        except (KeyError, ValueError, IndexError) as exc:
            self.record('config_error', event=call.event, error=str(exc))
            return
        if not isinstance(message, str) or not message.strip():
            return
        if call.event == 'hazard.spin':
            priority, lifetime = -1, 10
        elif call.event == 'hazard.rejoin':
            priority, lifetime = 2, 2
        elif call.event == 'car.contact':
            priority, lifetime = 0, 6
        elif call.event.startswith(URGENT):
            priority, lifetime = 0, 2
        elif call.event in GAP_CALLS:
            priority, lifetime = 1, 10
        elif call.event.startswith(RACE_ALERTS):
            priority, lifetime = 3, 6
        else:
            priority, lifetime = 4, 10
        self.serial += 1
        item = {'id': self.serial, 'event': call.event, 'text': message, 'priority': priority,
                'created': now, 'expiry': now + lifetime,
                'sequence': self.sequence, 'manual': manual,
                'detection_at': datetime.now().isoformat(timespec='milliseconds')}
        self.record('detected', item, values=call.values)
        if len(self.waiting) >= 24:
            worst = max(self.waiting, key=lambda e: (e['priority'], -e['id']))
            if worst['priority'] < item['priority']:
                self.record('dropped', item, reason='queue_full')
                return
            self.waiting.remove(worst)
            self.record('dropped', worst, reason='queue_full')
        self.waiting.append(item)
        self.record('queued', item)

    def accept(self, frame):
        with self.lock:
            now = time.monotonic()
            session = frame.get('session') or {}
            self.pit_menu = session.get('menu') is True
            probe = frame.get('probe') or {}
            self.csp_hud_ready = probe.get('hud') in ('ready', 'drawn')
            self.csp_pit_hud_ready = probe.get('pit_hud') in ('ready', 'drawn')
            key = (session.get('track_id'), session.get('index'), session.get('type'))
            new_sequence = frame.get('sequence')
            if (self.last_frame is not None and (now - self.last_frame > 1 or key != self.last_session_key
                or (type(new_sequence) is int and type(self.sequence) is int and new_sequence <= self.sequence))):
                self.clear_queue('session_or_stream_changed')
            self.last_frame, self.sequence = now, new_sequence
            self.last_session_key = key
            self.schema_version = frame.get('schema_version')
            player_active = any(car.get('id') == 0 and running(car) for car in frame['cars'])
            calls = self.rules.update(frame, now)

            self.monitoring = (
                self.schema_version == 3
                and session.get('type') == 3
                and player_active
                and not any(session.get(k) for k in ('paused', 'replay', 'online'))
                and (not session.get('menu') or self.rules.welcome_in_pit)
            )
            if self.monitoring:
                for call in calls:
                    self.enqueue(call, now)
            else:
                self.clear_queue('inactive_or_old_plugin')

    def clear_queue(self, reason):
        for item in self.waiting:
            self.record('dropped', item, reason=reason)
        self.waiting.clear()
        if self.current and not self.current.get('manual'):
            self.cancel(reason)
        self.subtitle = ''

    def cancel(self, reason):
        if self.current and 'cancel_at' not in self.current:
            item = self.current
            item['cancel_at'] = time.monotonic()
            self.record('cancel_requested', item, reason=reason)
            self.subtitle = ''
            self.voice.send('STOP')

    def snapshot(self):
        with self.lock:
            subtitle = self.subtitle if time.monotonic() <= self.subtitle_until else ''
            hud = ''
            pit_hud = ''
            if self.hud_enabled:
                if self.current and self.current.get('speaking') and 'cancel_at' not in self.current:
                    hud = self.current['text']
                    if self.pit_menu and self.current['event'] == 'pit.welcome':
                        pit_hud = hud
                elif self.hud_fallback:
                    hud = subtitle
            return {'subtitle': subtitle, 'voice': self.voice_status, 'muted': self.muted,
                    'voice_ready': self.voice_ready, 'gain_db': self.voice_gain_db if self.voice_ready else None,
                    'hud_enabled': self.hud_enabled, 'hud_subtitle': hud, 'pit_hud_subtitle': pit_hud,
                    'schema_version': self.schema_version, 'tracking': self.monitoring,
                    'events': list(self.recent)}

    def control(self, action):
        with self.lock:
            if action == 'test':
                self.enqueue(Call('spotter.right'), time.monotonic(), manual=True)
            elif action in ('hud-on', 'hud-off'):
                enabled = action == 'hud-on'
                atomic_write(self.hud_settings, json.dumps({'enabled': enabled}).encode('utf-8'))
                self.hud_enabled = enabled
            elif action == 'mute':
                self.muted = not self.muted
                self.record('mute_changed', muted=self.muted)
                if self.muted:
                    self.cancel('muted')

    def show(self, item, *, fallback=True):
        self.subtitle = item['text']
        self.hud_fallback = fallback
        self.subtitle_until = time.monotonic() + 4
        self.record('subtitle_shown', item)

    def process_acks(self):
        while True:
            try:
                line = self.voice.messages.get_nowait()
            except Empty:
                return
            stage, _, value = line.partition(' ')
            if stage == 'GAIN' and value in ('0', '18', '21', '24'):
                self.voice_gain_db = int(value)
            elif stage in ('READY', 'READY_FALLBACK'):
                self.voice_ready = True
                self.voice_failed = False
                self.voice_status = value
                if stage == 'READY_FALLBACK':
                    self.voice_status += '（所选音色不支持中文，已使用自动中文）'
                self.record('voice_ready', voice=value, gain_db=self.voice_gain_db,
                            requested_voice_id=self.requested_voice or None,
                            language_fallback=stage == 'READY_FALLBACK')
            elif stage == 'NO_VOICE':
                self.voice_ready = False
                self.voice_failed = True
                self.voice_status = '中文语音不可用，继续显示字幕'
                if self.requested_voice_label:
                    reason = '不支持中文，本机无可用中文声线' if value == 'unsupported_language' else '加载失败'
                    self.voice_status = f'{self.requested_voice_label}{reason}，继续显示字幕'
                self.record('voice_unavailable', requested_voice_id=self.requested_voice or None,
                            reason=value or 'voice_unavailable')
                if self.current and 'cancel_at' not in self.current:
                    self.record('voice_unavailable', self.current)
                    self.show(self.current)
                self.current = None
            elif self.current and value == str(self.current['id']):
                item = self.current
                if stage == 'STARTED':
                    self.record('speech_started', item)
                    if 'cancel_at' not in item:
                        item['speaking'] = True
                        self.show(item, fallback=False)
                elif stage in ('ENDED', 'CANCELLED', 'ERROR'):
                    self.record({'ENDED': 'speech_ended', 'CANCELLED': 'speech_cancelled',
                                 'ERROR': 'speech_error'}[stage], item)
                    if stage == 'ERROR' and 'cancel_at' not in item:
                        self.show(item)
                    self.current = None

    def update_pit_overlay(self):
        item = self.current or {}

        text = (
            item.get('text', '')
            if self.hud_enabled
            and self.monitoring
            and ((self.pit_menu and not self.csp_pit_hud_ready)
                 or (not self.pit_menu and self.rules.welcome_in_pit and not self.csp_hud_ready))
            and item.get('event') == 'pit.welcome'
            and item.get('speaking')
            and 'cancel_at' not in item
            else ''
        )

        if text != self.pit_overlay_text:
            if self.pit_overlay_text:
                self.pit_overlay_notify('end', self.pit_overlay_text)
            if text:
                self.pit_overlay_notify('start', text)
            self.pit_overlay_text = text
    
    def run(self):
        while not self.closed.wait(0.04):
            with self.lock:
                self.process_acks()
                now = time.monotonic()
                if self.monitoring and now - self.last_frame > 1:
                    self.monitoring = False
                    self.record('telemetry_stale')
                    self.clear_queue('telemetry_stale')
                self.update_pit_overlay()
                for item in list(self.waiting):
                    if not self.valid(item, now):
                        self.waiting.remove(item)
                        self.record('dropped', item, reason='expired_or_state_changed')
                next_item = min(self.waiting, key=lambda i: (i['priority'], i['id']), default=None)
                if self.current:
                    item = self.current
                    if 'cancel_at' in item:
                        if now - item['cancel_at'] > 2:
                            self.record('speech_cancel_timeout', item)
                            self.voice.close()
                            self.voice_ready = False
                            self.voice_failed = True
                            self.voice_status = '语音停止超时，继续显示字幕'
                            self.current = None
                    elif now - item['sent_at'] > 12:
                        self.cancel('speech_timeout')
                    elif not item['manual'] and not self.rules.side_valid(item['event']):
                        self.cancel('state_changed')
                    elif next_item and next_item['priority'] < item['priority']:
                        self.cancel('preempted')
                    continue
                if not next_item:
                    continue
                if not (self.muted or self.voice_ready or self.voice_failed) and now - self.started < 8:
                    continue
                self.waiting.remove(next_item)
                if self.muted or not self.voice_ready:
                    self.record('subtitle_only', next_item, reason='muted' if self.muted else 'no_voice')
                    self.show(next_item)
                    continue
                encoded = base64.b64encode(next_item['text'].encode('utf-8')).decode('ascii')
                if self.voice.send(f"SAY {next_item['id']} {encoded}"):
                    self.current = next_item
                    self.current['sent_at'] = now
                    self.record('speech_dispatched', next_item)
                else:
                    self.record('speech_error', next_item, reason='voice_process_unavailable')
                    self.show(next_item)

    def valid(self, item, now):
        return (now <= item['expiry'] and
                (item['manual'] or (self.monitoring and self.rules.side_valid(item['event']))))

    def close(self):
        self.closed.set()
        self.thread.join(timeout=3)
        self.pit_overlay.close()
        self.voice.close()
