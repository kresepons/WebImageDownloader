# -*- coding: utf-8 -*-
"""站点解析器注册表（exe 不内置任何站点解析器）。

所有站点解析器都放在 exe 同目录 sites/ 下的独立 .py 文件中，启动时自动扫描加载。
新增/修改解析器只需增删或编辑该目录下的 .py，重启程序即可生效，无需重新打包。

解析器编写说明见 exe 同目录《解析器编写说明.md》。
"""

import importlib.util
import os
import re
import sys

from .base import SiteParser, og_title, sanitize_title, unique

# 启动时由 load_external_parsers() 填充；exe 本身不含任何解析器
SITE_PARSERS = []

GENERIC_PARSER = None
LOAD_ERRORS = []  # [(文件名, 错误信息)]，供排查加载失败

_SKIP_FILES = {"__init__.py", "base.py", "generic.py"}


class _NoParser:
    """没有可用解析器时的占位对象，给出明确提示。"""

    id = "none"
    name = "未加载解析器"

    def matches_url(self, url: str) -> bool:
        return False

    def fetch_album(self, url: str, session=None, progress_cb=None) -> tuple:
        raise RuntimeError(
            "未找到匹配的站点解析器。请将该站点的解析器 .py 放到 exe 同目录 sites/ 下，"
            "参见《解析器编写说明.md》")


NO_PARSER = _NoParser()


def load_external_parsers(sites_dir: str = None) -> list:
    """加载 exe 同目录 sites/ 下的解析器 .py，返回已注册的解析器列表。

    仅注册继承了 SiteParser、定义了 url_re 且实现了 fetch_album 的类；
    同 id 覆盖已有解析器，其余插到最前面优先匹配。
    """
    if sites_dir is None:
        root = (os.path.dirname(os.path.abspath(sys.executable))
                if getattr(sys, "frozen", False)
                else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        sites_dir = os.path.join(root, "sites")
    sites_dir = os.path.abspath(sites_dir)
    if not os.path.isdir(sites_dir):
        return []
    LOAD_ERRORS.clear()
    added_path = sites_dir not in sys.path
    if added_path:
        sys.path.insert(0, sites_dir)
    loaded = []
    try:
        for fn in sorted(os.listdir(sites_dir)):
            if not fn.endswith(".py") or fn in _SKIP_FILES or fn.startswith("_"):
                continue
            mod_name = "site_parser_" + fn[:-3]
            try:
                spec = importlib.util.spec_from_file_location(mod_name, os.path.join(sites_dir, fn))
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                spec.loader.exec_module(mod)
                found = 0
                for obj in vars(mod).values():
                    if (isinstance(obj, type) and issubclass(obj, SiteParser)
                            and obj is not SiteParser
                            and getattr(obj, "url_re", None)
                            and getattr(obj, "fetch_album", None) is not SiteParser.fetch_album):
                        parser = obj()
                        SITE_PARSERS[:] = [p for p in SITE_PARSERS if p.id != parser.id]
                        SITE_PARSERS.insert(0, parser)
                        loaded.append(parser)
                        found += 1
                if not found:
                    LOAD_ERRORS.append((fn, "未找到继承 SiteParser 且定义 url_re 的解析器类"))
            except Exception as e:
                sys.modules.pop(mod_name, None)
                LOAD_ERRORS.append((fn, f"{type(e).__name__}: {e}"))
    finally:
        if added_path:
            try:
                sys.path.remove(sites_dir)
            except ValueError:
                pass
    write_site_home_shortcuts(sites_dir)
    return loaded


def _home_urls_from_pattern(url_re) -> list:
    """从 url_re 的 ^https?://host/... 中推导站点主页（仅支持字面域名）。"""
    pat = getattr(url_re, "pattern", "") or ""
    m = re.search(r"https\\?://(?:\(\?:www\\\.\)\?)?([^/\s]+)", pat)
    if not m:
        return []
    host = m.group(1).replace("\\.", ".")
    if not re.fullmatch(r"[A-Za-z0-9.-]+", host):
        return []
    return [f"https://{host}/"]


def site_home_urls(parser: SiteParser) -> list:
    """返回解析器的主网页地址列表。"""
    raw = getattr(parser, "home_url", "") or ""
    if isinstance(raw, str):
        urls = [raw.strip()] if raw.strip() else []
    else:
        urls = [str(u).strip() for u in raw if str(u).strip()]
    return urls or _home_urls_from_pattern(getattr(parser, "url_re", None))


def write_internet_shortcut(path: str, url: str):
    """写 Windows 标准 .url 快捷方式。"""
    with open(path, "w", encoding="utf-8") as f:
        f.write("[InternetShortcut]\n")
        f.write(f"URL={url.strip()}\n")
        f.write("IconIndex=0\n")


def write_site_home_shortcuts(sites_dir: str = None) -> int:
    """在 sites/ 下为每个已加载解析器生成主网页 .url 快捷方式。"""
    if sites_dir is None:
        root = (os.path.dirname(os.path.abspath(sys.executable))
                if getattr(sys, "frozen", False)
                else os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        sites_dir = os.path.join(root, "sites")
    if not os.path.isdir(sites_dir):
        return 0
    n = 0
    for parser in list(SITE_PARSERS):
        urls = site_home_urls(parser)
        for url in urls:
            if not url.startswith(("http://", "https://")):
                continue
            pid = re.sub(r'[\\/:*?"<>|]', "_", str(parser.id or parser.name or "site"))
            fname = f"{pid}.url" if len(urls) == 1 else f"{pid}_{re.sub(r'[^A-Za-z0-9.-]', '_', url.split('/')[2])}.url"
            try:
                write_internet_shortcut(os.path.join(sites_dir, fname), url)
                n += 1
            except OSError:
                pass
    return n


load_external_parsers()


def detect_parser(url: str) -> SiteParser:
    """根据链接自动选择解析器；没有匹配站点时返回 NO_PARSER。"""
    for parser in SITE_PARSERS:
        if parser.matches_url(url):
            return parser
    return NO_PARSER


def detect_site(url: str) -> str:
    return detect_parser(url).name


def is_supported_album_url(url: str) -> bool:
    """是否是已加载解析器的图集链接（用于剪贴板弹窗识别）。"""
    return any(p.matches_url(url) for p in SITE_PARSERS)


def list_sites() -> list:
    return [(p.id, p.name) for p in SITE_PARSERS]
