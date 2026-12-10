"""
audio_pace_test.py -- verify SPI2HDMI.audio_pace() audio continuity
====================================================================

Self-contained closed-loop test for the driver's audio_pace() pacing:

  1. Play a 440 Hz sine wave (48kHz / 16bit / mono) using
     ``stream_audio(..., between=audio_pace)`` to pace the writes.
  2. Simultaneously record the HDMI audio output with the MaixCAM2
     onboard microphone.
  3. Offline-analyze the recording: count silence gaps (dropouts) and
     check the FFT peak frequency (should be ~440 Hz).

The test runs a fixed number of seconds and then exits by itself; there is
no endless loop.

NOTE: the microphone analysis is only a rough aid; the onboard mic pickup of
the HDMI speaker output is unreliable, so the authoritative check is the
playback wall-clock time (should equal the sine duration) plus human listening.
"""

import math
import os
import sys
import threading

import numpy as np

from maix import audio, time

from spi2hdmi import SPI2HDMI


SINE_FREQ = 440
AMP = 8000
PLAY_SECS = 6.0
CAP_RATE = 16000


def make_sine(secs, freq=SINE_FREQ, amp=AMP):
    """Generate 48kHz / S16_LE / mono sine PCM."""
    total = int(48000 * secs)
    buf = bytearray(total * 2)
    phase = 0.0
    step = 2.0 * math.pi * freq / 48000.0
    for i in range(total):
        v = int(amp * math.sin(phase))
        phase += step
        b = v & 0xFFFF
        buf[i * 2] = b & 0xFF
        buf[i * 2 + 1] = (b >> 8) & 0xFF
    return bytes(buf)


def play_with_pace(s2h, pcm):
    """Play the whole PCM buffer paced by audio_pace().

    NOTE: audio_pace() must be used as the ``between`` callback of a single
    ``stream_audio()`` call (or a single continuous stream that does NOT reset
    the pacing clock per chunk). Calling ``write_audio()`` per chunk resets
    ``_audio_clock_t0`` every time and breaks the pacing arithmetic.
    """
    s2h.stream_audio(pcm, between=s2h.audio_pace)


def record_for(secs, path):
    """Record ``secs`` seconds with the onboard mic to ``path`` (S16_LE mono)."""
    if os.path.exists(path):
        os.remove(path)
    r = audio.Recorder(path, sample_rate=CAP_RATE,
                       format=audio.Format.FMT_S16_LE, channel=1)
    r.record(int(secs * 1000))
    r.finish()


def analyze(path, rate=CAP_RATE, win_ms=5, margin=6.0, noise_pct=20.0,
            expect_freq=SINE_FREQ, start_ms=300.0, end_ms=None):
    """Analyze the recording for silence gaps and FFT peak frequency.

    Only the [start_ms, end_ms) region is analyzed, so the natural silence
    before playback starts (and after it ends) does not count as a dropout.
    """
    data = open(path, "rb").read()
    a = np.frombuffer(data, np.int16)
    nsamples = len(a)
    if end_ms is None:
        end_ms = nsamples * 1000.0 / rate
    lo = int(start_ms * rate / 1000)
    hi = min(nsamples, int(end_ms * rate / 1000))
    core = a[lo:hi]

    win = max(1, int(rate * win_ms / 1000))
    nwin = len(core) // win
    if nwin < 2:
        print("[audio_pace_test] too few samples to analyze", file=sys.stderr)
        return
    seg = core[:nwin * win].reshape(nwin, win).astype(np.float32)
    rms = np.sqrt(np.mean(seg * seg, axis=1))
    noise_floor = float(np.percentile(rms, noise_pct))
    thr = max(noise_floor * margin, 8.0)
    silent = rms < thr

    gaps = []
    i = 0
    while i < nwin:
        if silent[i]:
            j = i
            while j < nwin and silent[j]:
                j += 1
            gaps.append((start_ms + i * win_ms, (j - i) * win_ms))
            i = j
        else:
            i += 1
    big = [g for g in gaps if g[1] > 5]

    print(f"[audio_pace_test] analyzed {len(core)} samples "
          f"({len(core) / rate:.2f}s), window={win_ms}ms, nwin={nwin}")
    print(f"[audio_pace_test] noise_floor(RMS)={noise_floor:.1f}, "
          f"threshold={thr:.1f}")
    print(f"[audio_pace_test] rms min/median/max = "
          f"{rms.min():.1f}/{np.median(rms):.1f}/{rms.max():.1f}")
    print(f"[audio_pace_test] silence gaps: {len(gaps)}, "
          f"max gap = {max((g[1] for g in gaps), default=0)}ms, "
          f"gaps >5ms: {len(big)}")
    for g in gaps:
        flag = "  <-- DROPOUT" if g[1] > 5 else ""
        print(f"    {g[0]:>8.0f}ms  {g[1]:>6.0f}ms{flag}")

    # FFT peak: the dominant tone should be ~440 Hz
    x = core.astype(np.float32)
    x = x - np.mean(x)
    wnd = np.hanning(len(x))
    sp = np.abs(np.fft.rfft(x * wnd))
    fr = np.fft.rfftfreq(len(x), 1.0 / rate)
    lo = max(1, int(40 * len(sp) / (rate / 2)))
    pk = lo + int(np.argmax(sp[lo:]))
    print(f"[audio_pace_test] FFT peak = {fr[pk]:.1f}Hz "
          f"(expect ~{expect_freq}Hz)")
    return len(big), float(fr[pk])


def main():
    if len(sys.argv) > 1:
        secs = float(sys.argv[1])
    else:
        secs = PLAY_SECS
    cap_path = "/tmp/audio_pace_cap.pcm"

    s2h = SPI2HDMI(freq=26_000_000, chunk_size=960)   # 10 ms per audio chunk
    try:
        s2h.configure(SPI2HDMI.MODE_640x480_60, 0, SPI2HDMI.FMT_RGB565)
        s2h.fill(0x0000)
    except Exception as e:
        print(f"[audio_pace_test] configure failed: {e}", file=sys.stderr)
        raise

    pcm = make_sine(secs)
    print(f"[audio_pace_test] playing {secs}s of {SINE_FREQ}Hz sine, "
          f"{len(pcm)} bytes PCM", flush=True)

    # Mic recording runs on a worker thread; playback on the main thread.
    cap_secs = secs + 1.0
    t = threading.Thread(target=record_for, args=(cap_secs, cap_path),
                         daemon=True)
    t.start()

    # Wait a moment so the recording clearly brackets the playback.
    time.sleep_ms(200)
    t_play = time.ticks_ms()
    play_with_pace(s2h, pcm)
    played_ms = time.ticks_ms() - t_play
    print(f"[audio_pace_test] playback wall time = {played_ms}ms "
          f"(expect ~{int(secs * 1000)}ms)", flush=True)

    t.join(timeout=cap_secs + 3)
    if os.path.exists(cap_path):
        print(f"[audio_pace_test] recording size = {os.path.getsize(cap_path)}B",
              flush=True)
        big, peak = analyze(cap_path)
        print(f"[audio_pace_test] RESULT: dropouts(>5ms)={big}, "
              f"peak={peak:.1f}Hz", flush=True)
    else:
        print("[audio_pace_test] recording file missing", file=sys.stderr)

    try:
        s2h.fill(0x0000)
    except Exception:
        pass


if __name__ == "__main__":
    main()
