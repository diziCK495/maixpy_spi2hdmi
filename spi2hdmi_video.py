"""
spi2hdmi_video.py -- SPI2HDMI streaming video output layer
==========================================================

Responsibility: read the video file + hardware decode (maix.video.Decoder) +
color conversion + stream the output to the module, while downmixing the audio
track to 48kHz/16bit mono PCM and playing it over HDMI via 0x8E.

Design: decoding (main thread; vdec has thread affinity) runs in parallel with
        output (worker thread; exclusive SPI access). Video uses double buffering
        (Ping-Pong, two preallocated buffers) to decode and output at the same time.
        Audio shares one PCM buffer; the output thread pulls chunks on a wall-clock
        cadence and sends them, interleaving audio pumping into the gaps between
        whole-frame pixel chunk pushes (4096B chunk boundaries). This squeezes the
        audio starvation window down to a single SPI transaction (<1ms) instead of
        the ~14ms a whole frame would monopolize.

Dependencies (imported on demand): maix.video, numpy, threading/queue, gc.
"""

import gc
import queue as _queue
import threading

import numpy as np

from maix import app, key, time, video

from spi2hdmi import SPI2HDMI


_AUDIO_CHUNK = 480          # each 0x8E audio packet = 480 samples = 10ms (per the official example)
_AUDIO_RATE = 48000
_LEAD_IN_MS = 150           # audio pre-fill duration before playback starts (between 100~200ms)


class _PcmBuffer:
    """Thread-safe PCM byte buffer: the decoder thread pushes, the output thread pops."""

    def __init__(self):
        self._buf = bytearray()
        self._lock = threading.Lock()

    def push(self, data: bytes):
        with self._lock:
            self._buf += data

    def pop(self, n: int):
        """Take n bytes; return None if there are not enough."""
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
    """S16_LE interleaved stereo -> S16_LE mono (average of left and right)."""
    a = np.frombuffer(pcm, np.int16).reshape(-1, 2)
    return (((a[:, 0].astype(np.int32) + a[:, 1].astype(np.int32)) >> 1)
            .astype(np.int16).tobytes())


