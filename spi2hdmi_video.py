"""
spi2hdmi_video.py —— SPI2HDMI 视频流式输出层
=============================================

职责：读取视频文件 + 硬解（maix.video.Decoder）+ 色彩转换 + 流式输出到模块，
      同时把音轨下混成 48kHz/16bit 单声道 PCM 经 0x8E 随 HDMI 发声。

设计：解码（主线程，vdec 有线程亲和性）与输出（工作线程，独占 SPI）并行；
      视频用双缓冲（Ping-Pong，两块预分配 buffer）边解码边输出；
      音频共享一段 PCM 缓冲，输出线程按墙钟节奏取块发送，并在整帧像素
      分块推送的缝里（4096B 块边界）交错泵音频，把音频断供窗口压到
      单块 SPI 事务量级（<1ms），而不是整帧独占的 ~14ms。

依赖（按需导入）：maix.video、numpy、threading/queue、gc。
"""

import gc
import queue as _queue
import threading

import numpy as np

from maix import app, key, time, video

from spi2hdmi import SPI2HDMI


_AUDIO_CHUNK = 480          # 每个 0x8E 音频包 480 采样 = 10ms（参考官方例程）
_AUDIO_RATE = 48000
_LEAD_IN_MS = 150           # 开播前音频预充时长（100~200ms 之间）


class _PcmBuffer:
    """线程安全的 PCM 字节缓冲：解码线程 push，输出线程 pop。"""

    def __init__(self):
        self._buf = bytearray()
        self._lock = threading.Lock()

    def push(self, data: bytes):
        with self._lock:
            self._buf += data

    def pop(self, n: int):
        """取 n 字节；不足返回 None。"""
        with self._lock:
            if len(self._buf) < n:
                return None
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out


