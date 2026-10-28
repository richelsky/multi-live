# multi-live

多平台直播分屏工具。斗鱼、虎牙、B站、抖音同时看，支持多格布局、画质切换、默认静音、单格暂停和关闭。

## 功能

- 画面数量：1 / 2 / 4 / 6 / 8 / 9 格
- 平台：斗鱼、虎牙、B站、抖音，粘直播间链接会自动识别
- 画质：默认流畅（最低），斗鱼 / B站 / 抖音可切；虎牙固定原画
- 声音：默认全部静音，点某一格喇叭只听那一路
- 每格独立暂停 / 播放，空格快捷键
- 每格右上角 × 关闭这一路
- 右侧边缘吸附工具栏，鼠标靠过去滑出，不挡画面
- 浅色界面，支持全屏（F）、双击放大、Esc 还原

## 使用

下载 Releases 里的 `多平台分屏.exe`，和 `browser.txt` 放同一个目录，双击运行。

程序会在本机启动一个只监听 `127.0.0.1` 的小服务，然后用浏览器打开页面。默认用系统浏览器；想指定浏览器，在设置面板里填 `chrome.exe` 完整路径，或者改 `browser.txt` 第一行。

`browser.txt` 可以删，删了就用系统默认浏览器。

## 源码运行

只用 Python 标准库，不需要装依赖：

```bash
python multi_live.py
```

打包 exe：

```bash
pip install pyinstaller
pyinstaller --onefile --noconsole --name MultiLive multi_live.py
```

## 说明

- 斗鱼 / 虎牙 / B站的取流地址借用了 `live.douyuex.com` 的公开接口，由本地服务转发。该接口变更会导致取不到流。
- 抖音由本地直接请求抖音 webcast 接口。
- 虎牙目前只有原画档，码率较高（实测约 14 Mbps）。
- 仅供个人学习使用，请遵守各平台服务条款，不要用于商业或传播用途。

## 版本

见 [Releases](https://github.com/richelsky/multi-live/releases)。开发过程中的中间版本没有留存可执行文件，从 v1.0.0 开始每个版本都会发布对应的 exe。
