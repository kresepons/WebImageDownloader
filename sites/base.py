# -*- coding: utf-8 -*-
"""站点解析器基类与公共工具。

新增站点支持时，只需要在 sites/ 下新建一个模块，继承 SiteParser 并实现：
    - url_re：用于自动识别该站点的链接正则（供路由与剪贴板识别）
    - fetch_album()：返回 (标题, 图片地址列表)
然后在 sites/__init__.py 的 SITE_PARSERS 里登记即可。
"""

import re
import time
from urllib.parse import urljoin

import requests

DEFAULT_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36"),
}


def sanitize_title(raw: str, fallback: str = "album", limit: int = 60) -> str:
    """清理成适合做文件夹名的标题。"""
    t = re.sub(r'[\\/:*?"<>|\r\n\t]', "_", str(raw or "")).strip(" .")
    return t[:limit] or fallback


COUNT_SUFFIX_RE = re.compile(r"[\[（(]\s*\d+\s*[Pp]\s*[\]）)]")


def album_folder_title(raw: str, count: int = 0, fallback: str = "album",
                       limit: int = 60) -> str:
    """生成图集文件夹名：标题后追加 (nP)，标题已含 (nP) 则不重复追加。

    兼容全角/方括号与小写 p，例如 (100P)、（100P）、[88P]、(100p)。
    """
    name = sanitize_title(raw, fallback=fallback, limit=limit)
    if count > 0 and not COUNT_SUFFIX_RE.search(name):
        name = f"{name} ({count}P)"
    return name


def unique(items) -> list:
    """去重并保持顺序。"""
    seen, out = set(), []
    for x in items:
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def og_title(html: str) -> str:
    m = re.search(r'<meta[^>]+property=["\']og:title["\'][^>]+content=["\']([^"\']+)["\']', html, re.I)
    if not m:
        m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:title["\']', html, re.I)
    return m.group(1).strip() if m else ""


class SiteParser:
    """站点解析器基类。"""

    id = "base"
    name = "通用站点"
    # 用于自动识别站点的正则；None 表示不参与自动识别（仅作兜底）
    url_re = None
    # 解析器主网页地址（str 或 list[str]），用于在 sites/ 下生成 .url 快捷方式；
    # 留空时尝试从 url_re 自动推导站点主页
    home_url = ""
    headers = DEFAULT_HEADERS
    encoding = "utf-8"

    def matches_url(self, url: str) -> bool:
        return bool(self.url_re and self.url_re.match(url or ""))

    @staticmethod
    def page_url(base: str, page: int) -> str:
        """把第一页地址拼成第 N 页地址（/2/ /3/ ...）。"""
        base = base.rstrip("/")
        return base + "/" if page <= 1 else base + f"/{page}/"

    def get(self, url: str, session: requests.Session) -> str:
        """带重试地抓取页面。"""
        headers = dict(self.headers or DEFAULT_HEADERS)
        for i in range(3):
            try:
                r = session.get(url, headers=headers, timeout=20)
                r.raise_for_status()
                r.encoding = self.encoding
                return r.text
            except Exception:
                if i == 2:
                    raise
                time.sleep(1 + i)

    def fetch_album(self, url: str, session: requests.Session = None,
                    progress_cb=None) -> tuple:
        """收集整个图集，返回 (标题, 图片地址列表)。

        progress_cb(page, total_pages) 用于进度回调；总页数未知时 total_pages 传 None。
        """
        raise NotImplementedError("请为站点解析器实现 fetch_album()")
