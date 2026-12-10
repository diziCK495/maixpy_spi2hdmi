# 适用于MaixCAM2的Sipeed SPI2HDMI小板驱动

暂存，后续持续完善。

TODO：
- 完善README
- 完善API手册
- MaixCAM Pro的测试

## 快速开始

按照MaixCAM的丝印如此接线，未涉及的引脚保持悬空(NC)：

- CAM -> SPI2HDMI
- 5V -> 5V
- GND -> GND
- SCK -> SCK
- MO -> IO0
- MI -> IO1
- CS -> CS

将[main.py](main.py)、[spi2hdmi.py](spi2hdmi.py)、[spi2hdmi_video.py](spi2hdmi_video.py)放置在同一目录，通过MaixVision的“打开文件夹/项目”打开此路径。把320x240@30fps的视频上传至[main.py](main.py)中`VIDEO_PATH`指定的路径后，即可链接设备、点击运行项目以运行此demo.

demo内容为先播放`VIDEO_PATH`指定的视频，播放完毕后将摄像头画面投放到HDMI屏幕上。

## AI生成内容标注

本demo部分使用到Agent辅助开发，其中[main.py](main.py)和[spi2hdmi_video.py](spi2hdmi_video.py)未仔细review,仅作为demo演示用。[spi2hdmi.py](spi2hdmi.py)使用到Agent生成，经过粗略的review。个人对SPI2HDMI类的方法名和添加的方法做出一些规划与取舍，方法实现主要经由Agent生成。做了简短的测试与粗略的review。

若您需要使用此驱动，建议在正式采用前先采取必要的测试或者完整的review。次仓库后续会编辑更加完备的API手册说明与测试。

## 相关链接：
- [API 手册](doc_API.md)
- [Wiki（SPI2HDMI 模块）](https://wiki.sipeed.com/hardware/zh/modules/spi2hdmi/spi2hdmi.html)
- [演示视频 BV12UCvzBEyx](https://www.bilibili.com/video/BV12UCvzBEyx)