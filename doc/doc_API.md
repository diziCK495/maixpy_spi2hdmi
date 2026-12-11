# spi2hdmi (SPI to HDMI display module)

SPI2HDMI is the Sipeed SPI2HDMI board driver for MaixCAM2 (MaixPy v4). It depends
only on `maix.spi` / `maix.gpio` / `maix.pinmap`. The instruction set is compatible
with ILI9341 (CASET/PASET/RAMWR/COLMOD/MADCTL...) and adds these extended
instructions: 0x88 scale factor, 0x8B output mode, 0x89 grayscale base color,
0x8A palette and 0x8E HDMI audio.

- Power and signal level: 5V (about 0.1A); signal level 3.3V.
- Host interface: SPI mode 0, MSB first, up to 80MHz; QSPI up to 40MHz.
- Audio interface (0x8E): PCM is fixed at 48kHz / 16bit / mono / low byte first
  (little-endian). In SPI mode each audio packet = command byte 0x8E + one chunk
  of PCM payload.
- Wiring (MaixCAM2 SPI2):
  - Module SCK -> B20 (SPI2_SCK)
  - Module CS  -> B21 (SPI2_CS1, hardware chip select, active low)
  - Module IO0 -> B18 (SPI2_MOSI)
  - Module IO1 -> B19 (reused as GPIOB19, software D/C)
  - Module 5V/GND -> 5V / GND
  - IO2/IO3/RST/TE floating (IO3 floating at reset release => SPI mode; SPI mode
    only needs six wires: 5V/GND/SCK/CS/IO0/IO1)
- Module datasheet: https://wiki.sipeed.com/hardware/en/modules/spi2hdmi/spi2hdmi.html

## Constants

The following constants are defined on the `SPI2HDMI` class and are accessed as
`SPI2HDMI.MODE_640x480_60`, etc.

### Output mode (0x8B command parameter)

* `SPI2HDMI.MODE_640x480_60`: 640x480@60Hz
* `SPI2HDMI.MODE_1280x720_30`: 1280x720@30Hz

### Color depth (0x3A command parameter)

* `SPI2HDMI.FMT_RGB565`: 2 bytes/pixel, high byte first (default)
* `SPI2HDMI.FMT_RGB332`: 1 byte/pixel, 256 colors
* `SPI2HDMI.FMT_PAL16`: half byte/pixel, 16-color palette
* `SPI2HDMI.FMT_GRAY4`: half byte/pixel, 4-bit grayscale, tintable
* `SPI2HDMI.FMT_GRAY2`: 1/4 byte/pixel, 2-bit grayscale, tintable
* `SPI2HDMI.FMT_MONO1`: 1/8 byte/pixel, black & white, tintable

> Grayscale and monochrome formats can use 0x89 to set a base color (white by default).
> For sub-byte formats (PAL16/GRAY4/GRAY2/MONO1), the window's start column and width
> must be aligned to a whole byte (e.g. a multiple of 8 for MONO1).

### Audio specification

* `SPI2HDMI.AUDIO_SAMPLE_RATE`: 48000 (sample rate)
* `SPI2HDMI.AUDIO_BYTES_PER_SAMPLE`: 2 (16bit)
* `SPI2HDMI.AUDIO_CHANNELS`: 1 (mono)

## Resolution and zoom

Canvas size = output resolution ÷ zoom factor. A smaller canvas means fewer bytes per frame.

| Output mode   | Zoom (0x88 parameter)      | Canvas                                     |
| ------------- | -------------------------- | ------------------------------------------ |
| 640×480@60Hz  | 1× / 2× / 4× / 8× / 16× (0–4) | 640×480 / 320×240 / 160×120 / 80×60 / 40×30 |
| 1280×720@30Hz | 2× / 4× / 8× / 16× (0–3)      | 640×360 / 320×180 / 160×90 / 80×45         |

> Switching the output mode (0x8B) blanks the screen briefly; the framebuffer is kept.
> Some PC monitors do not accept 720p30; TVs generally do.

## Constructor

### SPI2HDMI(spi_id=2, sck_pin="B20", mosi_pin="B18", cs_pin="B21", dc_pin="B19", freq=6500000, chunk_size=4096)

Initialize the SPI2HDMI driver: configure pin muxing and open the SPI bus

#### Parameters

* `spi_id`: SPI bus number
* `sck_pin`: SPI clock pin name
* `mosi_pin`: SPI data output pin name
* `cs_pin`: SPI chip-select pin name
* `dc_pin`: D/C pin name
* `freq`: SPI clock frequency (Hz)
* `chunk_size`: chunk size for per-frame data writes (bytes)

