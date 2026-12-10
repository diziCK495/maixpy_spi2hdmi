"""
spi2hdmi_video.py -- SPI2HDMI streaming video output layer
==========================================================

Decode a video file with maix.video.Decoder (hardware) and stream it to the
SPI2HDMI module:

  * video  -> color conversion -> SPI pixel chunks (CASET/PASET + RAMWR/RAMWRC)
  * audio  -> downmix to 48kHz/16bit/mono -> SPI 0x8E PCM, paced by the
              driver's ``audio_pace()``

Pacing model (builds on SPI2HDMI.audio_pace semantics, see task 1):
  ``audio_pace()`` keeps the *cumulative* written PCM aligned with the 48 kHz
  playback clock.  Video pixel chunks are written in between audio refreshes:
  after every pixel chunk we call ``refresh_audio()``, which tops the audio
  FIFO back up to the driver's pacing lead and then lets ``audio_pace()``
  absorb any overshoot.  Audio therefore stays continuous even while a large
  RGB565 frame monopolizes the SPI bus.

Frame rate:
  A frame is always pushed *completely* (never half-pushed), so the picture is
  never torn.  Frames whose PTS is more than one frame period behind are
  skipped entirely instead.  With a large RGB565 frame this simply lowers the
  effective frame rate; with small monochrome frames it stays at ``fps``.

Threading:
  Decoding stays on the main thread (vdec has thread affinity); SPI output +
  audio pacing run on a worker thread that owns the SPI bus exclusively.
"""

import gc
import queue as _queue
import threading

import numpy as np

from maix import app, key, time, video

from spi2hdmi import SPI2HDMI


class _PcmBuffer:
    """Thread-safe PCM byte buffer: the decoder thread pushes, the worker pops."""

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
    than the largest canvas, fall back to the 640x480 largest canvas (the
    conversion layer downscales with nearest-neighbor).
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


# RGB conversion scratch workspace (reused per (sh, sw, dh, dw) to reduce
# allocation pressure while gc is disabled)
_rgb_scratch = {}


# CGA 16-color palette (the SPI2HDMI default palette for FMT_PAL16; a SWRESET
# restores it, see sipeed/SPI2HDMI_demo common/spi2hdmi.h).  Values are the
# standard RGBI 16 colors as RGB888.
_CGA16 = (
    (0, 0, 0), (0, 0, 170), (0, 170, 0), (0, 170, 170),
    (170, 0, 0), (170, 0, 170), (170, 85, 0), (170, 170, 170),
    (85, 85, 85), (85, 85, 255), (85, 255, 85), (85, 255, 255),
    (255, 85, 85), (255, 85, 255), (255, 255, 85), (255, 255, 255),
)


def _build_pal16_lut():
    """Build a 16x16x16 nearest-neighbor lookup table RGB(4:4:4) -> CGA index."""
    lut = np.empty((16, 16, 16), np.uint8)
    for r4 in range(16):
        r = r4 * 17
        for g4 in range(16):
            g = g4 * 17
            for b4 in range(16):
                b = b4 * 17
                best = 0
                best_d = 1 << 30
                for i, (R, G, B) in enumerate(_CGA16):
                    d = (r - R) ** 2 + (g - G) ** 2 + (b - B) ** 2
                    if d < best_d:
                        best_d = d
                        best = i
                lut[r4, g4, b4] = best
    return lut


_PAL16_LUT = _build_pal16_lut()


