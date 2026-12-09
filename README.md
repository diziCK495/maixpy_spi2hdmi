# 适用于MaixCAM2的Sipeed SPI2HDMI小板驱动

暂存，后续持续完善。

- [API 手册](doc_API.md)


## 快速开始

将[main.py](main.py)、[spi2hdmi.py](spi2hdmi.py)、[spi2hdmi_video.py](spi2hdmi_video.py)放置在同一目录，通过MaixVision的“打开文件夹/项目”打开此路径。把320x240@30fps的视频上传至[main.py](main.py)中`VIDEO_PATH`指定的路径后，即可链接设备、点击运行项目以运行此demo.

demo内容为先播放`VIDEO_PATH`指定的视频，播放完毕后将摄像头画面投放到hdmi屏幕上。

## AI生成内容标注

本demo部分使用到Agent辅助开发，其中[main.py](main.py)和[spi2hdmi_video.py](spi2hdmi_video.py)未仔细review,仅作为demo演示用。[spi2hdmi.py](spi2hdmi.py)使用到Agent生成，经过粗略的review。个人对SPI2HDMI类的方法名和添加的方法做出一些规划与取舍，方法实现主要经由Agent生成。做了简短的测试与粗略的review。

若您需要使用此驱动，建议在正式采用前先采取必要的测试或者完整的review。次仓库后续会编辑更加完备的API手册说明与测试。

