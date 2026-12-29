#!/usr/bin/env python3
"""把 P4 交来的成片整理成可以直接发布的形式，并截出垫片。

用法: python3 prepare_clip.py <成片.mp4> <片段编号>

产出（都在 data/clips/ 下）:
    <编号>.mp4        H.264、无 B 帧、yuv420p、无音轨。成片已兼容时只转封装，否则转成 Baseline
    <编号>_idle.mp4   成片开头的 3 帧，MediaMTX 在没有发布端时循环播放它

结束时打印成片的实际宽高和时长，用来填写 data/overlays/<编号>.json。
四角坐标由 P4 提供，本脚本不改它。
"""
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
CLIPS = os.path.join(ROOT, 'data', 'clips')
CLIP_ID = re.compile(r'[A-Za-z0-9_-]+')
TRANSCODE = ['-c:v', 'libx264', '-profile:v', 'baseline', '-bf', '0', '-pix_fmt', 'yuv420p',
             '-vf', 'crop=trunc(iw/2)*2:trunc(ih/2)*2',      # yuv420p 要求宽高是偶数
             '-preset', 'veryfast', '-crf', '18']


def probe(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0',
                          '-show_entries', 'stream=codec_name,profile,pix_fmt,width,height,has_b_frames',
                          '-show_entries', 'format=duration', '-of', 'json', path],
                         capture_output=True, text=True)
    if out.returncode != 0:
        sys.exit('ffprobe 读不了 %s：%s' % (path, out.stderr.strip()[-300:]))
    data = json.loads(out.stdout)
    if not data.get('streams'):
        sys.exit('%s 里没有视频轨' % path)
    s = data['streams'][0]
    return {'codec': s.get('codec_name'), 'profile': s.get('profile'), 'pix_fmt': s.get('pix_fmt'),
            'width': int(s['width']), 'height': int(s['height']),
            'has_b_frames': int(s.get('has_b_frames') or 0),
            'duration': round(float(data['format'].get('duration') or 0), 3)}


def compatible(info):
    """浏览器经 WebRTC 读 H.264 的硬性条件：无 B 帧、yuv420p、宽高为偶数。"""
    return (info['codec'] == 'h264' and info['has_b_frames'] == 0 and info['pix_fmt'] == 'yuv420p'
            and info['width'] % 2 == 0 and info['height'] % 2 == 0)


def ffmpeg(args):
    cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-y'] + args
    if subprocess.run(cmd).returncode != 0:
        sys.exit('命令失败：%s' % ' '.join(cmd))


def main():
    if len(sys.argv) != 3 or not CLIP_ID.fullmatch(sys.argv[2]):
        sys.exit('用法: python3 prepare_clip.py <成片.mp4> <片段编号>')
    src, clip_id = sys.argv[1], sys.argv[2]
    if not os.path.isfile(src):
        sys.exit('找不到成片：%s' % src)
    os.makedirs(CLIPS, exist_ok=True)
    out = os.path.join(CLIPS, clip_id + '.mp4')
    idle = os.path.join(CLIPS, clip_id + '_idle.mp4')

    before = probe(src)
    if compatible(before):
        mode, video = '转封装（成片已兼容）', ['-c:v', 'copy']
    else:
        mode, video = '转码（成片不兼容：%s, %s, B 帧 %d, %s）' % (
            before['codec'], before['profile'], before['has_b_frames'], before['pix_fmt']), TRANSCODE
    ffmpeg(['-i', src] + video + ['-an', '-movflags', '+faststart', out])     # -an：去掉音轨
    ffmpeg(['-i', out, '-t', '0.1', '-c', 'copy', idle])

    after = probe(out)
    if not compatible(after):
        sys.exit('处理后的成片仍不兼容，请检查：%s' % after)
    print('处理方式：%s' % mode)
    print('成片：%s' % out)
    print('垫片：%s' % idle)
    print('请把下面的宽高和时长填进 data/overlays/%s.json（四角用 P4 给的坐标）：' % clip_id)
    print(json.dumps({'clip_id': clip_id, 'video': os.path.basename(out),
                      'width': after['width'], 'height': after['height'], 'duration': after['duration']},
                     ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
