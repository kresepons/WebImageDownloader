# WebImageDownloader (WID)

一个面向图集网页的便携图片下载器。程序主体只提供通用下载引擎、图形界面与解析器加载器，**不内置任何站点解析器**；每个网站的解析逻辑以独立 `.py` 文件放在 `sites/` 目录，启动时自动加载，新增或修改解析器无需重新打包。

## 功能特性

- **解析与下载分离**：exe 与站点解析器完全解耦，按 `sites/*.py` 热加载；窗口与命令行均可用。
- **流水线下载**：解析线程与下载线程池并行，某个图集解析完成立即开始下载，同时继续解析下一个任务。
- **可视化进度**：每条任务独立显示状态与进度条，自动从「解析 p/t 页」切换为「下载 x/y 张」；支持暂停 / 启动。
- **断点续传**：图片按序号命名，已存在文件自动跳过；任务状态写入 `tasks.json`，重启后恢复为「暂停」，需手动点「启动」。
- **剪贴板识别**：后台监听剪贴板，发现已加载解析器支持的链接时以常驻内联提示条显示「立即添加」，不弹窗、不抢焦点。
- **并发与路径可配**：设置页可调整并发解析数 / 并发下载数（默认均 3，范围 1–16），支持「按站点分目录」及每个解析器独立下载路径。
- **Cookie 管理**：设置页按站点配置 Cookie，支持通过独立 Edge 窗口 + CDP 抓取（含 HttpOnly），自动附带并按响应 `Set-Cookie` 续期；Cookie 使用 Windows DPAPI 加密存储，不明文落盘。
- **便携运行**：单文件 exe，免安装、不写注册表，配置与下载记录均保存在 exe 同目录。

## 目录结构

源码仓库：

```
WebImageDownloader.py      主程序（GUI / CLI）
cookie_grabber.py          Edge CDP Cookie 抓取模块
build_portable.py          PyInstaller 打包脚本
WebImageDownloader.ico     窗口与 exe 图标（多尺寸）
sites/
    __init__.py            解析器加载器与注册表
    base.py                解析器基类 SiteParser 与公共工具
解析器编写说明.md          解析器开发文档
README.md                 本说明
```

运行目录（执行 `python build_portable.py` 后生成于 `dist/`，或运行时自动生成）：

```
WebImageDownloader.exe     程序主体（不含解析器）
WebImageDownloader.ico     图标
解析器编写说明.md          解析器开发文档
config.json                设置、目录历史、Cookie（DPAPI 加密）、已下载记录
tasks.json                 任务与进度（重启后为暂停）
.wid_browser_profile/      Cookie 抓取用的独立 Edge 浏览器配置
sites/                     放置外部解析器 .py（仓库默认空）
```

`config.json`、`tasks.json`、`.wid_browser_profile/` 与 `dist/` 均为运行时产物，已加入 `.gitignore`，不会随仓库提交。

## 快速开始

### 方式一：源码运行

需要 Python 3.10+，依赖 `requests`、`websockets`；打包图标提取另需 `Pillow`。

```bash
pip install requests websockets Pillow pyinstaller
python WebImageDownloader.py
```

源码模式下，解析器放在项目根目录 `sites/` 中即可加载。

### 方式二：便携 exe

```bash
python build_portable.py
```

产物在 `dist/`。把站点解析器的 `.py` 文件放进 `dist/sites/`，再启动 `WebImageDownloader.exe` 即可；改动解析器后重启程序生效，无需重新打包。

命令行模式（便于调试解析器）：

```bash
WebImageDownloader.exe --sites                  # 列出已加载解析器及加载错误
WebImageDownloader.exe --list <图集URL>         # 只输出解析到的图片地址
```

## 编写解析器

参见 [解析器编写说明.md](解析器编写说明.md)。核心约定：

- 继承 `sites.base.SiteParser`，定义 `id`、`name`、`url_re`，实现 `fetch_album(url, session=None, progress_cb=None, workers=3)`。
- 必须使用绝对导入 `from sites.base import SiteParser, sanitize_title, unique`，不能用相对导入。
- 文件放在 exe 同目录 `sites/` 下，任意文件名（`.py`），以 `_` 开头的跳过。

## 隐私说明

- 项目不包含任何个人设置、下载历史、Cookie 或站点解析器。
- 运行时生成的 `config.json` 中 Cookie 经 Windows DPAPI 加密，仅当前 Windows 用户可解；浏览器登录态隔离在独立的 `.wid_browser_profile/` 中，与系统 Edge 不共享。