> The module requires SPI mode 0, MSB first (MaixPy's SPI defaults to MSB first, 8-bit).

## Function

### SPI2HDMI.deinit()

Log off the SPI2HDMI driver: turn off the display and release the SPI bus and the D/C pin

### SPI2HDMI.reset()

Software reset

### SPI2HDMI.set_format(fmt)

Set the pixel format

#### Parameters

* `fmt`: pixel format, one of `SPI2HDMI.FMT_RGB565` / `SPI2HDMI.FMT_RGB332` / `SPI2HDMI.FMT_PAL16` / `SPI2HDMI.FMT_GRAY4` / `SPI2HDMI.FMT_GRAY2` / `SPI2HDMI.FMT_MONO1`

> An unsupported pixel format raises `ValueError`

### SPI2HDMI.set_output_mode(mode)

Set the HDMI output mode

#### Parameters

* `mode`: output mode; `SPI2HDMI.MODE_640x480_60` = 640x480@60Hz, `SPI2HDMI.MODE_1280x720_30` = 1280x720@30Hz

> An unsupported output mode raises `ValueError`

### SPI2HDMI.set_scale(scale)

Set the scale factor and update the canvas size. Canvas = output resolution ÷ zoom factor:
in 640×480 mode the factor is 2^scale (1×/2×/4×/8×/16×), in 1280×720 mode it is 2^(scale+1)
(2×/4×/8×/16×); see the "Resolution and zoom" table

#### Parameters

* `scale`: scale parameter, from 0 up to the maximum for the current output mode

> Raises `RuntimeError` when `set_output_mode()` has not been called yet; raises
> `ValueError` when `scale` exceeds the allowed range

### SPI2HDMI.configure(output_mode=MODE_640x480_60, scale=0, pixfmt=FMT_RGB565)

Configure: reset + output mode + scale factor + color depth + display on

#### Parameters

* `output_mode`: output mode; see `set_output_mode()`
* `scale`: scale parameter; see `set_scale()`
* `pixfmt`: pixel format; see `set_format()`

#### Return

`(canvas_w, canvas_h)` tuple: canvas width and height (pixels)

### SPI2HDMI.display_on()

Turn the display on

### SPI2HDMI.display_off()

Turn the display off

### SPI2HDMI.invert(on)

Set whether the display is inverted

#### Parameters

* `on`: whether to invert the display, `True` or `False`

### SPI2HDMI.write_pcm_chunk(pcm16le)

Write one chunk of audio: command 0x8E + one chunk of PCM payload

#### Parameters

* `pcm16le`: 16-bit little-endian PCM data, no longer than `chunk_size`

> Raises `ValueError` when the audio chunk exceeds the SPI single-transaction length limit

### SPI2HDMI.write_pixel_chunk(data, first=False)

Write one chunk of pixel data

#### Parameters

* `data`: pixel data chunk, no longer than `chunk_size`
* `first`: `True` for the first chunk of a new window (uses RAMWR 0x2C),
  `False` for a continuation write (uses RAMWRC 0x3C)

> Raises `ValueError` when the data chunk exceeds `chunk_size`

### SPI2HDMI.stream_audio(data, between=None, reset_clock=True)

Output an audio stream over HDMI, writing it chunk-by-chunk according to `chunk_size`

#### Parameters

* `data`: 16-bit little-endian mono PCM data (48kHz)
* `between`: optional callback invoked between chunk writes
* `reset_clock`: whether to reset the audio pacing clock

### SPI2HDMI.audio_pace()

Fill the remaining gap of the current audio chunk's playback budget with sleep,
so chunk writes stay paced to the 48kHz consume rate

### SPI2HDMI.write_audio(pcm16le)

Output audio over HDMI, automatically splitting it into `chunk_size` blocks

#### Parameters

* `pcm16le`: 16-bit little-endian mono PCM data (48kHz)

### SPI2HDMI.set_frame_window(x0, y0, x1, y1)

Set the write window (inclusive bounds)

#### Parameters

* `x0`: X coordinate of the window's top-left corner (column start address), inclusive
* `y0`: Y coordinate of the window's top-left corner (row start address), inclusive
* `x1`: X coordinate of the window's bottom-right corner (column end address), inclusive;
  must satisfy `x1 >= x0` and not exceed screen width - 1
* `y1`: Y coordinate of the window's bottom-right corner (row end address), inclusive;
  must satisfy `y1 >= y0` and not exceed screen height - 1

> If the coordinates exceed the screen range, the display controller's behavior is undefined

### SPI2HDMI.stream_pixels(data, between=None)

Write a pixel byte stream to the current window, chunk-by-chunk according to `chunk_size`

#### Parameters

* `data`: pixel data
* `between`: optional callback invoked between chunk writes

### SPI2HDMI.write_pixels(data)

Write a pixel byte stream to the current window

#### Parameters

* `data`: pixel data

### SPI2HDMI.show_frame(data)

Full-frame refresh: set the window to the entire canvas and write a whole frame of data

#### Parameters

* `data`: full-frame pixel data

> Raises `ValueError` when the data length does not match the full-frame byte count

### SPI2HDMI.show_image(img)

Directly display a `maix.image.Image` object

#### Parameters

* `img`: `maix.image.Image` object; its size must match the canvas

> Raises `ValueError` when the image size does not match the canvas, or the byte
> layout does not match the current pixel format

### SPI2HDMI.fill(color, x0=0, y0=0, x1=None, y1=None)

Fill a window with a color in the current pixel format; out-of-range coordinates
are clamped into the canvas

#### Parameters

* `color`: color value; its meaning depends on the pixel format: an RGB color value
  for RGB565/RGB332, a palette index for PAL16, a grayscale value for GRAY4/GRAY2,
  and a monochrome value for MONO1
* `x0`: top-left X coordinate of the fill area, default 0
* `y0`: top-left Y coordinate of the fill area, default 0
* `x1`: bottom-right X coordinate of the fill area (inclusive), default canvas width - 1
* `y1`: bottom-right Y coordinate of the fill area (inclusive), default canvas height - 1

> Raises `RuntimeError` when the pixel format has not been configured yet

## spi2hdmi_video (video playback)

Decode a video file with `maix.video.Decoder` (hardware) and stream it to the
SPI2HDMI module:

* video -> color conversion -> SPI pixel chunks (CASET/PASET + RAMWR/RAMWRC)
* audio -> downmix to 48kHz/16bit/mono -> SPI 0x8E PCM, paced by the driver's `audio_pace()`

Pacing: `audio_pace()` keeps the cumulative written PCM aligned with the 48kHz
playback clock. Video pixel chunks are written between audio refreshes: after every
pixel chunk the audio is topped up, so audio stays continuous even while a large
frame monopolizes the SPI bus.

Frame rate: a frame is always pushed completely (never half-pushed), so the picture
is never torn. Frames whose PTS is more than one frame period behind are skipped
entirely instead. With a large RGB565 frame this lowers the effective frame rate;
with small monochrome frames it stays at `fps`.

### fit_canvas(lcd, vw, vh)

Pick a canvas for the target width/height: the smallest area that fully covers the target

#### Parameters

* `lcd`: `SPI2HDMI` instance
* `vw`: target width
* `vh`: target height

#### Return

`(output_mode, scale, canvas_w, canvas_h)` tuple; if the target is larger than the
largest canvas, falls back to the 640x480 largest canvas

### VideoPlayer(lcd, path, pixfmt=SPI2HDMI.FMT_RGB565, audio=True, fps=30, max_frames=0)

Video playback pipeline: decoder thread (main thread) + output thread (worker thread,
exclusive SPI access), with double-buffered video and audio paced by `audio_pace()`

#### Parameters

* `lcd`: configured `SPI2HDMI` driver instance
* `path`: video file path
* `pixfmt`: pixel format, one of `SPI2HDMI.FMT_*`; default RGB565
* `audio`: whether to play the audio track; default `True`
* `fps`: playback frame rate; frames that fall more than one period behind are
  skipped as a whole (the picture is never torn), default 30
* `max_frames`: stop after this many shown frames (0 = unlimited)

### VideoPlayer.run()

Run playback once

#### Return

Whether it was interrupted by the user/system (`False` means it played to completion naturally)

## Routine

### Example 1: Initialize and fill the screen with a color

```python
from spi2hdmi import SPI2HDMI

s2h = SPI2HDMI(freq=26000000)
s2h.configure(SPI2HDMI.MODE_640x480_60, 0, SPI2HDMI.FMT_RGB565)
s2h.fill(0xF800)      # fill the whole canvas with red
s2h.deinit()
```

### Example 2: Display an image

```python
from maix import image
from spi2hdmi import SPI2HDMI

s2h = SPI2HDMI(freq=26000000)
s2h.configure(SPI2HDMI.MODE_640x480_60, 0, SPI2HDMI.FMT_RGB565)

img = image.Image(640, 480, image.Format.FMT_RGB565)
s2h.show_image(img)
s2h.deinit()
```

### Example 3: Play a video (monochrome video can use MONO1)

```python
from spi2hdmi import SPI2HDMI
from spi2hdmi_video import VideoPlayer

s2h = SPI2HDMI(freq=26000000)
VideoPlayer(s2h, "/root/badapple_320.mp4", pixfmt=SPI2HDMI.FMT_MONO1).run()
s2h.fill(0x0000)
```

### Example 4: Display the camera feed in real time

```python
from maix import app, camera, image
from spi2hdmi import SPI2HDMI

s2h = SPI2HDMI(freq=26000000)
s2h.configure(SPI2HDMI.MODE_640x480_60, 0, SPI2HDMI.FMT_RGB565)

cam = camera.Camera(640, 480, image.Format.FMT_RGB565)
while not app.need_exit():
    s2h.show_image(cam.read())
```
