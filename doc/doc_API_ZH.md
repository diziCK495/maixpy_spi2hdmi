# spi2hdmi（SPI 转 HDMI 显示模块）

SPI2HDMI 是适用于 MaixCAM2（MaixPy v4）的 Sipeed SPI2HDMI 小板驱动，
仅依赖 `maix.spi` / `maix.gpio` / `maix.pinmap`。指令集兼容 ILI9341
（CASET/PASET/RAMWR/COLMOD/MADCTL 等），并扩展了 0x88 缩放系数、
0x8B 输出模式、0x89 灰度基色、0x8A 调色板、0x8E HDMI 音频等指令。

- 供电与电平：5V（约 0.1A）；信号电平 3.3V。
- 主机接口：SPI 模式 0、高位在前（MSB first），最高 80MHz；QSPI 最高 40MHz。
- 音频接口（0x8E）：PCM 固定为 48kHz / 16bit / 单声道 / 低字节在前（小端），
  SPI 模式下每个音频包 = 命令字节 0x8E + 一段 PCM 数据。
- 接线（MaixCAM2 SPI2）：
  - 模块 SCK -> B20（SPI2_SCK）
  - 模块 CS  -> B21（SPI2_CS1，硬件片选，低有效）
  - 模块 IO0 -> B18（SPI2_MOSI）
  - 模块 IO1 -> B19（复用为 GPIOB19，软件 D/C）
  - 模块 5V/GND -> 5V / GND
  - IO2/IO3/RST/TE 悬空（复位释放时 IO3 悬空 => SPI 模式；SPI 模式只需 5V/GND/SCK/CS/IO0/IO1 六根线）
- 模块资料：https://wiki.sipeed.com/hardware/zh/modules/spi2hdmi/spi2hdmi.html

## 常量

以下常量定义在 `SPI2HDMI` 类中，可通过 `SPI2HDMI.MODE_640x480_60` 等方式访问。

### 输出模式（0x8B 命令参数）

* `SPI2HDMI.MODE_640x480_60`：640x480@60Hz
* `SPI2HDMI.MODE_1280x720_30`：1280x720@30Hz

### 颜色深度（0x3A 命令参数）

* `SPI2HDMI.FMT_RGB565`：每像素 2 字节，高字节在前（默认）
* `SPI2HDMI.FMT_RGB332`：每像素 1 字节，256 色
* `SPI2HDMI.FMT_PAL16`：每像素半字节，16 色调色板
* `SPI2HDMI.FMT_GRAY4`：每像素半字节，4 位灰度，可着色
* `SPI2HDMI.FMT_GRAY2`：每像素 1/4 字节，2 位灰度，可着色
* `SPI2HDMI.FMT_MONO1`：每像素 1/8 字节，黑白，可着色

> 灰度和黑白格式可用 0x89 指定基底颜色（默认白色）。不足一字节的格式
> （PAL16/GRAY4/GRAY2/MONO1），窗口的起始列和宽度须对齐到整字节
> （例如 MONO1 为 8 的倍数）。

### 音频规格

* `SPI2HDMI.AUDIO_SAMPLE_RATE`：48000（采样率）
* `SPI2HDMI.AUDIO_BYTES_PER_SAMPLE`：2（16bit）
* `SPI2HDMI.AUDIO_CHANNELS`：1（单声道）

## 分辨率与放大

画布大小 = 输出分辨率 ÷ 放大倍数。画布越小，每帧需要发送的数据越少。

| 输出模式        | 放大倍数（0x88 参数）        | 画布大小                                          |
| --------------- | ---------------------------- | ------------------------------------------------- |
| 640×480@60Hz    | 1× / 2× / 4× / 8× / 16×（0~4） | 640×480 / 320×240 / 160×120 / 80×60 / 40×30 |
| 1280×720@30Hz   | 2× / 4× / 8× / 16×（0~3）       | 640×360 / 320×180 / 160×90 / 80×45         |

> 切换输出模式（0x8B）时画面会短暂黑一下，显存内容保留。部分电脑显示器不支持
> 720p30，电视一般支持。

## 构造函数

### SPI2HDMI(spi_id=2, sck_pin="B20", mosi_pin="B18", cs_pin="B21", dc_pin="B19", freq=6500000, chunk_size=4096)

初始化 SPI2HDMI 驱动：配置引脚复用并打开 SPI 总线

对于MaixCAM2，可通过SPI2HDMI(freq=26_000_000)实例化，此时引脚为MaixCAM2前面板丝印对应的引脚

#### 参数

* `spi_id`：SPI 总线编号
* `sck_pin`：SPI 时钟引脚名
* `mosi_pin`：SPI 数据输出引脚名
* `cs_pin`：SPI 片选引脚名
* `dc_pin`：D/C 引脚名
* `freq`：SPI 时钟频率（Hz）
* `chunk_size`：每帧数据写入时的分块大小（字节）

