# -*- coding: utf-8 -*-
r"""打包 portable 版单文件 exe（无需安装、不写注册表）。

WebImageDownloader（WID）不内置任何站点解析器；exe 只包含加载器与基类，
解析器以独立 .py 放在 exe 同目录 sites/ 下，启动时自动加载，
后续新增/修改解析器无需重新打包。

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
DIST_DIR = os.path.join(APP_DIR, "dist")
BUILD_DIR = os.path.join(APP_DIR, "build_tmp")
DOC_NAME = "解析器编写说明.md"
GUI_ICON_NAME = "WebImageDownloader_256.png"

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
)


def extract_gui_icon(ico_path: str, out_png: str) -> bool:
    """从 ICO 中提取 256x256 PNG 供 Tk 窗口图标使用；失败则跳过。"""
    try:
        from PIL import Image
        im = Image.open(ico_path)
        if (256, 256) not in im.info.get("sizes", []):
            return False
        im.size = (256, 256)
        im.convert("RGBA").save(out_png, format="PNG")
        return True
    except Exception as e:
        print(f"[warn] 无法提取 GUI 图标 PNG: {e}")
        return False


def main():
    os.makedirs(BUILD_DIR, exist_ok=True)
    gui_png = os.path.join(BUILD_DIR, GUI_ICON_NAME)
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
    if extract_gui_icon(ICON_ICO, gui_png):
        cmd += ["--add-data", f"{gui_png}{os.pathsep}."]
    for mod in HIDDEN_IMPORTS:
        if importlib.util.find_spec(mod):
            cmd += ["--hidden-import", mod]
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
