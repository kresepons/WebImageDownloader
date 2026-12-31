# -*- coding: utf-8 -*-
r"""
WebImageDownloader（WID）
========================
在图集地址框粘贴一个或多个图集链接（每行一个），点击「添加任务」即添加并启动。

程序按链接自动识别站点解析器（exe 同目录 sites/*.py，需自行放置），采用
「解析线程 → 下载线程池」流水线：某个图集解析完立即开始下载，同时继续解析
下一个；图片级断点续传，任务状态写入 tasks.json，重启后一律为暂停，
需手动点「启动」。每个图集目录写入「图集链接.url」快捷方式，启动时会扫描
下载目录（含各站点独立路径）下所有 .url 并恢复为「已下载」记录。

运行:
    python WebImageDownloader.py                      # 图形界面
    python WebImageDownloader.py --list <图集URL>     # 命令行只列出图片地址
    python WebImageDownloader.py --sites              # 列出已加载解析器
"""

import base64
import ctypes
import inspect
import json
import os
import random
import re
import subprocess
import sys
import threading
import time
import winreg
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

import requests

from sites import LOAD_ERRORS, detect_parser, is_supported_album_url, list_sites
from sites.base import DEFAULT_HEADERS as HEADERS
from cookie_grabber import CookieGrabber, base_domain, cookies_to_header
from image_convert import to_webp_bytes

# ---------------- 路径与配置 ----------------

APP_DIR = (os.path.dirname(os.path.abspath(sys.executable))
           if getattr(sys, "frozen", False)
           else os.path.dirname(os.path.abspath(__file__)))
RESOURCE_DIR = getattr(sys, "_MEIPASS", APP_DIR)
CONFIG_PATH = os.path.join(APP_DIR, "config.json")
TASKS_PATH = os.path.join(APP_DIR, "tasks.json")
BROWSER_PROFILE = os.path.join(APP_DIR, ".wid_browser_profile")


def load_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, (dict, list)) else default
    except Exception:
        return default


_FILE_LOCK = threading.RLock()


def save_json(path: str, data):
    with _FILE_LOCK:
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, path)
        except Exception:
            pass


def load_config() -> dict:
    d = load_json(CONFIG_PATH, {})
    return d if isinstance(d, dict) else {}


def save_config(cfg: dict):
    save_json(CONFIG_PATH, cfg)


def write_url_shortcut(out_dir: str, url: str):
    """在图集目录写入 Windows .url 快捷方式，双击可回到原图集页。"""
    try:
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(out_dir, "图集链接.url")
        content = "[InternetShortcut]\r\nURL=" + url.strip() + "\r\nIconIndex=0\r\n"
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(content)
    except Exception:
        pass


_URL_FILE_LINE = re.compile(r"^\s*URL\s*=\s*(.+?)\s*$", re.I)


def scan_url_shortcuts(dirs) -> list:
    """递归扫描下载根目录下的所有 .url 快捷方式，提取其中的图集链接。"""
    found, seen = [], set()
    for root in dirs:
        if not root or not os.path.isdir(root):
            continue
        try:
            for dirpath, _dirnames, filenames in os.walk(root):
                for fn in filenames:
                    if not fn.lower().endswith(".url"):
                        continue
                    try:
                        with open(os.path.join(dirpath, fn), "r",
                                  encoding="utf-8", errors="ignore") as f:
                            for line in f:
                                m = _URL_FILE_LINE.match(line)
                                if m:
                                    u = normalize_url(m.group(1))
                                    if u and u not in seen:
                                        seen.add(u)
                                        found.append(u)
                                    break
                    except Exception:
                        pass
        except Exception:
            pass
    return found


# ---------------- Windows DPAPI 加密（Cookie 不明文落盘） ----------------

