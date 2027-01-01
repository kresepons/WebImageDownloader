<!-- markdownlint-disable MD033 MD041 -->
<p align="center">
  <img src="WebImageDownloader.ico" width="160" height="160" alt="WebImageDownloader" />
</p>

<div align="center">

# WebImageDownloader

<!-- prettier-ignore-start -->
<!-- markdownlint-disable-next-line MD036 -->
_✨ 粘贴网址 → 添加任务 → 解析与下载并行，全部在图形界面里完成 ✨_
<!-- prettier-ignore-end -->

</div>

<p align="center">
  <img alt="platform" src="https://img.shields.io/badge/platform-Windows%2010%20%7C%2011-0078D6?logo=windows&logoColor=white">
  <img alt="python" src="https://img.shields.io/badge/Python-3.10%2B-3776AB?logo=python&logoColor=white">
  <br>
  <img alt="release" src="https://img.shields.io/github/v/release/kresepons/WebImageDownloader?label=release&color=2ea44f">
  <img alt="downloads" src="https://img.shields.io/github/downloads/kresepons/WebImageDownloader/total?color=%23ff69b4">
  <img alt="license" src="https://img.shields.io/github/license/kresepons/WebImageDownloader">
  <img alt="stars" src="https://img.shields.io/github/stars/kresepons/WebImageDownloader?style=social">
</p>

<p align="center">
  <a href="https://github.com/kresepons/WebImageDownloader/releases/latest">
    <img alt="下载最新版" src="https://img.shields.io/badge/%E2%AC%87%20%E4%B8%8B%E8%BD%BD%E6%9C%80%E6%96%B0%E7%89%88-2ea44f?style=for-the-badge">
  </a>
</p>

## 简介

**WebImageDownloader**（简称 **WID**）是一个便携的图集图片下载器。它把「粘贴网址 → 解析图集 → 并发下载 → 进度与断点续传」整条流程做成窗口，双击就能用；同时提供命令行模式便于调试解析器。

