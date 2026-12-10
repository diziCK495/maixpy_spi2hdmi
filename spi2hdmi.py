"""
SPI2HDMI driver for MaixPy v4 (MaixCAM2)
Partly generated with AI assistance, roughly reviewed.
See README.md for details. Review before production use.

Module datasheet: https://wiki.sipeed.com/hardware/zh/modules/spi2hdmi/spi2hdmi.html
The instruction set is compatible with ILI9341 (CASET/PASET/RAMWR/COLMOD/MADCTL...),
plus these extended instructions: 0x88 scale factor, 0x8B output mode, 0x89 grayscale
base color, 0x8A palette, and 0x8E HDMI audio.

Audio interface (0x8E):
  - PCM format is fixed at 48kHz / 16bit / mono / low byte first (little-endian).
  - In SPI mode each audio packet = command byte 0x8E + one chunk of PCM payload.

Wiring (MaixCAM2 SPI2):
    Module SCK -> B20 (SPI2_SCK)
    Module CS  -> B21 (SPI2_CS1, hardware chip select, active low)
    Module IO0 -> B18 (SPI2_MOSI)
    Module IO1 -> B19 (reused as GPIOB19, software D/C)
    Module 5V/GND -> 5V / GND
    IO2/IO3/RST/TE floating (IO3 floating at reset release => SPI mode)
"""

from maix import spi, gpio, pinmap, err, time


