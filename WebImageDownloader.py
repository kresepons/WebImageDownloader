# -*- coding: utf-8 -*-
r"""
WebImageDownloader（WID）
========================
在图集地址框粘贴一个或多个图集链接（每行一个），点击「添加任务」即添加并启动。

程序按链接自动识别站点解析器（exe 同目录 sites/*.py，需自行放置），采用
「解析线程 → 下载线程池」流水线：某个图集解析完立即开始下载，同时继续解析
下一个；图片级断点续传，任务状态写入 tasks.json，重启后一律为暂停，
需手动点「启动」。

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
import queue
import re
import subprocess
import sys
import threading
import time
import tkinter as tk
from concurrent.futures import ThreadPoolExecutor
from tkinter import ttk, filedialog

import requests

from sites import LOAD_ERRORS, detect_parser, is_supported_album_url, list_sites
from sites.base import DEFAULT_HEADERS as HEADERS
from cookie_grabber import CookieGrabber, base_domain, cookies_to_header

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
        if re.match(r'^\d{3,5}\.(?:jpg|jpeg|webp|png)$', fn, re.I) \
                and os.path.getsize(os.path.join(out_dir, fn)) > 0:
            n += 1
    return n


def has_image(out_dir: str, idx: int) -> str:
    for ext in (".jpg", ".jpeg", ".webp", ".png"):
        p = os.path.join(out_dir, f"{idx:03d}{ext}")
        if os.path.exists(p) and os.path.getsize(p) > 0:
            return p
    return ""


def download_one(url: str, out_dir: str, idx: int, session: requests.Session,
                 headers: dict, stop_evt: threading.Event) -> str:
    """下载单张图片，已存在则跳过；返回 "ok" / "skip" / "fail" / "stop"。"""
    if stop_evt.is_set():
        return "stop"
    if has_image(out_dir, idx):
        return "skip"
    url_ext = os.path.splitext(url.split("?")[0])[1].lower() or ".jpg"
    for attempt in range(3):
        if stop_evt.is_set():
            return "stop"
        try:
            with session.get(url, headers=headers, timeout=30, stream=True) as r:
                r.raise_for_status()
                head, chunks = b"", []
                for chunk in r.iter_content(1024 * 256):
                    if not chunk:
                        continue
                    if not head:
                        head = chunk[:16]
                    chunks.append(chunk)
                if not head:
                    raise ValueError("空响应")
                path = os.path.join(out_dir, f"{idx:03d}{sniff_ext(head, url_ext)}")
                tmp = path + ".part"
                with open(tmp, "wb") as f:
                    for c in chunks:
                        f.write(c)
                os.replace(tmp, path)
                return "ok"
        except Exception:
            if attempt == 2:
                return "fail"
            time.sleep(0.6 + attempt * 0.6)
    return "fail"


# ---------------- 任务对象 ----------------

PHASES = {
    "queued": "排队中",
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
        self.images = []          # 运行时内存，不持久化（签名链接会过期）
        self.out_dir = ""
        self.error = ""
        self.stop_evt = threading.Event()
        self.lock = threading.Lock()

    def to_dict(self) -> dict:
        return {
            "id": self.id, "url": self.url, "parser_id": self.parser_id,
            "parser_name": self.parser_name, "title": self.title,
            "phase": "paused" if self.phase in ("queued", "parsing", "downloading") else self.phase,
            "pages_done": self.pages_done, "pages_total": self.pages_total,
            "images_total": self.images_total, "images_done": self.images_done,
            "out_dir": self.out_dir, "error": self.error,
        }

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
        self.download_pool = ThreadPoolExecutor(max_workers=32, thread_name_prefix="wid-dl")
        self._dl_sem = threading.BoundedSemaphore(max(1, app.download_workers))
        self._dl_sem_active = app.download_workers
        self._lock = threading.Lock()
        self._parsing = 0
        self._sched_lock = threading.Lock()

    def set_download_workers(self, n: int):
        with self._lock:
            # 用一个新信号量替换旧信号量；已在途作业仍持有旧信号量直到结束
            self._dl_sem = threading.BoundedSemaphore(max(1, n))
            self._dl_sem_active = n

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
            self.tasks = [t for t in self.tasks if t.id != task_id]
        self.save()
        self.app.ui(self.app.refresh_tasks)

    def start_task(self, t: Task):
        with t.lock:
            t.stop_evt.clear()
            t.error = ""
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

    def schedule(self):
        """按 parse_workers 限制同时解析的任务数。"""
        with self._sched_lock:
            limit = max(1, self.app.parse_workers)
            while self._parsing < limit:
                with self._lock:
                    cand = next((t for t in reversed(self.tasks)
                                 if t.phase == "queued"), None)
                if not cand:
                    break
                with cand.lock:
                    if cand.phase != "queued":
                        continue
                    if cand.images and cand.out_dir:
                        # 本次运行内暂停后恢复：无需重新解析，直接续下载
                        cand.phase = "downloading"
                        self._submit_downloads(cand)
                        continue
                    cand.phase = "parsing"
                self._parsing += 1
                self.parse_pool.submit(self._run_parse, cand)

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
            out_dir = self.app.task_out_dir(parser.id, title)
            os.makedirs(out_dir, exist_ok=True)
            with t.lock:
                t.title = title
                t.images = images
                t.out_dir = out_dir
                t.images_total = len(images)
                t.images_done = existing_image_count(out_dir)
                t.pages_done = t.pages_total or t.pages_done
                t.phase = "downloading" if t.images_done < t.images_total else "done"
            if t.phase == "done":
                self.app.mark_done(t.url)
            else:
                self._submit_downloads(t)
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

    def _submit_downloads(self, t: Task):
        with t.lock:
            if t.phase != "downloading" or not t.images:
                return
            images = list(t.images)
            out_dir = t.out_dir
        for idx, u in enumerate(images, 1):
            if has_image(out_dir, idx):
                with t.lock:
                    t.images_done += 1
                continue
            self.download_pool.submit(self._run_download, t, idx, u, out_dir)

    def _run_download(self, t: Task, idx: int, url: str, out_dir: str):
        sem = self._dl_sem
        sem.acquire()
        try:
            if t.stop_evt.is_set() or t.phase in ("paused", "done", "error"):
                return
            session = self.app.make_session(t.parser_id)
            try:
                res = download_one(url, out_dir, idx, session,
                                   self.app.download_headers(t.url, t.parser_id), t.stop_evt)
            finally:
                session.close()
            if res == "stop":
                return
            with t.lock:
                if res in ("ok", "skip"):
                    t.images_done = min(t.images_total, t.images_done + 1)
                if t.images_total and t.images_done >= t.images_total and not t.stop_evt.is_set():
                    t.phase = "done"
                    finished = True
                else:
                    finished = False
            self.app.ui(self.app.update_task_row, t)
            if finished:
                self.app.mark_done(t.url)
                self.save()
                self.app.ui(self.app.refresh_tasks)
        finally:
            sem.release()

    def save(self):
        with self._lock:
            data = [t.to_dict() for t in self.tasks]
        save_json(TASKS_PATH, data)

    def load(self):
        raw = load_json(TASKS_PATH, [])
        if not isinstance(raw, list):
            return
        with self._lock:
            # 重启后一律暂停，不自动续跑
            self.tasks = [Task.from_dict(d) for d in raw if isinstance(d, dict) and d.get("url")]
        self.save()


# ---------------- 界面配色 ----------------

BG = "#f3f5fa"
CARD = "#ffffff"
TEXT = "#1f2937"
MUTED = "#6b7280"
ACCENT = "#3d6ff2"
ACCENT_HOVER = "#2f5bdb"
ACCENT_DISABLED = "#b9c8f7"
BORDER = "#dfe4ee"
DANGER_BG = "#fdeceb"
DANGER_FG = "#c0392b"
DANGER_HOVER = "#fadad7"
OK_FG = "#15803d"
WARN_FG = "#b45309"
FAMILY = "Microsoft YaHei UI"

PLACEHOLDER = ("每行粘贴一个图集链接\n"
               "需先在 exe 同目录 sites\\ 放入对应站点的解析器")


def make_minus_icon() -> tk.PhotoImage:
    """12x12 红色减号图标（用于历史路径下拉删除）。"""
    img = tk.PhotoImage(width=12, height=12)
    img.put("#c0392b", to=(2, 5, 10, 7))
    return img


def make_folder_icon() -> tk.PhotoImage:
    """14x12 文件夹图标（用于打开文件夹按钮）。"""
    img = tk.PhotoImage(width=14, height=12)
    img.put("#eab308", to=(0, 3, 13, 11))
    img.put("#ca8a04", to=(0, 1, 6, 3))
    img.put("#facc15", to=(1, 4, 12, 5))
    return img


class TaskRow:
    """一行自绘任务记录：地址 / 名称 / 进度 / 暂停启动 / 打开文件夹 /（已完成）删除。"""

    COLS = (240, 150, 160, 56, 46, 46)

    def __init__(self, parent, task: Task, app, show_delete: bool):
        self.task, self.app = task, app
        self.frame = tk.Frame(parent, bg=CARD, highlightthickness=1,
                              highlightbackground=BORDER)
        self.frame.pack(fill="x", padx=8, pady=3)
        grid = tk.Frame(self.frame, bg=CARD)
        grid.pack(fill="x", padx=8, pady=6)
        self.grid = grid
        cols = list(self.COLS)
        if not show_delete:
            cols[-1] = 0
        for i, w in enumerate(cols):
            grid.columnconfigure(i, weight=0, minsize=w)
        grid.columnconfigure(0, weight=1)

        self.url_lbl = tk.Label(grid, text="", bg=CARD, fg=TEXT, anchor="w",
                                font=(FAMILY, 9))
        self.url_lbl.grid(row=0, column=0, sticky="ew", padx=(0, 8))
        self.title_lbl = tk.Label(grid, text="", bg=CARD, fg=TEXT, anchor="w",
                                  font=(FAMILY, 9))
        self.title_lbl.grid(row=0, column=1, sticky="ew", padx=(0, 8))

        pcol = tk.Frame(grid, bg=CARD)
        pcol.grid(row=0, column=2, sticky="ew", padx=(0, 8))
        self.pb = ttk.Progressbar(pcol, style="Row.Horizontal.TProgressbar", maximum=100)
        self.pb.pack(fill="x")
        self.prog_lbl = tk.Label(pcol, text="", bg=CARD, fg=MUTED, anchor="w",
                                 font=(FAMILY, 8))
        self.prog_lbl.pack(fill="x")

        self.toggle_btn = ttk.Button(grid, text="启动", style="Mini.TButton", width=6,
                                     command=lambda: self.app.toggle_task(task))
        self.toggle_btn.grid(row=0, column=3, padx=(0, 4))
        self.open_btn = ttk.Button(grid, image=self.app.folder_icon, style="Mini.TButton",
                                   width=3, command=lambda: self.app.open_task_folder(task))
        self.open_btn.grid(row=0, column=4, padx=(0, 4))
        if show_delete:
            self.del_btn = ttk.Button(grid, text="删除", style="Mini.TButton", width=5,
                                      command=lambda: self.app.delete_task(task))
            self.del_btn.grid(row=0, column=5)
        task._row = self
        self.update()

    def update(self):
        t = self.task
        if not self.frame.winfo_exists():
            return
        self.url_lbl.configure(text=short_url(t.url, 40))
        self.title_lbl.configure(text=short_title(t.title or "等待解析", 18))
        if t.phase == "parsing":
            pct = (t.pages_done / t.pages_total * 100) if t.pages_total else 5
            txt = f"解析 {t.pages_done}/{t.pages_total} 页" if t.pages_total else "解析中…"
            col = ACCENT
        elif t.phase == "downloading":
            pct = (t.images_done / t.images_total * 100) if t.images_total else 0
            txt = f"下载 {t.images_done}/{t.images_total} 张"
            col = OK_FG
        elif t.phase == "done":
            pct = 100
            txt = f"完成 {t.images_total} 张"
            col = OK_FG
        elif t.phase == "error":
            pct = 0
            txt = t.error or "失败"
            col = DANGER_FG
        elif t.phase == "paused":
            pct = (t.images_done / t.images_total * 100) if t.images_total else 0
            if t.images_total:
                txt = f"暂停 {t.images_done}/{t.images_total} 张"
            elif t.pages_total:
                txt = f"暂停 解析 {t.pages_done}/{t.pages_total} 页"
            else:
                txt = "已暂停"
            col = WARN_FG
        else:
            pct, txt, col = 0, "排队中", MUTED
        self.pb["value"] = pct
        self.pb.configure(style="Row.Horizontal.TProgressbar")
        self.prog_lbl.configure(text=txt, fg=col)
        self.toggle_btn.configure(text="暂停" if t.phase in ("queued", "parsing", "downloading")
                                  else "启动")


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_config()
        self._q = queue.Queue()
        self._ph = False
        self._category = "all"
        self._clip_cands = []
        self._clip_seq = self._get_clip_seq()
        self._clip_text = ""
        self._popup = None

        # 设置项
        self.parse_workers = self._clamp_workers(self.cfg.get("parse_workers", 3))
        self.download_workers = self._clamp_workers(self.cfg.get("download_workers", 3))
        self.site_per_dir = bool(self.cfg.get("site_per_dir", False))
        self.clipboard_on = bool(self.cfg.get("clipboard", True))
        self.site_dirs = self.cfg.get("site_dirs") or {}
        self.site_cookies = self.cfg.get("site_cookies") or {}
        if not isinstance(self.site_dirs, dict):
            self.site_dirs = {}
        if not isinstance(self.site_cookies, dict):
            self.site_cookies = {}
        self._cookie_lock = threading.Lock()
        self._last_cookie_save = 0.0
        self._cookie_dirty = False

        # 保存目录历史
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
        self._minus_icon = make_minus_icon()
        self.folder_icon = make_folder_icon()

        # 已下载记忆（用于去重与剪贴板识别）
        self.done_keys = set()
        for u in (self.cfg.get("done_urls") or []):
            if url_key(u):
                self.done_keys.add(url_key(u))

        root.title("WebImageDownloader (WID)")
        try:
            icon_path = os.path.join(RESOURCE_DIR, "WebImageDownloader_256.png")
            if not os.path.exists(icon_path):
                icon_path = os.path.join(APP_DIR, "WebImageDownloader_256.png")
            if os.path.exists(icon_path):
                self._icon = tk.PhotoImage(file=icon_path)
                root.iconphoto(True, self._icon)
            else:
                ico_path = os.path.join(APP_DIR, "WebImageDownloader.ico")
                if os.path.exists(ico_path):
                    root.iconbitmap(ico_path)
        except Exception:
            pass
        root.configure(bg=BG)
        root.geometry("960x560")
        root.minsize(860, 500)
        self._center(960, 560)
        self._setup_style()
        self._build_ui()

        self.engine = TaskEngine(self)
        self.engine.load()

        root.protocol("WM_DELETE_WINDOW", self._on_close)
        root.after(40, self._pump)
        root.after(80, self.url_text.focus_set)
        root.after(600, self._clip_tick)
        self.refresh_tasks()
        if LOAD_ERRORS:
            self.set_status(f"解析器加载失败 {len(LOAD_ERRORS)} 个: {LOAD_ERRORS[0][0]}")
        elif not list_sites():
            self.set_status("未加载解析器，请把 .py 放到 exe 同目录 sites/ 下")

    @staticmethod
    def _clamp_workers(v) -> int:
        try:
            return max(1, min(16, int(v)))
        except Exception:
            return 3

    def _center(self, w, h):
        self.root.update_idletasks()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - 20)
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    # ---------------- 样式 ----------------
    def _setup_style(self):
        s = ttk.Style(self.root)
        try:
            s.theme_use("clam")
        except Exception:
            pass
        s.configure("TFrame", background=BG)
        s.configure("TButton", background="#e9edf5", foreground=TEXT,
                    bordercolor="#e9edf5", lightcolor="#e9edf5", darkcolor="#e9edf5",
                    focuscolor="#e9edf5", borderwidth=0, relief="flat",
                    padding=(10, 5), font=(FAMILY, 9))
        s.map("TButton",
              background=[("disabled", "#eef1f6"), ("pressed", "#d7deea"), ("active", "#dde3ee")],
              foreground=[("disabled", "#a3aab8")])
        s.configure("Accent.TButton", background=ACCENT, foreground="#ffffff",
                    bordercolor=ACCENT, lightcolor=ACCENT, darkcolor=ACCENT,
                    focuscolor=ACCENT, padding=(14, 6), font=(FAMILY, 9, "bold"))
        s.map("Accent.TButton",
              background=[("disabled", ACCENT_DISABLED), ("pressed", ACCENT_HOVER), ("active", ACCENT_HOVER)],
              foreground=[("disabled", "#f2f5ff")],
              bordercolor=[("disabled", ACCENT_DISABLED), ("active", ACCENT_HOVER)],
              lightcolor=[("disabled", ACCENT_DISABLED), ("active", ACCENT_HOVER)],
              darkcolor=[("disabled", ACCENT_DISABLED), ("active", ACCENT_HOVER)])
        s.configure("Mini.TButton", background="#eef1f7", foreground=TEXT,
                    padding=(4, 2), font=(FAMILY, 8), bordercolor="#eef1f7",
                    lightcolor="#eef1f7", darkcolor="#eef1f7", focuscolor="#eef1f7")
        s.map("Mini.TButton", background=[("active", "#dbe5ff"), ("pressed", "#cfe0ff")],
              foreground=[("active", ACCENT_HOVER)])
        s.configure("Cat.TButton", background=BG, foreground=TEXT, padding=(8, 3),
                    font=(FAMILY, 9), bordercolor=BG, lightcolor=BG, darkcolor=BG,
                    focuscolor=BG, anchor="w")
        s.map("Cat.TButton", background=[("active", "#dbe5ff"), ("pressed", "#dbe5ff")],
              foreground=[("active", ACCENT_HOVER)])
        s.configure("TEntry", fieldbackground=CARD, foreground=TEXT,
                    bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                    insertcolor=ACCENT, padding=(6, 5), font=(FAMILY, 9))
        s.map("TEntry", bordercolor=[("focus", ACCENT)], lightcolor=[("focus", ACCENT)],
              darkcolor=[("focus", ACCENT)])
        s.configure("TCombobox", fieldbackground=CARD, background="#e9edf5",
                    foreground=TEXT, arrowcolor=MUTED, bordercolor=BORDER,
                    insertcolor=ACCENT, padding=(6, 4), font=(FAMILY, 9))
        s.configure("Vertical.TScrollbar", background="#cfd6e4", troughcolor=CARD,
                    bordercolor=CARD, arrowcolor=MUTED, lightcolor="#cfd6e4",
                    darkcolor="#cfd6e4", gripcount=0, relief="flat")
        s.configure("Row.Horizontal.TProgressbar", troughcolor="#e6eaf3",
                    background=ACCENT, bordercolor="#e6eaf3", lightcolor=ACCENT,
                    darkcolor=ACCENT, thickness=6, relief="flat")
        s.configure("TCheckbutton", background=CARD, foreground=TEXT, font=(FAMILY, 9))
        s.configure("TSpinbox", fieldbackground=CARD, foreground=TEXT,
                    bordercolor=BORDER, arrowcolor=MUTED, padding=(4, 3),
                    font=(FAMILY, 9))

    # ---------------- 主页布局（方案 B 修订版） ----------------
    def _build_ui(self):
        root = self.root
        # 顶栏
        top = tk.Frame(root, bg=CARD, height=36)
        top.pack(fill="x")
        tk.Frame(top, bg=ACCENT, width=4).pack(side="left", fill="y")
        ht = tk.Frame(top, bg=CARD)
        ht.pack(side="left", fill="y", padx=12)
        tk.Label(ht, text="WID", bg=CARD, fg=ACCENT,
                 font=(FAMILY, 12, "bold")).pack(side="left", pady=7)
        tk.Label(ht, text="WebImageDownloader", bg=CARD, fg=MUTED,
                 font=(FAMILY, 9)).pack(side="left", padx=(8, 0), pady=(9, 0))
        ttk.Button(top, text="设置", style="Mini.TButton",
                   command=self.open_settings).pack(side="right", padx=10, pady=5)
        tk.Frame(root, bg=BORDER, height=1).pack(fill="x")

        # 新建任务条（3 行输入框 + 添加任务）
        new_row = tk.Frame(root, bg=BG)
        new_row.pack(fill="x", padx=12, pady=(8, 6))
        tk.Label(new_row, text="新建任务", bg=BG, fg=TEXT,
                 font=(FAMILY, 9, "bold")).pack(side="left", anchor="n", pady=6)
        url_wrap = tk.Frame(new_row, bg=CARD, highlightthickness=1,
                            highlightbackground=BORDER, highlightcolor=ACCENT)
        url_wrap.pack(side="left", fill="x", expand=True, padx=(10, 8))
        self.url_text = tk.Text(url_wrap, height=3, wrap="char", undo=True,
                                relief="flat", bd=0, bg=CARD, fg=TEXT,
                                insertbackground=ACCENT, selectbackground="#cfe0ff",
                                font=(FAMILY, 9), padx=8, pady=6, highlightthickness=0)
        url_sb = ttk.Scrollbar(url_wrap, orient="vertical", command=self.url_text.yview)
        self.url_text.configure(yscrollcommand=url_sb.set)
        url_sb.pack(side="right", fill="y")
        self.url_text.pack(side="left", fill="both", expand=True)
        self.url_text.bind("<FocusIn>", self._ph_clear)
        self.url_text.bind("<FocusOut>", self._ph_set)
        self.url_text.bind("<Control-Return>", lambda e: (self.add_from_input(), "break")[1])
        self.url_text.bind("<<Paste>>", self._on_paste)
        self._ph_set()
        ttk.Button(new_row, text="添加任务", style="Accent.TButton",
                   command=self.add_from_input).pack(side="left", anchor="n", pady=4)

        # 主体：左侧分类栏 + 右侧记录表
        main = tk.Frame(root, bg=BG)
        main.pack(fill="both", expand=True, padx=12, pady=(0, 6))
        left = tk.Frame(main, bg=CARD, highlightthickness=1, highlightbackground=BORDER,
                        width=152)
        left.pack(side="left", fill="y", padx=(0, 8))
        left.pack_propagate(False)
        tk.Label(left, text="分类", bg=CARD, fg=MUTED,
                 font=(FAMILY, 8)).pack(anchor="w", padx=10, pady=(8, 4))
        self.cat_btns = {}
        for key, label in CATEGORIES:
            b = ttk.Button(left, text=label, style="Cat.TButton",
                           command=lambda k=key: self.set_category(k))
            b.pack(fill="x", padx=6, pady=1)
            self.cat_btns[key] = b
        # 剪贴板内联提示卡
        self.clip_card = tk.Frame(left, bg="#e8f0fe", highlightthickness=1,
                                  highlightbackground="#c7d8fb")
        self.clip_card.pack(fill="x", padx=8, pady=(10, 8))
        self.clip_lbl = tk.Label(self.clip_card, text="剪贴板监听已开启", bg="#e8f0fe",
                                 fg=ACCENT_HOVER, font=(FAMILY, 8), justify="left",
                                 anchor="w", wraplength=126)
        self.clip_lbl.pack(fill="x", padx=8, pady=(8, 4))
        self.clip_add_btn = tk.Button(self.clip_card, text="立即添加", bg=ACCENT,
                                      fg="#ffffff", activebackground=ACCENT_HOVER,
                                      activeforeground="#ffffff", relief="flat", bd=0,
                                      font=(FAMILY, 9, "bold"), cursor="hand2",
                                      state="disabled", command=self.add_clipboard_links)
        self.clip_add_btn.pack(fill="x", padx=8, pady=(2, 8))
        self._update_clip_card()

        # 右侧 5 列记录表
        right = tk.Frame(main, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        right.pack(side="left", fill="both", expand=True)
        head = tk.Frame(right, bg="#f7f9fc", height=26)
        head.pack(fill="x")
        self.rows_canvas = tk.Canvas(right, bg=CARD, highlightthickness=0, bd=0)
        self.rows_sb = ttk.Scrollbar(right, orient="vertical", command=self.rows_canvas.yview)
        self.rows_canvas.configure(yscrollcommand=self.rows_sb.set)
        self.rows_sb.pack(side="right", fill="y")
        self.rows_canvas.pack(side="left", fill="both", expand=True)
        self.rows_frame = tk.Frame(self.rows_canvas, bg=CARD)
        self._canvas_win = self.rows_canvas.create_window((0, 0), window=self.rows_frame,
                                                          anchor="nw")
        self.rows_frame.bind("<Configure>", self._on_rows_configure)
        self.rows_canvas.bind("<Configure>", self._on_canvas_configure)
        self._build_head(head)

        # 底部：状态 + 保存目录 + 历史下拉（每项带红色减号）
        foot = tk.Frame(root, bg=CARD, height=38)
        foot.pack(fill="x", padx=12, pady=(0, 8))
        self.status_lbl = tk.Label(foot, text="就绪", bg=CARD, fg=MUTED,
                                   font=(FAMILY, 8), anchor="w")
        self.status_lbl.pack(side="left", padx=(8, 10))
        tk.Label(foot, text="保存目录", bg=CARD, fg=TEXT,
                 font=(FAMILY, 9, "bold")).pack(side="left")
        self.current_save_dir = self.default_dir
        self.dir_var = tk.StringVar(value=self.default_dir)
        self.dir_entry = ttk.Entry(foot, textvariable=self.dir_var, width=48)
        self.dir_entry.pack(side="left", padx=(8, 2), fill="x", expand=True)
        self.dir_var.trace_add("write", lambda *a: self._remember_default_dir())
        self.dir_menu_btn = ttk.Button(foot, text="▾", style="Mini.TButton", width=2,
                                       command=self._show_dir_popup)
        self.dir_menu_btn.pack(side="left", padx=(0, 4))
        ttk.Button(foot, text="浏览", style="Mini.TButton",
                   command=self.pick_dir).pack(side="left", padx=(0, 4))
        ttk.Button(foot, text="打开", style="Mini.TButton",
                   command=self.open_default_folder).pack(side="left")

    def _build_head(self, head):
        cols = TaskRow.COLS
        labels = ("地址", "名称", "进度", "操作", "文件夹", "")
        for i, w in enumerate(cols):
            head.columnconfigure(i, weight=1 if i == 0 else 0, minsize=w)
        for i, (w, label) in enumerate(zip(cols, labels)):
            if not w:
                continue
            anchor = "w" if i < 3 else "center"
            tk.Label(head, text=label, bg="#f7f9fc", fg=MUTED,
                     font=(FAMILY, 8, "bold"), anchor=anchor).grid(
                row=0, column=i, sticky="ew", padx=(8, 4), pady=5)

    def _on_rows_configure(self, _e=None):
        self.rows_canvas.configure(scrollregion=self.rows_canvas.bbox("all"))

    def _on_canvas_configure(self, e):
        self.rows_canvas.itemconfigure(self._canvas_win, width=e.width)

    # ---------------- 状态与 UI 队列 ----------------
    def ui(self, fn, *args, **kwargs):
        self._q.put((fn, args, kwargs))

    def _pump(self):
        try:
            if not self.root.winfo_exists():
                return
        except tk.TclError:
            return
        for _ in range(200):
            try:
                fn, args, kwargs = self._q.get_nowait()
            except queue.Empty:
                break
            try:
                fn(*args, **kwargs)
            except tk.TclError:
                pass
        try:
            self.root.after(40, self._pump)
        except tk.TclError:
            pass

    def set_status(self, msg: str):
        try:
            self.status_lbl.configure(text=msg)
        except tk.TclError:
            pass

    # ---------------- 输入与任务添加 ----------------
    def _ph_clear(self, _e=None):
        if self._ph:
            self.url_text.delete("1.0", "end")
            self.url_text.configure(fg=TEXT)
            self._ph = False

    def _ph_set(self, _e=None):
        if self.url_text.get("1.0", "end").strip():
            return
        self.url_text.delete("1.0", "end")
        self.url_text.insert("1.0", PLACEHOLDER)
        self.url_text.configure(fg="#9aa3b2")
        self._ph = True

    def _on_paste(self, _e=None):
        try:
            data = self.root.clipboard_get()
        except tk.TclError:
            return "break"
        links = extract_link_lines(data)
        sel = self.url_text.tag_ranges("sel")
        if sel:
            self.url_text.delete(sel[0], sel[1])
        if links:
            self._ph_clear()
            self.url_text.insert("insert", "\n".join(links) + "\n")
            self.url_text.see("insert")
        else:
            self._ph_clear()
            self.url_text.insert("insert", data)
            self.url_text.see("insert")
        return "break"

    def add_from_input(self):
        """添加并启动：输入框链接转入下载记录并清空输入框。"""
        raw = "" if self._ph else self.url_text.get("1.0", "end")
        urls = extract_link_lines(raw)
        if not urls:
            self.set_status("✘ 请先粘贴至少一个图集链接")
            return
        self.url_text.delete("1.0", "end")
        self._ph_set()
        self._add_urls(urls)

    def _add_urls(self, urls: list):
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

    def add_clipboard_links(self):
        links = list(self._clip_cands)
        self._clip_cands = []
        self._update_clip_card()
        if links:
            self._add_urls(links)

    # ---------------- 剪贴板内联提示 ----------------
    @staticmethod
    def _get_clip_seq():
        try:
            return int(ctypes.windll.user32.GetClipboardSequenceNumber())
        except Exception:
            return None

    def _clip_tick(self):
        try:
            if not self.root.winfo_exists():
                return
            if self.clipboard_on:
                changed = False
                seq = self._get_clip_seq()
                if seq is not None:
                    if seq != self._clip_seq:
                        self._clip_seq = seq
                        changed = True
                else:
                    try:
                        text = self.root.clipboard_get()
                    except tk.TclError:
                        text = ""
                    if text != self._clip_text:
                        self._clip_text = text
                        changed = True
                if changed:
                    try:
                        text = self.root.clipboard_get()
                    except tk.TclError:
                        text = ""
                    if text:
                        self._check_clipboard_links(text)
            self.root.after(600, self._clip_tick)
        except tk.TclError:
            pass

    def _check_clipboard_links(self, text: str):
        cands = [u for u in extract_link_lines(text) if is_supported_album_url(u)]
        if not cands:
            return
        blocked = {url_key(t.url) for t in self.engine.tasks} | self.done_keys
        new = [u for u in cands if url_key(u) not in blocked]
        if new:
            self._clip_cands = new
            self._update_clip_card()

    def _update_clip_card(self):
        try:
            n = len(self._clip_cands)
            if not self.clipboard_on:
                self.clip_lbl.configure(text="剪贴板监听已关闭")
            elif n:
                self.clip_lbl.configure(text=f"剪贴板发现新链接 {n} 个")
            else:
                self.clip_lbl.configure(text="剪贴板监听中")
            self.clip_add_btn.configure(state="normal" if n else "disabled")
        except tk.TclError:
            pass

    # ---------------- 任务列表与行操作 ----------------
    def set_category(self, key: str):
        self._category = key
        self.refresh_tasks()

    def _visible_tasks(self) -> list:
        with self.engine._lock:
            tasks = list(self.engine.tasks)
        cat = self._category
        if cat == "all":
            return tasks
        if cat == "active":
            return [t for t in tasks if t.phase == "downloading"]
        if cat == "done":
            return [t for t in tasks if t.phase == "done"]
        return [t for t in tasks if t.phase == cat]

    def refresh_tasks(self):
        if not self.rows_frame.winfo_exists():
            return
        for w in self.rows_frame.winfo_children():
            w.destroy()
        vis = self._visible_tasks()
        show_del = self._category == "done"
        for t in vis:
            TaskRow(self.rows_frame, t, self, show_del)
        self._on_rows_configure()
        counts = {k: 0 for k, _ in CATEGORIES}
        with self.engine._lock:
            for t in self.engine.tasks:
                counts["all"] += 1
                if t.phase == "downloading":
                    counts["active"] += 1
                if t.phase in counts:
                    counts[t.phase] += 1
        for k, label in CATEGORIES:
            self.cat_btns[k].configure(text=f"{label} ({counts[k]})")

    def update_task_row(self, task: Task):
        row = getattr(task, "_row", None)
        if row is not None and row.frame.winfo_exists():
            row.update()
            self._on_rows_configure()

    def toggle_task(self, t: Task):
        if t.phase in ("queued", "parsing", "downloading"):
            self.engine.pause_task(t)
            self.set_status(f"已暂停: {short_title(t.title or short_url(t.url))}")
        else:
            self.engine.start_task(t)
            self.set_status(f"已启动: {short_title(t.title or short_url(t.url))}")

    def delete_task(self, t: Task):
        """删除已完成的一条下载记录（不删除磁盘文件）。"""
        self.engine.remove(t.id)
        self.done_keys.discard(url_key(t.url))
        self.cfg["done_urls"] = [u for u in (self.cfg.get("done_urls") or [])
                                 if url_key(u) != url_key(t.url)]
        save_config(self.cfg)
        self.refresh_tasks()
        self.set_status(f"已删除记录: {short_title(t.title or short_url(t.url))}（保留本地文件）")

    def open_task_folder(self, t: Task):
        d = t.out_dir or self.task_out_dir(t.parser_id, t.title)
        self._open_folder(d)

    def open_default_folder(self):
        self._open_folder(self.dir_var.get().strip() or self.default_dir)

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
        except Exception as e:
            pass

    # ---------------- 下载路径与会话 ----------------
    def task_out_dir(self, parser_id: str, title: str) -> str:
        # 后台线程调用，只能读纯字符串缓存，不可访问 Tk 变量
        default = self.current_save_dir or self.default_dir
        if self.site_per_dir and parser_id:
            base = (self.site_dirs.get(parser_id) or "").strip()
            if not base:
                base = os.path.join(default, parser_id)
        else:
            base = default
        from sites.base import sanitize_title
        return os.path.join(base, sanitize_title(title or "album"))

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
        if k in self.done_keys:
            return
        self.done_keys.add(k)
        lst = self.cfg.get("done_urls") or []
        lst.append(url.strip().rstrip("/") + "/")
        self.cfg["done_urls"] = lst[-1000:]
        save_config(self.cfg)

    # ---------------- 保存目录历史下拉 ----------------
    def _remember_default_dir(self):
        d = self.dir_var.get().strip()
        if d:
            self.default_dir = d
            self.current_save_dir = d
            self.cfg["save_dir"] = d
            save_config(self.cfg)

    def _add_dir_history(self, d: str):
        d = os.path.normpath(d)
        key = os.path.normcase(d)
        self.dir_history = [p for p in self.dir_history if os.path.normcase(p) != key]
        self.dir_history.insert(0, d)
        self.cfg["save_dirs"] = self.dir_history[:30]
        self.cfg["save_dir"] = d
        save_config(self.cfg)

    def _delete_dir_history(self, d: str):
        key = os.path.normcase(os.path.normpath(d))
        self.dir_history = [p for p in self.dir_history if os.path.normcase(p) != key]
        self.cfg["save_dirs"] = self.dir_history
        if self.dir_var.get().strip() and os.path.normcase(os.path.normpath(self.dir_var.get().strip())) == key:
            new = self.dir_history[0] if self.dir_history else os.path.join(APP_DIR, "downloads")
            self.dir_var.set(new)
            self.default_dir = new
            self.cfg["save_dir"] = new
        save_config(self.cfg)
        self._close_dir_popup()
        self.set_status(f"已删除记忆路径: {short_dir(d)}")

    def _close_dir_popup(self):
        if self._popup is not None:
            try:
                self._popup.destroy()
            except tk.TclError:
                pass
            self._popup = None

    def _show_dir_popup(self):
        self._close_dir_popup()
        pop = tk.Toplevel(self.root)
        self._popup = pop
        pop.overrideredirect(True)
        pop.configure(bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        x = self.dir_menu_btn.winfo_rootx() - 320
        y = self.dir_menu_btn.winfo_rooty() + self.dir_menu_btn.winfo_height() + 2
        pop.geometry(f"340x{max(34, min(260, 30 * max(1, len(self.dir_history))))}+{x}+{y}")
        wrap = tk.Frame(pop, bg=CARD)
        wrap.pack(fill="both", expand=True)
        if not self.dir_history:
            tk.Label(wrap, text="暂无历史路径", bg=CARD, fg=MUTED,
                     font=(FAMILY, 9)).pack(padx=10, pady=8, anchor="w")
            return
        for p in self.dir_history:
            row = tk.Frame(wrap, bg=CARD)
            row.pack(fill="x", padx=4, pady=1)
            btn = tk.Button(row, text=short_dir(p, 38), bg=CARD, fg=TEXT,
                            activebackground="#dbe5ff", relief="flat", bd=0,
                            anchor="w", font=(FAMILY, 9), cursor="hand2",
                            command=lambda v=p: (self.dir_var.set(v), self._close_dir_popup()))
            btn.pack(side="left", fill="x", expand=True)
            tk.Button(row, image=self._minus_icon, bg=CARD, activebackground=DANGER_BG,
                      relief="flat", bd=0, cursor="hand2",
                      command=lambda v=p: self._delete_dir_history(v)).pack(side="right")
        pop.bind("<FocusOut>", lambda e: self._close_dir_popup())

    def pick_dir(self):
        cur = self.dir_var.get().strip()
        d = filedialog.askdirectory(initialdir=cur if os.path.isdir(cur) else APP_DIR,
                                    title="选择保存目录")
        if d:
            d = os.path.normpath(d)
            self.dir_var.set(d)
            self._add_dir_history(d)

    # ---------------- 设置页（方案 2） ----------------
    def open_settings(self):
        SettingsDialog(self, self.root)

    def persist_settings(self):
        self.cfg["parse_workers"] = self.parse_workers
        self.cfg["download_workers"] = self.download_workers
        self.cfg["site_per_dir"] = self.site_per_dir
        self.cfg["clipboard"] = self.clipboard_on
        self.cfg["site_dirs"] = self.site_dirs
        self.cfg["site_cookies"] = self.site_cookies
        save_config(self.cfg)
        self.engine.set_download_workers(self.download_workers)
        self._update_clip_card()
        self.set_status("设置已保存")

    def _on_close(self):
        self._close_dir_popup()
        for t in self.engine.tasks:
            t.stop_evt.set()
        self.engine.save()
        if self._cookie_dirty:
            cfg = dict(self.cfg)
            cfg["site_cookies"] = dict(self.site_cookies)
            save_config(cfg)
            self._cookie_dirty = False
        self.root.destroy()


class SettingsDialog:
    """设置页：顶部「站点配置 / 全局设置」双标签，左站点列表 + 右站点详情。"""

    def __init__(self, app: App, parent: tk.Tk):
        self.app, self.parent = app, parent
        self.current_site = None
        self.site_vars = {}
        self.dirs = dict(app.site_dirs)
        self.cookies = dict(app.site_cookies)
        self.dlg = tk.Toplevel(parent)
        self.dlg.title("设置 - WebImageDownloader")
        self.dlg.configure(bg=BG)
        self.dlg.resizable(False, False)
        self.dlg.transient(parent)
        self.dlg.grab_set()
        self.dlg.geometry("660x470")
        self._center()
        self._build()
        self.dlg.protocol("WM_DELETE_WINDOW", self.close)

    def _center(self):
        self.dlg.update_idletasks()
        x = self.parent.winfo_rootx() + max(0, (self.parent.winfo_width() - 660) // 2)
        y = self.parent.winfo_rooty() + max(0, (self.parent.winfo_height() - 470) // 2)
        self.dlg.geometry(f"660x470+{x}+{y}")

    def _build(self):
        d = self.dlg
        head = tk.Frame(d, bg=CARD)
        head.pack(fill="x")
        tk.Label(head, text="设置", bg=CARD, fg=TEXT,
                 font=(FAMILY, 12, "bold")).pack(side="left", padx=16, pady=10)
        tk.Button(head, text="×", bg=CARD, fg=MUTED, relief="flat", bd=0,
                  font=(FAMILY, 14), cursor="hand2", command=self.close).pack(side="right", padx=12)

        tabs = tk.Frame(head, bg=CARD)
        tabs.pack(side="left", padx=10)
        self.tab_site = ttk.Button(tabs, text="站点配置", style="Mini.TButton",
                                   command=lambda: self.show_tab("site"))
        self.tab_site.pack(side="left", padx=2, pady=4)
        self.tab_global = ttk.Button(tabs, text="全局设置", style="Mini.TButton",
                                     command=lambda: self.show_tab("global"))
        self.tab_global.pack(side="left", padx=2, pady=4)
        tk.Frame(d, bg=BORDER, height=1).pack(fill="x")

        self.body = tk.Frame(d, bg=BG)
        self.body.pack(fill="both", expand=True, padx=12, pady=10)
        self.site_page = tk.Frame(self.body, bg=BG)
        self.global_page = tk.Frame(self.body, bg=BG)

        self._build_global_page()
        self._build_site_page()

        foot = tk.Frame(d, bg=CARD)
        foot.pack(fill="x")
        ttk.Button(foot, text="取消", style="Mini.TButton",
                   command=self.close).pack(side="right", padx=12, pady=8)
        ttk.Button(foot, text="保存", style="Accent.TButton",
                   command=self.save).pack(side="right", padx=(0, 4), pady=6)

        self.show_tab("site")

    def _build_site_page(self):
        left = tk.Frame(self.site_page, bg=CARD, highlightthickness=1,
                        highlightbackground=BORDER, width=160)
        left.pack(side="left", fill="y", padx=(0, 10))
        left.pack_propagate(False)
        tk.Label(left, text="已加载解析器", bg=CARD, fg=MUTED,
                 font=(FAMILY, 8)).pack(anchor="w", padx=10, pady=(8, 4))
        sites = list_sites()
        self.site_buttons = {}
        for sid, name in sites:
            b = ttk.Button(left, text=sid, style="Cat.TButton",
                           command=lambda k=sid: self.select_site(k))
            b.pack(fill="x", padx=6, pady=1)
            self.site_buttons[sid] = b
        if not sites:
            tk.Label(left, text="无解析器", bg=CARD, fg=MUTED,
                     font=(FAMILY, 9)).pack(padx=10, pady=6)
        self.mode_hint = tk.Label(left, text="", bg=CARD, fg=MUTED,
                                  font=(FAMILY, 8), justify="left", wraplength=140)
        self.mode_hint.pack(anchor="w", padx=10, pady=(10, 6))

        right = tk.Frame(self.site_page, bg=CARD, highlightthickness=1,
                         highlightbackground=BORDER)
        right.pack(side="left", fill="both", expand=True)
        self.site_title = tk.Label(right, text="", bg=CARD, fg=TEXT,
                                   font=(FAMILY, 11, "bold"))
        self.site_title.pack(anchor="w", padx=14, pady=(12, 8))

        self.dir_var = tk.StringVar()
        tk.Label(right, text="独立下载路径", bg=CARD, fg=MUTED,
                 font=(FAMILY, 9)).pack(anchor="w", padx=14)
        r1 = tk.Frame(right, bg=CARD)
        r1.pack(fill="x", padx=14, pady=(4, 12))
        ttk.Entry(r1, textvariable=self.dir_var).pack(side="left", fill="x", expand=True)
        ttk.Button(r1, text="浏览", style="Mini.TButton",
                   command=self.pick_site_dir).pack(side="left", padx=(6, 0))

        tk.Label(right, text="Cookie（可选，本机加密保存）", bg=CARD, fg=MUTED,
                 font=(FAMILY, 9)).pack(anchor="w", padx=14)
        self.cookie_text = tk.Text(right, height=4, wrap="word", relief="flat", bd=0,
                                   bg="#f8fafc", fg=TEXT, font=(FAMILY, 9),
                                   padx=8, pady=6, highlightthickness=1,
                                   highlightbackground=BORDER)
        self.cookie_text.pack(fill="x", padx=14, pady=(4, 6))
        crow = tk.Frame(right, bg=CARD)
        crow.pack(fill="x", padx=14, pady=(0, 6))
        ttk.Button(crow, text="获取 Cookie", style="Accent.TButton",
                   command=self.open_cookie_fetcher).pack(side="left")
        tk.Label(crow, text="打开独立 Edge 窗口登录/刷新后自动抓取（含 HttpOnly）",
                 bg=CARD, fg=MUTED, font=(FAMILY, 8)).pack(side="left", padx=(8, 0))
        self.site_vars["dir"] = self.dir_var
        if sites:
            self.select_site(sites[0][0])

    def _build_global_page(self):
        p = self.global_page
        row1 = tk.Frame(p, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        row1.pack(fill="x", pady=(0, 10))
        self.per_dir_var = tk.BooleanVar(value=self.app.site_per_dir)
        tk.Checkbutton(row1, text="按站点分目录", variable=self.per_dir_var,
                       bg=CARD, fg=TEXT, font=(FAMILY, 10, "bold"),
                       command=self._update_mode_hint).pack(anchor="w", padx=14, pady=(10, 2))
        tk.Label(row1, text="打开后每个解析器使用自己的独立下载路径；关闭则全部使用默认路径",
                 bg=CARD, fg=MUTED, font=(FAMILY, 8)).pack(anchor="w", padx=14, pady=(0, 10))

        row2 = tk.Frame(p, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        row2.pack(fill="x", pady=(0, 10))
        tk.Label(row2, text="默认下载路径", bg=CARD, fg=TEXT,
                 font=(FAMILY, 9, "bold")).pack(anchor="w", padx=14, pady=(10, 4))
        r = tk.Frame(row2, bg=CARD)
        r.pack(fill="x", padx=14, pady=(0, 10))
        self.def_dir_var = tk.StringVar(value=self.app.default_dir)
        ttk.Entry(r, textvariable=self.def_dir_var).pack(side="left", fill="x", expand=True)
        ttk.Button(r, text="浏览", style="Mini.TButton",
                   command=self.pick_default_dir).pack(side="left", padx=(6, 0))

        row3 = tk.Frame(p, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        row3.pack(fill="x", pady=(0, 10))
        g = tk.Frame(row3, bg=CARD)
        g.pack(fill="x", padx=14, pady=10)
        tk.Label(g, text="并发解析数", bg=CARD, fg=TEXT,
                 font=(FAMILY, 9)).pack(side="left")
        self.parse_var = tk.StringVar(value=str(self.app.parse_workers))
        tk.Spinbox(g, from_=1, to=16, width=5, textvariable=self.parse_var,
                   font=(FAMILY, 9)).pack(side="left", padx=(6, 18))
        tk.Label(g, text="并发下载数", bg=CARD, fg=TEXT,
                 font=(FAMILY, 9)).pack(side="left")
        self.dl_var = tk.StringVar(value=str(self.app.download_workers))
        tk.Spinbox(g, from_=1, to=16, width=5, textvariable=self.dl_var,
                   font=(FAMILY, 9)).pack(side="left", padx=(6, 18))
        self.clip_var = tk.BooleanVar(value=self.app.clipboard_on)
        tk.Checkbutton(g, text="剪贴板监听", variable=self.clip_var,
                       bg=CARD, fg=TEXT, font=(FAMILY, 9)).pack(side="left")

        row4 = tk.Frame(p, bg=CARD, highlightthickness=1, highlightbackground=BORDER)
        row4.pack(fill="x")
        r4 = tk.Frame(row4, bg=CARD)
        r4.pack(fill="x", padx=14, pady=10)
        tk.Label(r4, text="重启后任务默认暂停，需手动点每行「启动」",
                 bg=CARD, fg=MUTED, font=(FAMILY, 8)).pack(side="left")
        ttk.Button(r4, text="打开解析器目录", style="Mini.TButton",
                   command=self.open_sites_dir).pack(side="right")

    def show_tab(self, which: str):
        self.site_page.pack_forget()
        self.global_page.pack_forget()
        page = self.site_page if which == "site" else self.global_page
        page.pack(fill="both", expand=True)
        self.tab_site.configure(style="Accent.TButton" if which == "site" else "Mini.TButton")
        self.tab_global.configure(style="Accent.TButton" if which == "global" else "Mini.TButton")

    def _update_mode_hint(self):
        txt = "当前：按站点分目录" if self.per_dir_var.get() else "当前：统一默认路径"
        try:
            self.mode_hint.configure(text=txt)
        except tk.TclError:
            pass

    def select_site(self, sid: str):
        if self.current_site:
            self.dirs[self.current_site] = self.dir_var.get().strip()
            self.cookies[self.current_site] = seal_secret(
                self.cookie_text.get("1.0", "end").strip())
        self.current_site = sid
        for k, b in self.site_buttons.items():
            b.configure(style="Accent.TButton" if k == sid else "Cat.TButton")
        names = dict(list_sites())
        self.site_title.configure(text=f"{sid}  ·  {names.get(sid, '')}")
        self.dir_var.set(self.dirs.get(sid, ""))
        self.cookie_text.delete("1.0", "end")
        ck = unseal_secret(self.cookies.get(sid, ""))
        if ck:
            self.cookie_text.insert("1.0", ck)
        self._update_mode_hint()

    def pick_site_dir(self):
        cur = self.dir_var.get().strip() or self.app.default_dir
        d = filedialog.askdirectory(initialdir=cur if os.path.isdir(cur) else APP_DIR,
                                    title="选择站点独立下载路径")
        if d:
            self.dir_var.set(os.path.normpath(d))

    def pick_default_dir(self):
        cur = self.def_dir_var.get().strip()
        d = filedialog.askdirectory(initialdir=cur if os.path.isdir(cur) else APP_DIR,
                                    title="选择默认下载路径")
        if d:
            self.def_dir_var.set(os.path.normpath(d))

    def open_sites_dir(self):
        self.app._open_folder(os.path.join(APP_DIR, "sites"))

    def open_cookie_fetcher(self):
        sid = self.current_site
        if not sid:
            return
        self.dirs[sid] = self.dir_var.get().strip()
        self.cookies[sid] = seal_secret(self.cookie_text.get("1.0", "end").strip())
        initial = ""
        for t in self.app.engine.tasks:
            if t.parser_id == sid and t.url:
                initial = t.url
                break
        if not initial:
            initial = f"https://www.{sid}.com/"
        self.cookie_dlg = CookieFetchDialog(self, sid, initial)

    def save(self):
        if self.current_site:
            self.dirs[self.current_site] = self.dir_var.get().strip()
            self.cookies[self.current_site] = seal_secret(
                self.cookie_text.get("1.0", "end").strip())
        self.app.site_dirs = self.dirs
        self.app.site_cookies = self.cookies
        self.app.site_per_dir = self.per_dir_var.get()
        self.app.clipboard_on = self.clip_var.get()
        self.app.parse_workers = self.app._clamp_workers(self.parse_var.get())
        self.app.download_workers = self.app._clamp_workers(self.dl_var.get())
        d = self.def_dir_var.get().strip()
        if d:
            self.app.default_dir = d
            self.app.dir_var.set(d)
            self.app._add_dir_history(d)
        self.app.persist_settings()
        self.close()

    def close(self):
        try:
            self.dlg.grab_release()
            self.dlg.destroy()
        except tk.TclError:
            pass


class CookieFetchDialog:
    """独立 Edge 窗口登录/刷新后，通过 CDP 抓取该站点 Cookie。"""

    def __init__(self, settings: SettingsDialog, sid: str, start_url: str):
        self.settings = settings
        self.sid = sid
        self.grabber = None
        self.dlg = tk.Toplevel(settings.dlg)
        self.dlg.title(f"获取 Cookie - {sid}")
        self.dlg.configure(bg=BG)
        self.dlg.resizable(False, False)
        self.dlg.transient(settings.dlg)
        self.dlg.grab_set()
        self.dlg.geometry("660x400")
        self._build(start_url)
        self._center()
        self.dlg.protocol("WM_DELETE_WINDOW", self.close)
        self._launch(start_url)

    def _center(self):
        self.dlg.update_idletasks()
        p = self.settings.dlg
        x = p.winfo_rootx() + max(0, (p.winfo_width() - 660) // 2)
        y = p.winfo_rooty() + max(0, (p.winfo_height() - 400) // 2)
        self.dlg.geometry(f"660x400+{x}+{y}")

    def _build(self, start_url):
        d = self.dlg
        head = tk.Frame(d, bg=CARD)
        head.pack(fill="x")
        tk.Label(head, text=f"获取 {self.sid} 的 Cookie", bg=CARD, fg=TEXT,
                 font=(FAMILY, 12, "bold")).pack(side="left", padx=16, pady=10)
        tk.Button(head, text="×", bg=CARD, fg=MUTED, relief="flat", bd=0,
                  font=(FAMILY, 14), cursor="hand2", command=self.close).pack(
            side="right", padx=12)
        tk.Frame(d, bg=BORDER, height=1).pack(fill="x")

        body = tk.Frame(d, bg=BG)
        body.pack(fill="both", expand=True, padx=14, pady=10)
        box = tk.Frame(body, bg=CARD, highlightthickness=1,
                       highlightbackground=BORDER)
        box.pack(fill="both", expand=True)
        tk.Label(box, text="在打开的 Edge 窗口中登录目标站点，完成后点「刷新并抓取」",
                 bg=CARD, fg=MUTED, font=(FAMILY, 9)).pack(anchor="w", padx=14, pady=(12, 4))

        url_row = tk.Frame(box, bg=CARD)
        url_row.pack(fill="x", padx=14, pady=(2, 8))
        self.url_var = tk.StringVar(value=start_url)
        ttk.Entry(url_row, textvariable=self.url_var).pack(
            side="left", fill="x", expand=True)
        ttk.Button(url_row, text="打开页面", style="Mini.TButton",
                   command=self._relaunch).pack(side="left", padx=(6, 0))

        self.status_lbl = tk.Label(box, text="正在打开 Edge…", bg=CARD, fg=MUTED,
                                   font=(FAMILY, 9), anchor="w")
        self.status_lbl.pack(fill="x", padx=14, pady=(0, 6))
        self.result_text = tk.Text(box, height=5, wrap="word", relief="flat", bd=0,
                                   bg="#f8fafc", fg=TEXT, font=(FAMILY, 9),
                                   padx=8, pady=6, highlightthickness=1,
                                   highlightbackground=BORDER, state="disabled")
        self.result_text.pack(fill="both", expand=True, padx=14, pady=(0, 6))

        foot = tk.Frame(d, bg=CARD)
        foot.pack(fill="x")
        ttk.Button(foot, text="取消", style="Mini.TButton",
                   command=self.close).pack(side="right", padx=12, pady=8)
        ttk.Button(foot, text="应用并关闭", style="Accent.TButton",
                   command=self._apply).pack(side="right", padx=(0, 4), pady=6)
        self.fetch_btn = ttk.Button(foot, text="刷新并抓取",
                                    command=self._fetch)
        self.fetch_btn.pack(side="right", padx=(0, 6), pady=6)

    def _launch(self, url: str):
        self.status_lbl.configure(text="正在打开 Edge 窗口…", fg=MUTED)
        g = CookieGrabber(BROWSER_PROFILE, url)

        def work():
            err = g.start()
            self.settings.app.ui(self._on_launched, g, err)

        threading.Thread(target=work, daemon=True).start()

    def _on_launched(self, g: CookieGrabber, err: str):
        if err:
            g.close()
            self.status_lbl.configure(text=err, fg="#c0392b")
            return
        old, self.grabber = self.grabber, g
        if old is not None:
            threading.Thread(target=old.close, daemon=True).start()
        self.status_lbl.configure(
            text="Edge 已打开，登录/刷新后点「刷新并抓取」", fg=OK_FG)

    def _relaunch(self):
        url = self.url_var.get().strip()
        if not url:
            return
        self.fetch_btn.configure(state="disabled")
        self._launch(url)

    def _fetch(self):
        g = self.grabber
        if g is None:
            self.status_lbl.configure(text="Edge 尚未就绪", fg="#c0392b")
            return
        self.fetch_btn.configure(state="disabled")
        self.status_lbl.configure(text="正在读取 Cookie…", fg=MUTED)
        domain = base_domain(self.url_var.get().strip() or g.start_url)

        def work():
            try:
                cookies = g.fetch(domain)
                self.settings.app.ui(self._on_fetched, cookies, "")
            except Exception as e:
                self.settings.app.ui(self._on_fetched, [], short_err(e))

        threading.Thread(target=work, daemon=True).start()

    def _on_fetched(self, cookies: list, err: str):
        self.fetch_btn.configure(state="normal")
        if err:
            self.status_lbl.configure(text=f"抓取失败: {err}", fg="#c0392b")
            return
        header = cookies_to_header(cookies)
        self.result_text.configure(state="normal")
        self.result_text.delete("1.0", "end")
        self.result_text.insert("1.0", header)
        self.result_text.configure(state="disabled")
        n_http = sum(1 for c in cookies if c.get("httpOnly"))
        self.status_lbl.configure(
            text=f"已抓取 {len(cookies)} 个 Cookie（含 {n_http} 个 HttpOnly）",
            fg=OK_FG if cookies else MUTED)

    def _apply(self):
        header = self.result_text.get("1.0", "end").strip()
        self.settings.cookie_text.delete("1.0", "end")
        self.settings.cookie_text.insert("1.0", header)
        self.settings.cookies[self.sid] = seal_secret(header)
        self.close()

    def close(self):
        try:
            self.dlg.grab_release()
            self.dlg.destroy()
        except tk.TclError:
            pass
        if self.grabber is not None:
            g, self.grabber = self.grabber, None
            threading.Thread(target=g.close, daemon=True).start()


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
    root = tk.Tk()
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