与内置站点规则的下载器不同，WID 的 exe **不内置任何站点解析器**：程序主体只包含通用下载引擎、图形界面和解析器加载器，每个网站的解析逻辑以独立 `.py` 文件放在 exe 同目录的 `sites\` 下，启动时自动扫描加载。新增或修改解析器只需改文件并重启程序，**无需重新打包 exe**，也不会把特定站点代码混进主程序。

打包为**单文件 exe**，不需要安装 Python，也不需要任何运行库；配置、任务进度与 Cookie 全部保存在 exe 同目录，整个文件夹可以拷到 U 盘带走。

> [!NOTE]
> 本仓库出于合规与隐私考虑，**不附带任何站点解析器**。需要下载具体站点时，请按[《解析器编写说明》](./解析器编写说明.md)自行编写或提供对应解析器 `.py` 放入 `sites\`。

## 功能演示

从「零解析器」起步：现场编写解析器放入 `sites\` 并重启加载，输入公开馆藏网址，解析 3 页共 24 张图片，并发下载并自动转换为 WebP。演示使用克利夫兰艺术博物馆开放馆藏（CC0），不含任何个人信息。

![WID 功能演示](./demo/WID功能演示.gif)

[观看完整视频（MP4，59 秒）](./demo/WID功能演示.mp4)

## 即刻开始

> [!TIP]
> 只需下载一个 exe（或便携包 zip），双击即用。配置、登录态、下载记录都保存在 exe 同目录，不写 C 盘用户目录。

1. 打开 [Releases](https://github.com/kresepons/WebImageDownloader/releases/latest)，下载 `WebImageDownloader.exe`，或下载 `WebImageDownloader-v1.0.0-win64.zip` 解压到任意目录（便携包内含 exe、图标、说明文档与空的 `sites\` 目录）。
2. 把目标站点的解析器 `.py` 放到 `sites\` 下，运行 `WebImageDownloader.exe --sites` 确认已加载；写法见[《解析器编写说明》](./解析器编写说明.md)。
3. 双击运行 `WebImageDownloader.exe`，在底部设置保存目录，在上方地址框粘贴一个或多个图集链接（每行一个），点「添加任务」。
4. 每条任务在「下载记录」里独立显示进度条：先显示「解析 p/t 页」，解析完自动切换为「下载 x/y 张」。可用左侧分类栏按状态筛选，可暂停/启动，下载完成后点文件夹图标直接打开目录。

> [!IMPORTANT]
> 没有放入解析器时，程序会提示「未加载任何站点解析器」，此时无法解析任何网址。任务列表写入 `tasks.json`，**重启后一律恢复为「暂停」**，需手动点每行「启动」继续；已下载的图片按序号跳过，不会重复下载。

## 功能

| 功能 | 说明 |
|---|---|
| **解析器外置** | exe 不含任何站点解析器，`sites\*.py` 启动时热加载；同 `id` 覆盖、其余插队优先匹配，改解析器无需重打包 |
| **WebView2 界面** | 界面由 Edge Chromium 内核渲染（pywebview），列表滚动与窗口缩放流畅；页面通过 `poll` 增量同步任务状态（约 90ms 一次），支持 pywebview 桥接与本地 HTTP 兜底双通道 |
| **解析下载流水线** | 解析线程与下载线程池并行，某个图集解析完立即开始下载，同时继续解析下一个 |
| **独立进度条** | 每条任务一行状态与进度条，自动从「解析 p/t 页」切为「下载 x/y 张」，支持暂停 / 启动 |
| **自动转 WebP** | 下载完成后把 jpg/png/bmp/单帧 gif 等静态图片自动转为同名 `.webp`（质量 90），动图（多帧 GIF / APNG / 动态 WebP）保持原格式，转换失败保留原图；可在设置页「全局设置 → 下载后自动转 WebP」开关（默认开启，立即生效） |
| **断点续传** | 图片按序号命名，已存在文件直接跳过；任务状态持久化到 `tasks.json`，重启后手动续跑 |
| **分类筛选** | 左侧「全部 / 下载中 / 解析中 / 暂停 / 已完成 / 失败」带计数，已完成页可逐条删除记录（保留本地文件） |
| **剪贴板识别** | 左侧栏底部独立开关；开启后发现已加载解析器支持的链接时，自动填入「新建任务」地址栏（不覆盖已有输入、去重），点击「添加任务」即可，不弹窗、不抢焦点 |
| **双主题** | 亮色 / 暗色 / 跟随系统（默认），设置页「全局设置」中切换，重启生效 |
| **并发可配** | 设置页独立调整「并发解析数」与「并发下载数」（默认均 3，范围 1–16），同时控制解析器内部详情页并发 |
| **按站点分目录** | 打开后每个解析器使用各自独立下载路径；关闭则全部落到统一默认目录 |
| **Cookie 管理** | 设置页按站点配置 Cookie，支持打开独立 Edge 窗口登录后经 CDP 自动抓取（含 HttpOnly）；DPAPI 加密存入 `config.json`，请求中按响应 `Set-Cookie` 自动续期 |
| **便携** | 配置、凭证、缓存、任务全部在 exe 同目录，不写 C 盘用户目录 |

## 常见问题

### 提示「未加载任何站点解析器」

exe 默认不带任何站点解析器。把对应站点的 `.py` 放到 exe 同目录 `sites\` 下再重启程序。可用 `WebImageDownloader.exe --sites` 查看已加载列表与 `[加载失败]` 明细。

### 解析器加载失败

最常见原因是在外部解析器里写了相对导入 `from .base import ...`；外部文件必须改成绝对导入 `from sites.base import SiteParser, ...`。另外需确认类继承了 `SiteParser` 且定义了 `url_re` 与 `fetch_album`。详见[《解析器编写说明》](./解析器编写说明.md)。

### 重启后任务停在「暂停」

这是设计行为：重启后不自动联网续跑，避免打开程序就产生流量。点对应行的「启动」即可从缺失图片继续下载。

### 需要登录或 Cookie 过期的站点

设置 →「站点配置」→ 选站点 → Cookie 区点「获取 Cookie」：在弹出的独立 Edge 窗口登录或刷新，点「刷新并抓取」，再「应用并关闭」并保存设置。该窗口使用 exe 同目录 `.wid_browser_profile\`，与系统 Edge 不共享登录态；如 Cookie 为会话级（关闭浏览器即失效），过期后需重新抓取。

### 解析出的链接下载失败

部分站点的原图地址带时效签名，解析完成后放置过久会失效。建议解析与下载紧随进行，或调高「并发下载数」缩短排队时间；也可检查该站点的 Referer / Cookie 配置。

### 下载中断或有重复文件

- 已完整下载的文件按序号跳过；中断时未写完的临时文件不会计入完成数，重新启动该任务即可补齐。
- 若某图集换了解析器或图片扩展名导致重复，可在「已完成」页删除该条记录（不会删除本地文件），调整目录后重新添加。

## 本地文件与配置

首次运行会在 exe 同目录生成：

| 路径 | 内容 |
|---|---|
| `config.json` | 保存目录、目录历史、并发数、站点路径、Cookie（DPAPI 加密）、已下载记忆 |
| `tasks.json` | 任务列表与相位进度；重启后恢复为「暂停」 |
| `.wid_browser_profile\` | Cookie 抓取使用的独立 Edge 浏览器配置，与系统 Edge 隔离 |
| `sites\` | 外部站点解析器目录，默认空；由用户自行放入 `.py` |

删掉上述运行时文件等于恢复出厂设置（`sites\` 中的解析器不会受影响）。

### 配置项

| 键 | 说明 |
|---|---|
| `save_dir` | 默认保存根目录 |
| `save_dirs` | 保存目录历史（底部输入框右侧下拉可逐条删除） |
| `parse_workers` / `download_workers` | 并发解析数与并发下载数，默认均 3，范围 1–16 |
| `site_per_dir` | 「按站点分目录」开关；打开后各解析器使用独立路径 |
| `clipboard` | 是否监听剪贴板发现新链接并自动填入地址栏 |
| `theme` | 界面主题：`auto`（跟随系统，默认）/ `light` / `dark` |
| `site_dirs` | 按解析器 `id` 配置的独立下载路径 |
| `site_cookies` | 按解析器 `id` 配置的 Cookie，以 `dpapi:` 前缀加密存储 |
| `done_urls` | 已完整下载的图集记录，用于去重与剪贴板识别 |

### 下载文件的目录结构

图集按「保存根目录 / 图集标题 (nP)」建一级文件夹，`n` 为解析出的图片总数（标题已含 `(nP)` 时不重复追加），并放入原图集页的 `图集链接.url` 快捷方式；图片按序号命名：

```
D:/Downloads/
└─ 示例图集 (3P)/
   ├─ 001.jpg
   ├─ 002.jpg
   ├─ 003.jpg
   └─ 图集链接.url
