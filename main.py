"""SPI2HDMI demo: play a video first, then switch to pushing the camera feed
directly to the HDMI screen (exit with the USER key)."""

import numpy as np
from maix import app, camera, image, key

try:
    from spi2hdmi import SPI2HDMI
    from spi2hdmi_video import VideoPlayer
except ImportError as e:
    raise ImportError(
        "Please sync spi2hdmi.py and spi2hdmi_video.py to the device as well; "
        "don't run only main.py"
    ) from e

VIDEO_PATH = "/root/badapple_320.mp4"


def _exit_key():
    """Register a USER key callback; returns (handle, pressed flag)."""
    pressed = [False]

    def _cb(_k, _s):
        pressed[0] = True

    try:
        return key.Key(_cb), pressed
    except Exception:
        return None, pressed


def _camera_to_hdmi(s2h):
    """Push the camera feed directly to HDMI and exit on the USER key; fall back
    to RGB888 conversion when the camera does not support RGB565."""
    k, pressed = _exit_key()
    try:
        try:
            cam = camera.Camera(320, 240, image.Format.FMT_RGB565)
            convert = False
        except RuntimeError:
            cam = camera.Camera(320, 240)
            convert = True

        buf = np.empty(320 * 240 * 2, np.uint8)   # RGB565 output buffer
        while not app.need_exit() and not pressed[0]:
            if not convert:
                s2h.show_image(cam.read())
                continue
            a = np.frombuffer(cam.read().to_bytes(), np.uint8).reshape(240, 320, 3)
            v = ((a[..., 0].astype(np.uint16) >> 3) << 11) | \
                ((a[..., 1].astype(np.uint16) >> 2) << 5) | \
                (a[..., 2].astype(np.uint16) >> 3)
            buf[0::2] = (v >> 8).ravel()
            buf[1::2] = (v & 0xFF).ravel()
            s2h.show_frame(bytes(buf))
    finally:
        if k:
            k.close()


def main():
    s2h = SPI2HDMI(freq=26_000_000)
    try:
        # Bad Apple is a black-and-white video: encode every frame as 1-bit
        # monochrome (8 pixels per byte, MSB first) to cut the per-frame SPI
        # traffic to 1/16 of RGB565, so 320x240@30fps plays smoothly.
        VideoPlayer(s2h, VIDEO_PATH, pixfmt=SPI2HDMI.FMT_MONO1).run()
    finally:
        try:
            s2h.fill(0x0000)
        except Exception:
            pass
    _camera_to_hdmi(s2h)


if __name__ == "__main__":
    main()
