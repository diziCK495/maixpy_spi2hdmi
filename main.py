"""SPI2HDMI 演示：先播放视频，结束后切换到摄像头直推 HDMI 屏（USER 键退出）。"""

import numpy as np
from maix import app, camera, image, key

try:
    from spi2hdmi import SPI2HDMI
    from spi2hdmi_video import VideoPlayer
except ImportError as e:
    raise ImportError(
        "请把 spi2hdmi.py 与 spi2hdmi_video.py 一并同步到设备，不要只运行 main.py"
    ) from e

VIDEO_PATH = "/root/badapple_320.mp4"


def _exit_key():
    """注册 USER 键回调；返回 (句柄, 按下标志)。"""
    pressed = [False]

    def _cb(_k, _s):
        pressed[0] = True

    try:
        return key.Key(_cb), pressed
    except Exception:
        return None, pressed


def _camera_to_hdmi(s2h):
    """摄像头画面直推 HDMI，USER 键退出；相机不支持 RGB565 时降级为 RGB888 转换。"""
    k, pressed = _exit_key()
    try:
        try:
            cam = camera.Camera(320, 240, image.Format.FMT_RGB565)
            convert = False
        except RuntimeError:
            cam = camera.Camera(320, 240)
            convert = True

        buf = np.empty(320 * 240 * 2, np.uint8)   # RGB565 输出缓冲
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
        VideoPlayer(s2h, VIDEO_PATH).run()
    finally:
        try:
            s2h.fill(0x0000)
        except Exception:
            pass
    _camera_to_hdmi(s2h)


if __name__ == "__main__":
    main()