def _resize_nearest(arr, dw: int, dh: int):
    h, w = arr.shape[:2]
    yy = (np.arange(dh) * h // dh).astype(np.intp)
    xx = (np.arange(dw) * w // dw).astype(np.intp)
    return arr[yy[:, None], xx[None, :]]


def _downmix_stereo(pcm: bytes) -> bytes:
    """S16_LE 双声道交错 -> S16_LE 单声道（左右取平均）。"""
    a = np.frombuffer(pcm, np.int16).reshape(-1, 2)
    return (((a[:, 0].astype(np.int32) + a[:, 1].astype(np.int32)) >> 1)
            .astype(np.int16).tobytes())


def fit_canvas(lcd, vw: int, vh: int):
    """给目标宽高挑选画布：面积最小、且能完整覆盖目标。

    返回 (output_mode, scale, canvas_w, canvas_h)；目标比最大画布还大时回退到
    640×480 最大画布（由转换层的最近邻缩放降采样填进去）。
    """
    best = None
    for mode in (SPI2HDMI.MODE_640x480_60, SPI2HDMI.MODE_1280x720_30):
        ow, oh = lcd.OUTPUT_RES[mode]
        for s in range(lcd.SCALE_MAX[mode] + 1):
            factor = lcd.BASE_SCALE[mode] << s
            cw, ch = ow // factor, oh // factor
            if cw >= vw and ch >= vh:
                area = cw * ch
                if best is None or area < best[0]:
                    best = (area, mode, s, cw, ch)
    if best is None:
        return SPI2HDMI.MODE_640x480_60, 0, 640, 480
    return best[1], best[2], best[3], best[4]


# RGB 转换临时工作区（按 (sh, sw, dh, dw) 复用，降低 gc.disable 期间的分配压力）
_rgb_scratch = {}


def _convert_into(dst, yuv: bytes, sw: int, sh: int, dw: int, dh: int, fmt: int):
    """把一帧 YUV420SP 转成目标像素格式，直接写入预分配的 dst（bytearray）。

    GRAY4 路径为黑白视频的快路径；RGB 路径复用模块级预分配工作区，避免每帧
    重复分配大块临时数组（gc.disable 播放期间只有引用计数回收，numpy 大块
    缓冲按尺寸复用可显著降低内存分配压力与抖动）。
    """
    if fmt == SPI2HDMI.FMT_GRAY4:
        y = np.frombuffer(yuv, np.uint8, sw * sh).reshape(sh, sw)
        g = (y if (sw, sh) == (dw, dh) else _resize_nearest(y, dw, dh)).ravel() >> 4
        g = g.astype(np.uint8)
        n = g.size
        out = np.empty((n + 1) // 2, np.uint8)
        out[:] = g[0::2] << 4            # 高半字节 = 偶数索引像素
        out[:n // 2] |= g[1::2]          # 低半字节 = 奇数索引像素；奇数末字节低半字节补 0
        np.frombuffer(dst, np.uint8)[:out.size] = out
        return

    key = (sh, sw, dh, dw)
    sc = _rgb_scratch.get(key)
    if sc is None:
        sc = {
            "y16": np.empty((sh, sw), np.int16),
            "u16": np.empty((sh, sw), np.int16),
            "v16": np.empty((sh, sw), np.int16),
            "f1": np.empty((sh, sw), np.float32),
            "f2": np.empty((sh, sw), np.float32),
            "r": np.empty((sh, sw), np.uint8),
            "g": np.empty((sh, sw), np.uint8),
            "b": np.empty((sh, sw), np.uint8),
            "vf": np.empty((dh, dw), np.uint16),
            "vf2": np.empty((dh, dw), np.uint16),
            "hi": np.empty((dh, dw), np.uint8),
            "lo": np.empty((dh, dw), np.uint8),
        }
        _rgb_scratch[key] = sc

    y16 = sc["y16"]; u16 = sc["u16"]; v16 = sc["v16"]
    f1 = sc["f1"]; f2 = sc["f2"]
    r = sc["r"]; g = sc["g"]; b = sc["b"]
    vf = sc["vf"].reshape(dh, dw); vf2 = sc["vf2"].reshape(dh, dw)
    hi = sc["hi"].reshape(dh, dw); lo = sc["lo"].reshape(dh, dw)

    ys = np.frombuffer(yuv, np.uint8, sw * sh).reshape(sh, sw)
    np.copyto(y16, ys, casting="unsafe")                    # y16 = y (int16)
    # 注意：YUV420SP 布局为「亮度(sw*sh) + 色度(sw*sh//2)」，色度须从 offset 读
    cbs = np.frombuffer(yuv, np.uint8, sw * sh // 2,
                        offset=sw * sh).reshape(sh // 2, sw // 2, 2)
    uh = cbs[..., 0]; vh = cbs[..., 1]                      # 实测 NV12：U、V 交错
    u16[0::2, 0::2] = uh; u16[0::2, 1::2] = uh
    u16[1::2, 0::2] = uh; u16[1::2, 1::2] = uh
    v16[0::2, 0::2] = vh; v16[0::2, 1::2] = vh
    v16[1::2, 0::2] = vh; v16[1::2, 1::2] = vh
    np.subtract(u16, 128, out=u16)                          # u16 = u - 128
    np.subtract(v16, 128, out=v16)                          # v16 = v - 128

    # r = clip(y + 1.402*(v-128))
    np.multiply(v16, 1.402, out=f1); np.add(f1, y16, out=f1)
    np.clip(f1, 0, 255, out=f1); np.copyto(r, f1, casting="unsafe")
    # g = clip(y - 0.344*(u-128) - 0.714*(v-128))
    np.multiply(u16, -0.344, out=f1)
    np.multiply(v16, -0.714, out=f2)
    np.add(f1, f2, out=f1); np.add(f1, y16, out=f1)
    np.clip(f1, 0, 255, out=f1); np.copyto(g, f1, casting="unsafe")
    # b = clip(y + 1.772*(u-128))
    np.multiply(u16, 1.772, out=f1); np.add(f1, y16, out=f1)
    np.clip(f1, 0, 255, out=f1); np.copyto(b, f1, casting="unsafe")

    if (sw, sh) != (dw, dh):
        r = _resize_nearest(r, dw, dh)
        g = _resize_nearest(g, dw, dh)
        b = _resize_nearest(b, dw, dh)

    if fmt == SPI2HDMI.FMT_RGB332:
        np.copyto(vf, r, casting="unsafe")
        np.right_shift(vf, 5, out=vf); np.left_shift(vf, 5, out=vf)
        np.copyto(vf2, g, casting="unsafe")
        np.right_shift(vf2, 5, out=vf2); np.left_shift(vf2, 2, out=vf2)
        np.bitwise_or(vf, vf2, out=vf)
        np.copyto(vf2, b, casting="unsafe"); np.right_shift(vf2, 6, out=vf2)
        np.bitwise_or(vf, vf2, out=vf)
        np.copyto(np.frombuffer(dst, np.uint8).reshape(dh, dw), vf, casting="unsafe")
    else:                                                  # RGB565 高字节在前
        np.copyto(vf, r, casting="unsafe")
        np.bitwise_and(vf, 0xF8, out=vf); np.left_shift(vf, 8, out=vf)
        np.copyto(vf2, g, casting="unsafe")
        np.bitwise_and(vf2, 0xFC, out=vf2); np.left_shift(vf2, 3, out=vf2)
        np.bitwise_or(vf, vf2, out=vf)
        np.copyto(vf2, b, casting="unsafe")
        np.right_shift(vf2, 3, out=vf2)
        np.bitwise_or(vf, vf2, out=vf)
        o = np.frombuffer(dst, np.uint8)
        np.right_shift(vf, 8, out=vf2); np.copyto(hi, vf2, casting="unsafe")
        o[0::2] = hi.ravel()
        np.bitwise_and(vf, 0xFF, out=vf2); np.copyto(lo, vf2, casting="unsafe")
        o[1::2] = lo.ravel()


class VideoPlayer:
    """视频播放管线：解码线程（主线程）+ 输出线程（工作线程），视频双缓冲、音频流式。"""

    def __init__(self, lcd: SPI2HDMI, path: str, pixfmt=SPI2HDMI.FMT_GRAY4,
                 audio=True, max_frames=0):
        self.lcd = lcd
        self.path = path
        self.pixfmt = pixfmt
        self.audio = audio
        self.max_frames = max_frames

    def run(self):
        """运行一次播放；返回是否被用户/系统中断（False 表示自然播完）。"""
        gc.disable()                 # 播放主流程禁用 GC，消除周期性 GC 停顿
        try:
            return self._run_impl()
        finally:
            gc.enable()

    def _run_impl(self):
        """
        线程分工（重要）：解码必须放在主线程——vdec 的 decode() 有线程亲和性，
        放到工作线程会在接近文件末尾时永久阻塞（实测卡在约 96% 处）。
        SPI 输出 + 音频放到工作线程，独占 SPI，与解码并行。
        """
        lcd = self.lcd
        dec = video.Decoder(self.path)
        vw, vh = dec.width(), dec.height()
        tb = dec.timebase()
        tb_num, tb_den = tb[0], tb[1] or 1
        has_audio = dec.has_audio() and self.audio
        try:
            frame_ms = max(1, int(1000 / dec.fps()))     # 单帧时长，丢帧阈值
        except Exception:
            frame_ms = 33

        mode, scale, cw, ch = fit_canvas(lcd, vw, vh)
        lcd.configure(mode, scale, self.pixfmt)
        frame_size = lcd.canvas_w * lcd.canvas_h * lcd._BPP_X8[self.pixfmt] // 8

        # ---- 双缓冲（Ping-Pong）：两块预分配输出 buffer ----
        slots = [bytearray(frame_size), bytearray(frame_size)]
        free_q = _queue.Queue(2)
        full_q = _queue.Queue(2)
        free_q.put(0)
        free_q.put(1)
        pcm = _PcmBuffer()
        stop = threading.Event()
        interrupted = [False]
        _EOF = object()
        worker_error = []           # 输出线程异常容器：主线程据此感知 worker 死亡

        try:                                    # USER 键退出，尽力而为
            def _on_key(_k, _s):
                stop.set()
                interrupted[0] = True
            kk = key.Key(_on_key)
        except Exception:
            kk = None

        stats = {"shown": 0, "sent": 0, "dropped": 0, "underruns": 0}

        def output_worker():
            """输出线程：独占 SPI，按 PTS 上屏、按墙钟发音频。"""
            try:
                t0 = time.ticks_ms()
                sent = 0
                shown = 0
                dropped = 0
                underruns = 0
                lead_in_done = False
                lead_samples = _AUDIO_RATE * _LEAD_IN_MS // 1000

                def pump(now_ms):
                    nonlocal sent, underruns
                    target = now_ms * _AUDIO_RATE // 1000
                    while target - sent >= _AUDIO_CHUNK:
                        data = pcm.pop(_AUDIO_CHUNK * 2)
                        if data is None:
                            data = bytes(_AUDIO_CHUNK * 2)      # 欠载补静音
                            underruns += 1
                        lcd.write_audio(data)
                        sent += _AUDIO_CHUNK

                while not stop.is_set():
                    try:
                        item = full_q.get(timeout=0.002)
                    except _queue.Empty:
                        item = None
                    now_ms = time.ticks_ms() - t0
                    pump(now_ms)
                    if item is None:
                        if app.need_exit():
                            stop.set()
                            interrupted[0] = True
                        continue
                    if item is _EOF:
                        break
                    pts_ms, slot = item
                    if now_ms - pts_ms > frame_ms:      # 落后超一帧：丢帧保同步
                        free_q.put(slot)
                        dropped += 1
                        continue
                    if not lead_in_done:
                        lead_in_done = True
                        # 音频预充：上第一帧前，把已解码的 100~200ms 音频先发出填
                        # 满小板 FIFO；PCM 缓冲不足则发完为止（不阻塞等待）。
                        while sent < lead_samples:
                            data = pcm.pop(_AUDIO_CHUNK * 2)
                            if data is None:
                                break
                            lcd.write_audio(data)
                            sent += _AUDIO_CHUNK
                    while not stop.is_set() and not app.need_exit():
                        now_ms = time.ticks_ms() - t0
                        if now_ms >= pts_ms:
                            break
                        pump(now_ms)
                        time.sleep_ms(1)
                    if app.need_exit() or stop.is_set():
                        free_q.put(slot)                # 归还槽，避免解码线程卡住
                        if app.need_exit():
                            interrupted[0] = True
                        break
                    # 交错式上屏：整帧按 4096B 分块写，每写完一块泵一次音频。
                    # 音频断供窗口从整帧独占(~14ms)降到单块 SPI 事务量级(<1ms)。
                    lcd.set_frame_window(0, 0, cw - 1, ch - 1)
                    lcd.stream_pixels(bytes(slots[slot]),
                                      between=lambda: pump(time.ticks_ms() - t0))
                    shown += 1
                    free_q.put(slot)
                    if self.max_frames and shown >= self.max_frames:
                        stop.set()
                        break
                stats.update(shown=shown, sent=sent, dropped=dropped,
                             underruns=underruns)
            except Exception as e:                      # worker 异常必须收敛：记异常 + 置 stop
                worker_error.append(e)
                stop.set()

        worker = threading.Thread(target=output_worker, daemon=True)
        worker.start()

        def free_slot_or_die():
            """取空闲槽；轮询超时期间若发现输出线程已死亡，抛出其原始异常，
            避免主线程永久阻塞在 free_q.get()。返回 None 表示被正常中断。"""
            while True:
                if worker_error:
                    raise RuntimeError(
                        f"output worker crashed: {worker_error[0]}") from worker_error[0]
                if not worker.is_alive():
                    raise RuntimeError("output worker died without error")
                if stop.is_set() or app.need_exit():
                    return None
                try:
                    return free_q.get(timeout=1.0)
                except _queue.Empty:
                    continue

        # ---- 主线程：解码（vdec 线程亲和，须在主线程调用）----
        eof = False
        streak = 0
        while not stop.is_set() and not eof and not app.need_exit():
            ctx = dec.decode(block=True)
            if ctx is None:                     # 首个 None 为预热，连续视为 EOF
                streak += 1
                if streak >= 2:
                    eof = True
                continue
            streak = 0
            mt = ctx.media_type()
            if mt == video.MediaType.MEDIA_TYPE_AUDIO:
                if has_audio:
                    p = ctx.get_pcm()
                    if p:
                        pcm.push(_downmix_stereo(bytes(p)))
                continue
            if mt == video.MediaType.MEDIA_TYPE_VIDEO:
                img = ctx.image()
                if img is None:
                    continue
                pts_ms = ctx.pts() * tb_num * 1000 // tb_den
                try:
                    slot = free_slot_or_die()   # 背压：等输出线程归还空闲槽
                except RuntimeError as e:
                    print(f"[video] {e}", flush=True)
                    interrupted[0] = True
                    break
                if slot is None:
                    break                       # 被 stop / need_exit 正常打断
                _convert_into(slots[slot], bytes(img.to_bytes()),
                              img.width(), img.height(), cw, ch, self.pixfmt)
                full_q.put((pts_ms, slot))
                continue
            eof = True
        if app.need_exit():
            interrupted[0] = True
        if not stop.is_set():                   # 自然播完才投递 EOF；中断时线程已随 stop 退出
            full_q.put(_EOF)
        stop.set()
        worker.join(timeout=3)
        alive = worker.is_alive()
        if alive:                               # join 超时兜底：worker 仍活则不再操作 SPI
            print("[video] warning: output worker still alive after join", flush=True)

        try:
            if kk:
                kk.close()
        except Exception:
            pass
        if not alive:                           # 收尾：退回默认输出并清屏
            try:
                lcd.configure(SPI2HDMI.MODE_640x480_60, 1, SPI2HDMI.FMT_RGB565)
                lcd.fill(0x0000)
            except Exception:
                pass

        print(f"[video] {self.path}: {stats['shown']} frames, "
              f"{stats['dropped']} dropped, {stats['sent']} audio samples "
              f"({stats['sent'] / _AUDIO_RATE:.1f}s), "
              f"{stats['underruns']} underruns", flush=True)
        return interrupted[0]
