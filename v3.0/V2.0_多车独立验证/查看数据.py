import datetime
import errno
import json
import os
import sys
import threading
import time
import webbrowser
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parent
OUT = ROOT / '测试结果'
VIEWER_URL = 'http://127.0.0.1:18740/'
state = {}
lock = threading.Lock()
session = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
radio = None
deployment = {}
archive = None

def accept(obj):
    if not isinstance(obj, dict) or obj.get('source') != 'csp' or not isinstance(obj.get('cars'), list):
        raise ValueError('invalid packet')
    if len(obj['cars']) > 256:
        raise ValueError('too many cars')
    if radio is not None:
        with radio.lock:
            save_packet(obj)
            radio.accept(obj)
            if archive is not None:
                archive.observe(obj)
    else:
        save_packet(obj)

def save_packet(obj):
    now = time.time()
    obj['received_at'] = datetime.datetime.now().isoformat(timespec='milliseconds')
    line = json.dumps(obj, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
    with lock:
        OUT.mkdir(exist_ok=True)
        with (OUT / ('csp_' + session + '.jsonl')).open('a', encoding='utf-8') as f:
            f.write(line + '\n')
        state['csp'] = {'data': obj, 'received_epoch': now}

PAGE = '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>AC 多车数据验证</title>
<style>body{font:16px system-ui;background:#101821;color:#e4eaf0;margin:30px}section{background:#1c2a35;padding:18px;margin:15px 0;border-radius:8px}pre{white-space:pre-wrap;overflow-wrap:anywhere}small{color:#b5c7d0}</style>
<h1>AC V2.0 多车播报测试</h1>
<section><h2>比赛电台</h2><p id="status">等待 CSP Lua 数据</p>
<p id="plugin"></p>
<p id="inputs" hidden></p>
<label><input type="checkbox" id="hud" checked> 多车顶部字幕</label>
<small id="hud-state"></small><p id="settings-error" role="alert" hidden></p>
<button type="button" data-action="test">测试中文语音</button>
<button type="button" data-action="mute" id="mute">静音</button>
<p id="subtitle" aria-live="polite" style="font-size:24px;color:#ffdd72"></p>
<details><summary>最近事件与播放记录</summary><pre id="events"></pre></details></section>
<small>车速单位为 km/h，速度向量单位为 m/s。空值和缺失字段不代表零。约 3 秒未收到数据显示中断。</small>
<section><details><summary>CSP Lua 原始数据</summary><pre id="csp">等待数据</pre></details></section>
<script>
const byId = id => document.getElementById(id);
async function refresh() {
  try {
    const state = await (await fetch('/state', {cache: 'no-store'})).json();
    const source = state.csp;
    const target = byId('csp');
    if (target.closest('details').open) {
      target.textContent = source
        ? (source.age_seconds > 3 ? '数据已中断\\n' : '正在接收\\n') + JSON.stringify(source.data, null, 2)
        : '等待数据';
    }
    const r = state.radio;
    if (r) {
      const install = state.deployment || {};
      const probe = source?.data.probe;
      const fresh = source && source.age_seconds <= 3;
      const status = !source ? '等待游戏连接' : !fresh ? '遥测已中断' :
        '已连接 · ' + (source.data.car_count ?? '？') + ' 辆车 · ' + (r.tracking ? '正在监测离线比赛' :
        r.schema_version !== 3 ? '需要 schema 3 插件' : '等待有效的离线 AI 比赛');
      byId('status').textContent = status + ' · ' + r.voice;
      byId('plugin').textContent = (probe?.csp || install.version ? 'CSP ' + (probe?.csp || install.version) + ' · ' : '') +
        (install.message || '') + (!source && install.ok ? ' 进入离线比赛后应自动连接。若仍在等待，请检查 CM 的 CSP / Lua Apps 是否启用。' : '');
      const cars = fresh ? source.data.cars : [];
      const player = cars.find(car => car.id === 0);
      const missing = [];
      if (player && source.data.session?.type === 3) {
        const active = cars.filter(car => car.active !== false && car.connected !== false);
        if (active.some(car => ['active','connected','speed_kmh','look_xyz','position_xyz'].some(key => car[key] == null))) missing.push('并排判定');
        if (active.some(car => car.best_lap_ms == null || car.race_position == null)) missing.push('最快圈及名次');
        if (player.fuel_l == null) missing.push('低油量提醒');
      }
      byId('inputs').hidden = missing.length === 0;
      byId('inputs').textContent = '本场遥测缺少部分字段，可能影响' + missing.join('、') + '。';
      const hudState = source?.data.session?.menu ? probe?.pit_hud ?? probe?.hud : probe?.hud;
      const hudStatus = !fresh ? '等待游戏确认字幕接口' : !probe ? '游戏正在运行旧插件，请重启 AC' :
        ({waiting: '等待游戏画面回调', ready: '游戏画面回调已连接', drawn: '游戏已执行字幕绘制',
          unavailable: '当前 CSP 缺少字幕绘制接口，可使用电台语音', error: '游戏字幕绘制失败，可使用电台语音'}[hudState] || '等待插件确认');
      byId('hud-state').textContent = r.hud_enabled ? hudStatus : '已关闭';
      if (!byId('hud').disabled) byId('hud').checked = r.hud_enabled;
      byId('subtitle').textContent = r.subtitle;
      byId('mute').textContent = r.muted ? '恢复声音' : '静音';
      byId('events').textContent = r.events.map(e =>
        [e.at, e.event, e.stage, e.text, e.reason].filter(Boolean).join(' ')).join('\\n');
    }
  } catch (e) {
    byId('status').textContent = '查看器已断开';
  }
  setTimeout(refresh, 300);
}
document.querySelectorAll('button[data-action]').forEach(button => {
  button.addEventListener('click', () => fetch('/radio/' + button.dataset.action, {method: 'POST'}));
});
byId('hud').addEventListener('change', async event => {
  const input = event.target;
  input.disabled = true;
  const error = byId('settings-error');
  try {
    const response = await fetch(input.checked ? '/radio/hud-on' : '/radio/hud-off', {method: 'POST'});
    if (!response.ok) throw Error();
    error.hidden = true;
  } catch {
    input.checked = !input.checked;
    error.textContent = '字幕设置保存失败，请检查查看器及测试结果目录的写权限。';
    error.hidden = false;
  } finally { input.disabled = false; }
});
refresh();
</script></html>'''

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/':
            data, content = PAGE.encode('utf-8'), 'text/html; charset=utf-8'
        elif self.path == '/state':
            with lock:
                snapshot = {k: {'age_seconds': max(0, time.time() - v['received_epoch']), 'data': v['data']}
                            for k, v in state.items()}
            if radio is not None:
                snapshot['radio'] = radio.snapshot()
            snapshot['deployment'] = deployment
            if archive is not None and archive.error:
                snapshot['archive_error'] = archive.error
            snapshot['session_id'] = session
            data, content = json.dumps(snapshot, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8'
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header('Content-Type', content)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(data)))
        token = getattr(self.server, 'desktop_token', None)
        if self.path == '/state' and token and self.headers.get('X-Race-Viewer-Token') == token:
            self.send_header('X-Race-Viewer-Token', token)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path in ('/radio/test', '/radio/mute', '/radio/hud-on', '/radio/hud-off') and radio is not None:
            if self.headers.get('Origin') != 'http://127.0.0.1:18740':
                self.send_error(403)
                return
            try:
                radio.control(self.path.rsplit('/', 1)[1])
            except OSError:
                self.send_error(500, 'Unable to save radio setting')
                return
            self.send_response(204)
            self.end_headers()
            return
        if self.path != '/csp':
            self.send_error(404)
            return
        try:
            size = int(self.headers.get('Content-Length', '0'))
            if size <= 0 or size > 262144:
                raise ValueError('invalid size')
            accept(json.loads(self.rfile.read(size).decode('utf-8')))
        except (ValueError, UnicodeError, OSError) as exc:
            self.send_error(400, str(exc))
            return
        if radio is not None:
            snapshot = radio.snapshot()
            data = json.dumps({k: snapshot[k] for k in ('subtitle', 'hud_subtitle', 'pit_hud_subtitle')},
                              ensure_ascii=False).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, fmt, *args):
        pass

def reopen_existing_viewer():
    try:
        with urlopen(VIEWER_URL, timeout=1) as response:
            page = response.read(16384)
    except (OSError, HTTPException):
        return False
    if '<h1>AC V2.0 多车播报测试</h1>'.encode('utf-8') not in page:
        return False
    print(f'V2.0 查看器已在运行，正在打开 {VIEWER_URL}', flush=True)
    webbrowser.open(VIEWER_URL)
    return True

def main(desktop_token=None):
    global radio, deployment, session, archive
    try:
        server = ThreadingHTTPServer(('127.0.0.1', 18740), Handler)
    except OSError as exc:
        if exc.errno != errno.EADDRINUSE and getattr(exc, 'winerror', None) != 10048:
            raise
        if desktop_token is None and reopen_existing_viewer():
            return 0
        print('TCP 18740 已被占用，未找到正在运行的 V2.0 查看器。', file=sys.stderr, flush=True)
        return 1
    try:
        from v2_radio import Radio
        from probe_setup import prepare
        deployment = prepare()
        # Only the bound server can allocate a log ID. Even rapid restarts must
        # never append a second customer's telemetry to an earlier radio.
        OUT.mkdir(exist_ok=True)
        stamp = datetime.datetime.now()
        while True:
            session = stamp.strftime('%Y%m%d_%H%M%S')
            if (not any(OUT.glob('*_' + session + '.jsonl'))
                    and not any((ROOT.parent / 'data' / 'customers').glob('*/ac_races/' + session + '.json'))):
                break
            stamp += datetime.timedelta(seconds=1)
        owner = os.environ.get('RACING_COACH_V2_CUSTOMER') if desktop_token else None
        if owner:
            from race_archive import ArchiveWriter, RaceArchive
            customer_id, nickname = json.loads(owner)
            sys.path.append(str(ROOT.parent))
            from race_review import RaceReview
            review = RaceReview(ROOT.parent, customer_id, nickname)
            archive = ArchiveWriter(RaceArchive(ROOT.parent, customer_id, nickname, session, OUT, review.save))
        radio = Radio(OUT / ('radio_' + session + '.jsonl'))
    except Exception:
        server.server_close()
        raise
    server.desktop_token = desktop_token
    if desktop_token:
        def watch_desktop():
            sys.stdin.buffer.read(1)
            server.shutdown()

        threading.Thread(target=watch_desktop, daemon=True).start()
    else:
        print('本地查看器：http://127.0.0.1:18740/，关闭窗口停止。', flush=True)
        webbrowser.open(VIEWER_URL)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        radio.close()
        if archive is not None:
            with radio.lock:
                archive.close()
                if archive.error:
                    print(archive.error, file=sys.stderr, flush=True)
    return 0

if __name__ == '__main__':
    desktop_token = sys.argv[2] if len(sys.argv) == 3 and sys.argv[1] == '--desktop-child' else None
    raise SystemExit(main(desktop_token))
