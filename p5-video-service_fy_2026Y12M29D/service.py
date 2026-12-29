#!/usr/bin/env python3
"""P5 视频服务：底图与叠加元数据接口，以及录像回放的播放控制。只依赖 Python 标准库。

用法:
    python3 service.py [service.json]

接口（任务书「建议接口与分工」）:
    GET  /api/map                        底图地址、map_id、宽高，读 data/map.json
    GET  /api/overlay/<片段编号>          corners_px、whep_url、成片尺寸和时长
    POST /api/overlay/<片段编号>/play     播放器就绪后，从片头发送正片
    POST /api/overlay/<片段编号>/stop     停止发送
    POST /api/overlay/<片段编号>/replay   先停，再从片头发送
    GET  /api/overlay/<片段编号>/status   状态、已播时长、播放器是否就绪
    GET  /static/<文件名>                 底图等静态文件

播放时序（任务书：先让播放器准备就绪，再从片头发送 10 秒正片）:
    MediaMTX 里该路径始终可用（alwaysAvailable），播放器连上后先收垫片。
    play 会先确认确实有播放器连好了才启动 FFmpeg，否则返回 409 player_not_ready，
    正片一个字节都不发，下次仍然从片头开始。
"""
import argparse
import json
import mimetypes
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
DEFAULTS = {
    'host': '0.0.0.0',
    'port': 8080,
    'public_base': '',            # 浏览器访问本服务用的地址，用来拼底图的绝对地址；留空则按请求的 Host 拼
    'webrtc_base': '',            # MediaMTX 的 WebRTC HTTP 地址，如 http://10.64.1.200:8889
    'mediamtx_api': 'http://127.0.0.1:9997',
    'rtsp_publish': 'rtsp://127.0.0.1:8554',
    'data_dir': 'data',           # 相对路径以配置文件所在目录为准
    'require_reader': True,       # 没有就绪的播放器时是否拒绝发片
}
CORNER_ORDER = ['A', 'B', 'C', 'D']     # 视频画面的左上、右上、右下、左下
PATH_PREFIX = 'plaza'                   # MediaMTX 路径名 = plaza + 片段编号，须与 mediamtx.yml 一致
CLIP_ID = re.compile(r'[A-Za-z0-9_-]+')

FFMPEG = shutil.which('ffmpeg')
FFPROBE = shutil.which('ffprobe')
_PROBE_CACHE = {}


def log(fmt, *args):
    print(time.strftime('%H:%M:%S'), fmt % args if args else fmt, flush=True)


class ApiError(Exception):
    def __init__(self, status, code, message, extra=None):
        super().__init__(message)
        self.status, self.code, self.message, self.extra = status, code, message, extra or {}


def read_json(path):
    with open(path, encoding='utf8') as f:
        return json.load(f)


def probe_video(path):
    """用 ffprobe 读成片的实际参数，按文件修改时间缓存。"""
    key = (os.path.getmtime(path), os.path.getsize(path))
    hit = _PROBE_CACHE.get(path)
    if hit and hit[0] == key:
        return hit[1]
    out = subprocess.run([FFPROBE, '-v', 'error', '-select_streams', 'v:0',
                          '-show_entries', 'stream=codec_name,profile,pix_fmt,width,height,has_b_frames',
                          '-show_entries', 'format=duration', '-of', 'json', path],
                         capture_output=True, text=True)
    if out.returncode != 0:
        raise ApiError(409, 'clip_unreadable', 'ffprobe 读不了成片：%s' % out.stderr.strip()[-200:])
    data = json.loads(out.stdout)
    if not data.get('streams'):
        raise ApiError(409, 'clip_no_video', '成片里没有视频轨')
    s = data['streams'][0]
    info = {'codec': s.get('codec_name'), 'profile': s.get('profile'), 'pix_fmt': s.get('pix_fmt'),
            'width': int(s.get('width') or 0), 'height': int(s.get('height') or 0),
            'has_b_frames': int(s.get('has_b_frames') or 0),
            'duration': float(data.get('format', {}).get('duration') or 0)}
    _PROBE_CACHE[path] = (key, info)
    return info


def webrtc_compatible(info):
    """浏览器经 WebRTC 读 H.264 的硬性条件：无 B 帧、yuv420p、宽高为偶数。"""
    return (info['codec'] == 'h264' and info['has_b_frames'] == 0 and info['pix_fmt'] == 'yuv420p'
            and info['width'] % 2 == 0 and info['height'] % 2 == 0)


