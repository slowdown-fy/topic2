#!/usr/bin/env python3
"""P5 视频服务的端到端自测。需要 ffmpeg 在 PATH 里，并保证 8080 端口空闲。

会自己启动 service.py；MediaMTX 若没在运行也会按 mediamtx.yml 启动，结束后一并关闭。
浏览器做不了的事（真实解码）不在这里测；用 RTSP 读者模拟"已就绪的播放器"。

用法: python3 tests/smoke_test.py
"""
import json
import os
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = 'http://127.0.0.1:8080'
MTX_API = 'http://127.0.0.1:9997'
WHEP = 'http://127.0.0.1:8889/plaza001/whep'
RTSP_READ = 'rtsp://127.0.0.1:8554/plaza001'
OVERLAY_FILE = os.path.join(ROOT, 'data', 'overlays', '001.json')
SAMPLE_CORNERS = [[2350, 1680], [4260, 1750], [4190, 2860], [2280, 2780]]     # 任务书联调示例
CLIP_SECONDS = 10.0

results = []


def check(name, ok, detail=''):
    ok = bool(ok)
    results.append(ok)
    print('  %s  %s%s' % ('PASS' if ok else 'FAIL', name, '' if ok else '  <- %s' % (detail,)), flush=True)


def http(method, path, body=None, headers=None):
    req = urllib.request.Request(BASE + path, data=body, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read() or b'null')
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b'null')


def mtx(path):
    with urllib.request.urlopen(MTX_API + path, timeout=5) as r:
        return json.loads(r.read())


def wait_until(pred, timeout, step=0.2):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = pred()
        if value:
            return value
        time.sleep(step)
    return None


def state():
    return http('GET', '/api/overlay/001/status')[1]


def finished():
    s = state()
    return s if s.get('state') in ('ended', 'error') else None