class SPI2HDMI:
    """SPI2HDMI module driver object. Depends only on maix.spi / maix.gpio / maix.pinmap."""

    # ---- Output mode (0x8B command parameter) ----
    MODE_640x480_60 = 0
    MODE_1280x720_30 = 1

    # ---- Color depth (0x3A command parameter) ----
    FMT_RGB565 = 0x55   # 2 bytes/pixel, high byte first
    FMT_RGB332 = 0x32   # 1 byte/pixel
    FMT_PAL16 = 0x24    # half byte/pixel, 16-color palette
    FMT_GRAY4 = 0x14    # half byte/pixel, 4-bit grayscale
    FMT_GRAY2 = 0x12    # 1/4 byte/pixel, 2-bit grayscale
    FMT_MONO1 = 0x11    # 1/8 byte/pixel, monochrome

    # ---- ILI9341 compatible instructions ----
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
    # ---- Extended instructions ----
    _SCALE = 0x88
    _OUTMODE = 0x8B
    _AUDIO = 0x8E

    # Module audio specification
    AUDIO_SAMPLE_RATE = 48000
    AUDIO_BYTES_PER_SAMPLE = 2     # 16bit
    AUDIO_CHANNELS = 1             # mono

    _AUDIO_BYTES_PER_MS = 96  # 48000 Hz × 2 B

    OUTPUT_RES = {MODE_640x480_60: (640, 480), MODE_1280x720_30: (1280, 720)}
    SCALE_MAX = {MODE_640x480_60: 4, MODE_1280x720_30: 3}
    BASE_SCALE = {MODE_640x480_60: 1, MODE_1280x720_30: 2}

    # Bits per pixel for each color format
    _BPP_X8 = {FMT_RGB565: 16, FMT_RGB332: 8, FMT_PAL16: 4,
               FMT_GRAY4: 4, FMT_GRAY2: 2, FMT_MONO1: 1}

    def __init__(self, spi_id=2, sck_pin="B20", mosi_pin="B18", cs_pin="B21",
                 dc_pin="B19", freq=6_500_000, chunk_size=4096):
        """
        Initialize the SPI2HDMI driver: configure pin muxing and open the SPI bus.

        Args:
            spi_id (int): SPI bus number.
            sck_pin (str): SPI clock pin name.
            mosi_pin (str): SPI data output pin name.
            cs_pin (str): SPI chip-select pin.
            dc_pin (str): D/C pin name.
            freq (int): SPI clock frequency (Hz).
            chunk_size (int): Chunk size for per-frame data writes (bytes).

        Raises:
            Exception: Raised by ``err.check_raise`` when pin-mux configuration fails.
        """
        self.spi_id = spi_id
        self.freq = freq
        self.chunk_size = chunk_size

        # Pin mux: three SPI signals + D/C as a normal GPIO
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

        # The module requires SPI mode 0, MSB first (MaixPy SPI defaults to MSB first, 8-bit)
        self._bus = spi.SPI(spi_id, spi.Mode.MASTER, freq,
                            polarity=0, phase=0, bits=8,
                            hw_cs=-1, cs_active_low=True)

        self.output_mode: int | None = None
        self.scale: int | None = None
        self.pixfmt: int | None = None
        self.canvas_w = 0
        self.canvas_h = 0

        self._audio_clock_t0: int | None = None
        self._audio_sched_bytes = 0
        self._audio_lead_ms = 4

    def deinit(self):
        """
        Release all hardware resources held by the instance: turn off the display,
        release the SPI bus and the D/C pin.
        """
        try:
            self.display_off()
        except Exception:
            pass
        for name in ("_bus", "_dc"):
            obj = getattr(self, name, None)
            if obj is not None:
                try:
                    obj.deinit()
                except Exception:
                    pass
            setattr(self, name, None)

    # ------------------------------------------------ Low-level send/receive
    def _write(self, data: bytes):
        """
        Low-level SPI write; requires all bytes to be written successfully.

        Args:
            data (bytes): Byte data to write.

        Raises:
            OSError: The actual number of bytes written differs from the data length.
        """
        n = self._bus.write(data)
        if n != len(data):
            raise OSError(f"spi write {len(data)}B failed, ret={n}")

    def _cmd(self, cmd: int):
        """
        Send a single-byte command.

        Args:
            cmd (int): Command byte (0x00-0xFF).
        """
        self._dc.value(0)
        self._write(bytes([cmd]))

    def _data(self, data: bytes):
        """
        Send data.

        Args:
            data (bytes): Data to send.
        """
        self._dc.value(1)
        self._write(data)

    def _cmd_with_params(self, cmd: int, params: bytes):
        """
        Send a command with parameters.

        Args:
            cmd (int): Command byte.
            params (bytes): Command parameters; may be empty.
        """
        self._cmd(cmd)
        if params:
            self._data(params)
    def _require_pixfmt(self) -> int:
        """
        Return the configured pixel format, raising if it is not set yet.

        Call this at the top of any method that interprets pixel data, so a
        missing ``configure()``/``set_format()`` fails fast with an actionable
        message instead of a cryptic ``KeyError: None`` from the format tables.

        Returns:
            int: Current pixel format, one of the ``FMT_*`` constants.

        Raises:
            RuntimeError: If the pixel format has not been configured yet
                (neither ``configure()`` nor ``set_format()`` has been called).
        """
        fmt = self.pixfmt
        if fmt is None:
            raise RuntimeError("pixel format not configured; call configure() or set_format() first")
        return fmt
    # ------------------------------------------------ Control commands
    def reset(self):
        """Software reset."""
        self._cmd(self._SWRESET)
        time.sleep_ms(150)

    def set_format(self, fmt: int):
        """
        Set the pixel format.

        Args:
            fmt (int): Pixel format, one of ``FMT_RGB565`` / ``FMT_RGB332`` /
                ``FMT_PAL16`` / ``FMT_GRAY4`` / ``FMT_GRAY2`` / ``FMT_MONO1``.

        Raises:
            ValueError: Unsupported pixel format.
        """
        if fmt not in self._BPP_X8:
            raise ValueError(f"unsupported pixel format 0x{fmt:02x}")
        self._cmd_with_params(self._COLMOD, bytes([fmt]))
        self.pixfmt = fmt

    def set_output_mode(self, mode: int):
        """
        Set the HDMI output mode.

        Args:
            mode (int): Output mode; ``MODE_640x480_60`` = 640x480@60Hz,
                ``MODE_1280x720_30`` = 1280x720@30Hz.

        Raises:
            ValueError: Unsupported output mode.
        """
        if mode not in self.OUTPUT_RES:
            raise ValueError(f"unsupported output mode {mode}")
        self._cmd_with_params(self._OUTMODE, bytes([mode]))
        self.output_mode = mode
        time.sleep_ms(500)   # wait for the display to re-lock

    def set_scale(self, scale: int):
        """
        Set the scale factor and update the canvas size.
        Canvas = output resolution >> scale (in 720p mode the actual factor is
        2^(scale+1)).

        Args:
            scale (int): Scale parameter, from 0 up to the maximum for the output mode.

        Raises:
            RuntimeError: ``set_output_mode()`` has not been called yet.
            ValueError: The scale parameter exceeds the allowed range of the current output mode.
        """
        mode = self.output_mode
        if mode is None:
            raise RuntimeError("call set_output_mode() first")
        if not 0 <= scale <= self.SCALE_MAX[mode]:
            raise ValueError(f"scale {scale} out of range for mode {mode}")
        ow, oh = self.OUTPUT_RES[mode]
        factor = self.BASE_SCALE[mode] << scale
        cw, ch = ow // factor, oh // factor
        self._cmd_with_params(self._SCALE, bytes([scale]))
        self.scale = scale
        self.canvas_w, self.canvas_h = cw, ch

    def configure(self, output_mode=MODE_640x480_60, scale=0, pixfmt=FMT_RGB565):
        """
        Configure: reset + output mode + scale factor + color depth + display on.

        Args:
            output_mode (int): Output mode; see ``set_output_mode()``.
            scale (int): Scale parameter; see ``set_scale()``.
            pixfmt (int): Pixel format; see ``set_format()``.

        Returns:
            tuple: (canvas_w, canvas_h) canvas width and height (pixels).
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
        Write one chunk of audio: command 0x8E + one chunk of PCM payload.

        Args:
            pcm16le (bytes): 16-bit little-endian PCM data, no longer than chunk_size.

        Raises:
            ValueError: The audio chunk exceeds the SPI single-transaction length limit.
        """
        if not pcm16le:
            return
        if len(pcm16le) > self.chunk_size:
            raise ValueError("pcm chunk exceeds spi transaction limit")
        self._cmd_with_params(self._AUDIO, pcm16le)
        if self._audio_clock_t0 is None:
            self._audio_clock_t0 = time.ticks_ms()
        self._audio_sched_bytes += len(pcm16le)


    def write_pixel_chunk(self, data, first: bool = False):
        """
        Write one chunk of pixel data.

        Args:
            data (bytes-like): Pixel data chunk, no longer than chunk_size.
            first (bool): True for the first chunk of a new window (uses RAMWR 0x2C),
                False for a continuation write (uses RAMWRC 0x3C).

        Raises:
            ValueError: The data chunk exceeds chunk_size.
        """
        if len(data) > self.chunk_size:
            raise ValueError(f"pixel chunk {len(data)}B exceeds {self.chunk_size}B limit")
        self._cmd(self._RAMWR if first else self._RAMWRC)
        self._data(bytes(data))
    # ------------------------------------------------ HDMI audio
    def stream_audio(self, data, between=None, reset_clock=True):
        """
        Output an audio stream over HDMI, writing it chunk-by-chunk according to chunk_size.

        Args:
            data (bytes-like): 16-bit little-endian mono PCM data (48kHz).
            between (callable, optional): Callback invoked between chunk writes.
        """
        if reset_clock:
            self._audio_clock_t0 = None
            self._audio_sched_bytes = 0
        total = len(data)
        off = 0
        while off < total:
            end = min(off + self.chunk_size, total)
            self.write_pcm_chunk(data[off:end])
            off = end
            if between is not None:
                between()

    def audio_pace(self):
        """
        Fill the remaining gap of the current audio chunk's playback budget
        with sleep, so chunk writes stay paced to the 48kHz consume rate. ...
        """
        t0 = self._audio_clock_t0
        if t0 is None:
            return
        due = (t0 + self._audio_sched_bytes // self._AUDIO_BYTES_PER_MS
               - self._audio_lead_ms)
        remaining = due - time.ticks_ms()
        if remaining > 0:
            time.sleep_ms(remaining)

    def write_audio(self, pcm16le: bytes):
        """
        Output audio over HDMI, automatically splitting it into chunk_size blocks.

        Args:
            pcm16le (bytes): 16-bit little-endian mono PCM data (48kHz).
        """
        self.stream_audio(pcm16le)

    # ------------------------------------------------ Pixel writing
    def set_frame_window(self, x0: int, y0: int, x1: int, y1: int):
        """
        Set the write window (inclusive bounds).

        Args:
            x0 (int): X coordinate of the window's top-left corner (column start
                address), inclusive.
            y0 (int): Y coordinate of the window's top-left corner (row start
                address), inclusive.
            x1 (int): X coordinate of the window's bottom-right corner (column end
                address), inclusive. Must satisfy ``x1 >= x0`` and not exceed
                screen width - 1.
            y1 (int): Y coordinate of the window's bottom-right corner (row end
                address), inclusive. Must satisfy ``y1 >= y0`` and not exceed
                screen height - 1.

        Raises:
            No explicit exception; if the coordinates exceed the screen range,
            the display controller's behavior is undefined.
        """
        self._cmd_with_params(self._CASET, bytes([x0 >> 8, x0 & 0xFF,
                                                  x1 >> 8, x1 & 0xFF]))
        self._cmd_with_params(self._PASET, bytes([y0 >> 8, y0 & 0xFF,
                                                  y1 >> 8, y1 & 0xFF]))

    def stream_pixels(self, data, between=None):
        """
        Write a pixel byte stream to the current window, chunk-by-chunk according to chunk_size.

        Args:
            data (bytes-like): Pixel data.
            between (callable, optional): Callback invoked between chunk writes.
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
        Write a pixel byte stream to the current window.

        Args:
            data (bytes-like): Pixel data.
        """
        self.stream_pixels(data)

    def show_frame(self, data):
        """
        Full-frame refresh: set the window to the entire canvas and write a whole frame of data.

        Args:
            data (bytes-like): Full-frame pixel data.

        Raises:
            ValueError: The data length does not match the full-frame byte count.
        """
        fmt = self._require_pixfmt()
        need = (self.canvas_w * self.canvas_h * self._BPP_X8[fmt] + 7) // 8
        if len(data) != need:
            raise ValueError(f"frame size mismatch: got {len(data)}, expect {need}")
        self.set_frame_window(0, 0, self.canvas_w - 1, self.canvas_h - 1)
        self.write_pixels(data)

    def show_image(self, img):
        """
        Directly display a maix.image.Image object.

        Args:
            img (maix.image.Image): Image object; its size must match the canvas.

        Raises:
            ValueError: The image size does not match the canvas, or the byte
                layout does not match the current pixel format.
        """
        fmt = self._require_pixfmt()
        if (img.width(), img.height()) != (self.canvas_w, self.canvas_h):
            raise ValueError(f"image size {img.width()}x{img.height()} != canvas")
        data = img.to_bytes()
        expect = (self.canvas_w * self.canvas_h * self._BPP_X8[fmt] + 7) // 8
        if len(data) != expect:
            raise ValueError(f"layout mismatch: {len(data)}B, expect {expect}B; "
                             f"convert before show")
        self.show_frame(data)

    def fill(self, color: int, x0=0, y0=0, x1=None, y1=None):
        """
        Fill a window with a color in the current pixel format; out-of-range
        coordinates are clamped into the canvas.

        Args:
            color (int): Color value; its meaning depends on pixfmt: an RGB color
                value for RGB565/RGB332, a palette index for PAL16, a grayscale
                value for GRAY4/GRAY2, and a monochrome value for MONO1.
            x0 (int): Top-left X coordinate of the fill area, default 0.
            y0 (int): Top-left Y coordinate of the fill area, default 0.
            x1 (int): Bottom-right X coordinate of the fill area (inclusive),
                default canvas width - 1.
            y1 (int): Bottom-right Y coordinate of the fill area (inclusive),
                default canvas height - 1.

        Raises:
            RuntimeError: The pixel format has not been configured yet (neither
                ``configure()`` nor ``set_format()`` has been called).
        """
        fmt = self._require_pixfmt()
        bits = self._BPP_X8[fmt]
        if x1 is None:
            x1 = self.canvas_w - 1
        if y1 is None:
            y1 = self.canvas_h - 1
        # Fully out of range -> no-op, avoid CASET/PASET writing outside the canvas
        if x1 < 0 or y1 < 0 or x0 >= self.canvas_w or y0 >= self.canvas_h:
            return
        # Clamp into the canvas
        x0 = max(0, min(x0, self.canvas_w - 1))
        y0 = max(0, min(y0, self.canvas_h - 1))
        x1 = max(0, min(x1, self.canvas_w - 1))
        y1 = max(0, min(y1, self.canvas_h - 1))

        if bits < 8:
            ppu = 8 // bits
            x0 = x0 // ppu * ppu
            w = x1 - x0 + 1
            x1 = min(x0 + (w + ppu - 1) // ppu * ppu - 1,
                     self.canvas_w - 1)
    
        w = x1 - x0 + 1
        h = y1 - y0 + 1
        if w <= 0 or h <= 0:
            return

        n = w * h
        color &= (1 << bits) - 1
        # Build a repeatable whole-byte template "unit", and the number of pixels
        # covered by one unit (ppu)
        if bits >= 8:
            ppu = 1
            unit = (bytes([color >> 8, color & 0xFF]) if bits == 16
                    else bytes([color]))
        else:
            ppu = 8 // bits
            b = 0
            for i in range(ppu):                 # high-order pixel first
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
        if tail_pixels:                            # last byte keeps only the high-order pixels, low bits padded with 0
            b = 0
            for i in range(tail_pixels):
                b |= color << (8 - bits - i * bits)
            self.write_pixel_chunk(bytes([b]), first=first)