def _dpapi(data: bytes, decrypt: bool = False) -> bytes:
    if sys.platform != "win32":
        raise RuntimeError("DPAPI 仅支持 Windows")
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.c_void_p)]
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    in_blob = DATA_BLOB(len(data), ctypes.cast(ctypes.create_string_buffer(data), ctypes.c_void_p))
    out_blob = DATA_BLOB()
    fn = crypt32.CryptUnprotectData if decrypt else crypt32.CryptProtectData
    if not fn(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise OSError("DPAPI 操作失败")
    buf = ctypes.create_string_buffer(out_blob.cbData)
    ctypes.memmove(buf, out_blob.pbData, out_blob.cbData)
    kernel32.LocalFree(out_blob.pbData)
    return buf.raw


def seal_secret(text: str) -> str:
    if not text:
        return ""
    try:
        return "dpapi:" + base64.b64encode(_dpapi(text.encode("utf-8"))).decode("ascii")
    except Exception:
        return "b64:" + base64.b64encode(text.encode("utf-8")).decode("ascii")


def unseal_secret(val: str) -> str:
    if not val:
        return ""
    try:
        if val.startswith("dpapi:"):
            return _dpapi(base64.b64decode(val[6:]), decrypt=True).decode("utf-8")
        if val.startswith("b64:"):
            return base64.b64decode(val[4:]).decode("utf-8")
    except Exception:
        return ""
    return val


def clean_cookie_header(text: str) -> str:
    """去掉可选的 'Cookie:' 前缀；不能用 lstrip（会误删 Cookie 名字符）。"""
    s = (text or "").strip()
    low = s.lower()
    if low.startswith("cookie:"):
        s = s[7:].lstrip()
    return s


# ---------------- 通用工具 ----------------

def sniff_ext(head: bytes, url_ext: str) -> str:
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return url_ext or ".jpg"


def short_title(t: str, n: int = 24) -> str:
    return t if len(t) <= n else t[:n - 1] + "…"


def short_err(e) -> str:
    s = str(e).replace("\n", " ").strip()
    return s if len(s) <= 80 else s[:77] + "..."


def short_url(u: str, n: int = 42) -> str:
    s = re.sub(r'^https?://(www\.)?', '', u).rstrip('/')
    return s if len(s) <= n else s[:n - 1] + "…"


def short_dir(d: str, n: int = 46) -> str:
    return d if len(d) <= n else d[:n // 2 - 1] + "…" + d[-(n // 2 - 1):]


def url_key(u: str) -> str:
    return u.strip().rstrip("/").lower()


URL_FIND_RE = re.compile(r'(?:https?://|www\.)[^\s"\'<>，。；、）)】\]]+', re.I)


def normalize_url(s: str) -> str:
    s = s.strip().strip('"\'').rstrip('.,;，。；')
    if not s:
        return ""
    low = s.lower()
    if re.match(r'^(?:www\.|[a-z0-9-]+\.(?:com|net|org|cn|cc|tv|me|io|xyz|top)/)', low):
        s = "https://" + s
    return s if re.match(r'^https?://', s, re.I) else ""


def extract_link_lines(text: str) -> list:
    out, seen = [], set()
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        for item in URL_FIND_RE.findall(line) or [line]:
            u = normalize_url(item)
            if u and u not in seen:
                seen.add(u)
                out.append(u)
    return out


def existing_image_count(out_dir: str) -> int:
    """扫描已下载图片数量（支持 .jpg/.webp/.png 混合），用于断点续传。"""
    if not os.path.isdir(out_dir):
        return 0
    n = 0
    for fn in os.listdir(out_dir):
        if re.match(r'^\d{3,5}\.(?:jpg|jpeg|webp|png|gif)$', fn, re.I) \
                and os.path.getsize(os.path.join(out_dir, fn)) > 0:
            n += 1
    return n


def has_image(out_dir: str, idx: int) -> str:
    for ext in (".jpg", ".jpeg", ".webp", ".png", ".gif"):
        p = os.path.join(out_dir, f"{idx:03d}{ext}")
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return p
    return ""


def count_present(out_dir: str, total: int) -> int:
    """统计 1..total 中实际已落盘的图片数（以磁盘文件为准，不信任持久化进度）。"""
    if total <= 0:
        return 0
    return sum(1 for idx in range(1, total + 1) if has_image(out_dir, idx))


# 按域名限制并发下载数：防止多个任务同时命中同一 CDN 被打限流；
# 收到 429/503 时该域名并发减半并进入冷却，连续成功后缓慢恢复。
HOST_MAX_CONCURRENCY = 6
HOST_RECOVER_STREAK = 8
_HOST_GATES = {}
_HOST_GATES_LOCK = threading.Lock()


class _HostGate:
    """单域名自适应并发闸门（线程安全）。"""

    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0
        self.cooldown_until = 0.0
        self.success_streak = 0
        self.cond = threading.Condition()

    def acquire(self, stop_evt: threading.Event) -> bool:
        with self.cond:
            while True:
                if stop_evt.is_set():
                    return False
                now = time.time()
                if self.active < self.limit and now >= self.cooldown_until:
                    self.active += 1
                    return True
                wait = 0.25
                if self.cooldown_until > now:
                    wait = min(0.25, self.cooldown_until - now)
                self.cond.wait(max(0.02, wait))

    def release(self, ok: bool, rate_limited: bool = False, retry_after: float = 0.0):
        with self.cond:
            self.active = max(0, self.active - 1)
            if rate_limited:
                self.limit = max(1, self.limit // 2)
                self.cooldown_until = max(self.cooldown_until,
                                          time.time() + max(2.0, min(60.0, retry_after or 0.0)))
                self.success_streak = 0
            elif ok:
                self.success_streak += 1
                if self.limit < HOST_MAX_CONCURRENCY and self.success_streak >= HOST_RECOVER_STREAK:
                    self.limit += 1
                    self.success_streak = 0
            self.cond.notify_all()


def _host_gate(host: str) -> _HostGate:
    key = (host or "").lower()
    with _HOST_GATES_LOCK:
        g = _HOST_GATES.get(key)
        if g is None:
            g = _HostGate(HOST_MAX_CONCURRENCY)
            _HOST_GATES[key] = g
        return g


def _retry_after(r, default: float) -> float:
    v = r.headers.get("Retry-After")
    if v:
        try:
            return max(0.0, min(60.0, float(v)))
        except (TypeError, ValueError):
            pass
    return default


def _sleep_interruptible(sec: float, stop_evt: threading.Event) -> bool:
    """可被停止事件打断的睡眠；被中断返回 False。"""
    end = time.time() + max(0.0, sec)
    while True:
        if stop_evt.is_set():
            return False
        left = end - time.time()
        if left <= 0:
            return True
        time.sleep(min(0.2, left))


# 明确不可重试的永久失败状态码（图片地址失效/无权限）
PERMANENT_HTTP = (400, 401, 403, 404, 405, 410, 451)
RATE_LIMIT_HTTP = (429, 503)


def download_one(url: str, out_dir: str, idx: int, session: requests.Session,
                 headers: dict, stop_evt: threading.Event,
                 webp: bool = True) -> str:
    """下载单张图片，已存在则跳过；返回 "ok" / "skip" / "fail" / "stop"。

    按域名自适应限流：429/503 尊重 Retry-After 退避并降并发；404/403 等直接判失败不重试。
    """
    if stop_evt.is_set():
        return "stop"
    if has_image(out_dir, idx):
        return "skip"
    url_ext = os.path.splitext(url.split("?")[0])[1].lower() or ".jpg"
    gate = _host_gate(urlsplit(url).hostname or "")
    max_attempts = 5
    for attempt in range(1, max_attempts + 1):
        if stop_evt.is_set():
            return "stop"
        if not gate.acquire(stop_evt):
            return "stop"
        ok = False
        rate_limited = False
        retry_after = 0.0
        permanent = False
        try:
            with session.get(url, headers=headers, timeout=(30, 300), stream=True) as r:
                status = r.status_code
                if status in RATE_LIMIT_HTTP:
                    rate_limited = True
                    retry_after = _retry_after(r, 0.0)
                elif status in PERMANENT_HTTP:
                    permanent = True
                elif status >= 400:
                    raise requests.HTTPError(f"HTTP {status}")
                else:
                    head, chunks = b"", []
                    for chunk in r.iter_content(1024 * 256):
                        if not chunk:
                            continue
                        if not head:
                            head = chunk[:16]
                        chunks.append(chunk)
                    if not head:
                        raise ValueError("空响应")
                    ext = sniff_ext(head, url_ext)
                    raw = b"".join(chunks)
                    if webp and ext != ".webp":
                        # 下载阶段直接在内存转 WebP，原图不落盘；动图/转码失败才写原文件
                        webp_data = to_webp_bytes(raw)
                        if webp_data:
                            path = os.path.join(out_dir, f"{idx:03d}.webp")
                            tmp = path + ".part"
                            with open(tmp, "wb") as f:
                                f.write(webp_data)
                            os.replace(tmp, path)
                            ok = True
                            return "ok"
                    path = os.path.join(out_dir, f"{idx:03d}{ext}")
                    tmp = path + ".part"
                    with open(tmp, "wb") as f:
                        f.write(raw)
                    os.replace(tmp, path)
                    ok = True
                    return "ok"
        except Exception:
            pass
        finally:
            gate.release(ok, rate_limited=rate_limited, retry_after=retry_after)
        if permanent:
            return "fail"
        if attempt >= max_attempts:
            break
        if rate_limited:
            # 优先 Retry-After；缺省用指数退避 + 抖动，避免多线程同时再撞限流
            back = retry_after if retry_after > 0 else min(30.0, 3.0 * (2 ** (attempt - 1)))
            wait = min(60.0, back + random.uniform(0.2, 0.8))
        else:
            wait = 0.6 * attempt + random.uniform(0.1, 0.4)
        if not _sleep_interruptible(wait, stop_evt):
            return "stop"
    return "fail"


# ---------------- 任务对象 ----------------

PHASES = {
    "queued": "等待中",
    "parsing": "解析中",
    "downloading": "下载中",
    "paused": "已暂停",
    "done": "已完成",
    "error": "失败",
}

CATEGORIES = [
    ("all", "全部"),
    ("active", "下载中"),
    ("parsing", "解析中"),
    ("paused", "暂停"),
    ("done", "已完成"),
    ("error", "失败"),
]


class Task:
    def __init__(self, url: str, parser_id: str = "", parser_name: str = ""):
        self.id = f"{int(time.time() * 1000)}_{os.urandom(2).hex()}"
        self.url = url
        self.parser_id = parser_id
        self.parser_name = parser_name
        self.title = ""
        self.phase = "queued"
        self.pages_done = 0
        self.pages_total = 0
        self.images_total = 0
        self.images_done = 0
        self.images = []          # 解析结果（随 tasks.json 持久化，重启后无需重新解析）
        self.parse_state = None   # 解析器导出的可恢复状态（如 asiaon 的 ZIP 条目表）
        self.images_cached = False  # images 是否来自本地快照（链接失效时可触发重解析）
        self.reparse_tried = False  # 本轮启动是否已因缓存失效重解析过一次
        self.out_dir = ""
        self.error = ""
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()

    def to_dict(self) -> dict:
        d = {
            "id": self.id, "url": self.url, "parser_id": self.parser_id,
            "parser_name": self.parser_name, "title": self.title,
            "phase": "paused" if self.phase in ("queued", "parsing", "downloading") else self.phase,
            "pages_done": self.pages_done, "pages_total": self.pages_total,
            "images_total": self.images_total, "images_done": self.images_done,
            "out_dir": self.out_dir, "error": self.error,
            # 有 parse_state 时由解析器按状态重建地址，原始 images 无需落盘
            "images": list(self.images) if (self.images and not self.parse_state) else [],
            "parse_state": self.parse_state,
        }
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Task":
        t = cls(d.get("url", ""), d.get("parser_id", ""), d.get("parser_name", ""))
        t.id = d.get("id") or t.id
        t.title = d.get("title", "")
        t.phase = d.get("phase", "paused")
        if t.phase not in ("paused", "done", "error"):
            t.phase = "paused"
        t.pages_done = int(d.get("pages_done", 0) or 0)
        t.pages_total = int(d.get("pages_total", 0) or 0)
        t.images_total = int(d.get("images_total", 0) or 0)
        t.images_done = int(d.get("images_done", 0) or 0)
        imgs = d.get("images")
        t.images = [u for u in imgs if isinstance(u, str) and u] if isinstance(imgs, list) else []
        ps = d.get("parse_state")
        t.parse_state = ps if isinstance(ps, dict) else None
        t.out_dir = d.get("out_dir", "")
        t.error = d.get("error", "")
        return t


# ---------------- 任务引擎 ----------------

class TaskEngine:
    """解析线程 → 下载线程池流水线；并发数运行时可调。"""

    def __init__(self, app):
        self.app = app
        self.tasks = []
        self.parse_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="wid-parse")
        # 每个正在下载的任务占一个线程；最多同时运行 download_workers 个任务
        self.download_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="wid-dl")
        self._lock = threading.Lock()
        self._parsing = 0
        self._downloading = set()       # 正在下载的任务 id
        self._dl_limit = max(1, app.download_workers)
        self._sched_lock = threading.RLock()

    def set_download_workers(self, n: int):
        """调整并发下载任务数；调大时立即放行等待中的任务，调小只影响后续放行。"""
        self._dl_limit = max(1, int(n))
        self._admit_downloads()

    def add(self, url: str, start: bool = True) -> Task:
        parser = detect_parser(url)
        t = Task(url, parser.id, parser.name)
        with self._lock:
            self.tasks.insert(0, t)
        if start:
            self.start_task(t)
        else:
            t.phase = "paused"
        self.save()
        self.app.ui(self.app.refresh_tasks)
        return t

    def remove(self, task_id: str):
        with self._lock:
            task = next((t for t in self.tasks if t.id == task_id), None)
            self.tasks = [t for t in self.tasks if t.id != task_id]
        if task:
            with task.lock:
                task.stop_evt.set()
                if task.phase in ("queued", "parsing", "downloading"):
                    task.phase = "paused"
        self.save()
        self.app.ui(self.app.refresh_tasks)

    def start_task(self, t: Task):
        with t.lock:
            t.stop_evt.clear()
            t.error = ""
            t.reparse_tried = False
            t.phase = "queued"
        self.save()
        self.app.ui(self.app.refresh_tasks)
        self.schedule()

    def pause_task(self, t: Task):
        with t.lock:
            t.stop_evt.set()
            if t.phase in ("queued", "parsing", "downloading"):
                t.phase = "paused"
        self.save()
        self.app.ui(self.app.refresh_tasks)

    def pause_all(self) -> int:
        """暂停所有排队/解析/下载中的任务，返回实际暂停的数量。"""
        with self._lock:
            tasks = list(self.tasks)
        n = 0
        for t in tasks:
            with t.lock:
                if t.phase in ("queued", "parsing", "downloading"):
                    t.stop_evt.set()
                    t.phase = "paused"
                    n += 1
        if n:
            self.save()
            self.app.ui(self.app.refresh_tasks)
        return n

    def start_all(self) -> int:
        """启动所有未完成任务（暂停/失败）；已完成、进行中、排队中的不重复启动。"""
        with self._lock:
            tasks = list(self.tasks)
        n = 0
        for t in tasks:
            with t.lock:
                if t.phase in ("done", "queued", "parsing", "downloading"):
                    continue
                t.stop_evt.clear()
                t.error = ""
                t.reparse_tried = False
                t.phase = "queued"
                n += 1
        if n:
            self.save()
            self.app.ui(self.app.refresh_tasks)
            self.schedule()
        return n

    def redownload_task(self, t: Task):
        """清空图集目录内已下载图片，重新解析并覆盖下载（保留 .url 快捷方式）。"""
        with t.lock:
            out_dir = t.out_dir
            t.images = []
            t.parse_state = None
            t.images_cached = False
            t.reparse_tried = False
            t.out_dir = ""
            t.images_total = 0
            t.images_done = 0
            t.pages_done = 0
            t.pages_total = 0
        if out_dir and os.path.isdir(out_dir):
            try:
                for fn in os.listdir(out_dir):
                    if re.match(r'^\d{3,5}\.(?:jpg|jpeg|webp|png|gif)(?:\.part)?$', fn, re.I):
                        try:
                            os.remove(os.path.join(out_dir, fn))
                        except OSError:
                            pass
            except OSError:
                pass
        self.start_task(t)

    def schedule(self):
        """按 parse_workers 限制同时解析的任务数；解析完的任务交给下载调度。"""
        with self._sched_lock:
            limit = max(1, self.app.parse_workers)
            while self._parsing < limit:
                with self._lock:
                    # 已有图片和目录（暂停后恢复）的任务不需要重新解析，留给下载调度
                    cand = next((t for t in reversed(self.tasks)
                                 if t.phase == "queued"
                                 and not (t.images and t.out_dir)), None)
                if not cand:
                    break
                with cand.lock:
                    if cand.phase != "queued" or (cand.images and cand.out_dir):
                        continue
                    cand.phase = "parsing"
                self._parsing += 1
                self.parse_pool.submit(self._run_parse, cand)
                self.app.ui(self.app.update_task_row, cand)
            self._admit_downloads()

    def _admit_downloads(self):
        """在并发下载任务数上限内，按先后顺序把等待中的任务提升为下载中。"""
        with self._sched_lock:
            limit = max(1, self._dl_limit)
            while len(self._downloading) < limit:
                with self._lock:
                    cand = next((t for t in reversed(self.tasks)
                                 if t.phase == "queued" and t.images and t.out_dir
                                 and t.id not in self._downloading), None)
                if not cand:
                    break
                with cand.lock:
                    if cand.phase != "queued" or not cand.images or not cand.out_dir:
                        continue
                    if cand.images_total and cand.images_done >= cand.images_total \
                            and not cand.stop_evt.is_set():
                        # 标 done 前以磁盘文件复核，防止进度虚高导致缺图
                        actual = count_present(cand.out_dir, cand.images_total)
                        cand.images_done = min(cand.images_total, actual)
                        if actual >= cand.images_total:
                            cand.phase = "done"
                            self.app.mark_done(cand.url)
                            self.app.ui(self.app.update_task_row, cand)
                            continue
                    cand.phase = "downloading"
                self._downloading.add(cand.id)
                self.download_pool.submit(self._run_task_download, cand)
                self.app.ui(self.app.update_task_row, cand)

    def _release_download(self, t: Task):
        with self._sched_lock:
            self._downloading.discard(t.id)
        # 释放后统一走一次调度：可能补位下载，也可能是缓存失效后重新解析
        self.schedule()

    def _restore_cached_images(self, t: Task) -> list:
        """按本地快照恢复解析结果；失败返回空列表（由调用方回退为重新解析）。"""
        if not t.out_dir or (not t.images and not t.parse_state):
            return []
        parser = detect_parser(t.url.rstrip("/") + "/")
        restore = getattr(parser, "restore_state", None)
        export = getattr(parser, "export_state", None)
        if callable(restore) or callable(export):
            # 解析器声明了状态导出（如 asiaon 本机代理地址）：只能按状态重建
            if not t.parse_state or not callable(restore):
                return []
            try:
                imgs = restore(t.url, t.parse_state)
            except Exception:
                return []
            return [u for u in (imgs or []) if isinstance(u, str) and u]
        return list(t.images)

    def _run_parse(self, t: Task):
        try:
            self._parse_task(t)
        finally:
            with self._sched_lock:
                self._parsing -= 1
            self.schedule()

    def _parse_task(self, t: Task):
        base = t.url.rstrip("/") + "/"
        parser = detect_parser(base)
        t.parser_id, t.parser_name = parser.id, parser.name
        session = self.app.make_session(parser.id)
        try:
            def progress_cb(p, total):
                with t.lock:
                    t.pages_done, t.pages_total = p, total or 0
                self.app.ui(self.app.update_task_row, t)

            kwargs = {}
            try:
                sig = inspect.signature(parser.fetch_album)
                if "workers" in sig.parameters:
                    kwargs["workers"] = max(1, self.app.parse_workers)
            except (TypeError, ValueError):
                pass
            title, images = parser.fetch_album(base, session,
                                               progress_cb=progress_cb, **kwargs)
            if t.stop_evt.is_set():
                with t.lock:
                    t.phase = "paused"
                self.save()
                self.app.ui(self.app.update_task_row, t)
                return
            if not images:
                raise RuntimeError("未找到图片")
            out_dir = self.app.task_out_dir(parser.id, title, len(images))
            os.makedirs(out_dir, exist_ok=True)
            write_url_shortcut(out_dir, t.url)
            # 导出解析结果快照，持久化到 tasks.json，重启后续下无需重新解析
            parse_state = None
            export = getattr(parser, "export_state", None)
            if callable(export):
                try:
                    st = export(base, title, images)
                    parse_state = st if isinstance(st, dict) else None
                except Exception:
                    parse_state = None
            with t.lock:
                t.title = title
                t.images = images
                t.parse_state = parse_state
                t.images_cached = False
                t.out_dir = out_dir
                t.images_total = len(images)
                t.images_done = count_present(out_dir, len(images))
                t.pages_done = t.pages_total or t.pages_done
                # 解析完成后先进入等待，由下载调度按并发数放行
                t.phase = "queued" if t.images_done < t.images_total else "done"
            if t.phase == "done":
                self.app.mark_done(t.url)
                self.save()
                self.app.ui(self.app.refresh_tasks)
            else:
                self._admit_downloads()
                self.save()
                self.app.ui(self.app.refresh_tasks)
        except Exception as e:
            with t.lock:
                t.error = short_err(e)
                t.phase = "paused" if t.stop_evt.is_set() else "error"
            self.save()
            self.app.ui(self.app.update_task_row, t)
        finally:
            session.close()

    IMG_WORKERS_PER_TASK = 3   # 单个任务内并行下载的图片数（任务并发仍由 download_workers 控制）

    def _run_task_download(self, t: Task):
        """占用一个并发下载位，图片级并行下载该任务的未完成图片。"""
        finished = False
        sessions = []
        sessions_lock = threading.Lock()
        try:
            with t.lock:
                if t.phase != "downloading" or not t.images:
                    return
                images = list(t.images)
                out_dir = t.out_dir
                total = t.images_total or len(images)
                cached = t.images_cached
            os.makedirs(out_dir, exist_ok=True)
            # 续下时以磁盘实际文件为准校正进度（tasks.json 进度可能滞后）
            with t.lock:
                t.images_done = min(total, count_present(out_dir, len(images)))
            cancel = threading.Event()
            local = threading.local()
            headers = self.app.download_headers(t.url, t.parser_id)
            webp = self.app.convert_webp
            save_mark = [0.0, -10]        # [上次落盘时间, 上次落盘时的已完成数]

            def worker_session():
                s = getattr(local, "session", None)
                if s is None:
                    s = self.app.make_session(t.parser_id)
                    local.session = s
                    with sessions_lock:
                        sessions.append(s)
                return s

            def do_one(idx):
                if t.stop_evt.is_set() or cancel.is_set():
                    return "stop"
                with t.lock:
                    if t.phase != "downloading":
                        return "stop"
                try:
                    res = download_one(images[idx - 1], out_dir, idx, worker_session(),
                                       headers, t.stop_evt, webp=webp)
                except Exception:
                    res = "fail"
                if res == "stop":
                    return res
                if res == "fail":
                    # 单张失败不立刻判整个任务失败：其余图片继续下，缺图由后续校验/补下处理
                    return res
                with t.lock:
                    if res == "ok":
                        t.images_done = min(total, t.images_done + 1)
                    done_now = t.images_done
                # 进度节流落盘：每 10 张或每 5 秒写一次 tasks.json
                now = time.time()
                if done_now - save_mark[1] >= 10 or now - save_mark[0] >= 5:
                    save_mark[0], save_mark[1] = now, done_now
                    self.save()
                self.app.ui(self.app.update_task_row, t)
                return res

            def run_batch(todo):
                if not todo:
                    return
                n = min(self.IMG_WORKERS_PER_TASK, len(todo))
                with ThreadPoolExecutor(max_workers=n, thread_name_prefix="wid-img") as ex:
                    for _ in ex.map(do_one, todo):
                        pass

            def missing_list():
                return [idx for idx in range(1, len(images) + 1) if not has_image(out_dir, idx)]

            todo = missing_list()
            run_batch(todo)
            # 首轮结束后缺图且任务仍在下载中 → 补下一轮。
            # 缓存的旧解析结果（链接可能已过期）不做补下，直接走重解析
            with t.lock:
                still = t.phase == "downloading" and not t.stop_evt.is_set()
            if still and not cached:
                retry = missing_list()
                if retry:
                    cancel.clear()
                    run_batch(retry)

            # 完成前逐个核对磁盘文件，不齐不算完成
            actual = min(total, count_present(out_dir, len(images)))
            requeued = False
            with t.lock:
                t.images_done = actual
                if t.phase == "downloading" and not t.stop_evt.is_set():
                    if total and actual >= total:
                        t.phase = "done"
                        finished = True
                    elif t.images_cached and not t.reparse_tried:
                        # 本地缓存的解析结果已失效（地址过期/代理重建失败）→ 丢弃缓存重新解析一次
                        t.reparse_tried = True
                        t.images = []
                        t.parse_state = None
                        t.images_cached = False
                        t.error = ""
                        t.phase = "queued"
                        requeued = True
                    else:
                        t.error = f"下载不完整（{actual}/{total}）"
                        t.phase = "error"
                elif t.stop_evt.is_set() and t.phase == "downloading":
                    t.phase = "paused"
            if finished:
                self.app.mark_done(t.url)
            if requeued:
                self.save()
                self.app.ui(self.app.refresh_tasks)
            elif finished or t.phase in ("paused", "error"):
                self.save()
                self.app.ui(self.app.refresh_tasks)
        except Exception as e:
            with t.lock:
                if t.phase == "downloading":
                    t.error = short_err(e)
                    t.phase = "error"
            self.save()
            self.app.ui(self.app.refresh_tasks)
        finally:
            for s in sessions:
                try:
                    s.close()
                except Exception:
                    pass
            self._release_download(t)

    def save(self):
        with self._lock:
            data = [t.to_dict() for t in self.tasks]
        save_json(TASKS_PATH, data)

    def load(self):
        raw = load_json(TASKS_PATH, [])
        if not isinstance(raw, list):
            return
        tasks = []
        for d in raw:
            if not (isinstance(d, dict) and d.get("url")):
                continue
            t = Task.from_dict(d)
            # 恢复本地解析快照（重启后续下无需重新解析）
            restored = self._restore_cached_images(t)
            if restored:
                t.images = restored
                t.images_cached = True
                t.images_total = len(restored)
                t.images_done = min(t.images_total, count_present(t.out_dir, t.images_total))
            else:
                t.images = []
                t.parse_state = None
                t.images_cached = False
            t.reparse_tried = False
            # 旧版进度可能虚高：标 done 但磁盘缺图的任务降级为暂停，便于重新启动补齐
            if t.phase == "done" and t.images_total > 0:
                actual = count_present(t.out_dir, t.images_total)
                if actual < t.images_total:
                    t.phase = "paused"
                    t.images_done = actual
                    t.error = f"上次未下载完整（{actual}/{t.images_total}）"
            tasks.append(t)
        with self._lock:
            # 重启后一律暂停，不自动续跑
            self.tasks = tasks
        self.save()



# ---------------- 界面（pywebview / WebView2） ----------------

APP_TITLE = "WebImageDownloader (WID)"
DEFAULT_COL_WIDTHS = (220, 180, 200)
LEGACY_COL_WIDTHS = ([240, 150, 160], [240, 200, 220])
THEME_BG = {"light": "#f4f6fa", "dark": "#1b2432"}
CF_UNICODETEXT = 13


def detect_system_dark() -> bool:
    """读取系统「应用使用浅色主题」开关；读取失败按浅色处理。"""
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize"
        ) as k:
            return int(winreg.QueryValueEx(k, "AppsUseLightTheme")[0]) == 0
    except Exception:
        return False