def mtx_get(api_base, path, params=None):
    """MediaMTX 控制 API 的 GET；404 返回 None，连不上抛 503。"""
    url = api_base.rstrip('/') + path + ('?' + urllib.parse.urlencode(params) if params else '')
    try:
        with urllib.request.urlopen(url, timeout=3) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise ApiError(503, 'mediamtx_unreachable', 'MediaMTX 控制 API 返回 %d' % e.code)
    except (urllib.error.URLError, ValueError, OSError) as e:
        raise ApiError(503, 'mediamtx_unreachable', '连不上 MediaMTX 控制 API，请确认 mediamtx 已启动（%s）' % e)


def reader_status(cfg, path_name):
    """是否有已就绪的播放器。返回 (就绪, 说明, 读者数)。

    WHEP 请求一发出 readerCount 就会加一，但那时 ICE 可能还没连通，所以不能只看读者数：
    要么有一个完成了握手的 WebRTC 会话，要么有非 WebRTC 的读者（比如自测用的 RTSP 读者）。
    """
    info = mtx_get(cfg['mediamtx_api'], '/v3/paths/get/' + path_name)
    if info is None:
        return False, 'path_missing', 0
    count = int(info.get('readerCount') or 0)
    sessions = mtx_get(cfg['mediamtx_api'], '/v3/webrtc/sessions/list', {'path': path_name}) or {}
    webrtc = [s for s in sessions.get('items', []) if s.get('path') == path_name]
    if any(s.get('peerConnectionEstablished') for s in webrtc) or count - len(webrtc) >= 1:
        return True, 'ok', count
    return False, ('no_reader' if count == 0 else 'webrtc_handshaking'), count