def with_overlay(**changes):
    """临时改 overlays/001.json 的字段，返回恢复函数。"""
    with open(OVERLAY_FILE, encoding='utf8') as f:
        original = f.read()

    def restore():
        with open(OVERLAY_FILE, 'w', encoding='utf8') as f:
            f.write(original)

    data = json.loads(original)
    data.update(changes)
    with open(OVERLAY_FILE, 'w', encoding='utf8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    return restore


def main():
    procs, mtx_started = [], False
    service_log = open('/tmp/p5_service.log', 'w')
    try:
        try:
            mtx('/v3/paths/get/plaza001')
        except Exception:
            mtx_started = True
            procs.append(subprocess.Popen(['mediamtx', 'mediamtx.yml'], cwd=ROOT, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT))
            if not wait_until(lambda: _alive(MTX_API + '/v3/paths/get/plaza001'), 10):
                sys.exit('MediaMTX 没能启动')
        procs.append(subprocess.Popen([sys.executable, 'service.py'], cwd=ROOT, stdout=service_log, stderr=subprocess.STDOUT))
        if not wait_until(lambda: _alive(BASE + '/api/map'), 10):
            sys.exit('service.py 没能启动，日志见 /tmp/p5_service.log')
        run_checks()
    finally:
        for p in reversed(procs):
            p.send_signal(signal.SIGINT)
        for p in reversed(procs):
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        service_log.close()
    passed = sum(results)
    print('\n%d / %d 项通过' % (passed, len(results)))
    if not mtx_started:
        print('（MediaMTX 是原本就在运行的，没有关闭）')
    sys.exit(0 if passed == len(results) else 1)


def _alive(url):
    try:
        urllib.request.urlopen(url, timeout=2)
        return True
    except Exception:
        return False


def run_checks():
    print('== 接口 ==')
    st, m = http('GET', '/api/map')
    check('GET /api/map 返回底图信息', st == 200 and m.get('map_id') == 'plaza_sample_v1'
          and (m.get('width'), m.get('height')) == (10000, 8000)
          and m.get('url') == 'http://10.64.1.200:8080/static/plaza.jpg', (st, m))
    with urllib.request.urlopen(m['url'], timeout=10) as r:
        check('底图可以按返回的地址取到', r.status == 200 and r.headers.get_content_type() == 'image/jpeg' and int(r.headers['Content-Length']) > 0)
    st, ov = http('GET', '/api/overlay/001')
    check('GET /api/overlay/001 返回四角、播放地址、尺寸和时长', st == 200 and ov.get('corners_px') == SAMPLE_CORNERS
          and ov.get('corner_order') == ['A', 'B', 'C', 'D'] and ov.get('whep_url') == 'http://10.64.1.200:8889/plaza001/whep'
          and (ov.get('width'), ov.get('height')) == (1920, 1080) and abs(ov.get('duration', 0) - CLIP_SECONDS) < 0.1, (st, ov))
    st, body = http('GET', '/api/overlay/999')
    check('未发布的片段返回 404', st == 404 and body.get('error') == 'clip_not_found', (st, body))
    st, body = http('POST', '/api/map')
    check('用错方法返回 405', st == 405, (st, body))

    print('== 发布前核对 ==')
    restore = with_overlay(map_id='plaza_old_v0')
    st, body = http('GET', '/api/overlay/001')
    check('底图版本不符时拒绝发布（409 map_version_mismatch）', st == 409 and body.get('error') == 'map_version_mismatch'
          and body.get('map_id') == 'plaza_sample_v1' and body.get('overlay_map_id') == 'plaza_old_v0', (st, body))
    st, body = http('POST', '/api/overlay/001/play')
    check('版本不符时 play 也被拒绝', st == 409 and body.get('error') == 'map_version_mismatch', (st, body))
    restore()
    restore = with_overlay(width=1280)
    st, body = http('GET', '/api/overlay/001')
    check('成片宽度与登记不符时拒绝发布（409 clip_size_mismatch）', st == 409 and body.get('error') == 'clip_size_mismatch', (st, body))
    restore()

    print('== 播放时序 ==')
    st, body = http('POST', '/api/overlay/001/play')
    check('没有播放器时 play 被拒绝（409 player_not_ready）', st == 409 and body.get('error') == 'player_not_ready', (st, body))
    check('被拒绝后正片没有发出', mtx('/v3/paths/get/plaza001').get('online') is False)

    with open(os.path.join(ROOT, 'tests', 'offer.sdp'), 'rb') as f:
        req = urllib.request.Request(WHEP, data=f.read(), headers={'Content-Type': 'application/sdp'})
    with urllib.request.urlopen(req, timeout=5) as r:
        answer, location = r.read(), r.headers.get('Location')
    check('WHEP 播放地址可用：返回 201 和应答 SDP', r.status == 201 and b'profile-level-id=42e01f' in answer and location)
    st, body = http('POST', '/api/overlay/001/play')
    check('只发了 WHEP 请求、ICE 未连通时 play 仍被拒绝', st == 409 and body.get('error') == 'player_not_ready'
          and body.get('reason') == 'webrtc_handshaking', (st, body))
    req = urllib.request.Request(WHEP.replace('/whep', '') + location, method='DELETE')
    urllib.request.urlopen(req, timeout=5).read()
    wait_until(lambda: mtx('/v3/paths/get/plaza001').get('readerCount') == 0, 5)

    reader = subprocess.Popen(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-rtsp_transport', 'tcp',
                               '-i', RTSP_READ, '-t', '90', '-f', 'null', '-'],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    check('测试读者连上垫片流', bool(wait_until(lambda: mtx('/v3/paths/get/plaza001').get('readerCount') == 1, 10)))
    s = state()
    check('status 报告播放器已就绪', s.get('reader_ready') is True and s.get('state') == 'idle', s)

    st, body = http('POST', '/api/overlay/001/play')
    check('播放器就绪后 play 成功，从片头开始', st == 200 and body.get('state') == 'playing' and body.get('elapsed', 9) < 1.5, (st, body))
    check('MediaMTX 路径上线（正片在发）', bool(wait_until(lambda: mtx('/v3/paths/get/plaza001').get('online') is True, 5)))
    st, body = http('POST', '/api/overlay/001/play')
    check('播放中再 play 返回 409 already_playing', st == 409 and body.get('error') == 'already_playing', (st, body))
    time.sleep(2)
    s = state()
    check('已播时长在增长', s.get('state') == 'playing' and 1.5 <= s.get('elapsed', 0) <= 4, s)
    check('播完自动变为 ended', bool(wait_until(finished, 15)))
    s = state()
    check('ended 时已播时长约等于成片时长', s.get('state') == 'ended' and abs(s.get('elapsed', 0) - CLIP_SECONDS) < 0.6, s)
    p = mtx('/v3/paths/get/plaza001')
    check('播完后回到垫片（online=false），播放器连接保持', p.get('online') is False and p.get('readerCount') == 1 and reader.poll() is None, p)

    st, body = http('POST', '/api/overlay/001/replay')
    check('replay 从片头重新开始', st == 200 and body.get('state') == 'playing' and body.get('elapsed', 9) < 1.5
          and bool(wait_until(lambda: mtx('/v3/paths/get/plaza001').get('online') is True, 5)), (st, body))
    time.sleep(3)
    st, body = http('POST', '/api/overlay/001/stop')
    check('stop 后状态为 stopped，已播时长小于成片时长', st == 200 and body.get('state') == 'stopped' and body.get('elapsed', 99) < 8, (st, body))
    check('stop 后回到垫片', bool(wait_until(lambda: mtx('/v3/paths/get/plaza001').get('online') is False, 5)))
    st, body = http('POST', '/api/overlay/001/stop')
    check('没有在播放时 stop 不报错', st == 200, (st, body))

    reader.send_signal(signal.SIGINT)
    try:
        reader.wait(timeout=5)
    except subprocess.TimeoutExpired:
        reader.kill()


if __name__ == '__main__':
    main()
