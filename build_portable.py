# -*- coding: utf-8 -*-
r"""打包 portable 版单文件 exe（无需安装、不写注册表）。

WebImageDownloader（WID）不内置任何站点解析器；exe 只包含加载器、基类与
pywebview 界面资源（web_ui/index.html），解析器以独立 .py 放在 exe 同目录
sites/ 下，启动时自动加载，后续新增/修改解析器无需重新打包。

界面由 pywebview（Windows 上为 WebView2 / Edge Chromium）渲染，运行需要
系统已安装 Microsoft Edge WebView2 Runtime（Win10/11 一般自带）。

运行:
    python build_portable.py

产物:
    dist/WebImageDownloader.exe
    dist/解析器编写说明.md
    dist/sites/                    ← 空目录，放置外部解析器
"""

import importlib.util
import os
import shutil
import subprocess
import sys

APP_DIR = os.path.dirname(os.path.abspath(__file__))
EXE_NAME = "WebImageDownloader"
ICON_ICO = os.path.join(APP_DIR, "WebImageDownloader.ico")
MAIN_SCRIPT = os.path.join(APP_DIR, "WebImageDownloader.py")
WEB_UI_DIR = os.path.join(APP_DIR, "web_ui")
DIST_DIR = os.path.join(APP_DIR, "dist")
BUILD_DIR = os.path.join(APP_DIR, "build_tmp")
DOC_NAME = "解析器编写说明.md"

# 外部解析器可能用到的标准库/解析库，不打包进 exe 会导致运行期 ModuleNotFoundError
HIDDEN_IMPORTS = (
    "html", "html.entities", "html.parser",
    "urllib.parse", "urllib.request", "urllib.error", "urllib.robotparser",
    "http.client", "http.cookiejar",
    "xml.etree.ElementTree", "xml.dom.minidom",
    "collections", "itertools", "functools", "hashlib", "base64",
    "csv", "datetime", "gzip", "mimetypes", "ssl",
    "bs4", "lxml", "lxml.html",
    # CDP Cookie 抓取（Edge 调试端口）
    "websockets", "websockets.sync", "websockets.sync.client",
    # pywebview 界面层（惰性 import，需要显式声明）
    "webview", "webview.http", "webview.util",
    "webview.platforms.winforms", "webview.platforms.edgechromium",
    # 下载后转 WebP（image_convert.py）
    "image_convert", "PIL", "PIL.Image", "PIL.WebPImagePlugin",
)

# 不使用的可选依赖，排除以免体积膨胀（requests 必须保留）
EXCLUDED_MODULES = (
    "socketio", "engineio", "flask", "flask_socketio", "flask_cors", "werkzeug",
    "pydantic", "pydantic_core", "cryptography", "zstandard", "chardet",
    "win32", "win32evtlog", "win32evtlogutil", "win32api",
    "tkinter", "aiohttp",
    # pywebview 的非 Windows 平台后端（webview.guilib 会静态引用全部平台，
    # 不排除会把 PyQt5 / numpy / PIL 一并打包进来）
    "webview.platforms.qt", "webview.platforms.qtwebkit",
    "webview.platforms.gtk", "webview.platforms.cocoa",
    "webview.platforms.android", "webview.platforms.cef",
    "PyQt5", "PyQt6", "PySide2", "PySide6", "numpy",
)


def main():
    os.makedirs(BUILD_DIR, exist_ok=True)
    if not os.path.isfile(os.path.join(WEB_UI_DIR, "index.html")):
        raise SystemExit(f"缺少界面文件: {os.path.join(WEB_UI_DIR, 'index.html')}")

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean",
        "--onefile", "--windowed",
        "--name", EXE_NAME,
        "--distpath", DIST_DIR,
        "--workpath", BUILD_DIR,
        "--specpath", BUILD_DIR,
    ]
    if os.path.exists(ICON_ICO):
        cmd += ["--icon", ICON_ICO]
        # 运行期窗口图标（App 在窗口显示后按 ico 设置小/大图标）
        cmd += ["--add-data", f"{ICON_ICO}{os.pathsep}."]
    # 界面资源（HTML/CSS/JS 单文件）随 exe 一起打包
    cmd += ["--add-data", f"{WEB_UI_DIR}{os.pathsep}web_ui"]
    for mod in HIDDEN_IMPORTS:
        if importlib.util.find_spec(mod):
            cmd += ["--hidden-import", mod]
    for mod in EXCLUDED_MODULES:
        cmd += ["--exclude-module", mod]
    cmd.append(MAIN_SCRIPT)

    subprocess.run(cmd, check=True, cwd=APP_DIR)

    ext_dir = os.path.join(DIST_DIR, "sites")
    os.makedirs(ext_dir, exist_ok=True)
    doc_src, doc_dst = os.path.join(APP_DIR, DOC_NAME), os.path.join(DIST_DIR, DOC_NAME)
    if os.path.exists(doc_src):
        shutil.copy2(doc_src, doc_dst)

    exe = os.path.join(DIST_DIR, EXE_NAME + ".exe")
    print(f"完成: {exe}")
    print(f"外部解析器目录: {ext_dir}")
    print(f"编写说明: {doc_dst}")


if __name__ == "__main__":
    main()