def _convert_into(dst, yuv: bytes, sw: int, sh: int, dw: int, dh: int, fmt: int):
    """Convert one YUV420SP frame to the target pixel format and write it
    directly into the preallocated dst (bytearray).

    Supported formats: RGB565 (high byte first), RGB332, PAL16 (CGA palette),
    GRAY4, GRAY2 and MONO1.  Sub-byte formats are packed MSB-first: MONO1 puts
    8 pixels in one byte, GRAY2 puts 4, GRAY4 and PAL16 put 2.
    """
    if fmt == SPI2HDMI.FMT_MONO1:
        y = np.frombuffer(yuv, np.uint8, sw * sh).reshape(sh, sw)
        if (sw, sh) != (dw, dh):
            y = _resize_nearest(y, dw, dh)
        bits = np.ascontiguousarray(y >= 128, dtype=np.uint8)
        packed = np.packbits(bits.reshape(dh, dw), axis=1)   # MSB first
        np.frombuffer(dst, np.uint8)[:packed.size] = packed.reshape(-1)
        return

    if fmt == SPI2HDMI.FMT_GRAY4:
        y = np.frombuffer(yuv, np.uint8, sw * sh).reshape(sh, sw)
        g = (y if (sw, sh) == (dw, dh) else _resize_nearest(y, dw, dh)).ravel() >> 4
        g = g.astype(np.uint8)
        n = g.size
        out = np.empty((n + 1) // 2, np.uint8)
        out[:] = g[0::2] << 4            # high nibble = even-indexed pixels
        out[:n // 2] |= g[1::2]          # low nibble = odd-indexed pixels; the
                                         # low nibble of the last byte is padded 0
        np.frombuffer(dst, np.uint8)[:out.size] = out
        return

    if fmt == SPI2HDMI.FMT_GRAY2:
        y = np.frombuffer(yuv, np.uint8, sw * sh).reshape(sh, sw)
        g = (y if (sw, sh) == (dw, dh) else _resize_nearest(y, dw, dh)).ravel() >> 6
        g = g.astype(np.uint8)
        n = g.size
        out = np.empty((n + 3) // 4, np.uint8)
        out[:] = 0
        out[:] = g[0::4] << 6
        g1 = g[1::4]; out[:len(g1)] |= g1 << 4
        g2 = g[2::4]; out[:len(g2)] |= g2 << 2
        g3 = g[3::4]; out[:len(g3)] |= g3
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
    # YUV420SP layout: luma(sw*sh) + chroma(sw*sh//2); chroma is interleaved U,V
    cbs = np.frombuffer(yuv, np.uint8, sw * sh // 2,
                        offset=sw * sh).reshape(sh // 2, sw // 2, 2)
    uh = cbs[..., 0]; vh = cbs[..., 1]
    u16[0::2, 0::2] = uh; u16[0::2, 1::2] = uh
    u16[1::2, 0::2] = uh; u16[1::2, 1::2] = uh
    v16[0::2, 0::2] = vh; v16[0::2, 1::2] = vh
    v16[1::2, 0::2] = vh; v16[1::2, 1::2] = vh
    np.subtract(u16, 128, out=u16)
    np.subtract(v16, 128, out=v16)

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

    if fmt == SPI2HDMI.FMT_PAL16:
        # Merge the three 4-bit channels into one 12-bit key and use a flat
        # lookup (np.take) instead of 3-D fancy indexing -- much faster.
        key = ((r >> 4).astype(np.uint16) << 8) | \
              ((g >> 4).astype(np.uint16) << 4) | (b >> 4)
        idx = _PAL16_LUT.ravel()[key]
        flat = idx.ravel()
        n = flat.size
        out = np.empty((n + 1) // 2, np.uint8)
        out[:] = flat[0::2] << 4
        out[:n // 2] |= flat[1::2]
        np.frombuffer(dst, np.uint8)[:out.size] = out
        return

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
    """Video playback pipeline: decoder thread (main thread) + output thread
    (worker thread, exclusive SPI access), with double-buffered video and audio
    paced by ``audio_pace()``.

    Args:
        lcd (SPI2HDMI): configured driver instance.
        path (str): video file path.
        pixfmt (int): pixel format, one of SPI2HDMI.FMT_*; default RGB565.
        audio (bool): whether to play the audio track; default True.
        fps (int): playback frame rate; frames that fall more than one period
            behind are skipped as a whole (the picture is never torn).
            Default 30.
        max_frames (int): stop after this many shown frames (0 = unlimited).
    """

    def __init__(self, lcd: SPI2HDMI, path: str,
                 pixfmt=SPI2HDMI.FMT_RGB565, audio=True, fps=30, max_frames=0):
        self.lcd = lcd
        self.path = path
        self.pixfmt = pixfmt
        self.audio = audio
        self.fps = fps
        self.max_frames = max_frames

    def run(self):
        """Run playback once; returns whether it was interrupted by the
        user/system (False means it played to completion naturally)."""
        gc.disable()                 # eliminate periodic GC pauses during playback
        try:
            return self._run_impl()
        finally:
            gc.enable()

    def _run_impl(self):
        lcd = self.lcd
        dec = video.Decoder(self.path)
        vw, vh = dec.width(), dec.height()
        tb = dec.timebase()
        tb_num, tb_den = tb[0], tb[1] or 1
        has_audio = dec.has_audio() and self.audio
        frame_ms = max(1, 1000 // max(1, self.fps))

        mode, scale, cw, ch = fit_canvas(lcd, vw, vh)
        lcd.configure(mode, scale, self.pixfmt)
        bpp = lcd._BPP_X8[self.pixfmt]
        frame_size = (cw * ch * bpp + 7) // 8
        audio_chunk = lcd._AUDIO_BYTES_PER_MS          # 96 bytes == 1 ms of PCM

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
        worker_error = []           # worker-thread exception container

        try:                        # USER key exit, best effort
            def _on_key(_k, _s):
                stop.set()
                interrupted[0] = True
            kk = key.Key(_on_key)
        except Exception:
            kk = None

        stats = {"shown": 0, "sent_audio": 0, "dropped_frames": 0,
                 "underruns": 0, "wall_ms": 0}

        def output_worker():
            """Worker thread: owns SPI. Presents frames by PTS and keeps audio
            flowing at the 48 kHz clock via refresh_audio()/audio_pace()."""
            try:
                t0 = time.ticks_ms()
                shown = 0
                sent_audio = 0
                dropped_frames = 0
                underruns = 0

                def audio_lead_ms():
                    """Current audio lead in ms (positive = ahead of the clock).
                    Mirrors the arithmetic inside audio_pace(); the driver keeps
                    these internals private so the video layer reproduces them
                    (spi2hdmi.py must not be modified)."""
                    t = lcd._audio_clock_t0
                    if t is None:
                        return None
                    return (lcd._audio_sched_bytes // lcd._AUDIO_BYTES_PER_MS
                            - (time.ticks_ms() - t))

                def refresh_audio():
                    """Top audio up to the driver's pacing lead, then let
                    audio_pace() absorb any overshoot. Called between pixel
                    chunk writes so a long frame never starves the audio FIFO."""
                    nonlocal underruns, sent_audio
                    while True:
                        lead = audio_lead_ms()
                        if lead is not None and lead >= lcd._audio_lead_ms:
                            break
                        data = pcm.pop(audio_chunk)
                        if data is None:
                            data = bytes(audio_chunk)
                            underruns += 1
                        lcd.write_pcm_chunk(data)
                        sent_audio += len(data)
                    lcd.audio_pace()

                while not stop.is_set():
                    try:
                        item = full_q.get(timeout=0.002)
                    except _queue.Empty:
                        item = None

                    if item is _EOF:
                        break
                    if item is None:
                        refresh_audio()
                        if app.need_exit():
                            stop.set()
                            interrupted[0] = True
                        continue

                    pts_ms, slot = item
                    now = time.ticks_ms() - t0
                    while now < pts_ms and not stop.is_set():
                        refresh_audio()
                        now = time.ticks_ms() - t0
                        if app.need_exit():
                            stop.set()
                            interrupted[0] = True
                    if stop.is_set():
                        free_q.put(slot)
                        break
                    if now - pts_ms > frame_ms:     # behind by more than one frame
                        free_q.put(slot)            # skip this frame entirely
                        dropped_frames += 1
                        continue

                    # Push the frame completely (never half-pushed); refresh the
                    # audio between pixel chunks (the "between" hook). If the SPI
                    # bus cannot keep up with ``fps``, whole frames are skipped
                    # above instead of tearing a frame in half.
                    lcd.set_frame_window(0, 0, cw - 1, ch - 1)
                    data = slots[slot]
                    off = 0
                    first = True
                    while off < len(data):
                        end = min(off + lcd.chunk_size, len(data))
                        lcd.write_pixel_chunk(data[off:end], first=first)
                        first = False
                        off = end
                        refresh_audio()
                    shown += 1
                    free_q.put(slot)
                    if self.max_frames and shown >= self.max_frames:
                        stop.set()
                        break

                wall_ms = time.ticks_ms() - t0
                stats.update(shown=shown, sent_audio=sent_audio,
                             dropped_frames=dropped_frames,
                             underruns=underruns, wall_ms=wall_ms)
            except Exception as e:                  # keep worker exceptions contained
                worker_error.append(e)
                stop.set()

        worker = threading.Thread(target=output_worker, daemon=True)
        worker.start()

        def free_slot_or_die():
            """Get a free slot; raise the worker's original exception if the
            worker died, so the main thread never blocks forever."""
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

        # ---- Main thread: decode (vdec has thread affinity) ----
        eof = False
        streak = 0
        while not stop.is_set() and not eof and not app.need_exit():
            ctx = dec.decode(block=True)
            if ctx is None:                     # first None is warm-up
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
                    slot = free_slot_or_die()
                except RuntimeError as e:
                    print(f"[video] {e}", flush=True)
                    interrupted[0] = True
                    break
                if slot is None:
                    break
                _convert_into(slots[slot], bytes(img.to_bytes()),
                              img.width(), img.height(), cw, ch, self.pixfmt)
                full_q.put((pts_ms, slot))
                continue
            eof = True

        if app.need_exit():
            interrupted[0] = True
        if not stop.is_set():                   # deliver EOF only on natural completion
            full_q.put(_EOF)
        stop.set()
        worker.join(timeout=3)
        alive = worker.is_alive()
        if alive:
            print("[video] warning: output worker still alive after join", flush=True)

        try:
            if kk:
                kk.close()
        except Exception:
            pass
        if not alive:                           # cleanup: revert and clear the screen
            try:
                lcd.configure(SPI2HDMI.MODE_640x480_60, 1, SPI2HDMI.FMT_RGB565)
                lcd.fill(0x0000)
            except Exception:
                pass

        actual_fps = stats['shown'] / max(0.001, stats['wall_ms'] / 1000.0)
        print(f"[video] {self.path}: {stats['shown']} frames shown in "
              f"{stats['wall_ms'] / 1000:.1f}s ({actual_fps:.1f}fps, budget {self.fps}fps), "
              f"{stats['dropped_frames']} frames dropped, "
              f"{stats['sent_audio'] / (SPI2HDMI.AUDIO_SAMPLE_RATE * 2):.1f}s audio, "
              f"{stats['underruns']} underruns", flush=True)
        return interrupted[0]
