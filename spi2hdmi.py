"""
spi2hdmi.py — Sipeed SPI2HDMI 模块纯 Python 驱动（基于 MaixPy API）

模块资料: https://wiki.sipeed.com/hardware/zh/modules/spi2hdmi/spi2hdmi.html
指令集兼容 ILI9341（CASET/PASET/RAMWR/COLMOD/MADCTL...），
另有扩展指令：0x88 放大倍数、0x8B 输出模式、0x89 灰度基色、0x8A 调色板、
0x8E HDMI 音频。

音频接口（0x8E）：
  - PCM 格式固定为 48kHz / 16bit / 单声道 / 低字节在前（小端）。
  - SPI 模式下每个音频包 = 命令字节 0x8E + 一段 PCM 载荷；

接线（MaixCAM2 SPI2，已在本机 pinmap 确认）:
    模块 SCK -> B20 (SPI2_SCK)
    模块 CS  -> B21 (SPI2_CS1, 硬件片选, 低有效)
    模块 IO0 -> B18 (SPI2_MOSI)
    模块 IO1 -> B19 (复用为 GPIOB19, 软件 D/C)
    模块 5V/GND -> 5V / GND
    IO2/IO3/RST/TE 悬空（IO3 在复位释放时悬空 => SPI 模式）

注意：模块只收不发（无 MISO），写数据即全部交互。
"""

from maix import spi, gpio, pinmap, err, time