class Player:
    """同一时间只发布一个片段。状态：idle → playing → ended / stopped / error。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.Lock()
        self.proc = None
        self.state = 'idle'
        self.clip_id = None
        self.map_id = None
        self.duration = 0.0
        self.started_at = None
        self.ended_at = None
        self.last_error = None
        self.recent_log = deque(maxlen=20)

    def play(self, overlay, clip_path):
        path_name = overlay['path_name']
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                raise ApiError(409, 'already_playing', '片段 %s 正在播放，要从头重播请用 replay' % self.clip_id)
            if self.cfg['require_reader']:
                ready, reason, count = reader_status(self.cfg, path_name)
                if not ready:
                    raise ApiError(409, 'player_not_ready', '没有已连接的播放器，正片未发送',
                                   {'reason': reason, 'reader_count': count})
            cmd = [FFMPEG, '-hide_banner', '-nostdin', '-loglevel', 'error', '-re', '-i', clip_path,
                   '-c', 'copy', '-f', 'rtsp', '-rtsp_transport', 'tcp',
                   self.cfg['rtsp_publish'].rstrip('/') + '/' + path_name]
            self.proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
            self.state, self.clip_id, self.map_id = 'playing', overlay['clip_id'], overlay['map_id']
            self.duration, self.started_at, self.ended_at, self.last_error = overlay['duration'], time.time(), None, None
        log('片段 %s 开始发送（%.1f 秒）', overlay['clip_id'], overlay['duration'])
        threading.Thread(target=self._watch, args=(self.proc,), daemon=True).start()

    def _watch(self, proc):
        """等 FFmpeg 退出：退出码 0 是正常播完，否则记为 error（例如成片文件中途被删）。"""
        for line in proc.stderr:
            self.recent_log.append(line.rstrip())
        code = proc.wait()
        with self.lock:
            self.ended_at = time.time()
            if self.state == 'playing':
                self.state = 'ended' if code == 0 else 'error'
                self.last_error = None if code == 0 else 'FFmpeg 以退出码 %d 结束' % code
        log('片段 %s 结束：%s%s', self.clip_id, self.state, '' if code == 0 else '（退出码 %d）' % code)

    def stop(self):
        with self.lock:
            proc, playing = self.proc, self.proc is not None and self.proc.poll() is None
            if playing:
                self.state, self.ended_at = 'stopped', time.time()
        if playing:
            proc.send_signal(signal.SIGINT)
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            log('片段 %s 已停止', self.clip_id)
        return self.state

    def status(self, cfg, clip_id):
        """查询某一片段。注意播放器同一时间只发一个片段，state 始终是当前片段的状态。"""
        ready, reason, count = reader_status(cfg, PATH_PREFIX + clip_id)
        with self.lock:
            now = time.time()
            elapsed = 0.0 if self.started_at is None else (self.ended_at or now) - self.started_at
            return {'state': self.state, 'clip_id': self.clip_id, 'map_id': self.map_id,
                    'duration': self.duration, 'elapsed': round(min(elapsed, self.duration), 3),
                    'reader_ready': ready, 'reader_reason': reason, 'reader_count': count,
                    'error': self.last_error}


def load_overlay(cfg, clip_id, host):
    """读片段的元数据并做发布前核对（任务书：核对编号与尺寸后发布）。
    返回 (给网页的数据, 成片文件路径)；核对不通过抛 409。"""
    if not CLIP_ID.fullmatch(clip_id):
        raise ApiError(404, 'clip_not_found', '片段编号只能是字母、数字、- 和 _')
    data_dir = cfg['data_dir']
    path = os.path.join(data_dir, 'overlays', clip_id + '.json')
    if not os.path.exists(path):
        raise ApiError(404, 'clip_not_found', '片段 %s 还没有发布' % clip_id)
    ov = read_json(path)
    if ov.get('clip_id') != clip_id:
        raise ApiError(409, 'clip_id_mismatch', '编号与文件名不一致',
                       {'file': clip_id, 'clip_id': ov.get('clip_id')})

    map_path = os.path.join(data_dir, 'map.json')
    if not os.path.exists(map_path):
        raise ApiError(409, 'map_not_published', '底图还没有发布（缺 map.json）')
    cur_map = read_json(map_path)
    if ov.get('map_id') != cur_map.get('map_id'):
        raise ApiError(409, 'map_version_mismatch', '四角是对着另一个底图版本算的，停止覆盖',
                       {'map_id': cur_map.get('map_id'), 'overlay_map_id': ov.get('map_id')})

    corners = ov.get('corners_px')
    if (not isinstance(corners, list) or len(corners) != 4
            or any(not isinstance(p, list) or len(p) != 2 or not all(isinstance(v, (int, float)) for v in p) for p in corners)):
        raise ApiError(409, 'invalid_corners', 'corners_px 必须是 A、B、C、D 四个 [x, y]')

    clip_path = os.path.join(data_dir, 'clips', ov.get('video') or clip_id + '.mp4')
    if not os.path.exists(clip_path):
        raise ApiError(409, 'clip_missing', '成片文件不存在：%s' % clip_path)
    info = probe_video(clip_path)
    if not webrtc_compatible(info):
        raise ApiError(409, 'clip_not_webrtc_compatible', '成片不能直接用于 WebRTC，请先用 prepare_clip.py 处理',
                       {'codec': info['codec'], 'profile': info['profile'], 'pix_fmt': info['pix_fmt'],
                        'has_b_frames': info['has_b_frames']})
    for key in ('width', 'height'):
        if key in ov and int(ov[key]) != info[key]:
            raise ApiError(409, 'clip_size_mismatch', '成片实际%s与登记的不一致' % ('宽度' if key == 'width' else '高度'),
                           {'declared': int(ov[key]), 'actual': info[key]})
    if 'duration' in ov and abs(float(ov['duration']) - info['duration']) > 0.5:
        log('提示：片段 %s 登记时长 %.2f 秒，实际 %.2f 秒，以实际为准', clip_id, float(ov['duration']), info['duration'])

    return {'clip_id': clip_id, 'map_id': ov['map_id'], 'path_name': PATH_PREFIX + clip_id,
            'whep_url': cfg['webrtc_base'].rstrip('/') + '/' + PATH_PREFIX + clip_id + '/whep',
            'width': info['width'], 'height': info['height'], 'duration': round(info['duration'], 3),
            'corners_px': corners, 'corner_order': CORNER_ORDER}, clip_path


def get_map(cfg, host):
    path = os.path.join(cfg['data_dir'], 'map.json')
    if not os.path.exists(path):
        raise ApiError(404, 'map_not_published', '底图还没有发布（缺 map.json）')
    m = read_json(path)
    url = m.get('url') or ''
    if not url.startswith('http'):
        url = (cfg['public_base'] or 'http://' + (host or '127.0.0.1')) + '/static/' + url.lstrip('/')
    return {'map_id': m.get('map_id'), 'url': url, 'width': m.get('width'), 'height': m.get('height')}


class Handler(BaseHTTPRequestHandler):
    server_version = 'p5-video-service/1.0'
    cfg = None
    player = None

    def log_message(self, fmt, *args):      # 默认实现写到 stderr，这里统一到 stdout
        pass

    def cors(self):
        self.send_header('Access-Control-Allow-Origin', '*')
        self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        self.send_header('Access-Control-Allow-Headers', 'Content-Type')

    def send_json(self, body, status=200):
        data = json.dumps(body, ensure_ascii=False).encode('utf8')
        self.send_response(status)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.cors()
        self.end_headers()
        self.wfile.write(data)
        log('%s %s -> %d %s', self.command, self.path, status, body.get('error') or body.get('state') or 'ok')

    def send_static(self, name):
        path = os.path.join(self.cfg['data_dir'], name)
        if not os.path.isfile(path):
            raise ApiError(404, 'not_found', '没有这个文件：%s' % name)
        size = os.path.getsize(path)
        self.send_response(200)
        self.send_header('Content-Type', mimetypes.guess_type(name)[0] or 'application/octet-stream')
        self.send_header('Content-Length', str(size))
        self.cors()
        self.end_headers()
        with open(path, 'rb') as f:
            shutil.copyfileobj(f, self.wfile)
        log('GET /static/%s -> 200 (%d 字节)', name, size)

    def do_GET(self):
        self.route('GET')

    def do_POST(self):
        self.route('POST')

    def do_OPTIONS(self):
        self.send_response(204)
        self.cors()
        self.end_headers()

    def route(self, method):
        path = urllib.parse.urlsplit(self.path).path
        host = self.headers.get('Host')
        rules = [
            ('GET', r'/api/map', lambda m: self.send_json(get_map(self.cfg, host))),
            ('GET', r'/api/overlay/([A-Za-z0-9_-]+)',
             lambda m: self.send_json(load_overlay(self.cfg, m.group(1), host)[0])),
            ('POST', r'/api/overlay/([A-Za-z0-9_-]+)/(play|stop|replay)',
             lambda m: self.send_json(self.control(m.group(1), m.group(2)))),
            ('GET', r'/api/overlay/([A-Za-z0-9_-]+)/status',
             lambda m: self.send_json(self.player.status(self.cfg, m.group(1)))),
            ('GET', r'/static/([^/]+)', lambda m: self.send_static(m.group(1))),
        ]
        try:
            known = False
            for m_method, pattern, func in rules:
                m = re.fullmatch(pattern, path)
                if m:
                    known = True
                    if m_method == method:
                        return func(m)
            raise ApiError(405 if known else 404, 'method_not_allowed' if known else 'not_found',
                           '没有这个接口：%s %s' % (method, path))
        except ApiError as e:
            body = {'error': e.code, 'message': e.message}
            body.update(e.extra)
            self.send_json(body, e.status)
        except OSError as e:                 # 多半是浏览器中途断开
            log('%s %s -> 连接中断：%s', method, path, e)
        except Exception as e:
            log('内部错误：%r', e)
            self.send_json({'error': 'internal', 'message': str(e)}, 500)

    def control(self, clip_id, action):
        if action == 'stop':
            self.player.stop()
        else:
            if action == 'replay':
                self.player.stop()
            overlay, clip_path = load_overlay(self.cfg, clip_id, self.headers.get('Host'))
            self.player.play(overlay, clip_path)
        return self.player.status(self.cfg, clip_id)


def main():
    ap = argparse.ArgumentParser(description='P5 视频服务')
    ap.add_argument('config', nargs='?', default=os.path.join(ROOT, 'service.json'), help='JSON 配置文件')
    args = ap.parse_args()
    cfg = dict(DEFAULTS)
    if os.path.exists(args.config):
        cfg.update(read_json(args.config))
    else:
        log('找不到配置文件 %s，全部使用默认值', args.config)
    if not os.path.isabs(cfg['data_dir']):
        cfg['data_dir'] = os.path.join(os.path.dirname(os.path.abspath(args.config)), cfg['data_dir'])

    for name, tool in (('ffmpeg', FFMPEG), ('ffprobe', FFPROBE)):
        if not tool:
            sys.exit('%s 不在 PATH 里，无法发片（这台机器装在 ~/.local/bin）' % name)

    Handler.cfg, Handler.player = cfg, Player(cfg)
    srv = ThreadingHTTPServer((cfg['host'], cfg['port']), Handler)
    log('P5 视频服务已启动：http://%s:%d  （数据目录 %s）', cfg['host'], cfg['port'], cfg['data_dir'])
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        Handler.player.stop()
        srv.server_close()


if __name__ == '__main__':
    main()
