"""
spi2hdmi.py — Sipeed SPI2HDMI 模块纯 Python 驱动（基于 MaixPy API）

模块资料: https://wiki.sipeed.com/hardware/zh/modules/spi2hdmi/spi2hdmi.html
指令集兼容 ILI9341（CASET/PASET/RAMWR/COLMOD/MADCTL...），
另有扩展指令：0x88 放大倍数、0x8B 输出模式、0x89 灰度基色、0x8A 调色板、
0x8E HDMI 音频。

音频接口（0x8E）：
  - PCM 格式固定为 48kHz / 16bit / 单声道 / 低字节在前（小端）。
  - SPI 模式下每个音频包 = 命令字节 0x8E + 一段 PCM 载荷；

接线（MaixCAM2 SPI2:
    模块 SCK -> B20 (SPI2_SCK)
    模块 CS  -> B21 (SPI2_CS1, 硬件片选, 低有效)
    模块 IO0 -> B18 (SPI2_MOSI)
    模块 IO1 -> B19 (复用为 GPIOB19, 软件 D/C)
    模块 5V/GND -> 5V / GND
    IO2/IO3/RST/TE 悬空（IO3 在复位释放时悬空 => SPI 模式）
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

    OUTPUT_RES = {MODE_640x480_60: (640, 480), MODE_1280x720_30: (1280, 720)}
    SCALE_MAX = {MODE_640x480_60: 4, MODE_1280x720_30: 3}
    BASE_SCALE = {MODE_640x480_60: 1, MODE_1280x720_30: 2}

    # 每种色深每像素字节数
    _BPP_X8 = {FMT_RGB565: 16, FMT_RGB332: 8, FMT_PAL16: 4,
               FMT_GRAY4: 4, FMT_GRAY2: 2, FMT_MONO1: 1}

    def __init__(self, spi_id=2, sck_pin="B20", mosi_pin="B18", cs_pin="B21",
                 dc_pin="B19", freq=6_500_000, chunk_size=4096):
        """
        初始化 SPI2HDMI 驱动，配置引脚复用并打开 SPI 总线。

        Args:
            spi_id (int): SPI 总线号。
            sck_pin (str): SPI 时钟引脚名。
            mosi_pin (str): SPI 数据输出引脚名。
            cs_pin (str): SPI 片选引脚。
            dc_pin (str): D/C引脚名。
            freq (int): SPI 时钟频率（Hz）。
            chunk_size (int): 单帧数据分块大小（字节）。

        Raises:
            Exception: 引脚复用配置失败时由 ``err.check_raise`` 抛出。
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
        """
        底层 SPI 写，要求全部字节写入成功。

        Args:
            data (bytes): 待写入的字节数据。

        Raises:
            OSError: 实际写入字节数与数据长度不符。
        """
        n = self._bus.write(data)
        if n != len(data):
            raise OSError(f"spi write {len(data)}B failed, ret={n}")

    def _cmd(self, cmd: int):
        """
        发送单字节命令。

        Args:
            cmd (int): 命令字节（0x00-0xFF）。
        """
        self._dc.value(0)
        self._write(bytes([cmd]))

    def _data(self, data: bytes):
        """
        发送数据。

        Args:
            data (bytes): 待发送的数据。
        """
        self._dc.value(1)
        self._write(data)

    def _cmd_with_params(self, cmd: int, params: bytes):
        """
        发送带有参数的命令。

        Args:
            cmd (int): 命令字节。
            params (bytes): 命令参数，可为空。
        """
        self._cmd(cmd)
        if params:
            self._data(params)

    # ------------------------------------------------ 控制指令
    def reset(self):
        """软件复位"""
        self._cmd(self._SWRESET)
        time.sleep_ms(150)

    def set_format(self, fmt: int):
        """
        设置像素格式。

        Args:
            fmt (int): 像素格式，取 ``FMT_RGB565`` / ``FMT_RGB332`` / ``FMT_PAL16`` /
                ``FMT_GRAY4`` / ``FMT_GRAY2`` / ``FMT_MONO1`` 之一。

        Raises:
            ValueError: 不支持的像素格式。
        """
        if fmt not in self._BPP_X8:
            raise ValueError(f"unsupported pixel format 0x{fmt:02x}")
        self._cmd_with_params(self._COLMOD, bytes([fmt]))
        self.pixfmt = fmt

    def set_output_mode(self, mode: int):
        """
        设置 HDMI 输出模式。

        Args:
            mode (int): 输出模式，``MODE_640x480_60`` = 640x480@60Hz，
                ``MODE_1280x720_30`` = 1280x720@30Hz。

        Raises:
            ValueError: 不支持的输出模式。
        """
        if mode not in self.OUTPUT_RES:
            raise ValueError(f"unsupported output mode {mode}")
        self._cmd_with_params(self._OUTMODE, bytes([mode]))
        self.output_mode = mode
        time.sleep_ms(500)   # 等待显示器重新锁定

    def set_scale(self, scale: int):
        """
        设置放大倍数，并更新画布尺寸。
        画布 = 输出分辨率 >> scale（720p 模式实际倍数为 2^(scale+1)）。

        Args:
            scale (int): 放大参数，范围 0 到该输出模式的最大值。

        Raises:
            RuntimeError: 尚未调用 ``set_output_mode()``。
            ValueError: 放大参数超出当前输出模式允许范围。
        """
        if self.output_mode is None:
            raise RuntimeError("call set_output_mode() first")
        if not 0 <= scale <= self.SCALE_MAX[self.output_mode]:
            raise ValueError(f"scale {scale} out of range for mode {self.output_mode}")
        ow, oh = self.OUTPUT_RES[self.output_mode]
        factor = self.BASE_SCALE[self.output_mode] << scale
        cw, ch = ow // factor, oh // factor
        self._cmd_with_params(self._SCALE, bytes([scale]))
        self.scale = scale
        self.canvas_w, self.canvas_h = cw, ch

    def configure(self, output_mode=MODE_640x480_60, scale=0, pixfmt=FMT_RGB565):
        """
        配置：复位 + 输出模式 + 放大倍数 + 色深 + 开显示。

        Args:
            output_mode (int): 输出模式，见 ``set_output_mode()``。
            scale (int): 放大参数，见 ``set_scale()``。
            pixfmt (int): 像素格式，见 ``set_format()``。

        Returns:
            tuple: (canvas_w, canvas_h) 画布宽高（像素）。
        """
        self.reset()
        self.set_output_mode(output_mode)
        self.set_scale(scale)
        self.set_format(pixfmt)
        self.display_on()
        return self.canvas_w, self.canvas_h

    def display_on(self):
        self._cmd(self._DISPON)

    def display_off(self):
        self._cmd(self._DISPOFF)

    def invert(self, on: bool):
        self._cmd(self._INVON if on else self._INVOFF)

    def write_pcm_chunk(self, pcm16le: bytes):
        """
        写入单块音频：命令 0x8E + 一块 PCM 载荷。

        Args:
            pcm16le (bytes): 16bit 小端 PCM 数据，长度不超过 chunk_size。

        Raises:
            ValueError: 音频块超过 SPI 单事务长度限制。
        """
        if not pcm16le:
            return
        if len(pcm16le) > self.chunk_size:
            raise ValueError("pcm chunk exceeds spi transaction limit")
        self._cmd_with_params(self._AUDIO, pcm16le)

    def write_pixel_chunk(self, data, first: bool = False):
        """
        写入单块像素数据。

        Args:
            data (bytes-like): 像素数据块，长度不超过 chunk_size。
            first (bool): True 表示新窗口的首块（用 RAMWR 0x2C），
                False 表示续写（用 RAMWRC 0x3C）。

        Raises:
            ValueError: 数据块超过 chunk_size。
        """
        if len(data) > self.chunk_size:
            raise ValueError(f"pixel chunk {len(data)}B exceeds {self.chunk_size}B limit")
        self._cmd(self._RAMWR if first else self._RAMWRC)
        self._data(bytes(data))
    # ------------------------------------------------ HDMI 音频
    def stream_audio(self, data, between=None):
        """
        经 HDMI 输出音频流，按 chunk_size 逐块写入。

        Args:
            data (bytes-like): 16bit 小端单声道 PCM 数据（48kHz）。
            between (callable, optional): 写块间回调。
        """
        total = len(data)
        off = 0
        while off < total:
            end = min(off + self.chunk_size, total)
            self.write_pcm_chunk(data[off:end])
            off = end
            if between is not None:
                between()

    def write_audio(self, pcm16le: bytes):
        """
        经 HDMI 输出音频，自动按 chunk_size 分块发送。

        Args:
            pcm16le (bytes): 16bit 小端单声道 PCM 数据（48kHz）。
        """
        self.stream_audio(pcm16le)

    # ------------------------------------------------ 像素写入
    def set_frame_window(self, x0: int, y0: int, x1: int, y1: int):
        """
        设置写入窗口（含边界）

        Args:
        x0 (int): 窗口左上角的 X 坐标（列起始地址），含边界。
        y0 (int): 窗口左上角的 Y 坐标（行起始地址），含边界。
        x1 (int): 窗口右下角的 X 坐标（列结束地址），含边界。
                  必须满足 ``x1 >= x0``，且不超过屏幕宽度 - 1。
        y1 (int): 窗口右下角的 Y 坐标（行结束地址），含边界。
                  必须满足 ``y1 >= y0``，且不超过屏幕高度 - 1。

        Raises:
        无显式异常；若坐标超出屏幕范围，显示控制器行为未定义
        """
        self._cmd_with_params(self._CASET, bytes([x0 >> 8, x0 & 0xFF,
                                                  x1 >> 8, x1 & 0xFF]))
        self._cmd_with_params(self._PASET, bytes([y0 >> 8, y0 & 0xFF,
                                                  y1 >> 8, y1 & 0xFF]))

    def stream_pixels(self, data, between=None):
        """
        向当前窗口写像素字节流，按 chunk_size 逐块写入。

        Args:
            data (bytes-like): 像素数据。
            between (callable, optional): 写块间回调。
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
        """
        向当前窗口写像素字节流。

        Args:
            data (bytes-like): 像素数据。
        """
        self.stream_pixels(data)

    def show_frame(self, data):
        """
        整帧刷新：窗口设为整个画布并写入整帧数据。

        Args:
            data (bytes-like): 整帧像素数据。

        Raises:
            ValueError: 数据长度与整帧字节数不符。
        """
        need = self.canvas_w * self.canvas_h * self._BPP_X8[self.pixfmt] // 8
        if len(data) != need:
            raise ValueError(f"frame size mismatch: got {len(data)}, expect {need}")
        self.set_frame_window(0, 0, self.canvas_w - 1, self.canvas_h - 1)
        self.write_pixels(data)

    def show_image(self, img):
        """
        直接显示 maix.image.Image 对象。

        Args:
            img (maix.image.Image): 图像对象，尺寸须与画布一致。

        Raises:
            ValueError: 图像尺寸与画布不符，或字节布局与当前像素格式不匹配。
        """
        if (img.width(), img.height()) != (self.canvas_w, self.canvas_h):
            raise ValueError(f"image size {img.width()}x{img.height()} != canvas")
        data = img.to_bytes()
        expect = self.canvas_w * self.canvas_h * self._BPP_X8[self.pixfmt] // 8
        if len(data) != expect:
            raise ValueError(f"layout mismatch: {len(data)}B, expect {expect}B; "
                             f"convert before show")
        self.show_frame(data)

    def fill(self, color: int, x0=0, y0=0, x1=None, y1=None):
        """
        用当前像素格式的颜色填充窗口，越界坐标收敛到画布内。

        Args:
            color (int): 颜色值，语义随 pixfmt 而定：RGB565/RGB332 为颜色值，
                PAL16 为调色板索引，GRAY4/GRAY2 为灰度值，MONO1 为黑白值。
            x0 (int): 填充区域左上角 X 坐标，默认 0。
            y0 (int): 填充区域左上角 Y 坐标，默认 0。
            x1 (int): 填充区域右下角 X 坐标（含边界），默认画布宽度 - 1。
            y1 (int): 填充区域右下角 Y 坐标（含边界），默认画布高度 - 1。

        Raises:
            RuntimeError: 尚未配置像素格式（未调用 ``configure()`` / ``set_format()``）。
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

    def deinit(self):
        """
        释放实例占用的全部硬件资源：关显示、释放 SPI 总线与 D/C 引脚。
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