> 模块要求 SPI 模式 0、MSB 在前（MaixPy 的 SPI 默认 MSB 在前、8 位）。

## 函数

### SPI2HDMI.deinit()

注销 SPI2HDMI 驱动，关闭显示并释放 SPI 总线与 D/C 引脚

### SPI2HDMI.reset()

软件复位

### SPI2HDMI.set_format(fmt)

设置像素格式

#### 参数

* `fmt`：像素格式，为 `SPI2HDMI.FMT_RGB565` / `SPI2HDMI.FMT_RGB332` / `SPI2HDMI.FMT_PAL16` / `SPI2HDMI.FMT_GRAY4` / `SPI2HDMI.FMT_GRAY2` / `SPI2HDMI.FMT_MONO1` 之一

> 不支持的像素格式会抛出 `ValueError`

### SPI2HDMI.set_output_mode(mode)

设置 HDMI 输出模式

#### 参数

* `mode`：输出模式，`SPI2HDMI.MODE_640x480_60` = 640x480@60Hz，`SPI2HDMI.MODE_1280x720_30` = 1280x720@30Hz

> 不支持的输出模式会抛出 `ValueError`

### SPI2HDMI.set_scale(scale)

设置缩放系数并更新画布尺寸。画布 = 输出分辨率 ÷ 放大倍数：640×480 模式的放大倍数为
2^scale（1×/2×/4×/8×/16×），1280×720 模式为 2^(scale+1)（2×/4×/8×/16×），
具体见「分辨率与放大」表

#### 参数

* `scale`：缩放参数，取值从 0 到当前输出模式允许的最大值

> 未调用 `set_output_mode()` 时抛出 `RuntimeError`；`scale` 超出范围时抛出 `ValueError`

### SPI2HDMI.configure(output_mode=MODE_640x480_60, scale=0, pixfmt=FMT_RGB565)

配置模块：复位 + 输出模式 + 缩放系数 + 颜色深度 + 开显示

#### 参数

* `output_mode`：输出模式，见 `set_output_mode()`
* `scale`：缩放参数，见 `set_scale()`
* `pixfmt`：像素格式，见 `set_format()`

#### 返回值

`(canvas_w, canvas_h)` 元组：画布宽高（像素）

### SPI2HDMI.display_on()

打开显示

### SPI2HDMI.display_off()

关闭显示

### SPI2HDMI.invert(on)

设置是否反色显示

#### 参数

* `on`：是否反色显示，`True` 或 `False`

### SPI2HDMI.write_pcm_chunk(pcm16le)

写入一块音频：命令 0x8E + 一块 PCM 数据

#### 参数

* `pcm16le`：16 位小端 PCM 数据，长度不得超过 `chunk_size`

> 音频块超过 SPI 单次传输长度限制时抛出 `ValueError`

### SPI2HDMI.write_pixel_chunk(data, first=False)

写入一块像素数据

#### 参数

* `data`：像素数据块，长度不得超过 `chunk_size`
* `first`：新窗口的第一块数据时置 `True`（使用 RAMWR 0x2C），续写时置 `False`（使用 RAMWRC 0x3C）

> 数据块超过 `chunk_size` 时抛出 `ValueError`

### SPI2HDMI.stream_audio(data, between=None, reset_clock=True)

通过 HDMI 输出音频流，按 `chunk_size` 分块写入

#### 参数

* `data`：16 位小端单声道 PCM 数据（48kHz）
* `between`：可选，每块之间调用的回调函数
* `reset_clock`：是否重置音频节拍时钟

### SPI2HDMI.audio_pace()

用睡眠填满当前音频块播放预算的剩余时间，使分块写入与 48kHz 的消耗速率保持同步

### SPI2HDMI.write_audio(pcm16le)

通过 HDMI 输出音频，自动按 `chunk_size` 分块

#### 参数

* `pcm16le`：16 位小端单声道 PCM 数据（48kHz）

### SPI2HDMI.set_frame_window(x0, y0, x1, y1)

设置写入窗口（边界包含）

#### 参数

* `x0`：窗口左上角 X 坐标（列起始地址），包含
* `y0`：窗口左上角 Y 坐标（行起始地址），包含
* `x1`：窗口右下角 X 坐标（列结束地址），包含，须满足 `x1 >= x0` 且不超过屏幕宽度 - 1
* `y1`：窗口右下角 Y 坐标（行结束地址），包含，须满足 `y1 >= y0` 且不超过屏幕高度 - 1

> 若坐标超出屏幕范围，显示控制器的行为未定义

### SPI2HDMI.stream_pixels(data, between=None)

向当前窗口写入像素字节流，按 `chunk_size` 分块写入

#### 参数

* `data`：像素数据
* `between`：可选，每块之间调用的回调函数

### SPI2HDMI.write_pixels(data)

向当前窗口写入像素字节流

#### 参数

* `data`：像素数据

### SPI2HDMI.show_frame(data)

整帧刷新：将窗口设为整个画布并写入一整帧数据