```

打开「按站点分目录」后，保存根目录改为对应解析器配置的独立路径（留空则在默认目录下按解析器 `id` 建子目录）。

启动时会在 `sites/` 下为每个已加载解析器自动生成 `<id>.url` 主网页快捷方式，双击即可打开对应站点主页。

## 系统要求

| 项目 | 要求 |
|---|---|
| 系统 | **64 位 Windows 10（1809+）/ Windows 11** |
| 架构 | x64（Intel / AMD） |
| 运行库 | 无需安装 Python、.NET；界面依赖 Microsoft Edge WebView2 Runtime（Windows 11 自带，Windows 10 一般随 Edge 已安装；缺失时启动会弹窗提示下载地址） |
| Cookie 抓取 | 需本机已安装 Microsoft Edge（用于独立 profile + CDP） |
| 不支持 | Windows 7 / 8 / 8.1、32 位系统 |

从源码运行支持 Python 3.10+（界面依赖 pywebview；下载后转 WebP 依赖 Pillow；解析器与 Cookie 抓取依赖 requests / beautifulsoup4 / lxml / websockets）。

## 从源码运行

```bat
python -m venv .venv
.venv\Scripts\python.exe -m pip install requests beautifulsoup4 lxml websockets pywebview Pillow pyinstaller
.venv\Scripts\python.exe WebImageDownloader.py
```

自行打包：

```bat
.venv\Scripts\python.exe build_portable.py
```

产物为 `dist\WebImageDownloader.exe`，使用 `WebImageDownloader.ico` 作为 exe 与窗口图标；脚本会同时复制《解析器编写说明》并创建空的 `dist\sites\`。

命令行参数（便于调试解析器）：

```bat
WebImageDownloader.exe --sites                 :: 列出已加载解析器与加载错误
WebImageDownloader.exe --list <图集URL>        :: 只输出解析到的图片地址
```

## 项目结构

```
WebImageDownloader.py      应用入口、任务引擎、界面桥接与命令行入口
web_ui/
    index.html             界面页面（HTML+CSS+JS 单文件，内嵌图标，打包进 exe）