def fit_canvas(lcd, vw: int, vh: int):
    """Pick a canvas for the target width/height: the smallest area that fully
    covers the target.

    Returns (output_mode, scale, canvas_w, canvas_h). If the target is larger
    than the largest canvas, fall back to the 640x480 largest canvas (filled in
    by the conversion layer's nearest-neighbor downscaling).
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


# RGB conversion scratch workspace (reused per (sh, sw, dh, dw) to reduce allocation
# pressure while gc is disabled)
_rgb_scratch = {}


def _convert_into(dst, yuv: bytes, sw: int, sh: int, dw: int, dh: int, fmt: int):
    """Convert one YUV420SP frame to the target pixel format and write it directly
    into the preallocated dst (bytearray).

    The GRAY4 path is a fast path for grayscale video. The RGB path reuses the
    module-level preallocated workspace to avoid allocating large temporary arrays
    every frame (while playback runs with gc disabled, only reference-counting
    reclaims memory; reusing large numpy buffers by size significantly reduces
    allocation pressure and jitter).
    """
    if fmt == SPI2HDMI.FMT_GRAY4:
        y = np.frombuffer(yuv, np.uint8, sw * sh).reshape(sh, sw)
        g = (y if (sw, sh) == (dw, dh) else _resize_nearest(y, dw, dh)).ravel() >> 4
        g = g.astype(np.uint8)
        n = g.size
        out = np.empty((n + 1) // 2, np.uint8)
        out[:] = g[0::2] << 4            # high nibble = even-indexed pixels
        out[:n // 2] |= g[1::2]          # low nibble = odd-indexed pixels; the low nibble
                                         # of the last odd byte is padded with 0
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
    # Note: YUV420SP layout is "luma(sw*sh) + chroma(sw*sh//2)"; chroma must be
    # read from an offset
    cbs = np.frombuffer(yuv, np.uint8, sw * sh // 2,
                        offset=sw * sh).reshape(sh // 2, sw // 2, 2)
    uh = cbs[..., 0]; vh = cbs[..., 1]                      # tested NV12: U and V are interleaved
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
    else:                                                  # RGB565 high byte first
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
    """Video playback pipeline: decoder thread (main thread) + output thread (worker
    thread), with double-buffered video and streamed audio."""

    def __init__(self, lcd: SPI2HDMI, path: str, pixfmt=SPI2HDMI.FMT_GRAY4,
                 audio=True, max_frames=0):
        self.lcd = lcd
        self.path = path
        self.pixfmt = pixfmt
        self.audio = audio
        self.max_frames = max_frames

    def run(self):
        """Run playback once; returns whether it was interrupted by the user/system
        (False means it played to completion naturally)."""
        gc.disable()                 # disable GC during the main playback flow to eliminate periodic GC pauses
        try:
            return self._run_impl()
        finally:
            gc.enable()

    def _run_impl(self):
        """
        Thread division of labor (important): decoding must run on the main thread —
        vdec's decode() has thread affinity; putting it on a worker thread blocks
        forever near the end of the file (observed to stall at about 96%).
        SPI output + audio run on the worker thread, which holds exclusive SPI
        access and runs in parallel with decoding.
        """
        lcd = self.lcd
        dec = video.Decoder(self.path)
        vw, vh = dec.width(), dec.height()
        tb = dec.timebase()
        tb_num, tb_den = tb[0], tb[1] or 1
        has_audio = dec.has_audio() and self.audio
        try:
            frame_ms = max(1, int(1000 / dec.fps()))     # per-frame duration, used as the drop threshold
        except Exception:
            frame_ms = 33

        mode, scale, cw, ch = fit_canvas(lcd, vw, vh)
        lcd.configure(mode, scale, self.pixfmt)
        frame_size = lcd.canvas_w * lcd.canvas_h * lcd._BPP_X8[self.pixfmt] // 8

        # ---- Double buffering (Ping-Pong): two preallocated output buffers ----
        slots = [bytearray(frame_size), bytearray(frame_size)]
        free_q = _queue.Queue(2)
        full_q = _queue.Queue(2)
        free_q.put(0)
        free_q.put(1)
        pcm = _PcmBuffer()
        stop = threading.Event()
        interrupted = [False]
        _EOF = object()
        worker_error = []           # worker-thread exception container: lets the main thread detect worker death

        try:                                    # USER key exit, best effort
            def _on_key(_k, _s):
                stop.set()
                interrupted[0] = True
            kk = key.Key(_on_key)
        except Exception:
            kk = None

        stats = {"shown": 0, "sent": 0, "dropped": 0, "underruns": 0}

        def output_worker():
            """Output thread: holds exclusive SPI access; presents frames by PTS and
            sends audio by wall clock."""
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
                            data = bytes(_AUDIO_CHUNK * 2)      # underrun: pad with silence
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
                    if now_ms - pts_ms > frame_ms:      # behind by more than one frame: drop to stay in sync
                        free_q.put(slot)
                        dropped += 1
                        continue
                    if not lead_in_done:
                        lead_in_done = True
                        # Audio pre-fill: before presenting the first frame, send out
                        # the already-decoded 100~200ms of audio to fill the board's
                        # FIFO; if the PCM buffer is insufficient, send what's there
                        # (no blocking wait).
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
                        free_q.put(slot)                # return the slot so the decoder thread won't stall
                        if app.need_exit():
                            interrupted[0] = True
                        break
                    # Interleaved presentation: write the whole frame in 4096B chunks
                    # and pump audio once after each chunk. This reduces the audio
                    # starvation window from a whole-frame monopoly (~14ms) down to a
                    # single SPI transaction (<1ms).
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
            except Exception as e:                      # worker exceptions must be contained: record the exception + set stop
                worker_error.append(e)
                stop.set()

        worker = threading.Thread(target=output_worker, daemon=True)
        worker.start()

        def free_slot_or_die():
            """Get a free slot. If the output thread is found dead while polling
            times out, raise its original exception to avoid the main thread
            blocking forever in free_q.get(). Returns None to mean normal interruption."""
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

        # ---- Main thread: decode (vdec has thread affinity; must be called on the main thread) ----
        eof = False
        streak = 0
        while not stop.is_set() and not eof and not app.need_exit():
            ctx = dec.decode(block=True)
            if ctx is None:                     # first None is warm-up; consecutive Nones are treated as EOF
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
                    slot = free_slot_or_die()   # backpressure: wait for the output thread to return a free slot
                except RuntimeError as e:
                    print(f"[video] {e}", flush=True)
                    interrupted[0] = True
                    break
                if slot is None:
                    break                       # interrupted normally by stop / need_exit
                _convert_into(slots[slot], bytes(img.to_bytes()),
                              img.width(), img.height(), cw, ch, self.pixfmt)
                full_q.put((pts_ms, slot))
                continue
            eof = True
        if app.need_exit():
            interrupted[0] = True
        if not stop.is_set():                   # deliver EOF only on natural completion; on interruption the thread has already exited via stop
            full_q.put(_EOF)
        stop.set()
        worker.join(timeout=3)
        alive = worker.is_alive()
        if alive:                               # join-timeout fallback: if the worker is still alive, don't touch SPI anymore
            print("[video] warning: output worker still alive after join", flush=True)

        try:
            if kk:
                kk.close()
        except Exception:
            pass
        if not alive:                           # cleanup: revert to default output and clear the screen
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
