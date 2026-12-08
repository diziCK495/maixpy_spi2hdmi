"""
SPI2HDMI 视频 + 音频 Demo —— MaixCAM2
====================================

┌──────────────────────────────────────────────────────┐
│ L2 应用层    main.py
│   编排：创建驱动 → VideoPlayer 播放 → 恢复摄像头直传
├──────────────────────────────────────────────────────┤
│ L1 媒体层    spi2hdmi_video.py
│   解码(主线程) / 色彩转换 / 双缓冲 / PTS 同步 / 墙钟音频泵
├──────────────────────────────────────────────────────┤
│ L0 驱动层    spi2hdmi.py   class SPI2HDMI
│   模块抽象(ILI9341 指令面 + 扩展指令)
│   + MaixCAM2 平台约束
└──────────────────────────────────────────────────────┘
        ↓ SPI Mode 0 / MSB first / 硬件 CS / 软件 D/C
┌──────────────────────────────────────────────────────┐
│ SPI2HDMI 小板:GRAM + 缩放 + HDMI 发送 + 音频
└──────────────────────────────────────────────────────┘

"""

import sys
import numpy as np
from maix import app, camera, image, key

try:
    from spi2hdmi import SPI2HDMI
    from spi2hdmi_video import VideoPlayer
except ImportError:
    raise ImportError(
        "直接运行主文件；不要只上传 main 文件单独运行。"
    )

VIDEO_PATH = "/root/badapple_320.mp4"


class _ExitButton:

    def __init__(self):
        self.pressed = False
        self._key = None
        try:
            def _cb(key_id, state):
                self.pressed = True
            self._key = key.Key(_cb)
        except Exception:
            pass

    def close(self):
        try:
            if self._key:
                self._key.close()
        except Exception:
            pass


def restore_direct_display(s2h):
    """摄像头画面直推 HDMI 屏（复用 main() 的驱动实例），按 USER 键退出。
    优先相机 RGB565 直通；相机不支持时降级为 RGB888 + 软件转换。"""
    print("[main] restore: camera -> hdmi display")
    btn = _ExitButton()
    try:
        try:
            cam = camera.Camera(320, 240, image.Format.FMT_RGB565)
            use_convert = False
        except RuntimeError:
            print("[main] camera RGB565 unsupported, fallback: RGB888 + convert")
            cam = camera.Camera(320, 240)          # RGB888
            use_convert = True
        if not use_convert:
            while not app.need_exit() and not btn.pressed:
                s2h.show_image(cam.read())
        else:
            buf = np.empty(320 * 240 * 2, np.uint8)    # 复用的 RGB565 输出缓冲
            while not app.need_exit() and not btn.pressed:
                a = np.frombuffer(cam.read().to_bytes(), np.uint8).reshape(240, 320, 3)
                v = ((a[..., 0].astype(np.uint16) >> 3) << 11) | \
                    ((a[..., 1].astype(np.uint16) >> 2) << 5) | \
                    (a[..., 2].astype(np.uint16) >> 3)
                buf[0::2] = (v >> 8).ravel()
                buf[1::2] = (v & 0xFF).ravel()
                s2h.show_frame(bytes(buf))
    finally:
        btn.close()
    print("[main] exit")

def main():
    s2h = SPI2HDMI(freq=26_000_000)
    try:
        VideoPlayer(s2h, VIDEO_PATH).run()
    finally:
        try:
            s2h.fill(0x0000)
        except Exception:
            pass
    restore_direct_display(s2h)

if __name__ == "__main__":
    main()