def resolve_theme(mode: str) -> str:
    """把主题模式解析为实际主题：light / dark。auto 时跟随系统。"""
    if mode == "dark":
        return "dark"
    if mode == "light":
        return "light"
    return "dark" if detect_system_dark() else "light"


def read_clipboard_text() -> str:
    """用 Win32 API 读取剪贴板中的 Unicode 文本（替代原 Tk clipboard_get）。"""
    try:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        user32.OpenClipboard.argtypes = [ctypes.c_void_p]
        user32.OpenClipboard.restype = ctypes.c_int
        user32.GetClipboardData.argtypes = [ctypes.c_uint]
        user32.GetClipboardData.restype = ctypes.c_void_p
        user32.CloseClipboard.restype = ctypes.c_int
        kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalLock.restype = ctypes.c_void_p
        kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
        kernel32.GlobalUnlock.restype = ctypes.c_int
    except Exception:
        return ""
    opened = False
    for _ in range(5):
        try:
            if user32.OpenClipboard(None):
                opened = True
                break
        except Exception:
            pass
        time.sleep(0.02)
    if not opened:
        return ""
    text = ""
    try:
        h = user32.GetClipboardData(CF_UNICODETEXT)
        if h:
            ptr = kernel32.GlobalLock(ctypes.c_void_p(h))
            if ptr:
                try:
                    text = ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(ctypes.c_void_p(h))
    except Exception:
        text = ""
    finally:
        try:
            user32.CloseClipboard()
        except Exception:
            pass
    return text or ""