image_convert.py           下载后静态图片转 WebP
cookie_grabber.py          Edge CDP Cookie 抓取模块
icon/                      界面按钮 SVG 图标源文件
build_portable.py          PyInstaller 打包脚本
WebImageDownloader.ico     多尺寸图标（exe、窗口与界面品牌图标共用）
sites/
    __init__.py            外部解析器加载器与注册表
    base.py                解析器基类 SiteParser 与公共工具
解析器编写说明.md          解析器开发文档
README.md                 本说明
```

## 声明与许可

### 开源许可

本项目采用 [`MIT`](./LICENSE) 许可证。

### 分发说明

本仓库分发的 exe 由 PyInstaller 打包，内含 Python 解释器与下列开源库的二进制内容，均遵循各自许可证。程序不含任何图片或站点内容，也不托管任何文件；仓库与 Release 均不包含站点解析器。

### 预期用途

本项目仅用于个人学习、研究与技术交流，方便下载自己有权访问的图片资源。请遵守所在地区法律法规以及目标网站的服务条款。

### 禁止滥用

禁止将本项目用于（包括但不限于）：

- 绕过网站的付费、权限或风控机制；
- 大规模抓取、批量分发受版权保护的内容；
- 任何侵犯他人合法权益或违反法律的行为。

### 责任豁免

本项目按「原样」提供，作者不对使用本项目造成的任何直接、间接或衍生损失负责，包括但不限于账号受限、数据丢失、法律纠纷。

### 用户义务

使用本项目即表示您同意自行承担全部使用风险，并确保使用场景合法；本项目与任何第三方网站官方均无关联。

## 鸣谢

### 开源库

| 库 | 用途 |
|---|---|
| [Python](https://www.python.org/) | 运行时 |
| [pywebview](https://pywebview.flowrl.com/) | 桌面窗口与 JS 桥接 |
| [Microsoft Edge WebView2](https://developer.microsoft.com/microsoft-edge/webview2/) | 界面渲染内核（Chromium） |
| [Requests](https://requests.readthedocs.io/) | HTTP 请求与会话管理 |
| [websockets](https://github.com/python-websockets/websockets) | Edge CDP 通信（Cookie 抓取） |
| [Pillow](https://github.com/python-pillow/Pillow) | 图片转 WebP（`image_convert.py`） |
| [PyInstaller](https://github.com/pyinstaller/pyinstaller) | 打包为单文件 exe |

### 开发工具

本项目在 [腾讯 WorkBuddy](https://www.workbuddy.cn/) 中完成界面设计、代码迭代、打包验证与文档撰写。

## 反馈

- 遇到问题请到 [Issues](https://github.com/kresepons/WebImageDownloader/issues) 反馈，附上 `--sites` 输出或报错信息会快很多。
- 解析器接口、加载规则与排查方法见[《解析器编写说明》](./解析器编写说明.md)。
