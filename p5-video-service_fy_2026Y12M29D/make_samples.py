#!/usr/bin/env python3
"""生成联调样例：10 秒示例视频、垫片、占位底图、map.json 和 overlay.json。

数值全部取自任务书：视频 1920x1080，底图 10000x8000，四角为联调示例表里的像素坐标。
P2、P4 的真实素材到位后，用它们的文件替换 data/ 下对应文件即可，接口不变。

用法: python3 make_samples.py     （需要 ffmpeg 在 PATH 里）
"""
import json
import os
import struct
import subprocess
import sys
import zlib

ROOT = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(ROOT, 'data')
CLIPS = os.path.join(DATA, 'clips')
OVERLAYS = os.path.join(DATA, 'overlays')

MAP_ID = 'plaza_sample_v1'
MAP_W, MAP_H = 10000, 8000
CLIP_ID = '001'
CLIP_W, CLIP_H, CLIP_FPS, CLIP_SECONDS = 1920, 1080, 30, 10
# 任务书「联调示例」表：A 左上、B 右上、C 右下、D 左下，单位是底图像素
CORNERS_PX = [[2350, 1680], [4260, 1750], [4190, 2860], [2280, 2780]]


def run(cmd, **kw):
    subprocess.run(cmd, check=True, **kw)


def make_clip():
    os.makedirs(CLIPS, exist_ok=True)
    clip = os.path.join(CLIPS, CLIP_ID + '.mp4')
    idle = os.path.join(CLIPS, CLIP_ID + '_idle.mp4')
    # 示例视频按任务书要求编码：H.264、无 B 帧、yuv420p，不带音轨
    run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y',
         '-f', 'lavfi', '-i', 'testsrc2=size=%dx%d:rate=%d' % (CLIP_W, CLIP_H, CLIP_FPS),
         '-t', str(CLIP_SECONDS), '-c:v', 'libx264', '-profile:v', 'baseline', '-bf', '0',
         '-pix_fmt', 'yuv420p', '-preset', 'veryfast', '-crf', '20', '-g', str(CLIP_FPS), '-an', clip])
    # 垫片取成片开头的 3 帧，流复制，编码参数与正片完全一致
    run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-i', clip, '-t', '0.1', '-c', 'copy', idle])
    print('示例视频:', clip)
    print('垫片    :', idle)


def png_bytes(w, h, rgb):
    """把 w*h*3 的 RGB 字节流封装成 PNG（只用标准库）。"""
    stride = w * 3
    raw = bytearray()
    for y in range(h):
        raw.append(0)                              # 每行的过滤类型：不过滤
        raw += rgb[y * stride:(y + 1) * stride]

    def chunk(kind, body):
        return struct.pack('>I', len(body)) + kind + body + struct.pack('>I', zlib.crc32(kind + body))

    ihdr = struct.pack('>IIBBBBB', w, h, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr)
            + chunk(b'IDAT', zlib.compress(bytes(raw), 1)) + chunk(b'IEND', b''))


def make_map():
    """占位底图：深色底 + 500 像素网格 + 用示例四角画出的斜四边形。
    P6 可以用它核对叠加是否落在四边形里。"""
    w, h = MAP_W, MAP_H
    buf = bytearray(bytes((52, 66, 56)) * (w * h))
    stride = w * 3

    def put(x, y, color):
        i = (y * w + x) * 3
        buf[i:i + 3] = color

    grid = bytes((150, 158, 148))
    for y in range(0, h, 500):                     # 横线：整行写入
        for dy in (0, 1):
            if y + dy < h:
                buf[(y + dy) * stride:(y + dy + 1) * stride] = grid * w
    for x in range(0, w, 500):                     # 竖线：每行写 2 个像素
        for dx in (0, 1):
            if x + dx < w:
                for y in range(h):
                    put(x + dx, y, grid)

    line = bytes((255, 236, 92))
    pts = [(x, y) for x, y in CORNERS_PX]
    for (x0, y0), (x1, y1) in zip(pts, pts[1:] + pts[:1]):
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = 1 if x0 < x1 else -1, 1 if y0 < y1 else -1
        err = dx + dy
        x, y = x0, y0
        while True:                                # Bresenham 直线，加粗到 5 像素
            for ox in range(-2, 3):
                for oy in range(-2, 3):
                    put(x + ox, y + oy, line)
            if (x, y) == (x1, y1):
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x += sx
            if e2 <= dx:
                err += dx
                y += sy

    corner = bytes((236, 80, 80))
    for x, y in pts:                                # 四个角点画 21x21 的方块
        for oy in range(-10, 11):
            for ox in range(-10, 11):
                put(x + ox, y + oy, corner)

    jpg = os.path.join(DATA, 'plaza.jpg')
    run(['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y', '-f', 'image2pipe', '-i', 'pipe:0',
         '-frames:v', '1', '-q:v', '3', jpg], input=png_bytes(w, h, buf))
    print('占位底图:', jpg)


def write_json():
    os.makedirs(OVERLAYS, exist_ok=True)
    with open(os.path.join(DATA, 'map.json'), 'w', encoding='utf8') as f:
        json.dump({'map_id': MAP_ID, 'url': 'plaza.jpg', 'width': MAP_W, 'height': MAP_H},
                  f, ensure_ascii=False, indent=2)
    # 四角来自 P4；宽高和时长是成片的实际参数，发布前会用 ffprobe 核对
    with open(os.path.join(OVERLAYS, CLIP_ID + '.json'), 'w', encoding='utf8') as f:
        json.dump({'clip_id': CLIP_ID, 'map_id': MAP_ID, 'video': CLIP_ID + '.mp4',
                   'width': CLIP_W, 'height': CLIP_H, 'duration': float(CLIP_SECONDS),
                   'corners_px': CORNERS_PX}, f, ensure_ascii=False, indent=2)
    print('map.json / overlays/%s.json 已写入' % CLIP_ID)


if __name__ == '__main__':
    os.makedirs(DATA, exist_ok=True)
    try:
        make_clip()
        make_map()
        write_json()
    except FileNotFoundError as e:
        sys.exit('找不到 %s，请确认 ffmpeg 在 PATH 里' % e.filename)
    except subprocess.CalledProcessError as e:
        sys.exit('命令失败（退出码 %d）：%s' % (e.returncode, ' '.join(e.cmd)))