class Api:
    """只暴露给 JS 的公开 API。

    pywebview 会递归暴露对象的公开属性/方法（下划线开头跳过），
    因此这里只放公开方法，App 引用保存在私有的 _app 中。
    """

    def __init__(self, app):
        self._app = app

    # ---------- 状态轮询 ----------
    def poll(self, since=0):
        return self._app.poll(since)

    # ---------- 新建任务 / 分类 ----------
    def add_from_input(self, text=""):
        return self._app.add_from_input(text or "")

    def set_category(self, key="all"):
        return self._app.set_category(key or "all")

    def task_action(self, task_id="", action=""):
        return self._app.task_action(task_id or "", action or "")

    def pause_all(self):
        return self._app.pause_all()

    def start_all(self):
        return self._app.start_all()

    # ---------- 保存目录 ----------
    def set_save_dir(self, path=""):
        return self._app.set_save_dir(path or "")

    def pick_save_dir(self, initial=""):
        return self._app.pick_save_dir(initial or "")

    def delete_dir_history(self, path=""):
        return self._app.delete_dir_history(path or "")

    def open_folder(self, path=""):
        return self._app.open_folder(path or "")

    # ---------- 其它 ----------
    def set_clipboard(self, on=False):
        return self._app.set_clipboard(on)

    def set_col_widths(self, widths=None):
        return self._app.set_col_widths(widths or [])

    def set_page_size(self, n=50):
        return self._app.set_page_size(n)

    def get_settings(self):
        return self._app.get_settings()

    def save_settings(self, data=None):
        return self._app.save_settings(data or {})

    def pick_folder(self, initial=""):
        return self._app.pick_folder(initial or "")

    def open_sites_dir(self):
        return self._app.open_sites_dir()

    # ---------- Cookie 抓取 ----------
    def cookie_launch(self, url=""):
        return self._app.cookie_launch(url or "")

    def cookie_fetch(self, url=""):
        return self._app.cookie_fetch(url or "")

    def cookie_close(self):
        return self._app.cookie_close()


class _UiBridge:
    """本地 HTTP 兜底通道（127.0.0.1 随机端口）。

    正常路径是 js_api 返回值；但 pywebview 5.1 的 js_api 返回值内部依赖
    window.evaluate_js，个别 WebView2 版本上会卡死。页面首次 poll 超时后
    会自动改用本通道（GET /poll?rev=…、POST /call/<method>，参数为 JSON 数组）。
    """

    def __init__(self, api):
        self.api = api
        self.port = 0
        self._srv = None

    def start(self) -> int:
        import http.server
        import socketserver
        import urllib.parse

        bridge = self.api

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _send(self, obj, code=200):
                body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Access-Control-Allow-Origin", "*")
                    self.send_header("Access-Control-Allow-Headers", "*")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    self.wfile.write(body)
                except Exception:
                    pass

            def do_OPTIONS(self):
                self._send({})

            def do_GET(self):
                try:
                    parsed = urllib.parse.urlparse(self.path)
                    q = urllib.parse.parse_qs(parsed.query)
                    if parsed.path == "/poll":
                        since = int(q.get("rev", ["0"])[0])
                        self._send({"ok": True, "state": bridge.poll(since)})
                    else:
                        self._send({"ok": False, "msg": "not found"}, 404)
                except Exception as e:
                    self._send({"ok": False, "msg": str(e)})

            def do_POST(self):
                try:
                    parsed = urllib.parse.urlparse(self.path)
                    name = parsed.path.rsplit("/", 1)[-1]
                    n = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(n) if n > 0 else b"[]"
                    args = json.loads(raw.decode("utf-8") or "[]")
                    if not isinstance(args, list):
                        args = [args]
                    fn = None
                    if name and not name.startswith("_") and name != "poll":
                        fn = getattr(bridge, name, None)
                    if not callable(fn):
                        self._send({"ok": False, "msg": "unknown method"}, 404)
                        return
                    self._send({"ok": True, "result": fn(*args)})
                except Exception as e:
                    self._send({"ok": False, "msg": str(e)})

        class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
            daemon_threads = True
            allow_reuse_address = True

        try:
            self._srv = Server(("127.0.0.1", 0), Handler)
            self.port = int(self._srv.server_address[1])
            threading.Thread(target=self._srv.serve_forever, daemon=True,
                             name="wid-http-bridge").start()
        except Exception:
            self._srv = None
            self.port = 0
        return self.port

    def stop(self):
        srv, self._srv = self._srv, None
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass


class App:
    """界面后端：状态同步、任务操作、配置与界面状态全部通过 poll() 推给页面。"""

    def __init__(self):
        self.cfg = load_config()
        cfg_theme = self.cfg.get("theme", "auto")
        self.theme_mode = cfg_theme if cfg_theme in ("auto", "light", "dark") else "auto"

        # ---- 状态同步（线程安全） ----
        self._state_lock = threading.RLock()
        self._rev = 0
        self._force_full = True
        self._dirty = set()
        self._pending_input = []
        self._vis_order = []
        self._category = "all"
        self._state_closing = threading.Event()
        self._status_msg = "就绪"

        # ---- 剪贴板监听 ----
        self._clip_cands = []
        self._clip_seq = self._get_clip_seq()
        self._clip_text = ""
        self._clip_thread = None

        # ---- .url 快捷方式扫描 ----
        self._done_scan_started = False

        # ---- Cookie 抓取 ----
        self._cookie_status = {"status": "", "kind": "muted", "header": ""}
        self._cookie_grabber = None
        self._cookie_lock = threading.Lock()
        self._last_cookie_save = 0.0
        self._cookie_dirty = False

        # ---- 系统主题缓存 ----
        self._sys_theme_ts = 0.0
        self._sys_dark = False

        # ---- 窗口 / 清理 ----
        self.window = None
        self._webview = None
        self._cleaned = False
        self._bridge = None

        # ---- 设置项 ----
        self.parse_workers = self._clamp_workers(self.cfg.get("parse_workers", 3))
        self.download_workers = self._clamp_workers(self.cfg.get("download_workers", 3))
        self.site_per_dir = bool(self.cfg.get("site_per_dir", False))
        self.clipboard_on = bool(self.cfg.get("clipboard", True))
        self.convert_webp = bool(self.cfg.get("convert_webp", True))
        self.page_size = self._norm_page_size(self.cfg.get("page_size", 50))
        self.site_dirs = self.cfg.get("site_dirs") or {}
        self.site_cookies = self.cfg.get("site_cookies") or {}
        if not isinstance(self.site_dirs, dict):
            self.site_dirs = {}
        if not isinstance(self.site_cookies, dict):
            self.site_cookies = {}

        # ---- 保存目录历史 ----
        default_dir = os.path.join(APP_DIR, "downloads")
        self.dir_history = []
        for p in (self.cfg.get("save_dirs") or []):
            p = str(p).strip()
            if p:
                p = os.path.normpath(p)
                if os.path.normcase(p) not in {os.path.normcase(x) for x in self.dir_history}:
                    self.dir_history.append(p)
        saved_dir = str(self.cfg.get("save_dir") or "").strip()
        self.default_dir = saved_dir or (self.dir_history[0] if self.dir_history else default_dir)
        self.current_save_dir = self.default_dir

        # ---- 列宽（None = 自适应容器宽度） ----
        raw_cols = self.cfg.get("col_widths") or []
        try:
            raw_list = list(raw_cols[:3])
        except Exception:
            raw_list = []
        if raw_list in LEGACY_COL_WIDTHS:
            raw_list = list(DEFAULT_COL_WIDTHS)  # 迁移旧默认列宽
        saved_cols = None
        try:
            if len(raw_list) == 3:
                saved_cols = [max(80, min(900, int(v))) for v in raw_list]
        except (TypeError, ValueError):
            saved_cols = None
        self.saved_col_widths = saved_cols
        self.col_widths = list(saved_cols or DEFAULT_COL_WIDTHS)

        # ---- 已下载记忆（用于去重与剪贴板识别） ----
        self.done_keys = set()
        for u in (self.cfg.get("done_urls") or []):
            if url_key(u):
                self.done_keys.add(url_key(u))

        # ---- 任务引擎 ----
        self.engine = TaskEngine(self)
        self.engine.load()

        if LOAD_ERRORS:
            self._status_msg = f"解析器加载失败 {len(LOAD_ERRORS)} 个: {LOAD_ERRORS[0][0]}"
        elif not list_sites():
            self._status_msg = "未加载解析器，请把 .py 放到 exe 同目录 sites/ 下"

    # ---------------- 线程 / 状态同步 ----------------
    def ui(self, fn, *args, **kwargs):
        """后台线程投递 UI 更新：直接执行（所有状态都经锁保护，页面靠轮询取走）。"""
        fn(*args, **kwargs)

    def set_status(self, msg: str):
        with self._state_lock:
            self._status_msg = msg
            self._rev += 1

    def refresh_tasks(self):
        with self._state_lock:
            self._force_full = True
            self._rev += 1

    def update_task_row(self, task: Task):
        with self._state_lock:
            self._dirty.add(task.id)
            self._rev += 1

    def _current_theme(self) -> str:
        if self.theme_mode == "light":
            return "light"
        if self.theme_mode == "dark":
            return "dark"
        now = time.time()
        if now - self._sys_theme_ts > 1.0:
            self._sys_dark = detect_system_dark()
            self._sys_theme_ts = now
        return "dark" if self._sys_dark else "light"

    def _clip_dict(self) -> dict:
        if not self.clipboard_on:
            return {"on": False, "title": "○ 剪贴板已关闭",
                    "detail": "开启后自动识别并填入地址栏"}
        n = len(self._clip_cands)
        if n:
            detail = f"已填入 {n} 条：{short_url(self._clip_cands[-1], 26)}"
        else:
            detail = "识别到链接将自动填入地址栏"
        return {"on": True, "title": "● 剪贴板监听中", "detail": detail}

    def _visible_tasks(self, category: str = None) -> list:
        with self.engine._lock:
            tasks = list(self.engine.tasks)
        cat = self._category if category is None else category
        if cat == "all":
            return tasks
        if cat == "active":
            return [t for t in tasks if t.phase == "downloading"]
        if cat == "done":
            return [t for t in tasks if t.phase == "done"]
        return [t for t in tasks if t.phase == cat]

    def _cat_counts(self) -> dict:
        counts = {k: 0 for k, _ in CATEGORIES}
        with self.engine._lock:
            for t in self.engine.tasks:
                counts["all"] += 1
                if t.phase == "downloading":
                    counts["active"] += 1
                if t.phase in counts:
                    counts[t.phase] += 1
        return counts

    def _row_state(self, t: Task):
        """返回 (百分比 0-100, 进度文案, kind: cyan/accent/ok/err/warn/muted)。"""
        if t.phase == "parsing":
            pct = (t.pages_done / t.pages_total * 100) if t.pages_total else 5
            txt = f"解析 {t.pages_done}/{t.pages_total} 页" if t.pages_total else "解析中…"
            kind = "cyan"
        elif t.phase == "downloading":
            pct = (t.images_done / t.images_total * 100) if t.images_total else 0
            txt = f"下载 {t.images_done}/{t.images_total} 张"
            kind = "ok"
        elif t.phase == "done":
            pct, txt, kind = 100, f"完成 {t.images_total} 张", "accent"
        elif t.phase == "error":
            # 失败无进度：进度条整条填红，区别于空的灰色轨道
            pct, txt, kind = 100, ("解析失败" if t.error else "失败"), "err"
        elif t.phase == "paused":
            pct = (t.images_done / t.images_total * 100) if t.images_total else 0
            if t.images_total:
                txt = f"暂停 {t.images_done}/{t.images_total} 张"
            elif t.pages_total:
                txt = f"暂停 解析 {t.pages_done}/{t.pages_total} 页"
            else:
                txt = "已暂停"
            kind = "warn"
        else:
            # 等待：排队等解析位，或解析完等并发下载位（颜色与解析一致）
            pct = (t.images_done / t.images_total * 100) if t.images_total else 0
            txt = f"等待下载 {t.images_done}/{t.images_total} 张" if t.images_total else "等待中"
            kind = "cyan"
        return max(0.0, min(100.0, pct)), txt, kind

    def _row_toggle(self, t: Task, category: str = None):
        """返回 (操作提示, 图标名: pause / restart / play)。"""
        if t.phase in ("queued", "parsing", "downloading"):
            return "暂停", "pause"
        if t.phase == "done":
            return "重新下载", "restart"
        return "启动", "play"

    def _row_dict(self, t: Task, category: str = None) -> dict:
        pct, txt, kind = self._row_state(t)
        tip, icon = self._row_toggle(t, category)
        title = t.title or "等待解析"
        return {
            "id": t.id,
            "url": t.url,
            "title": title,
            "full_title": title,
            "phase": t.phase,
            "pct": int(round(pct)),
            "prog": txt,
            "kind": kind,
            "prog_tip": (t.error or "解析失败") if t.phase == "error" else txt,
            "toggle_tip": tip,
            "icon": icon,
            "parser_id": t.parser_id,
        }

    def poll(self, since: int = 0):
        """增量状态接口：rev 未变化返回 None，否则返回本轮差异（页面每 ~90ms 轮询一次）。"""
        with self._state_lock:
            if since == self._rev:
                return None
            rev = self._rev
            full = self._force_full
            self._force_full = False
            dirty = self._dirty
            self._dirty = set()
            pending = self._pending_input
            self._pending_input = []
            cat = self._category
            out = {
                "rev": rev,
                "full": full,
                "cats": None,  # 占位，锁外计算
                "tasks": [],
                "status": self._status_msg,
                "clip": self._clip_dict(),
                "cookie": dict(self._cookie_status),
                "theme_mode": self.theme_mode,
                "theme": self._current_theme(),
                "category": cat,
                "save_dir": self.current_save_dir or self.default_dir,
                "dir_history": list(self.dir_history),
                "input_add": pending,
            }
        vis = self._visible_tasks(cat)
        vis_ids = [t.id for t in vis]
        if full or vis_ids != self._vis_order:
            full = True
            self._vis_order = vis_ids
            tasks = [self._row_dict(t, cat) for t in vis]
        else:
            tasks = [self._row_dict(t, cat) for t in vis if t.id in dirty]
        out["full"] = full
        out["tasks"] = tasks
        out["cats"] = self._cat_counts()
        return out

    def _init_state(self, http_port: int = 0) -> dict:
        st = self.poll(-1)
        if not st:
            st = {
                "rev": self._rev, "full": True, "tasks": [], "cats": self._cat_counts(),
                "status": self._status_msg, "clip": self._clip_dict(),
                "cookie": dict(self._cookie_status), "theme_mode": self.theme_mode,
                "theme": self._current_theme(), "category": self._category,
                "save_dir": self.current_save_dir or self.default_dir,
                "dir_history": list(self.dir_history), "input_add": [],
            }
        st["cols"] = list(self.saved_col_widths) if self.saved_col_widths else None
        st["http_port"] = int(http_port or 0)
        st["page_size"] = self.page_size
        return st

    @staticmethod
    def _norm_page_size(v) -> int:
        try:
            n = int(v)
        except Exception:
            return 50
        return n if n in (20, 50, 100, 200) else 50

    def set_page_size(self, n=50):
        """设置任务列表每页显示条数并写入 config.json。"""
        v = self._norm_page_size(n)
        self.page_size = v
        with self._state_lock:
            self.cfg["page_size"] = v
            save_config(dict(self.cfg))
        return {"ok": True, "page_size": v}

    # ---------------- 输入与任务添加 ----------------
    @staticmethod
    def _clamp_workers(v) -> int:
        try:
            return max(1, min(16, int(v)))
        except Exception:
            return 3

    def add_from_input(self, text: str):
        """添加并启动：输入框链接转入下载列表。返回 {ok}，ok 时页面清空输入框。"""
        urls = extract_link_lines(text or "")
        if not urls:
            self.set_status("✘ 请先粘贴至少一个图集链接")
            return {"ok": False}
        with self._state_lock:
            self._clip_cands = []
        added, skip = self._add_urls(urls)
        return {"ok": True, "added": added, "skipped": skip}

    def _add_urls(self, urls: list):
        with self.engine._lock:
            existing = {url_key(t.url) for t in self.engine.tasks}
        added = skip = 0
        for u in urls:
            k = url_key(u)
            if k in existing:
                skip += 1
                continue
            existing.add(k)
            self.engine.add(u, start=True)
            added += 1
        msg = f"已添加并启动 {added} 个任务"
        if skip:
            msg += f"（跳过已在列表的 {skip} 个）"
        self.set_status(msg)
        return added, skip

    # ---------------- 剪贴板监听（后台线程轮询，链接交给页面填入地址栏） ----------------
    @staticmethod
    def _get_clip_seq():
        try:
            return int(ctypes.windll.user32.GetClipboardSequenceNumber())
        except Exception:
            return None

    def _ensure_clip_thread(self):
        th = self._clip_thread
        if th is not None and th.is_alive():
            return
        th = threading.Thread(target=self._clipboard_loop, daemon=True,
                              name="wid-clipboard")
        self._clip_thread = th
        th.start()

    def _clipboard_loop(self):
        """每 0.6s 检查剪贴板序号；有变化则读取文本并识别图集链接。"""
        while not self._state_closing.wait(0.6):
            try:
                if not self.clipboard_on:
                    continue
                changed = False
                seq = self._get_clip_seq()
                if seq is not None:
                    if seq != self._clip_seq:
                        with self._state_lock:
                            self._clip_seq = seq
                        changed = True
                else:
                    text = read_clipboard_text()
                    if text != self._clip_text:
                        self._clip_text = text
                        changed = True
                if changed:
                    text = read_clipboard_text()
                    if text:
                        self._check_clipboard_links(text)
            except Exception:
                pass

    def _check_clipboard_links(self, text: str):
        cands = [u for u in extract_link_lines(text) if is_supported_album_url(u)]
        if not cands:
            return
        with self._state_lock:
            with self.engine._lock:
                tasks = list(self.engine.tasks)
            blocked = {url_key(t.url) for t in tasks} | self.done_keys
            new = [u for u in cands if url_key(u) not in blocked]
            if not new:
                return
            self._pending_input.extend(new)
            self._clip_cands = list(new)
            self._rev += 1

    def set_clipboard(self, on):
        on = bool(on)
        with self._state_lock:
            self.clipboard_on = on
            self.cfg["clipboard"] = on
            save_config(dict(self.cfg))
            if on:
                self._clip_seq = self._get_clip_seq()
            self._rev += 1
        if on:
            self._ensure_clip_thread()
        return {"ok": True}

    # ---------------- 任务列表与行操作 ----------------
    def set_category(self, key: str):
        if not any(k == key for k, _ in CATEGORIES):
            key = "all"
        with self._state_lock:
            self._category = key
            self._force_full = True
            self._rev += 1
        return {"ok": True}

    def task_action(self, task_id: str, action: str):
        with self.engine._lock:
            t = next((x for x in self.engine.tasks if x.id == task_id), None)
        if t is None:
            return {"ok": False}
        if action == "toggle":
            self.toggle_task(t)
        elif action == "delete":
            self.delete_task(t)
        elif action == "open":
            self.open_task_folder(t)
        else:
            return {"ok": False}
        with self._state_lock:
            self._rev += 1
        return {"ok": True}

    def pause_all(self):
        n = self.engine.pause_all()
        with self._state_lock:
            self._status_msg = f"已暂停 {n} 个任务" if n else "没有运行中的任务"
            self._rev += 1
        return {"ok": True, "count": n}

    def start_all(self):
        n = self.engine.start_all()
        with self._state_lock:
            self._status_msg = f"已启动 {n} 个未完成任务" if n else "没有未完成的任务"
            self._rev += 1
        return {"ok": True, "count": n}

    def toggle_task(self, t: Task):
        name = short_title(t.title or short_url(t.url))
        if t.phase in ("queued", "parsing", "downloading"):
            self.engine.pause_task(t)
            self.set_status(f"已暂停: {name}")
        elif t.phase == "done":
            self.engine.redownload_task(t)
            self.set_status(f"重新下载: {name}")
        else:
            self.engine.start_task(t)
            self.set_status(f"已启动: {name}")

    def delete_task(self, t: Task):
        """删除一条下载记录（不删除磁盘文件）。"""
        self.engine.remove(t.id)
        k = url_key(t.url)
        with self._state_lock:
            self.done_keys.discard(k)
            self.cfg["done_urls"] = [u for u in (self.cfg.get("done_urls") or [])
                                     if url_key(u) != k]
            save_config(dict(self.cfg))
        self.set_status(f"已删除记录: {short_title(t.title or short_url(t.url))}（保留本地文件）")

    def open_task_folder(self, t: Task):
        d = t.out_dir or self.task_out_dir(t.parser_id, t.title, t.images_total)
        self._open_folder(d)
        return d

    def open_folder(self, path: str = ""):
        d = (path or "").strip() or self.current_save_dir or self.default_dir
        self._open_folder(d)
        return {"ok": True}

    @staticmethod
    def _open_folder(d: str):
        try:
            os.makedirs(d, exist_ok=True)
            if sys.platform == "win32":
                os.startfile(d)
            elif sys.platform == "darwin":
                subprocess.Popen(["open", d])
            else:
                subprocess.Popen(["xdg-open", d])
        except Exception:
            pass

    def open_sites_dir(self):
        self._open_folder(os.path.join(APP_DIR, "sites"))
        return {"ok": True}

    # ---------------- 下载路径与会话 ----------------
    def task_out_dir(self, parser_id: str, title: str, image_count: int = 0) -> str:
        # 后台线程调用，只能读纯字符串缓存
        default = self.current_save_dir or self.default_dir
        if self.site_per_dir and parser_id:
            base = (self.site_dirs.get(parser_id) or "").strip()
            if not base:
                base = os.path.join(default, parser_id)
        else:
            base = default
        from sites.base import album_folder_title
        return os.path.join(base, album_folder_title(title or "album", image_count))

    def download_headers(self, url: str, parser_id: str) -> dict:
        h = dict(HEADERS)
        try:
            h.update(dict(detect_parser(url).headers or {}))
        except Exception:
            pass
        cookie = unseal_secret(self.site_cookies.get(parser_id, ""))
        if cookie:
            h["Cookie"] = clean_cookie_header(cookie)
        return h

    def make_session(self, parser_id: str) -> requests.Session:
        s = requests.Session()
        s.headers.update(dict(HEADERS))
        cookie = unseal_secret(self.site_cookies.get(parser_id, ""))
        if cookie:
            s.headers["Cookie"] = clean_cookie_header(cookie)
        if parser_id:
            s.hooks["response"].append(
                lambda resp, *a, **kw: self._sync_cookies(parser_id, resp))
        return s

    def _sync_cookies(self, parser_id: str, resp):
        """把站点响应中的 Set-Cookie 合并回加密 Cookie，实现自动续期。"""
        try:
            jar = resp.cookies
            if not jar or not parser_id:
                return
            cur = clean_cookie_header(unseal_secret(self.site_cookies.get(parser_id, "")))
            d = {}
            for part in cur.split(";"):
                if "=" in part:
                    k, v = part.strip().split("=", 1)
                    d[k.strip()] = v.strip()
            for c in jar:
                if c.name and c.value is not None:
                    d[c.name] = c.value
            new = "; ".join(f"{k}={v}" for k, v in d.items() if k)
            if not new or new == cur:
                return
            self.site_cookies[parser_id] = seal_secret(new)
            with self._cookie_lock:
                self._cookie_dirty = True
                now = time.time()
                if now - self._last_cookie_save >= 3.0:
                    self._last_cookie_save = now
                    self._cookie_dirty = False
                    cfg = dict(self.cfg)
                    cfg["site_cookies"] = dict(self.site_cookies)
                    save_config(cfg)
        except Exception:
            pass

    def mark_done(self, url: str):
        k = url_key(url)
        with self._state_lock:
            if k in self.done_keys:
                return
            self.done_keys.add(k)
            lst = list(self.cfg.get("done_urls") or [])
            lst.append(url.strip().rstrip("/") + "/")
            self.cfg["done_urls"] = lst[-1000:]
            save_config(dict(self.cfg))

    # ---------------- .url 快捷方式扫描 ----------------
    def _shortcut_roots(self) -> list:
        roots, seen_dirs = [], set()
        candidates = ([self.default_dir] + list(self.dir_history)
                      + list((self.site_dirs or {}).values()))
        for d in candidates:
            if not d or not os.path.isdir(d):
                continue
            key = os.path.normcase(os.path.abspath(d))
            if key not in seen_dirs:
                seen_dirs.add(key)
                roots.append(d)
        return roots

    def _apply_done_shortcuts(self, urls) -> int:
        added = []
        with self._state_lock:
            for u in urls:
                k = url_key(u)
                if k and k not in self.done_keys:
                    self.done_keys.add(k)
                    added.append(u.strip().rstrip("/") + "/")
            if added:
                lst = list(self.cfg.get("done_urls") or [])
                have = {url_key(x) for x in lst}
                lst.extend(x for x in added if url_key(x) not in have)
                self.cfg["done_urls"] = lst[-1000:]
                save_config(dict(self.cfg))
        return len(added)

    def _start_done_shortcut_scan(self):
        """启动时把目录扫描放到后台线程，避免大目录拖慢首屏显示。"""
        if self._done_scan_started:
            return
        roots = self._shortcut_roots()
        if not roots:
            return
        self._done_scan_started = True

        def work():
            try:
                urls = scan_url_shortcuts(roots)
            except Exception:
                return
            if urls:
                self.ui(self._on_shortcuts_scanned, urls)

        threading.Thread(target=work, daemon=True, name="wid-shortcut-scan").start()

    def _rescan_shortcuts_async(self):
        """设置保存后（下载路径可能变化）后台重扫 .url 快捷方式。"""
        roots = self._shortcut_roots()
        if not roots:
            return

        def work():
            try:
                urls = scan_url_shortcuts(roots)
            except Exception:
                return
            if urls:
                self._on_shortcuts_scanned(urls)

        threading.Thread(target=work, daemon=True, name="wid-shortcut-scan").start()

    def _on_shortcuts_scanned(self, urls):
        n = self._apply_done_shortcuts(urls)
        if n:
            self.set_status(f"已从下载目录的 .url 快捷方式识别 {n} 条已下载记录")

    # ---------------- 保存目录 ----------------
    def set_save_dir(self, path: str):
        p = (path or "").strip()
        if not p:
            return {"ok": False, "save_dir": self.current_save_dir or self.default_dir}
        p = os.path.normpath(p)
        with self._state_lock:
            self.default_dir = p
            self.current_save_dir = p
            self.cfg["save_dir"] = p
            save_config(dict(self.cfg))
            self._rev += 1
        return {"ok": True, "save_dir": p}

    def _add_dir_history(self, d: str) -> str:
        d = os.path.normpath(d)
        key = os.path.normcase(d)
        with self._state_lock:
            self.dir_history = [p for p in self.dir_history if os.path.normcase(p) != key]
            self.dir_history.insert(0, d)
            self.cfg["save_dirs"] = self.dir_history[:30]
            self.cfg["save_dir"] = d
            save_config(dict(self.cfg))
            self._rev += 1
        return d

    def _pick_folder_dialog(self, initial: str = "") -> str:
        """弹出系统文件夹选择框（pywebview FOLDER_DIALOG），返回目录或空串。"""
        wv = self._webview
        if wv is None or self.window is None:
            return ""
        cur = (initial or "").strip()
        if not os.path.isdir(cur):
            cur = self.default_dir if os.path.isdir(self.default_dir) else APP_DIR
        try:
            res = self.window.create_file_dialog(wv.FOLDER_DIALOG, directory=cur)
        except Exception:
            return ""
        if not res:
            return ""
        if isinstance(res, (list, tuple)):
            res = res[0] if res else ""
        res = str(res or "").strip()
        return os.path.normpath(res) if res else ""

    def pick_folder(self, initial: str = ""):
        d = self._pick_folder_dialog(initial)
        return {"ok": bool(d), "dir": d}

    def pick_save_dir(self, initial: str = ""):
        d = self._pick_folder_dialog(initial or self.current_save_dir)
        if not d:
            return {"ok": False}
        with self._state_lock:
            self.current_save_dir = d
            self.default_dir = d
            self._add_dir_history(d)
        return {"ok": True, "save_dir": d}

    def delete_dir_history(self, path: str):
        d = (path or "").strip()
        if not d:
            return {"ok": False}
        key = os.path.normcase(os.path.normpath(d))
        with self._state_lock:
            self.dir_history = [p for p in self.dir_history if os.path.normcase(p) != key]
            self.cfg["save_dirs"] = self.dir_history[:30]
            cur = (self.current_save_dir or self.default_dir or "").strip()
            if cur and os.path.normcase(os.path.normpath(cur)) == key:
                new = self.dir_history[0] if self.dir_history else os.path.join(APP_DIR, "downloads")
                self.current_save_dir = new
                self.default_dir = new
                self.cfg["save_dir"] = new
            save_config(dict(self.cfg))
        self.set_status(f"已删除记忆路径: {short_dir(d)}")
        return {"ok": True}

    def set_col_widths(self, widths):
        """保存列宽（拖拽表头分隔条后由页面调用）。"""
        try:
            vals = [max(80, min(900, int(v))) for v in list(widths)[:3]]
        except (TypeError, ValueError):
            return {"ok": False}
        if len(vals) != 3:
            return {"ok": False}
        with self._state_lock:
            self.col_widths = vals
            self.saved_col_widths = vals
            self.cfg["col_widths"] = vals
            save_config(dict(self.cfg))
        return {"ok": True, "col_widths": vals}

    # ---------------- 设置 ----------------
    def get_settings(self) -> dict:
        return {
            "sites": [{"id": sid, "name": name} for sid, name in list_sites()],
            "site_dirs": dict(self.site_dirs),
            "site_cookies": {k: unseal_secret(v) for k, v in self.site_cookies.items()},
            "per_dir": bool(self.site_per_dir),
            "clipboard": bool(self.clipboard_on),
            "convert_webp": bool(self.convert_webp),
            "theme": self.theme_mode,
            "parse_workers": self.parse_workers,
            "download_workers": self.download_workers,
            "default_dir": self.current_save_dir or self.default_dir,
        }

    def save_settings(self, data):
        try:
            data = data or {}
            dirs_in = data.get("site_dirs") if isinstance(data.get("site_dirs"), dict) else {}
            cookies_in = data.get("site_cookies") if isinstance(data.get("site_cookies"), dict) else {}
            with self._state_lock:
                self.site_dirs = {str(k).strip(): str(v).strip() for k, v in dirs_in.items()
                                  if str(k).strip() and str(v).strip()}
                self.site_cookies = {str(k).strip(): seal_secret(str(v).strip())
                                     for k, v in cookies_in.items()
                                     if str(k).strip() and str(v).strip()}
                self.site_per_dir = bool(data.get("per_dir"))
                self.convert_webp = bool(data.get("convert_webp", self.convert_webp))
                new_clip = bool(data.get("clipboard"))
                if new_clip != self.clipboard_on:
                    self.clipboard_on = new_clip
                    if new_clip:
                        self._clip_seq = self._get_clip_seq()
                theme = data.get("theme")
                self.theme_mode = theme if theme in ("auto", "light", "dark") else "auto"
                self.parse_workers = self._clamp_workers(data.get("parse_workers", self.parse_workers))
                self.download_workers = self._clamp_workers(data.get("download_workers", self.download_workers))
                d = str(data.get("default_dir") or "").strip()
                if d:
                    d = os.path.normpath(d)
                    self.default_dir = d
                    self.current_save_dir = d
                    self._add_dir_history(d)
            self.persist_settings()
            self._rescan_shortcuts_async()
            return {"ok": True}
        except Exception as e:
            return {"ok": False, "msg": short_err(e)}

    def persist_settings(self):
        with self._state_lock:
            self.cfg["parse_workers"] = self.parse_workers
            self.cfg["download_workers"] = self.download_workers
            self.cfg["site_per_dir"] = self.site_per_dir
            self.cfg["clipboard"] = self.clipboard_on
            self.cfg["convert_webp"] = self.convert_webp
            self.cfg["theme"] = self.theme_mode
            self.cfg["site_dirs"] = self.site_dirs
            self.cfg["site_cookies"] = self.site_cookies
            save_config(dict(self.cfg))
            self.engine.set_download_workers(self.download_workers)
        self.set_status("设置已保存")

    # ---------------- Cookie 抓取（独立 Edge 窗口 + CDP） ----------------
    def _set_cookie_status(self, status=None, kind=None, header=None):
        with self._state_lock:
            if status is not None:
                self._cookie_status["status"] = status
            if kind is not None:
                self._cookie_status["kind"] = kind
            if header is not None:
                self._cookie_status["header"] = header
            self._rev += 1

    def cookie_launch(self, url: str = ""):
        url = (url or "").strip() or "about:blank"
        self._set_cookie_status(status="正在打开 Edge 窗口…", kind="muted", header="")

        def work():
            g = CookieGrabber(BROWSER_PROFILE, url)
            try:
                err = g.start()
            except Exception as e:
                err = short_err(e)
            self.ui(self._on_cookie_launched, g, err)

        threading.Thread(target=work, daemon=True, name="wid-cookie-launch").start()
        return {"ok": True}

    def _on_cookie_launched(self, g: CookieGrabber, err: str):
        if err:
            try:
                g.close()
            except Exception:
                pass
            self._set_cookie_status(status=err, kind="err", header="")
            return
        old, self._cookie_grabber = self._cookie_grabber, g
        if old is not None:
            threading.Thread(target=old.close, daemon=True).start()
        self._set_cookie_status(status="Edge 已打开，登录/刷新后点「刷新并抓取」", kind="ok")

    def cookie_fetch(self, url: str = ""):
        g = self._cookie_grabber
        if g is None:
            self._set_cookie_status(status="Edge 尚未就绪", kind="err")
            return {"ok": False}
        self._set_cookie_status(status="正在读取 Cookie…", kind="muted")
        domain = base_domain((url or "").strip() or g.start_url)

        def work():
            try:
                cookies = g.fetch(domain)
                self.ui(self._on_cookie_fetched, cookies, "")
            except Exception as e:
                self.ui(self._on_cookie_fetched, [], short_err(e))

        threading.Thread(target=work, daemon=True, name="wid-cookie-fetch").start()
        return {"ok": True}

    def _on_cookie_fetched(self, cookies: list, err: str):
        if err:
            self._set_cookie_status(status=f"抓取失败: {err}", kind="err")
            return
        header = cookies_to_header(cookies)
        n_http = sum(1 for c in cookies if c.get("httpOnly"))
        self._set_cookie_status(
            status=f"已抓取 {len(cookies)} 个 Cookie（含 {n_http} 个 HttpOnly）",
            kind="ok" if cookies else "muted", header=header)

    def cookie_close(self):
        g, self._cookie_grabber = self._cookie_grabber, None
        if g is not None:
            threading.Thread(target=g.close, daemon=True).start()
        return {"ok": True}

    # ---------------- 关闭清理 ----------------
    def _cleanup(self):
        if self._cleaned:
            return
        self._cleaned = True
        self._state_closing.set()
        try:
            for t in self.engine.tasks:
                t.stop_evt.set()
            self.engine.save()
            if self._cookie_dirty:
                with self._cookie_lock:
                    cfg = dict(self.cfg)
                    cfg["site_cookies"] = dict(self.site_cookies)
                    save_config(cfg)
                    self._cookie_dirty = False
            g, self._cookie_grabber = self._cookie_grabber, None
            if g is not None:
                threading.Thread(target=g.close, daemon=True).start()
            bridge, self._bridge = self._bridge, None
            if bridge is not None:
                bridge.stop()
        except Exception:
            pass

    def _on_closing(self, *a):
        try:
            self._cleanup()
        except Exception:
            pass
        return True

    # ---------------- 窗口与启动 ----------------
    def _load_ui_template(self) -> str:
        for p in (os.path.join(RESOURCE_DIR, "web_ui", "index.html"),
                  os.path.join(APP_DIR, "web_ui", "index.html")):
            try:
                with open(p, "r", encoding="utf-8") as f:
                    return f.read()
            except OSError:
                continue
        return ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>WID</title></head>"
                "<body style='font-family:sans-serif;padding:24px;color:#1f2937'>"
                "<h3>界面资源缺失</h3><p>未找到 web_ui/index.html，请重新解压/打包程序。</p>"
                "</body></html>")

    def _make_html(self, init_state: dict) -> str:
        tpl = self._load_ui_template()
        theme = init_state.get("theme") or "light"
        payload = json.dumps(init_state, ensure_ascii=False).replace("</", "<\\/")
        html = tpl.replace("__THEME__", "dark" if theme == "dark" else "light")
        html = html.replace("__TITLE__", APP_TITLE)
        html = html.replace("__INIT__", payload)
        return html

    def _on_shown(self, *a):
        """窗口显示后给 WinForms 窗口换上程序图标（默认是 exe 图标，这里用 ico 更清晰）。"""
        ico = os.path.join(APP_DIR, "WebImageDownloader.ico")
        if not os.path.exists(ico):
            ico = os.path.join(RESOURCE_DIR, "WebImageDownloader.ico")
        if not os.path.exists(ico):
            return
        name = APP_TITLE

        def work():
            try:
                user32 = ctypes.windll.user32
                user32.FindWindowW.restype = ctypes.c_void_p
                user32.FindWindowW.argtypes = [ctypes.c_wchar_p, ctypes.c_wchar_p]
                user32.LoadImageW.restype = ctypes.c_void_p
                user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p,
                                              ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                              ctypes.c_uint]
                user32.SendMessageW.restype = ctypes.c_void_p
                user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                ctypes.c_void_p, ctypes.c_void_p]
                hwnd = None
                deadline = time.time() + 4.0
                while time.time() < deadline:
                    hwnd = user32.FindWindowW(None, name)
                    if hwnd:
                        break
                    time.sleep(0.1)
                if not hwnd:
                    return
                IMAGE_ICON, LR_LOADFROMFILE = 1, 0x0010
                WM_SETICON = 0x0080
                for size, which in ((16, 0), (32, 1), (48, 1)):
                    h = user32.LoadImageW(None, ico, IMAGE_ICON, size, size, LR_LOADFROMFILE)
                    if h:
                        user32.SendMessageW(hwnd, WM_SETICON, which, h)
            except Exception:
                pass

        threading.Thread(target=work, daemon=True, name="wid-icon").start()

    def run(self):
        # 惰性导入：--list / --sites 不需要加载 webview
        try:
            import webview
        except Exception as e:
            ctypes.windll.user32.MessageBoxW(
                None, f"缺少 pywebview：{e}\n\n请先执行 pip install pywebview。",
                APP_TITLE, 0x10)
            return
        self._webview = webview

        api = Api(self)
        self._bridge = _UiBridge(api)
        http_port = self._bridge.start()
        init_state = self._init_state(http_port)
        html = self._make_html(init_state)
        theme = init_state.get("theme") or "light"
        w, h = 960, 560
        try:
            sw = int(ctypes.windll.user32.GetSystemMetrics(0))
            sh = int(ctypes.windll.user32.GetSystemMetrics(1))
        except Exception:
            sw, sh = 1920, 1080
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 20)

        self.window = webview.create_window(
            APP_TITLE, html=html, js_api=api,
            width=w, height=h, x=x, y=y, min_size=(880, 500),
            background_color=THEME_BG.get(theme, THEME_BG["light"]),
        )
        self.window.events.shown += self._on_shown
        self.window.events.closing += self._on_closing

        self._ensure_clip_thread()
        self._start_done_shortcut_scan()

        err = None
        try:
            webview.start(gui="edgechromium", private_mode=True)
        except Exception as e:
            err = e
        finally:
            self._state_closing.set()
            self._cleanup()
        if err is not None:
            try:
                ctypes.windll.user32.MessageBoxW(
                    None,
                    f"界面启动失败：{err}\n\n请确认已安装 Microsoft Edge WebView2 Runtime。",
                    APP_TITLE, 0x10)
            except Exception:
                pass


# ---------------- 命令行测试模式 ----------------

def cli_list(url: str):
    parser = detect_parser(url)
    title, urls = parser.fetch_album(url)
    print(f"[{parser.name}] 《{title}》 共 {len(urls)} 张:")
    for u in urls:
        print(" ", u)


def main():
    if len(sys.argv) >= 3 and sys.argv[1] == "--list":
        cli_list(sys.argv[2])
        return
    if len(sys.argv) >= 2 and sys.argv[1] == "--sites":
        sites = list_sites()
        if not sites:
            print("(未加载任何站点解析器，请把解析器 .py 放到 exe 同目录 sites/ 下)")
        for sid, name in sites:
            print(f"{sid:<12} {name}")
        for fn, err in LOAD_ERRORS:
            print(f"[加载失败] {fn}: {err}")
        return
    App().run()


if __name__ == "__main__":
    main()