class SPI2HDMI:
    """SPI2HDMI 模块驱动对象。只依赖 maix.spi / maix.gpio / maix.pinmap。"""

    # ---- 输出模式（0x8B 指令参数）----
    MODE_640x480_60 = 0
    MODE_1280x720_30 = 1

    # ---- 色深（0x3A 指令参数）----
    FMT_RGB565 = 0x55   # 2 字节/像素, 高字节在前
    FMT_RGB332 = 0x32   # 1 字节/像素
    FMT_PAL16 = 0x24    # 半字节/像素, 16 色调色板
    FMT_GRAY4 = 0x14    # 半字节/像素, 4 位灰度
    FMT_GRAY2 = 0x12    # 1/4 字节/像素, 2 位灰度
    FMT_MONO1 = 0x11    # 1/8 字节/像素, 黑白

    # ---- ILI9341 兼容指令 ----
    _SWRESET = 0x01
    _CASET = 0x2A
    _PASET = 0x2B
    _RAMWR = 0x2C
    _RAMWRC = 0x3C
    _MADCTL = 0x36
    _COLMOD = 0x3A
    _INVOFF = 0x20
    _INVON = 0x21
    _DISPOFF = 0x28
    _DISPON = 0x29
    # ---- 扩展指令 ----
    _SCALE = 0x88
    _OUTMODE = 0x8B
    _AUDIO = 0x8E

    # 模块音频规格
    AUDIO_SAMPLE_RATE = 48000
    AUDIO_BYTES_PER_SAMPLE = 2     # 16bit
    AUDIO_CHANNELS = 1             # 单声道

    # 各输出模式的输出分辨率、允许的放大参数范围、放大参数 0 对应的实际倍数
    _OUTPUT_RES = {MODE_640x480_60: (640, 480), MODE_1280x720_30: (1280, 720)}
    _SCALE_MAX = {MODE_640x480_60: 4, MODE_1280x720_30: 3}
    _BASE_SCALE = {MODE_640x480_60: 1, MODE_1280x720_30: 2}

    # 每种色深每像素字节数
    _BPP_X8 = {FMT_RGB565: 16, FMT_RGB332: 8, FMT_PAL16: 4,
               FMT_GRAY4: 4, FMT_GRAY2: 2, FMT_MONO1: 1}

    def __init__(self, spi_id=2, sck_pin="B20", mosi_pin="B18", cs_pin="B21",
                 dc_pin="B19", freq=6_500_000, chunk_size=4096):
        """
        spi_id:     SPI 总线号（MaixCAM2 上 SPI2 对应 B18/B19/B20/B21）
        freq:       SPI 时钟，MaixCAM2 上限 26MHz；模块上限 80MHz。
        chunk_size: 单帧数据分块大小。块间用 RAMWRC(0x3C) 续写。
        """
        self.spi_id = spi_id
        self.freq = freq
        self.chunk_size = chunk_size

        # 引脚复用：三根 SPI 信号 + D/C 用普通 GPIO
        err.check_raise(pinmap.set_pin_function(sck_pin, f"SPI{spi_id}_SCK"),
                        f"set {sck_pin} SPI{spi_id}_SCK failed")
        err.check_raise(pinmap.set_pin_function(mosi_pin, f"SPI{spi_id}_MOSI"),
                        f"set {mosi_pin} SPI{spi_id}_MOSI failed")
        err.check_raise(pinmap.set_pin_function(cs_pin, f"SPI{spi_id}_CS1"),
                        f"set {cs_pin} SPI{spi_id}_CS1 failed")
        err.check_raise(pinmap.set_pin_function(dc_pin, f"GPIO{dc_pin}"),
                        f"set {dc_pin} GPIO failed")

        self._dc = gpio.GPIO(dc_pin, gpio.Mode.OUT)
        self._dc.value(1)

        # 模块要求 SPI 模式 0、高位在前（MaixPy SPI 默认即 MSB first、8bit）
        self._bus = spi.SPI(spi_id, spi.Mode.MASTER, freq,
                            polarity=0, phase=0, bits=8,
                            hw_cs=-1, cs_active_low=True)

        self.output_mode = None
        self.scale = None
        self.pixfmt = None
        self.canvas_w = 0
        self.canvas_h = 0

    # ------------------------------------------------ 底层收发
    def _write(self, data: bytes):
        n = self._bus.write(data)
        if n != len(data):
            raise OSError(f"spi write {len(data)}B failed, ret={n}")

    def _cmd(self, cmd: int):
        self._dc.value(0)
        self._write(bytes([cmd]))

    def _data(self, data: bytes):
        self._dc.value(1)
        self._write(data)

    def _cmd_with_params(self, cmd: int, params: bytes):
        self._cmd(cmd)
        if params:
            self._data(params)

    # ------------------------------------------------ 控制指令
    def reset(self):
        """软件复位"""
        self._cmd(self._SWRESET)
        time.sleep_ms(150)

    def set_format(self, fmt: int):
        if fmt not in self._BPP_X8:
            raise ValueError(f"unsupported pixel format 0x{fmt:02x}")
        self._cmd_with_params(self._COLMOD, bytes([fmt]))
        self.pixfmt = fmt

    def set_output_mode(self, mode: int):
        """0 = 640x480@60Hz, 1 = 1280x720@30Hz。"""
        if mode not in self._OUTPUT_RES:
            raise ValueError(f"unsupported output mode {mode}")
        self._cmd_with_params(self._OUTMODE, bytes([mode]))
        self.output_mode = mode
        time.sleep_ms(500)   # 等待显示器重新锁定

    def set_scale(self, scale: int):
        """设置放大倍数。画布 = 输出分辨率 >> scale（720p 模式实际倍数为 2^(scale+1)）。"""
        if self.output_mode is None:
            raise RuntimeError("call set_output_mode() first")
        cw, ch = self.canvas_size(self.output_mode, scale)
        self._cmd_with_params(self._SCALE, bytes([scale]))
        self.scale = scale
        self.canvas_w, self.canvas_h = cw, ch

    def configure(self, output_mode=MODE_640x480_60, scale=0, pixfmt=FMT_RGB565):
        """设置输出模式 + 放大倍数 + 色深，返回 (canvas_w, canvas_h)。"""
        self.reset()
        self.set_output_mode(output_mode)
        self.set_scale(scale)
        self.set_format(pixfmt)
        self.display_on()
        return self.canvas_w, self.canvas_h

    def output_resolution(self):
        """当前输出模式的 HDMI 输出分辨率 (w, h)。未配置时为 None。"""
        if self.output_mode is None:
            return None
        return self._OUTPUT_RES[self.output_mode]

    def display_on(self):
        self._cmd(self._DISPON)

    def display_off(self):
        self._cmd(self._DISPOFF)

    def invert(self, on: bool):
        self._cmd(self._INVON if on else self._INVOFF)

    def write_pcm_chunk(self, pcm16le: bytes):
        """单块音频：一个 0x8E + ≤chunk_size 的 PCM 载荷。"""
        if not pcm16le:
            return
        if len(pcm16le) > self.chunk_size:
            raise ValueError("pcm chunk exceeds spi transaction limit")
        self._cmd_with_params(self._AUDIO, pcm16le)

    def write_pixel_chunk(self, data, first: bool = False):
        """单块写像素"""
        if len(data) > self.chunk_size:
            raise ValueError(f"pixel chunk {len(data)}B exceeds {self.chunk_size}B limit")
        self._cmd(self._RAMWR if first else self._RAMWRC)
        self._data(bytes(data))
    # ------------------------------------------------ HDMI 音频
    def write_audio(self, pcm16le: bytes):
        """经 HDMI 输出音频。"""
        if not pcm16le:
            return
        for off in range(0, len(pcm16le), self.chunk_size):
            self.write_pcm_chunk(pcm16le[off:off + self.chunk_size])

    # ------------------------------------------------ 像素写入
    def set_frame_window(self, x0: int, y0: int, x1: int, y1: int):
        """设置写入窗口（含边界）"""
        self._cmd_with_params(self._CASET, bytes([x0 >> 8, x0 & 0xFF,
                                                  x1 >> 8, x1 & 0xFF]))
        self._cmd_with_params(self._PASET, bytes([y0 >> 8, y0 & 0xFF,
                                                  y1 >> 8, y1 & 0xFF]))

    def stream_pixels(self, data, between=None):
        """
        向当前窗口写像素字节流，逐块写入，块间调用 between()。
        """
        total = len(data)
        off = 0
        first = True
        while off < total:
            end = min(off + self.chunk_size, total)
            self.write_pixel_chunk(data[off:end], first=first)
            first = False
            off = end
            if between is not None:
                between()

    def write_pixels(self, data):
        """向当前窗口写像素字节流。"""
        self.stream_pixels(data)

    def frame_bytes(self) -> int:
        """当前画布整帧字节数。"""
        return self.canvas_w * self.canvas_h * self._BPP_X8[self.pixfmt] // 8

    def show_frame(self, data):
        """整帧刷新：窗口设为整个画布，然后写入 data（长度须等于 frame_bytes()）。"""
        need = self.frame_bytes()
        if len(data) != need:
            raise ValueError(f"frame size mismatch: got {len(data)}, expect {need}")
        self.set_frame_window(0, 0, self.canvas_w - 1, self.canvas_h - 1)
        self.write_pixels(data)

    def show_image(self, img):
        """直接显示 maix.image.Image类。"""
        if (img.width(), img.height()) != (self.canvas_w, self.canvas_h):
            raise ValueError(f"image size {img.width()}x{img.height()} != canvas")
        data = img.to_bytes()
        if len(data) != self.frame_bytes():
            raise ValueError(f"layout mismatch: {len(data)}B, expect "
                             f"{self.frame_bytes()}B; convert before show")
        self.show_frame(data)

    def fill(self, color: int, x0=0, y0=0, x1=None, y1=None):
        """用当前像素格式的「颜色」填充窗口（默认整画布），越界坐标收敛到画布内。

        color 语义随 pixfmt 而定：
          FMT_RGB565        16bit RGB565 值
          FMT_RGB332         8bit RGB332 值
          FMT_PAL16          4bit 调色板索引
          FMT_GRAY4          4bit 灰度值
          FMT_GRAY2          2bit 灰度值
          FMT_MONO1          1bit 黑白值
        """
        bits = self._BPP_X8.get(self.pixfmt)
        if bits is None:
            raise RuntimeError("fill() 需要先 configure() 设置像素格式")
        if x1 is None:
            x1 = self.canvas_w - 1
        if y1 is None:
            y1 = self.canvas_h - 1
        # 完全越界 -> 无操作，避免 CASET/PASET 写出画布范围
        if x1 < 0 or y1 < 0 or x0 >= self.canvas_w or y0 >= self.canvas_h:
            return
        # 收敛到画布内
        x0 = max(0, min(x0, self.canvas_w - 1))
        y0 = max(0, min(y0, self.canvas_h - 1))
        x1 = max(0, min(x1, self.canvas_w - 1))
        y1 = max(0, min(y1, self.canvas_h - 1))
        w = x1 - x0 + 1
        h = y1 - y0 + 1
        if w <= 0 or h <= 0:
            return

        n = w * h
        color &= (1 << bits) - 1
        # 构造可重复的「整字节」模板 unit，及一个 unit 覆盖的像素数 ppu
        if bits >= 8:
            ppu = 1
            unit = (bytes([color >> 8, color & 0xFF]) if bits == 16
                    else bytes([color]))
        else:
            ppu = 8 // bits
            b = 0
            for i in range(ppu):                 # 高位像素在前
                b |= color << (8 - bits - i * bits)
            unit = bytes([b])

        full_units = n // ppu
        tail_pixels = n % ppu

        self.set_frame_window(x0, y0, x1, y1)
        units_per_chunk = max(1, self.chunk_size // len(unit))
        chunk = unit * units_per_chunk
        first = True
        done = 0
        while done < full_units:
            k = min(units_per_chunk, full_units - done)
            self.write_pixel_chunk(chunk[: k * len(unit)], first=first)
            first = False
            done += k
        if tail_pixels:                            # 末字节只保留高位像素，低位补 0
            b = 0
            for i in range(tail_pixels):
                b |= color << (8 - bits - i * bits)
            self.write_pixel_chunk(bytes([b]), first=first)

    def close(self):
        """释放实例占用的全部硬件资源：关闭显示、释放 SPI 总线与 D/C 引脚。

        调用后实例即「关闭」——底层硬件句柄已归还系统，不应再调用本实例的方法；
        但 Python 对象本身仍在，如需彻底解除引用请由调用方 `del` / 置 None。
        """
        try:
            self.display_off()
        except Exception:
            pass
        for name in ("_bus", "_dc"):
            obj = getattr(self, name, None)
            if obj is None:
                continue
            for meth in ("close", "deinit"):   # 兼容不同 MaixPy 版本的释放方法名
                fn = getattr(obj, meth, None)
                if fn is not None:
                    try:
                        fn()
                    except Exception:
                        pass
                    break
            setattr(self, name, None)

    # ------------------------------------------------ 画布能力查询（低层）
    def max_scale(self, mode: int) -> int:
        """返回某输出模式允许的最大放大倍数参数。"""
        if mode not in self._SCALE_MAX:
            raise ValueError(f"unsupported output mode {mode}")
        return self._SCALE_MAX[mode]

    def canvas_size(self, mode: int, scale: int):
        """返回 (mode, scale) 组合对应的画布尺寸 (w, h)。纯硬件事实，无选择策略。"""
        if mode not in self._OUTPUT_RES:
            raise ValueError(f"unsupported output mode {mode}")
        if not 0 <= scale <= self._SCALE_MAX[mode]:
            raise ValueError(f"scale {scale} out of range for mode {mode}")
        ow, oh = self._OUTPUT_RES[mode]
        factor = self._BASE_SCALE[mode] << scale
        return ow // factor, oh // factor