#### 参数

* `data`：整帧像素数据

> 数据长度与整帧字节数不符时抛出 `ValueError`

### SPI2HDMI.show_image(img)

直接显示 `maix.image.Image` 对象

#### 参数

* `img`：`maix.image.Image` 对象，其尺寸须与画布一致

> 图像尺寸与画布不符、或字节布局与当前像素格式不符时抛出 `ValueError`

### SPI2HDMI.fill(color, x0=0, y0=0, x1=None, y1=None)

以当前像素格式填充一个窗口，越界坐标会被限制在画布内

#### 参数

* `color`：颜色值，含义取决于像素格式：RGB565/RGB332 为 RGB 颜色值，PAL16 为调色板索引，GRAY4/GRAY2 为灰度值，MONO1 为单色值
* `x0`：填充区域左上角 X 坐标，默认 0
* `y0`：填充区域左上角 Y 坐标，默认 0
* `x1`：填充区域右下角 X 坐标（包含），默认画布宽度 - 1
* `y1`：填充区域右下角 Y 坐标（包含），默认画布高度 - 1

> 未配置像素格式时抛出 `RuntimeError`

## spi2hdmi_video（视频播放）

基于 `maix.video.Decoder`（硬件）解码视频文件并流式输出到 SPI2HDMI 模块：

* 视频 -> 颜色转换 -> SPI 像素块（CASET/PASET + RAMWR/RAMWRC）
* 音频 -> 下混为 48kHz/16bit/单声道 -> SPI 0x8E PCM，由驱动的 `audio_pace()` 节拍

播放节奏：`audio_pace()` 使累计写入的 PCM 与 48kHz 播放时钟对齐，视频像素块在两次音频补充之间写入；
每写完一块像素就调用一次音频补充，使大帧占满 SPI 总线时音频依然连续。

帧率：每帧总是完整写入（绝不写一半），画面不会撕裂；PTS 落后超过一个帧周期的帧会被整体跳过。
大 RGB565 帧下实际帧率会下降；小单色帧则保持在 `fps`。

### fit_canvas(lcd, vw, vh)

为目标宽高挑选画布：选择能完整覆盖目标的最小画布

#### 参数

* `lcd`：`SPI2HDMI` 实例
* `vw`：目标宽度
* `vh`：目标高度

#### 返回值

`(output_mode, scale, canvas_w, canvas_h)` 元组；若目标大于最大画布，回退到 640x480 最大画布

### VideoPlayer(lcd, path, pixfmt=SPI2HDMI.FMT_RGB565, audio=True, fps=30, max_frames=0)

视频播放流水线：解码线程（主线程）+ 输出线程（工作线程，独占 SPI），视频双缓冲，音频由 `audio_pace()` 节拍

#### 参数

* `lcd`：已配置的 `SPI2HDMI` 驱动实例
* `path`：视频文件路径
* `pixfmt`：像素格式，为 `SPI2HDMI.FMT_*` 之一，默认 RGB565
* `audio`：是否播放音轨，默认 `True`
* `fps`：播放帧率；落后超过一个帧周期的帧会被整体跳过（画面不会撕裂），默认 30
* `max_frames`：显示这么多帧后停止（0 = 不限）

### VideoPlayer.run()

运行一次播放

#### 返回值

是否被用户/系统中断（`False` 表示自然播放完毕）

## 例程

### 例程 1：初始化并填充整屏颜色

```python
from spi2hdmi import SPI2HDMI

s2h = SPI2HDMI(freq=26000000)
s2h.configure(SPI2HDMI.MODE_640x480_60, 0, SPI2HDMI.FMT_RGB565)
s2h.fill(0xF800)      # 红色填满整个画布
s2h.deinit()
```

### 例程 2：显示一张图像

```python
from maix import image
from spi2hdmi import SPI2HDMI

s2h = SPI2HDMI(freq=26000000)
s2h.configure(SPI2HDMI.MODE_640x480_60, 0, SPI2HDMI.FMT_RGB565)

img = image.Image(640, 480, image.Format.FMT_RGB565)
s2h.show_image(img)
s2h.deinit()
```

### 例程 3：播放视频（黑白视频可用 MONO1 编码）

```python
from spi2hdmi import SPI2HDMI
from spi2hdmi_video import VideoPlayer

s2h = SPI2HDMI(freq=26000000)
VideoPlayer(s2h, "/root/badapple_320.mp4", pixfmt=SPI2HDMI.FMT_MONO1).run()
s2h.fill(0x0000)
```

### 例程 4：实时显示摄像头画面

```python
from maix import app, camera, image
from spi2hdmi import SPI2HDMI

s2h = SPI2HDMI(freq=26000000)
s2h.configure(SPI2HDMI.MODE_640x480_60, 0, SPI2HDMI.FMT_RGB565)

cam = camera.Camera(640, 480, image.Format.FMT_RGB565)
while not app.need_exit():
    s2h.show_image(cam.read())
```
