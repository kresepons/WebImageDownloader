"""Edge CDP Cookie 抓取器。

启动一个独立的 Edge 窗口（专用 profile、127.0.0.1 随机端口），
用户登录/刷新后通过 Chrome DevTools Protocol 读取该站点的 Cookie（含 HttpOnly）。
不读取系统 Edge/Chrome 的 Cookie 库，不改动系统代理。
"""
import json
import os
import socket
import subprocess
import time
from urllib.parse import urlparse

import requests

EDGE_CANDIDATES = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
)
BROWSER_ARGS = (
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-extensions",
    "--window-size=1000,700",
)


def find_edge() -> str:
    for p in EDGE_CANDIDATES:
        if os.path.isfile(p):
            return p
    return ""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def base_domain(url_or_host: str) -> str:
    """从 URL 或域名提取主域（用于过滤 Cookie）。"""
    s = (url_or_host or "").strip()
    if "://" not in s:
        s = "https://" + s
    host = (urlparse(s).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = host.split(".")
    if len(parts) >= 3 and len(parts[-2]) <= 3 and parts[-2] not in ("com", "net", "org", "gov", "edu"):
        return ".".join(parts[-3:])
    return ".".join(parts[-2:]) if len(parts) >= 2 else host


def cookies_to_header(cookies: list) -> str:
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("name"))


class CookieGrabber:
    """管理一个独立的 Edge 浏览器实例及其 CDP 会话。"""

    def __init__(self, profile_dir: str, start_url: str = ""):
        self.profile_dir = profile_dir
        self.start_url = start_url or "about:blank"
        self.proc = None
        self.port = 0
        self._ws_url = ""
        self._fallback_profile = ""

    def start(self) -> str:
        """启动 Edge，返回空串表示成功，否则返回错误信息。"""
        edge = find_edge()
        if not edge:
            return "未找到 Microsoft Edge"
        self.close()
        self.port = free_port()
        profile = self.profile_dir
        try:
            os.makedirs(profile, exist_ok=True)
            # 检测 profile 是否被占用（锁文件存在且对应进程仍在）
            lock = os.path.join(profile, "SingletonLock")
            if os.path.exists(lock):
                raise OSError("profile in use")
        except Exception:
            import tempfile
            self._fallback_profile = tempfile.mkdtemp(prefix="wid_edge_")
            profile = self._fallback_profile
        self.profile_dir = profile
        args = [edge, f"--remote-debugging-port={self.port}",
                f"--user-data-dir={profile}", *BROWSER_ARGS, self.start_url]
        try:
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception as e:
            return f"启动 Edge 失败: {e}"
        # 等待 CDP 端口就绪
        for _ in range(60):
            time.sleep(0.2)
            if self._find_page():
                return ""
        return "Edge 调试端口未就绪"

    def _find_page(self) -> str:
        if not self.port:
            return ""
        try:
            tabs = requests.get(f"http://127.0.0.1:{self.port}/json", timeout=1).json()
            for t in tabs:
                if t.get("type") == "page" and t.get("webSocketDebuggerUrl"):
                    self._ws_url = t["webSocketDebuggerUrl"]
                    return self._ws_url
        except Exception:
            pass
        return ""

    def fetch(self, domain: str = "") -> list:
        """通过 CDP 获取当前浏览器 profile 的全部 Cookie，按站点主域过滤。"""
        from websockets.sync.client import connect
        ws_url = self._find_page()
        if not ws_url:
            raise RuntimeError("Edge 未运行或调试端口已断开")
        with connect(ws_url, timeout=12) as ws:
            ws.send(json.dumps({"id": 1, "method": "Network.enable"}))
            ws.send(json.dumps({"id": 2, "method": "Network.getAllCookies"}))
            while True:
                msg = json.loads(ws.recv())
                if msg.get("id") == 2:
                    all_cookies = msg["result"]["cookies"]
                    break
        host = base_domain(domain or self.start_url)
        now = time.time()
        out = []
        for c in all_cookies:
            cd = (c.get("domain") or "").lower().lstrip(".")
            if not cd or not host:
                continue
            if cd != host and not cd.endswith("." + host) and not host.endswith("." + cd):
                continue
            exp = c.get("expires", -1)
            if exp and exp > 0 and exp < now:
                continue
            out.append({
                "name": c.get("name", ""),
                "value": c.get("value", ""),
                "domain": c.get("domain", ""),
                "httpOnly": bool(c.get("httpOnly")),
                "session": not exp or exp < 0,
            })
        out.sort(key=lambda x: (x["domain"], x["name"]))
        return out

    def close(self):
        if self.proc is not None:
            try:
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(self.proc.pid)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                               timeout=6)
            except Exception:
                try:
                    self.proc.terminate()
                except Exception:
                    pass
        self.proc = None
        self.port = 0
        self._ws_url = ""
