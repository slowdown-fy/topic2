# P5 视频服务

「广场航拍拼接与局部视频更新」课题里 P5（编码与流媒体服务）的交付，负责人方影、许焕。

把 P4 交来的 10 秒校正视频发布成网页能播的 WebRTC 流，并向 P6 提供底图、四角坐标和播放控制接口。

## 和任务书的对应

| 任务书要求 | 在哪里 |
|---|---|
| 用 FFmpeg 发布无 B 帧的 H.264 局部视频，已兼容的视频可直接转封装 | `prepare_clip.py` |
| 按 MediaMTX 的浏览器接入说明提供 WebRTC 播放地址 | `mediamtx.yml`，地址由 `service.py` 以 `whep_url` 给出 |
| `GET /api/map`、`GET /api/overlay/001`、播放控制与状态 | `service.py` |
| 核对编号与尺寸后发布固定四角和播放地址 | `service.py` 的发布前核对 |
| 先让播放器准备就绪，再从片头发送 10 秒正片；每次重播都从片头开始 | `service.py` 加 `mediamtx.yml` 里的 `alwaysAvailable` |

## 运行

需要 `ffmpeg` 和 `mediamtx` 在 PATH 里。本机（topic2-gpu，10.64.1.200）装在 `~/.local/bin`，新开的终端会自动带上。

```bash
cd p5-video-service
python3 make_samples.py     # 只在第一次：生成联调样例
mediamtx mediamtx.yml       # 终端 1：流服务器
python3 service.py          # 终端 2：接口服务
```

起来的地址：

| 用途 | 地址 |
|---|---|
| 接口 | `http://10.64.1.200:8080/api/map`、`/api/overlay/001` |
| WebRTC 播放地址（P6 用） | `http://10.64.1.200:8889/plaza001/whep` |
| 浏览器快速验证 | `http://10.64.1.200:8889/plaza001/`，MediaMTX 自带的播放页，连上后显示片头定格 |

用到的端口：8080/TCP（接口）、8889/TCP（信令）、8189/UDP（媒体流）。浏览器要能访问到后两个。

## 接口

| 接口 | 返回 |
|---|---|
| `GET /api/map` | `map_id`、`url`、`width`、`height` |
| `GET /api/overlay/001` | `clip_id`、`map_id`、`corners_px`、`corner_order`、`whep_url`、`width`、`height`、`duration` |
| `POST /api/overlay/001/play` | 从片头开始发送，返回当前状态 |
| `POST /api/overlay/001/stop` | 停止发送 |
| `POST /api/overlay/001/replay` | 先停，再从片头发送 |
| `GET /api/overlay/001/status` | `state`、`elapsed`、`reader_ready` 等 |
| `GET /static/<文件名>` | 底图等静态文件 |

`corners_px` 按 A、B、C、D 排列，对应视频画面的左上、右上、右下、左下，坐标是底图原图像素，保留浮点不取舍。

出错时统一返回 `{"error": "代码", "message": "说明"}`：

| HTTP | `error` | 含义 |
|---|---|---|
| 404 | `clip_not_found` | 片段还没发布 |
| 409 | `player_not_ready` | 没有已连接的播放器，正片没有发出 |
| 409 | `already_playing` | 正在播放，要用 `replay` |
| 409 | `map_version_mismatch` | 四角是对着另一个底图版本算的 |
| 409 | `clip_size_mismatch` | 成片实际宽高和登记的不一致 |
| 409 | `clip_not_webrtc_compatible` | 成片带 B 帧或不是 yuv420p，先用 `prepare_clip.py` 处理 |
| 503 | `mediamtx_unreachable` | MediaMTX 没在运行 |

## 播放时序（给 P6）

1. `GET /api/overlay/001`，用 `whep_url` 建 WebRTC 连接。这时收到的是片头定格，视频层先不显示。
2. 等播放器真正收到画面后再 `POST /play`。服务端会再核对一次，没有就绪的播放器就返回 409，正片一个字节都不发。
3. 状态变成 `playing` 后显示视频层，按 `corners_px` 做透视映射。
4. 轮询 `GET /status`。`state` 为 `ended`、`stopped` 或 `error` 时撤掉视频层，恢复 JPG；`error` 时把 `message` 显示出来。
5. 重播用 `POST /replay`。连接一直保持着，不用重新连。
6. `GET /api/overlay/001` 返回 409 `map_version_mismatch` 时不要叠加，保留 JPG 并提示原因。

判断「播放器就绪」不能只看 MediaMTX 的读者数：WHEP 请求一发出读者数就加一，但那时 ICE 可能还没连通，现在发片会丢开头。服务端检查的是 WebRTC 会话是否完成了握手。

## 换成真实素材

1. P4 的成片：`python3 prepare_clip.py corrected.mp4 001`。兼容就只转封装，不兼容会转成 Baseline。按脚本打印的宽高和时长填 `data/overlays/001.json`，四角用 P4 给的坐标。
2. P2 的底图：替换 `data/plaza.jpg` 和 `data/map.json`，`map_id` 换成新版本号。
3. 底图重新裁剪或缩放后，`map_id` 必须变。旧片段的四角会因版本不符被拒绝发布。
4. 新增片段：加 `data/overlays/<编号>.json` 和 `data/clips/<编号>.mp4`，并在 `mediamtx.yml` 里加一段 `plaza<编号>` 的路径。

## 联调准备（给 P1）

P5 这边的东西已经可以直接跑，联调前需要凑齐：

- P2 的 `plaza.jpg` 和 `map.json`，按「换成真实素材」替换。
- P4 的 `corrected.mp4` 和成片四角，用 `prepare_clip.py` 处理后填 `data/overlays/001.json`。
- P6 的网页，按上面「播放时序」接入。
- 运行的机器上要有 `ffmpeg` 和 `mediamtx`，浏览器要能访问 8889/TCP 和 8189/UDP。

对应任务书里由 P5 执行、P6 复核的验收项「播放与重播」，检查三条：

1. 10 秒画面首尾完整。
2. 重播从头开始。
3. 结束或断流后恢复 JPG。

「异常处理」一项里和 P5 相关的是底图版本错误：把 `map.json` 的 `map_id` 改掉，`GET /api/overlay/001` 会返回 409 `map_version_mismatch`，网页应停止覆盖并显示原因。

## 自测

```bash
python3 tests/smoke_test.py
```

25 项，覆盖接口、发布前核对和完整播放时序（拒绝未就绪的播放器、播放、播完、重播、停止）。脚本会自己启动 `service.py`，MediaMTX 没在运行时也会一起启动并关闭。

没用浏览器测真实解码，这一步要和 P6 联调。脚本用 RTSP 读者代替浏览器里的播放器。

## 文件

| 文件 | 作用 |
|---|---|
| `service.py` | 接口和播放控制，只用 Python 标准库 |
| `prepare_clip.py` | 处理 P4 的成片：判断能否直接转封装，并截垫片 |
| `make_samples.py` | 生成联调样例：10 秒示例视频、垫片、占位底图、示例坐标 |
| `mediamtx.yml` | MediaMTX 配置 |
| `service.json` | 接口服务的地址、端口等配置 |
| `tests/smoke_test.py` | 端到端自测 |
| `data/` | `map.json`、`plaza.jpg`、`clips/`、`overlays/` |
