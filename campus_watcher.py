#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
示例大学公告监测器 (CAMPUS Watcher)
=====================================

一个零第三方依赖的单文件本地程序，定时轮询示例大学各学院 / 部门网站的
公告通知页面，发现新发布的内容后记录为「未读」并通过系统通知提醒。

设计要点
--------
* 纯标准库实现（urllib + html.parser + http.server），无需 pip install。
* 抓取由本机发起，因此不受 CORS / 境外代理不可达国内站点的限制。
* 内嵌 Web 界面：启动后自动打开浏览器，可手动触发检测、查看未读条目、
  管理站点与设置。数据保存在脚本同目录的 data.json。
* 跨平台：Windows / macOS / Linux / Android(Termux) 通用。

用法
----
    python campus_watcher.py              # 启动（自动打开浏览器）
    python campus_watcher.py --port 9000  # 指定端口
    python campus_watcher.py --once       # 只检测一次，结果打印到终端后退出
    python campus_watcher.py --no-browser # 不自动打开浏览器
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

APP_NAME = "CAMPUS Watcher"
APP_VERSION = "1.6.0"
DEFAULT_PORT = 8765

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_FILE = os.path.join(BASE_DIR, "data.json")

DEFAULT_SITES = [
    {"id": "main",    "name": "教学管理", "url": "https://main.campus.edu.cn/index/tzgg.htm"},
    {"id": "dept6",    "name": "电子学院",   "url": "https://dept.campus.edu.cn/index/tzgg.htm"},
    {"id": "cs",      "name": "计算机学院", "url": "https://dept.campus.edu.cn/index/xygg.htm"},
    {"id": "dept7",     "name": "理学院",             "url": "https://dept.campus.edu.cn/2022/imagelist.jsp?urltype=tree.TreeTempUrl&wbtreeid=4546"},
    {"id": "dept1", "name": "学生工作部",     "url": "https://dept.campus.edu.cn/tzgg/tzgg.htm"},
    {"id": "dept8",     "name": "宣传部（校园要闻）", "url": "https://dept.campus.edu.cn/ylxc/xgyw.htm"},
    {"id": "dept9",     "name": "文学院",             "url": "https://dept.campus.edu.cn/xyzx/tzgg.htm"},
    {"id": "dept10",    "name": "机电工程学院",       "url": "https://dept.campus.edu.cn/xydt/xygg.htm"},
    {"id": "dept2",    "name": "机电学院",           "url": "https://dept.campus.edu.cn/index/tzgg.htm"},
    {"id": "dept3",   "name": "人文学院",     "url": "https://dept.campus.edu.cn/tzgg.htm"},
    {"id": "dept11",     "name": "设计学院",           "url": "https://dept.campus.edu.cn/xyzx/tzgg.htm"},
    {"id": "dept12",    "name": "管理学院",       "url": "https://mgmt.campus.edu.cn/index/tzgg.htm"},
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
HEADERS = {
    "User-Agent": UA,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "identity",
    "Connection": "close",
}


# ---------------------------------------------------------------------------
# 极简 DOM：标准库没有 DOM 实现，这里用 HTMLParser 构造一棵足够用的树
# ---------------------------------------------------------------------------

VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input",
             "link", "meta", "param", "source", "track", "wbr"}
SKIP_TEXT_TAGS = {"script", "style", "noscript", "template"}


class Node:
    __slots__ = ("tag", "attrs", "children", "parent", "texts")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = attrs or {}
        self.children = []
        self.parent = parent
        self.texts = []

    def cls(self) -> str:
        return self.attrs.get("class", "") or ""

    def own_text(self) -> str:
        return "".join(self.texts)

    def text(self) -> str:
        parts = []
        if self.texts:
            parts.append("".join(self.texts))
        for c in self.children:
            t = c.text()
            if t:
                parts.append(t)
        return " ".join(p for p in parts if p)


class _DomBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("#root")
        self.stack = [self.root]

    def _in_skip(self) -> bool:
        return any(n.tag in SKIP_TEXT_TAGS for n in self.stack)

    def handle_starttag(self, tag, attrs):
        node = Node(tag, {k: (v if v is not None else "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag, attrs):
        node = Node(tag, {k: (v if v is not None else "") for k, v in attrs}, self.stack[-1])
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if not self._in_skip():
            self.stack[-1].texts.append(data)


def build_dom(html: str) -> Node:
    p = _DomBuilder()
    try:
        p.feed(html)
    except Exception:
        pass
    return p.root


def walk(node: Node):
    yield node
    for c in node.children:
        for x in walk(c):
            yield x


# ---------------------------------------------------------------------------
# 列表项提取
# ---------------------------------------------------------------------------

# 这批站点绝大多数由同一套网站群 CMS 生成，列表项都带 id="line_u{列号}_{序号}"。
CONTENT_HREF_RE = re.compile(r"(?:info|news)/\d+/\d+\.htm|wbnewsid=\d+", re.I)
DATE_FULL_RE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*[-/.月]\s*(\d{1,2})\s*日?")
DATE_YM_RE = re.compile(r"(20\d{2})\s*[-/.年]\s*(\d{1,2})\s*月?")
DAY_ONLY_RE = re.compile(r"^\d{1,2}$")


def is_content_href(href: str) -> bool:
    if not href:
        return False
    low = href.lower()
    if low.startswith(("javascript:", "mailto:", "#")):
        return False
    return bool(CONTENT_HREF_RE.search(low))


def norm_text(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()


def find_date(container: Node) -> str:
    """从列表项子树中推断发布日期，返回 YYYY-MM-DD，失败返回空串。"""
    full = container.text()
    m = DATE_FULL_RE.search(full)
    if m:
        y, mo, d = m.group(1), int(m.group(2)), int(m.group(3))
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return "%s-%02d-%02d" % (y, mo, d)
    m = DATE_YM_RE.search(full)
    if m:
        y, mo = m.group(1), int(m.group(2))
        if 1 <= mo <= 12:
            for n in walk(container):
                if n.children:
                    continue
                t = norm_text(n.own_text())
                if DAY_ONLY_RE.match(t) and 1 <= int(t) <= 31:
                    return "%s-%02d-%02d" % (y, mo, int(t))
            return "%s-%02d" % (y, mo)
    return ""


def pick_title(anchor: Node, container: Node) -> str:
    t = norm_text(anchor.attrs.get("title", ""))
    if len(t) >= 4:
        return t
    # 逐级优先：h1 > h2 > h3 > h4 > h5，避免把 h4 里的摘要当成标题
    for tag in ("h1", "h2", "h3", "h4", "h5"):
        heads = [norm_text(n.text()) for n in walk(container) if n.tag == tag]
        heads = [h for h in heads if 6 <= len(h) <= 150]
        if heads:
            return max(heads, key=len)
    s = norm_text(anchor.text())
    if s:
        return s[:150]
    return norm_text(container.text())[:150]


def make_key(href_abs: str) -> str:
    m = re.search(r"(?:info|news)/(\d+)/(\d+)\.htm", href_abs, re.I)
    if m:
        return "i:%s/%s" % (m.group(1), m.group(2))
    m = re.search(r"wbnewsid=(\d+)", href_abs, re.I)
    if m:
        return "w:%s" % m.group(1)
    return "u:" + href_abs


def parse_item(container: Node, base_url: str):
    anchors = [n for n in walk(container) if n.tag == "a" and n.attrs.get("href")]
    if not anchors:
        return None
    preferred = [a for a in anchors if is_content_href(a.attrs.get("href", ""))]
    a = preferred[0] if preferred else anchors[0]
    href = urllib.parse.urljoin(base_url, a.attrs.get("href", ""))
    title = pick_title(a, container)
    if not title or len(title) < 4:
        return None
    return {
        "key": make_key(href),
        "title": title,
        "url": href,
        "date": find_date(container),
    }


def _collect_containers(root: Node):
    """返回承载列表项的容器节点集合。"""
    # 策略 A：CMS 生成的列表项 id 前缀 line_u
    cands = [n for n in walk(root) if (n.attrs.get("id", "") or "").startswith("line_u")]
    cands = [c for c in cands if any(n.tag == "a" and n.attrs.get("href") for n in walk(c))]
    if len(cands) >= 2:
        return cands

    # 策略 B：把所有「内容链接」按祖先层级聚类，取条目最多的那一层
    links = []
    for n in walk(root):
        if n.tag == "a" and is_content_href(n.attrs.get("href", "")):
            links.append(n)
    if len(links) < 2:
        return []
    best, best_size = [], 0
    for depth in range(1, 7):
        groups = {}
        for a in links:
            anc = a
            for _ in range(depth):
                if anc.parent is None:
                    break
                anc = anc.parent
            groups.setdefault(id(anc), []).append((anc, a))
        for _, members in groups.items():
            if len(members) > best_size:
                best_size = len(members)
                best = [m[1].parent if m[1].parent is not None else m[1] for m in members]
        if best_size >= 3:
            break
    return best


def extract_items(html: str, base_url: str):
    root = build_dom(html)
    containers = _collect_containers(root)
    out, seen_sig = [], set()
    for c in containers:
        it = parse_item(c, base_url)
        if not it:
            continue
        # 同一条公告常被同步到多个栏目，按 标题+日期 去重
        sig = (it["title"], it["date"])
        if sig in seen_sig:
            continue
        seen_sig.add(sig)
        out.append(it)
    return out


# ---------------------------------------------------------------------------
# 网络抓取
# ---------------------------------------------------------------------------

def _ssl_relaxed():
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def http_get(url: str, timeout: int = 25):
    """抓取页面，返回 (html_str, final_url)。失败抛异常。"""
    req = urllib.request.Request(url, headers=HEADERS)
    last = None
    for ctx in (None, _ssl_relaxed()):
        try:
            kw = {"timeout": timeout}
            if ctx is not None:
                kw["context"] = ctx
            with urllib.request.urlopen(req, **kw) as resp:
                raw = resp.read()
                return decode_html(raw, resp.headers), resp.geturl()
        except Exception as e:  # noqa: BLE001
            last = e
            msg = str(e).lower()
            retryable = isinstance(e, ssl.SSLError) or "certificate" in msg or "ssl" in msg
            if not retryable:
                break
    # http 兜底
    if url.lower().startswith("https://"):
        try:
            with urllib.request.urlopen(urllib.request.Request(
                    "http://" + url[8:], headers=HEADERS), timeout=timeout) as resp:
                return decode_html(resp.read(), resp.headers), resp.geturl()
        except Exception:
            pass
    raise last if last else RuntimeError("fetch failed")


def decode_html(data: bytes, headers=None) -> str:
    enc = None
    ct = ""
    try:
        ct = (headers.get("Content-Type") or "") if headers else ""
    except Exception:
        ct = ""
    m = re.search(r"charset=([\w\-]+)", ct, re.I)
    if m:
        enc = m.group(1)
    if not enc:
        m = re.search(rb"charset=[\"']?\s*([\w\-]+)", data[:4096], re.I)
        if m:
            enc = m.group(1).decode("ascii", "ignore")
    if not enc:
        if data[:3] == b"\xef\xbb\xbf":
            enc = "utf-8"
    cands = ([enc] if enc else []) + ["utf-8", "gb18030"]
    for c in cands:
        try:
            t = data.decode(c)
            if "\ufffd" not in t or c == "gb18030":
                return t.lstrip("\ufeff")
        except Exception:
            continue
    return data.decode("utf-8", "ignore").lstrip("\ufeff")


# ---------------------------------------------------------------------------
# 数据存取
# ---------------------------------------------------------------------------

def default_state() -> dict:
    return {
        "version": 1,
        "settings": {
            "interval_min": 30,
            "notify": True,
            "keywords": "",
            "port": DEFAULT_PORT,
            "auto_open": True,
            "notify_mode": "auto",
            "notify_channel": "auto",
            "notify_cooldown_min": 60,
            "webhook_url": "",
            "webhook_type": "auto",
            "wecom_corpid": "",
            "wecom_secret": "",
            "wecom_agentid": "",
            "wecom_touser": "@all",
            "qmsg_qq": "",
        },
        "sites": [dict(s, enabled=True, baselined=False,
                       last_check=None, last_ok=None, last_error=None,
                       last_count=None) for s in DEFAULT_SITES],
        "seen": {},
        "unread": [],
        "latest": {},
        "log": [],
    }


class Store:
    def __init__(self, path):
        self.path = path
        self.lock = threading.RLock()
        self.data = self._load()

    def _load(self):
        if os.path.exists(self.path):
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    d = json.load(f)
                base = default_state()
                base.update(d)
                base["settings"] = dict(default_state()["settings"], **d.get("settings", {}))
                return base
            except Exception:
                pass
        return default_state()

    def save(self):
        with self.lock:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=1)
            os.replace(tmp, self.path)

    def log(self, msg, level="info"):
        with self.lock:
            self.data["log"].insert(0, {"ts": time.time(), "level": level, "msg": msg})
            del self.data["log"][300:]
        print("[%s] %s" % (level.upper(), msg), flush=True)

    def site(self, sid):
        for s in self.data["sites"]:
            if s["id"] == sid:
                return s
        return None


# ---------------------------------------------------------------------------
# 通知
# ---------------------------------------------------------------------------

def _xml_escape(s: str) -> str:
    return (s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
             .replace('"', "&quot;").replace("'", "&apos;"))


LAST_NOTIFY = {"ts": None, "ok": None, "msg": "尚未推送过"}


def _tail(b, n=200) -> str:
    try:
        return (b or b"").decode("utf-8", "ignore").strip()[:n]
    except Exception:
        return ""


def format_notify(new_items):
    """把新公告列表拼成通知标题 + 正文（正文里带上站点和标题，方便一眼判断要不要看）。"""
    n = len(new_items or [])
    if n <= 0:
        return "", ""
    title = "校园新公告：%d 条" % n
    lines = []
    for it in new_items[:5]:
        t = (it.get("title") or "").strip()
        if len(t) > 38:
            t = t[:37] + "…"
        lines.append("· [%s] %s" % (it.get("site_name") or it.get("site") or "?", t))
    if n > 5:
        lines.append("…等共 %d 条，打开面板看全部" % n)
    return title, "\n".join(lines)


def notify(title: str, body: str):
    """按配置的渠道推送通知，返回 (是否有渠道成功, 汇总说明)。"""
    title = (title or "")[:120]
    body = (body or "")[:600]
    chan = NOTIFY_CHANNEL.get("v", "auto")
    parts = []
    ok = False

    if chan in ("auto", "system"):
        try:
            if sys.platform == "win32":
                o, m = _notify_windows(title, body)
            elif sys.platform == "darwin":
                o, m = _notify_macos(title, body)
            else:
                o, m = _notify_linux(title, body)
        except Exception as e:  # noqa: BLE001
            o, m = False, "异常：%s" % e
        parts.append("系统通知：" + m)
        ok = ok or o

    if chan in ("auto", "webhook"):
        o, m = _notify_webhook(title, body)
        if m != "未配置":
            parts.append("Webhook：" + m)
            ok = ok or o

    if chan == "browser" or (chan == "auto" and not ok):
        _queue_pending(title, body)
        parts.append("浏览器通知：已排队（页面打开时弹出）")
        ok = True  # 页面打开时一定会送达，不算失败

    msg = "；".join(parts) if parts else "未推送"
    LAST_NOTIFY.update(ts=time.time(), ok=ok, msg=msg)
    print("[notify] %s | %s" % ("OK" if ok else "FAIL", msg), flush=True)
    return ok, msg


def notify_diag():
    """返回通知通道的诊断信息，用于排查为什么收不到通知。"""
    import shutil
    lines = []
    termux = is_termux()
    lines.append("运行环境：%s" % ("Android（Termux）" if termux else sys.platform))
    if termux:
        tn = shutil.which("termux-notification")
        lines.append("termux-notification：%s"
                     % (tn if tn else "未安装 → pkg install -y termux-api，并安装 Termux:API App"))
        sdk = _android_sdk()
        if sdk is not None:
            if sdk >= 33:
                lines.append("Android SDK：%d（Android 13+，需给 Termux:API 通知权限）" % sdk)
            else:
                lines.append("Android SDK：%d（无需运行时通知权限，装好 Termux:API 即可）" % sdk)
        lines.append("提醒：Termux 自己会常驻一条 'Termux' 唤醒锁通知，那不是本程序发的")
    else:
        lines.append("Windows：原生 WinRT Toast，失败时回退托盘气泡；macOS：osascript；Linux：notify-send")
    lines.append("通知渠道：%s" % {"auto": "自动", "system": "仅系统通知", "webhook": "仅 Webhook",
                                 "browser": "仅浏览器"}.get(NOTIFY_CHANNEL.get("v"), "自动"))
    wu = (WEBHOOK_URL.get("v") or "").strip()
    lines.append("Webhook：%s" % (("已配置（%s）" % (WEBHOOK_TYPE.get("v") or "自动识别"))
                                 if wu else "未配置（可在设置里填，不依赖 Termux:API）"))
    if sys.platform == "win32":
        import shutil
        exe = _win_ps()
        lines.append("PowerShell：%s" % (exe or "未找到"))
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                                r"Software\Classes\AppUserModelId\%s" % WIN_AUMID):
                lines.append("AUMID 注册：已注册（%s）" % WIN_AUMID)
        except Exception:
            lines.append("AUMID 注册：未注册（将回退到 PowerShell 的 AUMID）")
        lines.append("通知方式：%s" % {"auto": "自动", "toast": "仅原生 Toast",
                                     "balloon": "仅托盘气泡"}.get(NOTIFY_MODE.get("v"), "自动"))
    last = LAST_NOTIFY
    if last["ok"] is None:
        lines.append("上次推送：%s" % last["msg"])
    else:
        lines.append("上次推送：%s（%s）" % ("成功" if last["ok"] else "失败", last["msg"]))
    return lines


def _android_sdk():
    try:
        p = subprocess.run(["getprop", "ro.build.version.sdk"],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=8)
        v = (p.stdout or b"").decode("utf-8", "ignore").strip()
        return int(v) if v.isdigit() else None
    except Exception:
        return None


# Windows 原生通知需要一个「已注册」的 AppUserModelID(AUMID)。
# 用随便起的字符串当 AppID，Windows 10/11 会静默丢弃，通知根本不会出现。
WIN_AUMID = "Campus.Watcher.Notice"
PS_FALLBACK_AUMID = (r"{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}"
                     r"\WindowsPowerShell\v1.0\powershell.exe")
NOTIFY_MODE = {"v": "auto"}  # Windows: auto / toast / balloon
NOTIFY_CHANNEL = {"v": "auto"}   # auto / system / webhook / browser
WEBHOOK_URL = {"v": ""}
WEBHOOK_TYPE = {"v": "auto"}     # auto / serverchan / json / wecom / dingtalk / feishu / wecom_app
QMSG_QQ = {"v": ""}           # Qmsg 酱：接收消息的 QQ 号
WECOM_APP = {"corpid": "", "secret": "", "agentid": "", "touser": "@all"}
_WECOM_TOKEN = {"v": None, "exp": 0}
PENDING = []                     # 待浏览器弹窗的通知（页面打开时取走）


def _wecom_token(corpid, secret):
    """取企业微信 access_token（内存缓存，有效期 2 小时）。"""
    now = time.time()
    if _WECOM_TOKEN["v"] and _WECOM_TOKEN["exp"] > now:
        return _WECOM_TOKEN["v"], ""
    url = ("https://qyapi.weixin.qq.com/cgi-bin/gettoken?corpid=%s&corpsecret=%s"
           % (urllib.parse.quote(corpid), urllib.parse.quote(secret)))
    try:
        with urllib.request.urlopen(url, timeout=15) as r:
            j = json.loads(r.read().decode("utf-8"))
        if j.get("errcode") == 0 and j.get("access_token"):
            _WECOM_TOKEN["v"] = j["access_token"]
            _WECOM_TOKEN["exp"] = now + int(j.get("expires_in", 7200)) - 300
            return _WECOM_TOKEN["v"], ""
        return None, "取 token 失败：%s（errcode=%s）" % (j.get("errmsg"), j.get("errcode"))
    except Exception as e:  # noqa: BLE001
        return None, "取 token 异常：%s" % e


def _notify_wecom_app(title, body):
    """企业微信「应用消息」：直接推到个人/成员，不需要建群。"""
    corpid = (WECOM_APP.get("corpid") or "").strip()
    secret = (WECOM_APP.get("secret") or "").strip()
    if not corpid or not secret:
        return False, "未填写企业 ID 或应用 Secret"
    token, err = _wecom_token(corpid, secret)
    if not token:
        return False, err
    try:
        agentid = int(str(WECOM_APP.get("agentid") or "0").strip() or 0)
    except ValueError:
        return False, "AgentId 必须是数字"
    if not agentid:
        return False, "未填写 AgentId"
    payload = {
        "touser": (WECOM_APP.get("touser") or "@all").strip() or "@all",
        "msgtype": "text",
        "agentid": agentid,
        "text": {"content": "%s\n%s" % (title, body)},
    }
    req = urllib.request.Request(
        "https://qyapi.weixin.qq.com/cgi-bin/message/send?access_token=%s" % token,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            j = json.loads(r.read().decode("utf-8"))
        if j.get("errcode") == 0:
            return True, "企业微信应用消息已发送"
        return False, "发送失败：%s（errcode=%s）" % (j.get("errmsg"), j.get("errcode"))
    except Exception as e:  # noqa: BLE001
        return False, "发送异常：%s" % e


def _queue_pending(title, body):
    """排队一条浏览器通知。页面轮询 /api/state 时取走并弹出。"""
    PENDING.append({"title": title, "body": body, "ts": time.time()})
    del PENDING[:-20]


def _notify_webhook(title, body):
    """Webhook 推送，不依赖 Termux:API，可真正后台到达。

    支持：
      - Server酱（https://sctapi.ftqq.com/<key>.send）→ 推到微信服务号
      - 自定义 JSON：POST {"title": ..., "body": ..., "text": ...}
    """
    url = (WEBHOOK_URL.get("v") or "").strip()
    kind = WEBHOOK_TYPE.get("v") or "auto"
    if kind == "auto":
        if "ftqq.com" in url or "sctapi" in url:
            kind = "serverchan"
        elif "qyapi.weixin.qq.com" in url:
            kind = "wecom"
        elif "oapi.dingtalk.com" in url:
            kind = "dingtalk"
        elif "open.feishu.cn" in url or "open.larksuite.com" in url:
            kind = "feishu"
        elif "qmsg.zendee.cn" in url:
            kind = "qmsg"
        else:
            kind = "json"
    if kind == "wecom_app":
        # 应用消息走企业微信 API，不需要 Webhook 地址
        return _notify_wecom_app(title, body)
    if not url:
        return False, "未配置"
    try:
        if kind == "serverchan":
            data = urllib.parse.urlencode({"title": title, "desp": body}).encode("utf-8")
            req = urllib.request.Request(url, data=data)
        elif kind == "wecom":
            # 企业微信群机器人：免费、无限额度，每分钟限 20 条
            data = json.dumps({"msgtype": "text",
                               "text": {"content": "%s\n%s" % (title, body)}},
                              ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data,
                                         headers={"Content-Type": "application/json"})
        elif kind == "dingtalk":
            data = json.dumps({"msgtype": "text",
                               "text": {"content": "%s\n%s" % (title, body)}},
                              ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data,
                                         headers={"Content-Type": "application/json"})
        elif kind == "qmsg":
            # Qmsg 酱（推 QQ）：v3 接口必须带 qq 参数；HTTP 200 也可能是失败，要看 success
            qq = (QMSG_QQ.get("v") or "").strip()
            if not qq:
                return False, "未填写接收 QQ 号"
            data = urllib.parse.urlencode(
                {"qq": qq, "msg": ("%s\n%s" % (title, body))[:1000]}).encode("utf-8")
            req = urllib.request.Request(url, data=data)
            with urllib.request.urlopen(req, timeout=15) as r:
                j = json.loads(r.read().decode("utf-8"))
            if j.get("success"):
                return True, "Qmsg 已推送（消息 ID %s）" % j.get("data")
            return False, "Qmsg 推送失败：%s" % (j.get("message") or j.get("reason"))
        elif kind == "feishu":
            data = json.dumps({"msgtype": "text",
                               "content": {"text": "%s\n%s" % (title, body)}},
                              ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(url, data=data,
                                         headers={"Content-Type": "application/json"})
        else:
            payload = json.dumps({"title": title, "body": body,
                                  "text": "%s\n%s" % (title, body)}).encode("utf-8")
            req = urllib.request.Request(
                url, data=payload,
                headers={"Content-Type": "application/json; charset=utf-8"})
        with urllib.request.urlopen(req, timeout=15) as r:
            return True, "已推送（HTTP %d）" % r.status
    except Exception as e:  # noqa: BLE001
        return False, "推送失败：%s" % e


def _win_register_aumid():
    """在 HKCU 下注册本程序的 AUMID，让 Toast 显示为「校园公告监测」。"""
    if sys.platform != "win32":
        return False
    import winreg
    try:
        path = r"Software\Classes\AppUserModelId\%s" % WIN_AUMID
        with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0, winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "DisplayName", 0, winreg.REG_SZ, "校园公告监测")
            winreg.SetValueEx(k, "IconUri", 0, winreg.REG_EXPAND_SZ,
                              r"%SystemRoot%\System32\shell32.dll,44")
            winreg.SetValueEx(k, "ShowInSettings", 0, winreg.REG_DWORD, 0)
        # Windows 可能默认关掉陌生 AUMID 的通知，这里显式打开
        with winreg.CreateKeyEx(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Notifications\Settings\%s"
                % WIN_AUMID, 0, winreg.KEY_SET_VALUE) as k2:
            winreg.SetValueEx(k2, "Enabled", 0, winreg.REG_DWORD, 1)
            winreg.SetValueEx(k2, "ShowInActionCenter", 0, winreg.REG_DWORD, 1)
        return True
    except Exception:
        return False


def _win_ps():
    import shutil
    return shutil.which("powershell") or shutil.which("pwsh")


def _win_toast(title, body):
    """WinRT Toast（Windows 原生通知）。"""
    xml = ('<toast><visual><binding template="ToastText02">'
           '<text id="1">%s</text><text id="2">%s</text>'
           '</binding></visual></toast>'
           % (_xml_escape(title), _xml_escape(body))).replace("'", "''")
    ps = (
        "$ErrorActionPreference='Stop';"
        "try{"
        "[Windows.UI.Notifications.ToastNotificationManager,Windows.UI.Notifications,ContentType=WindowsRuntime]|Out-Null;"
        "[Windows.Data.Xml.Dom.XmlDocument,Windows.Data.Xml.Dom.XmlDocument,ContentType=WindowsRuntime]|Out-Null;"
        "$x=New-Object Windows.Data.Xml.Dom.XmlDocument;"
        "$x.LoadXml('%s');"
        "$toast=New-Object Windows.UI.Notifications.ToastNotification $x;"
        "$toast.Priority=[Windows.UI.Notifications.ToastNotificationPriority]::High;"
        "$toast.Tag='campus';$toast.Group='campus';"
        "$ids=@('%s','%s');"
        "$done=$false;"
        "foreach($i in $ids){try{[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($i).Show($toast);$done=$true;break}catch{}}"
        "if($done){Write-Output 'OK'}else{Write-Output 'NO-AUMID';exit 2}"
        "}catch{Write-Output ('ERR:'+$_.Exception.Message);exit 1}"
    ) % (xml, WIN_AUMID, PS_FALLBACK_AUMID.replace("\\", "\\"))
    exe = _win_ps()
    if not exe:
        return False, "未找到 powershell / pwsh"
    try:
        p = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", ps],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        out = _tail(p.stdout)
        if p.returncode == 0 and "OK" in out:
            return True, "原生 Toast 已发送"
        return False, (_tail(p.stderr) or out or ("返回码 %d" % p.returncode))
    except subprocess.TimeoutExpired:
        return False, "PowerShell 超时"
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def _win_balloon(title, body):
    """托盘气泡兜底：不依赖 AUMID，一定能显示；进程需存活若干秒。"""
    t = title.replace("'", "''")
    b = body.replace("'", "''")
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms;"
        "Add-Type -AssemblyName System.Drawing;"
        "$n=New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon=[System.Drawing.SystemIcons]::Information;"
        "$n.BalloonTipTitle='%s';"
        "$n.BalloonTipText='%s';"
        "$n.BalloonTipIcon='Info';"
        "$n.Visible=$true;"
        "$n.ShowBalloonTip(10000);"
        "Start-Sleep -Seconds 10;"
        "$n.Dispose();"
        "Write-Output 'OK'"
    ) % (t, b)
    exe = _win_ps()
    if not exe:
        return False, "未找到 powershell / pwsh"
    try:
        p = subprocess.run([exe, "-NoProfile", "-NonInteractive", "-Command", ps],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if p.returncode == 0:
            return True, "托盘气泡已显示（约 10 秒）"
        return False, _tail(p.stderr) or ("返回码 %d" % p.returncode)
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def _notify_windows(title, body):
    mode = NOTIFY_MODE.get("v", "auto")
    if mode == "balloon":
        return _win_balloon(title, body)
    registered = _win_register_aumid()
    ok, msg = _win_toast(title, body)
    if ok:
        return True, msg + ("（AUMID 已注册）" if registered else "（用 PowerShell 的 AUMID）")
    if mode == "toast":
        return False, msg
    ok2, msg2 = _win_balloon(title, body)
    if ok2:
        return True, "托盘气泡已显示（原生 Toast 失败：%s）" % msg
    return False, "Toast：%s；气泡：%s" % (msg, msg2)


def _notify_macos(title, body):
    script = 'display notification "%s" with title "%s"' % (
        body.replace('"', '\\"'), title.replace('"', '\\"'))
    try:
        p = subprocess.run(["osascript", "-e", script],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20)
        return (p.returncode == 0), ("osascript 已发送" if p.returncode == 0
                                     else "osascript 返回码 %d %s" % (p.returncode, _tail(p.stderr)))
    except FileNotFoundError:
        return False, "未找到 osascript"
    except Exception as e:  # noqa: BLE001
        return False, str(e)


def _notify_termux(title, body):
    """Termux:API 环境下用 termux-notification 推送到 Android 通知栏。"""
    import shutil
    exe = shutil.which("termux-notification")
    if not exe:
        return False, "未找到 termux-notification"
    try:
        # 超时别设太长：Termux:API 缺失时会一直挂起，10 秒足够判断
        p = subprocess.run([exe, "--title", title, "--content", body],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10)
        if p.returncode == 0:
            return True, "termux-notification 已发送"
        return False, "返回码 %d %s" % (p.returncode, _tail(p.stderr) or _tail(p.stdout))
    except subprocess.TimeoutExpired:
        return False, ("termux-notification 超时 —— 需要安装 Termux:API App："
                       "① F-Droid 安装 Termux:API App；② pkg install -y termux-api；"
                       "③ 两者版本需一致（同为 F-Droid 源）；④ 设置→应用→Termux:API→通知 打开")
    except Exception as e:  # noqa: BLE001
        return False, "调用失败：%s" % e


def _notify_linux(title, body):
    import shutil
    ok, msg = _notify_termux(title, body)
    if ok or is_termux():
        return ok, msg
    if shutil.which("notify-send"):
        try:
            p = subprocess.run(["notify-send", title, body],
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=15)
            return (p.returncode == 0), ("notify-send 已发送" if p.returncode == 0
                                         else "notify-send 返回码 %d %s"
                                         % (p.returncode, _tail(p.stderr)))
        except Exception as e:  # noqa: BLE001
            return False, str(e)
    return False, "未找到可用的通知命令（notify-send / termux-notification）"


# ---------------------------------------------------------------------------
# 检测核心
# ---------------------------------------------------------------------------

class Watcher:
    def __init__(self, store: Store):
        self.store = store
        self.running = False
        self.last_run = None
        self.next_run = None
        self.wake = threading.Event()
        self.timer = None

    # -- 单次检测 ---------------------------------------------------------
    def check_all(self, reason="manual"):
        if self.running:
            return False
        self.running = True
        self.store.log("开始检测（%s），共 %d 个站点"
                       % ("定时" if reason == "auto" else "手动",
                          len([s for s in self.store.data["sites"] if s.get("enabled", True)])))
        t0 = time.time()
        try:
            enabled = [s for s in self.store.data["sites"] if s.get("enabled", True)]
            with ThreadPoolExecutor(max_workers=min(6, max(1, len(enabled)))) as ex:
                results = list(ex.map(self.check_site, enabled))
            new_items = []
            for r in results:
                if r:
                    new_items.extend(r)
            total_new = len(new_items)
            self.last_run = time.time()
            if total_new:
                self.store.log("检测完成：发现 %d 条新公告" % total_new, "ok")
                if self.store.data["settings"].get("notify", True):
                    cd = int(self.store.data["settings"].get("notify_cooldown_min") or 0)
                    last_ts = LAST_NOTIFY.get("ts")
                    if cd > 0 and last_ts and (time.time() - last_ts) < cd * 60:
                        self.store.log("距上次推送不足 %d 分钟，本次合并（%d 条已记入未读）"
                                       % (cd, total_new))
                    else:
                        n_title, n_body = format_notify(new_items)
                        ok, msg = notify(n_title, n_body)
                        if not ok:
                            self.store.log("通知发送失败：%s" % msg, "warn")
            else:
                self.store.log("检测完成：暂无新公告")
        finally:
            self.running = False
            self.store.save()
            self.schedule_next()
        return True

    def check_site(self, site):
        sid = site["id"]
        try:
            html, final_url = http_get(site["url"])
        except Exception as e:  # noqa: BLE001
            site["last_error"] = str(e)[:200]
            site["last_check"] = time.time()
            self.store.log("[%s] 抓取失败：%s" % (site["name"], str(e)[:120]), "error")
            return []

        items = extract_items(html, site["url"])
        if not items:
            site["last_error"] = "未解析到列表条目（页面结构可能已改版）"
            site["last_check"] = time.time()
            self.store.log("[%s] 未解析到条目" % site["name"], "warn")
            return []

        site["last_ok"] = time.time()
        site["last_check"] = time.time()
        site["last_count"] = len(items)
        site["last_error"] = None

        seen = self.store.data["seen"].setdefault(sid, {})
        first_run = not site.get("baselined")
        kws = [k.strip() for k in (self.store.data["settings"].get("keywords") or "").split(",")
               if k.strip()]
        unread_keys = {(u["site"], u["key"]) for u in self.store.data["unread"]}

        new_items = []
        for it in items:
            if it["key"] in seen:
                continue
            seen[it["key"]] = {"t": it["title"], "d": it["date"], "u": it["url"],
                               "at": time.time()}
            if first_run:
                continue
            if kws and not any(k in it["title"] for k in kws):
                continue
            if (sid, it["key"]) in unread_keys:
                continue
            new_items.append(it)

        # 控制 seen 体积
        if len(seen) > 800:
            for k, _ in sorted(seen.items(), key=lambda kv: kv[1].get("at", 0))[: len(seen) - 800]:
                seen.pop(k, None)

        self.store.data["latest"][sid] = items[:40]

        if new_items:
            for it in new_items:
                self.store.data["unread"].append({
                    "site": sid,
                    "site_name": site["name"],
                    "key": it["key"],
                    "title": it["title"],
                    "url": it["url"],
                    "date": it["date"],
                    "found": time.time(),
                })
            self.store.data["unread"] = self.store.data["unread"][-1000:]
            for it in new_items:
                self.store.log("[%s] 新公告：%s" % (site["name"], it["title"][:60]), "ok")

        if first_run:
            site["baselined"] = True
            self.store.log("[%s] 已建立基线，收录 %d 条历史条目" % (site["name"], len(items)))

        # 补上站点信息，否则通知正文里显示不出来源
        for it in new_items:
            it.setdefault("site", sid)
            it.setdefault("site_name", site["name"])
        return new_items

    # -- 定时 -------------------------------------------------------------
    def schedule_next(self):
        interval = max(1, int(self.store.data["settings"].get("interval_min", 30))) * 60
        self.next_run = time.time() + interval
        if self.timer and self.timer.is_alive():
            return
        self.timer = threading.Thread(target=self._loop, daemon=True)
        self.timer.start()

    def _loop(self):
        while True:
            interval = max(1, int(self.store.data["settings"].get("interval_min", 30))) * 60
            self.next_run = time.time() + interval
            fired = self.wake.wait(interval)
            if fired:
                self.wake.clear()
                continue
            try:
                self.check_all(reason="auto")
            except Exception as e:  # noqa: BLE001
                self.store.log("定时检测异常：%s" % e, "error")

    def trigger(self):
        self.wake.set()


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------

UI_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="theme-color" content="#ffffff">
<title>校园公告监测</title>
<style>
:root{
  --bg:#f5f6f8; --card:#fff; --bd:#e5e7eb; --bd2:#eef0f3;
  --tx:#1f2328; --mut:#6b7280; --acc:#2563eb; --acc-soft:#eff6ff;
  --ok:#16a34a; --warn:#d97706; --err:#dc2626;
}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html,body{margin:0;padding:0}
body{
  background:var(--bg);color:var(--tx);
  font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
  padding-bottom:40px;
}
.wrap{max-width:900px;margin:0 auto;padding:0 14px}
header{
  position:sticky;top:0;z-index:20;background:rgba(255,255,255,.92);
  backdrop-filter:saturate(180%) blur(10px);border-bottom:1px solid var(--bd);
}
.hd{max-width:900px;margin:0 auto;padding:12px 14px;display:flex;align-items:center;gap:12px;flex-wrap:wrap}
.logo{font-weight:700;font-size:17px;letter-spacing:.2px}
.logo span{color:var(--mut);font-weight:400;font-size:12px;margin-left:6px}
.spacer{flex:1}
.status{font-size:12px;color:var(--mut);line-height:1.5}
.status b{color:var(--tx);font-weight:600}
button{
  font:inherit;border:1px solid var(--bd);background:#fff;color:var(--tx);
  border-radius:9px;padding:8px 14px;cursor:pointer;transition:.15s;
}
button:hover{border-color:#c7cbd1;background:#fafafa}
button:active{transform:translateY(1px)}
button.pri{background:var(--acc);border-color:var(--acc);color:#fff;font-weight:600}
button.pri:hover{background:#1d4ed8;border-color:#1d4ed8}
button:disabled{opacity:.5;cursor:default}
button.sm{padding:4px 10px;font-size:13px;border-radius:7px}
button.link{border:none;background:none;color:var(--acc);padding:4px 6px;font-size:13px}
button.link:hover{background:var(--acc-soft)}
button.danger{color:var(--err);border-color:#f3c7c7}
nav{display:flex;gap:2px;border-bottom:1px solid var(--bd);background:#fff;position:sticky;top:0;z-index:10;overflow-x:auto}
nav .in{max-width:900px;margin:0 auto;display:flex;gap:2px;width:100%;padding:0 10px}
nav button{
  border:none;background:none;border-radius:0;padding:11px 14px;color:var(--mut);
  font-size:14px;border-bottom:2px solid transparent;white-space:nowrap;
}
nav button:hover{background:#f6f7f9;color:var(--tx)}
nav button.on{color:var(--acc);border-bottom-color:var(--acc);font-weight:600}
nav .badge{
  display:inline-block;min-width:18px;padding:0 5px;margin-left:5px;border-radius:9px;
  background:var(--err);color:#fff;font-size:11px;line-height:18px;text-align:center;font-weight:600;
}
main{max-width:900px;margin:0 auto;padding:14px}
.card{background:var(--card);border:1px solid var(--bd);border-radius:12px;overflow:hidden}
.sec{margin-bottom:16px}
.sec h2{font-size:13px;color:var(--mut);font-weight:600;margin:0 0 8px 2px;letter-spacing:.3px}
.item{display:flex;gap:10px;padding:12px 14px;border-bottom:1px solid var(--bd2);align-items:flex-start}
.item:last-child{border-bottom:none}
.item .body{flex:1;min-width:0}
.item .tt{display:block;color:var(--tx);text-decoration:none;font-weight:500;word-break:break-word}
.item .tt:hover{color:var(--acc)}
.item .meta{margin-top:5px;font-size:12px;color:var(--mut);display:flex;gap:8px;flex-wrap:wrap;align-items:center}
.pill{display:inline-block;padding:1px 8px;border-radius:20px;background:#f1f3f5;color:#495057;font-size:11px}
.pill.new{background:#fef2f2;color:var(--err);font-weight:600}
.pill.src{background:var(--acc-soft);color:var(--acc)}
.empty{padding:44px 16px;text-align:center;color:var(--mut);font-size:14px}
.empty b{display:block;color:var(--tx);font-size:15px;margin-bottom:6px;font-weight:600}
.row{display:flex;gap:10px;padding:11px 14px;border-bottom:1px solid var(--bd2);align-items:center;flex-wrap:wrap}
.row:last-child{border-bottom:none}
.row label{flex:0 0 92px;font-size:13px;color:var(--mut)}
.row input[type=text],.row input[type=number],.row input[type=url],select{
  flex:1;min-width:120px;font:inherit;padding:7px 10px;border:1px solid var(--bd);border-radius:8px;background:#fff;color:var(--tx);
}
.row input:focus,select:focus{outline:none;border-color:var(--acc);box-shadow:0 0 0 3px var(--acc-soft)}
.hint{font-size:12px;color:var(--mut);padding:10px 14px;background:#fafbfc;border-top:1px solid var(--bd2);line-height:1.7}
.hint code{background:#eef0f3;padding:1px 5px;border-radius:4px;font-size:11px}
.chk{display:flex;align-items:center;gap:7px;font-size:14px;cursor:pointer}
.chk input{width:16px;height:16px;accent-color:var(--acc)}
.log{font:12px/1.7 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;padding:10px 14px;border-bottom:1px solid var(--bd2);word-break:break-all}
.log .ts{color:var(--mut);margin-right:8px}
.log.ok .msg{color:var(--ok)} .log.warn .msg{color:var(--warn)} .log.error .msg{color:var(--err)}
.search{width:100%;font:inherit;padding:9px 12px;border:1px solid var(--bd);border-radius:9px;margin-bottom:12px}
.spin{display:inline-block;width:13px;height:13px;border:2px solid #cbd5e1;border-top-color:var(--acc);border-radius:50%;animation:sp .7s linear infinite;vertical-align:-2px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
@media(max-width:560px){
  .row label{flex:0 0 100%}
  .item{padding:11px 12px}
  .logo{font-size:16px}
}
</style>
</head>
<body>
<header><div class="hd">
  <div class="logo">校园公告监测<span id="ver"></span></div>
  <div class="spacer"></div>
  <div class="status" id="status">加载中…</div>
  <button class="pri" id="btnCheck">立即检测</button>
</div></header>

<nav><div class="in">
  <button data-tab="unread" class="on">未读<span class="badge" id="badge" style="display:none">0</span></button>
  <button data-tab="all">全部条目</button>
  <button data-tab="sites">站点</button>
  <button data-tab="settings">设置</button>
  <button data-tab="log">日志</button>
</div></nav>

<main>
<section id="v-unread"></section>
<section id="v-all" style="display:none"></section>
<section id="v-sites" style="display:none"></section>
<section id="v-settings" style="display:none"></section>
<section id="v-log" style="display:none"></section>
</main>

<script>
var S=null, TAB='unread', TIMER=null;

function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){
  return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function fmt(ts){if(!ts)return '—';var d=new Date(ts*1000);
  var p=function(n){return n<10?'0'+n:''+n;};
  return (d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes());}
function ago(ts){if(!ts)return '—';var s=Math.floor(Date.now()/1000-ts);
  if(s<60)return s+' 秒前'; if(s<3600)return Math.floor(s/60)+' 分钟前';
  if(s<86400)return Math.floor(s/3600)+' 小时前'; return Math.floor(s/86400)+' 天前';}

async function api(p,o){var r=await fetch(p,o);return await r.json();}
async function post(p,b){return await api(p,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(b||{})});}

function renderTab(t,force){
  var ae=document.activeElement;
  var editing = ae && (ae.tagName==='INPUT'||ae.tagName==='SELECT'||ae.tagName==='TEXTAREA')
                && ae.closest && ae.closest('#v-'+t);
  if(editing && !force) return;
  if(t==='unread')renderUnread();
  else if(t==='all')renderAll();
  else if(t==='sites')renderSites();
  else if(t==='settings')renderSettings();
  else renderLog();
}
async function refresh(force){
  try{ S=await api('/api/state'); }catch(e){ return; }
  document.getElementById('ver').textContent='v'+S.version;
  renderStatus();
  var b=document.getElementById('badge');
  if(S.unread.length>0){b.style.display='inline-block';b.textContent=S.unread.length;}else{b.style.display='none';}
  renderTab(TAB,!!force);
  flushPending();
}
function flushPending(){
  if(!S.pending_notify||!S.pending_notify.length)return;
  if(!('Notification' in window))return;
  if(Notification.permission!=='granted')return;
  S.pending_notify.forEach(function(p){
    try{ var n=new Notification(p.title,{body:p.body,tag:'campus'});
         n.onclick=function(){ window.focus(); n.close(); }; }
    catch(e){}
  });
  post('/api/notify-ack',{});
}
function renderStatus(){
  var s=S.status;
  var t='上次检测：<b>'+(s.last_run?ago(s.last_run):'尚未检测')+'</b>';
  if(s.running){t+=' · <span class="spin"></span>检测中…';}
  else if(s.next_run){var d=Math.max(0,Math.round((s.next_run-Date.now()/1000)/60));
    t+=' · 下次：'+d+' 分钟后';}
  t+=' · 站点 '+S.sites.filter(function(x){return x.enabled;}).length+'/'+S.sites.length;
  var errs=S.sites.filter(function(x){return x.last_error;}).length;
  if(errs)t+=' · <span style="color:var(--err)">'+errs+' 个异常</span>';
  document.getElementById('status').innerHTML=t;
  document.getElementById('btnCheck').disabled=s.running;
  document.getElementById('btnCheck').innerHTML=s.running?'检测中…':'立即检测';
}

function itemHtml(u,readAction){
  var h='<div class="item"><div class="body">';
  h+='<a class="tt" href="'+esc(u.url)+'" target="_blank" rel="noopener">'+esc(u.title)+'</a>';
  h+='<div class="meta">';
  h+='<span class="pill src">'+esc(u.site_name||u.site)+'</span>';
  if(u.date)h+='<span>'+esc(u.date)+'</span>';
  h+='<span>发现于 '+ago(u.found)+'</span>';
  h+='</div></div>';
  if(readAction)h+='<button class="sm" data-read="'+esc(u.site+'|'+u.key)+'">已读</button>';
  h+='</div>';
  return h;
}

function renderUnread(){
  var el=document.getElementById('v-unread');
  if(!S.unread.length){
    el.innerHTML='<div class="card"><div class="empty"><b>暂无未读公告</b>首次运行会把现有条目记为已读基线，之后新发布的公告会出现在这里。</div></div>';
    return;
  }
  var h='<div class="sec"><h2>未读公告 '+S.unread.length+' 条</h2><div class="card">';
  var list=S.unread.slice().reverse();
  for(var i=0;i<list.length;i++)h+=itemHtml(list[i],true);
  h+='</div><div style="margin-top:10px"><button class="sm" id="btnAllRead">全部标为已读</button></div></div>';
  el.innerHTML=h;
}

var ALLQ='';
function renderAll(){
  var el=document.getElementById('v-all');
  var h='<div class="sec"><h2>各站点最新条目</h2>';
  h+='<input class="search" id="q" placeholder="搜索标题 / 站点…" value="'+esc(ALLQ)+'">';
  var blocks='';
  S.sites.forEach(function(s){
    var items=S.latest[s.id]||[];
    if(!items.length)return;
    var rows='';
    items.forEach(function(it){
      var unread=S.unread.some(function(u){return u.site===s.id&&u.key===it.key;});
      rows+='<div class="item" data-t="'+esc(it.title)+'" data-s="'+esc(s.name)+'"><div class="body">'
        +'<a class="tt" href="'+esc(it.url)+'" target="_blank" rel="noopener">'+esc(it.title)+'</a>'
        +'<div class="meta"><span class="pill src">'+esc(s.name)+'</span>'
        +(it.date?'<span>'+esc(it.date)+'</span>':'')
        +(unread?'<span class="pill new">未读</span>':'')+'</div></div></div>';
    });
    if(rows)blocks+='<div class="card" style="margin-bottom:10px">'+rows+'</div>';
  });
  h+= blocks || '<div class="card"><div class="empty">还没有抓取记录，点「立即检测」试试。</div></div>';
  h+='</div>';
  el.innerHTML=h;
  var q=document.getElementById('q');
  if(q) q.oninput=function(){ ALLQ=this.value; applyFilter(); };
  applyFilter();
}
function applyFilter(){
  var q=(ALLQ||'').trim();
  document.querySelectorAll('#v-all .item').forEach(function(n){
    var ok = !q || n.dataset.t.indexOf(q)>=0 || n.dataset.s.indexOf(q)>=0;
    n.style.display = ok ? '' : 'none';
  });
}

function renderSites(){
  var el=document.getElementById('v-sites');
  var h='<div class="sec"><h2>监听站点</h2><div class="card">';
  S.sites.forEach(function(s){
    h+='<div class="row">';
    h+='<label>名称</label><input type="text" value="'+esc(s.name)+'" data-f="name" data-id="'+esc(s.id)+'">';
    h+='<label style="flex:0 0 auto">网址</label><input type="text" value="'+esc(s.url)+'" data-f="url" data-id="'+esc(s.id)+'">';
    h+='<label class="chk" style="flex:0 0 auto"><input type="checkbox" data-f="enabled" data-id="'+esc(s.id)+'"'+(s.enabled?' checked':'')+'>启用</label>';
    h+='<button class="sm danger" data-del="'+esc(s.id)+'">删除</button>';
    h+='</div>';
    h+='<div class="hint">'+esc(s.id)+' · '+(s.last_error?('<span style="color:var(--err)">'+esc(s.last_error)+'</span>'):('上次成功 '+fmt(s.last_ok)+' · 收录 '+(s.last_count==null?'—':s.last_count)+' 条'+(s.baselined?'':' · 尚未建立基线')))+'</div>';
  });
  h+='</div>';
  h+='<div style="margin-top:10px;display:flex;gap:8px">'
   +'<button class="sm" id="btnAdd">添加站点</button>'
   +'<button class="sm" id="btnRebase">重置基线（全部条目标记为已读）</button></div>';
  h+='<div class="hint" style="margin-top:10px;border:1px solid var(--bd);border-radius:10px">'
   +'修改名称或网址后点击右侧「保存站点改动」生效。列表解析使用通用规则：优先识别 CMS 的 <code>line_u*</code> 列表项，'
   +'否则按「内容链接聚类」自动推断，改版后通常无需手动调整。</div>';
  h+='<div style="margin-top:8px"><button class="sm" id="btnSaveSites">保存站点改动</button></div>';
  h+='</div>';
  el.innerHTML=h;
}

function renderSettings(){
  var st=S.settings;
  var el=document.getElementById('v-settings');
  var h='<div class="sec"><h2>检测设置</h2><div class="card">';
  h+='<div class="row"><label>轮询间隔</label><select id="iv">';
  [5,10,15,30,60,120,240].forEach(function(m){
    h+='<option value="'+m+'"'+(st.interval_min==m?' selected':'')+'>每 '+m+' 分钟</option>';});
  h+='</select></div>';
  h+='<div class="row"><label>系统通知</label><label class="chk"><input type="checkbox" id="nf"'+(st.notify?' checked':'')+'>发现新公告时推送系统通知</label></div>';
  h+='<div class="row"><label>通知渠道</label><select id="nc">';
  var nc=st.notify_channel||'auto';
  [['auto','自动（系统通知→Webhook→浏览器）'],['system','仅系统通知（Termux:API / WinRT）'],['webhook','仅 Webhook 推送'],['browser','仅浏览器通知']].forEach(function(o){
    h+='<option value="'+o[0]+'"'+(nc===o[0]?' selected':'')+'>'+o[1]+'</option>';});
  h+='</select></div>';
  h+='<div class="row"><label>Webhook</label><input type="text" id="wh" value="'+esc(st.webhook_url||'')+'" placeholder="粘贴推送地址，如企业微信/钉钉机器人或 Server酱"></div>';
  h+='<div class="row"><label>接口类型</label><select id="wt">';
  var wt=st.webhook_type||'auto';
  [['auto','自动识别（推荐）'],['wecom','企业微信群机器人（发到群）'],['wecom_app','企业微信应用消息（发到个人）'],['dingtalk','钉钉机器人'],['feishu','飞书机器人'],['qmsg','Qmsg酱（推到 QQ，免费 30 条/天）'],['serverchan','Server酱'],['json','自定义 JSON']].forEach(function(o){
    h+='<option value="'+o[0]+'"'+(wt===o[0]?' selected':'')+'>'+o[1]+'</option>';});
  h+='</select></div>';
  h+='<div class="hint" style="border:1px solid var(--bd);border-radius:10px;margin:8px 14px">'
   +'选「企业微信应用消息」时不需要填上面的地址，改填下面四项：'
   +'<b>企业ID</b>（我的企业→企业信息）、<b>AgentId + Secret</b>（应用管理→自建应用）、'
   +'<b>成员账号</b>（多人用 | 分隔，填 @all 表示全员）。</div>';
  h+='<div class="row"><label>接收 QQ 号</label><input type="text" id="qq" value="'+esc(st.qmsg_qq||'')+'" placeholder="仅 Qmsg 酱需要，如 12345678" style="max-width:220px"></div>';
  h+='<div class="row"><label>企业ID</label><input type="text" id="wc" value="'+esc(st.wecom_corpid||'')+'" placeholder="CorpID，如 ww1234abcd"></div>';
  h+='<div class="row"><label>应用Secret</label><input type="text" id="ws" value="'+esc(st.wecom_secret||'')+'" placeholder="自建应用的 Secret"></div>';
  h+='<div class="row"><label>AgentId</label><input type="text" id="wa" value="'+esc(st.wecom_agentid||'')+'" placeholder="如 1000002" style="max-width:160px">'
   +'<label style="flex:0 0 auto;margin-left:10px">成员</label><input type="text" id="wu" value="'+esc(st.wecom_touser||'@all')+'" placeholder="@all 或 ZhangSan" style="max-width:180px"></div>';
  h+='<div class="row"><label>通知方式</label><select id="nm">';
  var nm=st.notify_mode||'auto';
  [['auto','自动（原生通知，失败则转托盘气泡）'],['toast','仅原生通知 Toast'],['balloon','仅托盘气泡']].forEach(function(o){
    h+='<option value="'+o[0]+'"'+(nm===o[0]?' selected':'')+'>'+o[1]+'</option>';});
  h+='</select></div>';
  h+='<div class="row"><label>推送冷却</label><input type="number" id="cd" value="'+esc(st.notify_cooldown_min==null?60:st.notify_cooldown_min)+'" style="max-width:110px"><span style="font-size:12px;color:var(--mut)">分钟内不再重复推送（未读照常记录），0=不限制</span></div>';
  h+='<div class="row"><label>关键词过滤</label><input type="text" id="kw" value="'+esc(st.keywords)+'" placeholder="留空=全部；多个用逗号分隔，如：推免,竞赛"></div>';
  h+='<div class="row"><label>服务端口</label><input type="number" id="pt" value="'+esc(st.port)+'"><span style="font-size:12px;color:var(--mut)">改动后需重启</span></div>';
  h+='</div><div style="margin-top:10px;display:flex;gap:8px;flex-wrap:wrap">'
   +'<button class="sm pri" id="btnSaveSet">保存设置</button>'
   +'<button class="sm" id="btnExport">导出数据</button>'
   +'<button class="sm" id="btnNotifyTest">测试通知</button>'
   +'<button class="sm" id="btnPerm">开启浏览器通知权限</button>'
   +'</div></div>';

  h+='<div class="sec"><h2>关于</h2><div class="card"><div class="hint" style="border-top:none">'
   +'本程序在本机运行，抓取请求直接由你的设备发出，数据只保存在 <code>data.json</code>，不上传任何服务器。<br>'
   +'定时检测依赖本程序持续运行：Windows 保持窗口/后台进程，Android(Termux) 保持会话常驻；页面打开时也会自动补检。<br>'
   +'如需跨设备同步，用「导出数据」把 data.json 复制到另一台设备即可。'
   +'</div></div></div>';
  el.innerHTML=h;
}

function renderLog(){
  var el=document.getElementById('v-log');
  var h='<div class="sec"><h2>运行日志（最新 100 条）</h2><div class="card">';
  if(!S.log.length)h+='<div class="empty">暂无日志</div>';
  S.log.slice(0,100).forEach(function(l){
    h+='<div class="log '+esc(l.level)+'"><span class="ts">'+fmt(l.ts)+'</span><span class="msg">'+esc(l.msg)+'</span></div>';});
  h+='</div></div>';
  el.innerHTML=h;
}

document.querySelector('nav').addEventListener('click',function(e){
  var b=e.target.closest('button[data-tab]'); if(!b)return;
  TAB=b.dataset.tab;
  document.querySelectorAll('nav button').forEach(function(x){x.classList.toggle('on',x===b);});
  ['unread','all','sites','settings','log'].forEach(function(t){
    document.getElementById('v-'+t).style.display=(t===TAB)?'':'none';});
  renderTab(TAB,true);
});

document.addEventListener('click',async function(e){
  var t=e.target;
  if(t.id==='btnCheck'){ t.disabled=true; t.innerHTML='<span class="spin"></span>检测中…';
    await post('/api/check',{}); await refresh(true); return; }
  var r=t.dataset&&t.dataset.read;
  if(r){ var p=r.split('|'); await post('/api/read',{site:p[0],key:p.slice(1).join('|')}); await refresh(true); return; }
  if(t.id==='btnAllRead'){ await post('/api/read',{all:true}); await refresh(true); return; }
  if(t.id==='btnSaveSet'){
    var iv=parseInt(document.getElementById('iv').value,10);
    await post('/api/settings',{interval_min:iv,
      notify:document.getElementById('nf').checked,
      notify_mode:document.getElementById('nm').value,
      notify_channel:document.getElementById('nc').value,
      webhook_url:document.getElementById('wh').value,
      webhook_type:document.getElementById('wt').value,
      wecom_corpid:document.getElementById('wc').value,
      wecom_secret:document.getElementById('ws').value,
      wecom_agentid:document.getElementById('wa').value,
      wecom_touser:document.getElementById('wu').value||'@all',
      qmsg_qq:document.getElementById('qq').value,
      notify_cooldown_min:parseInt(document.getElementById('cd').value,10)||0,
      keywords:document.getElementById('kw').value,
      port:parseInt(document.getElementById('pt').value,10)});
    await refresh(true); alert('设置已保存'); return; }
  if(t.id==='btnNotifyTest'){ var r=await post('/api/test-notify',{});
    alert((r.ok?'通知已送达':'通知未送达')+'\n'+r.msg+'\n\n'+(r.detail||[]).join('\n'));
    await refresh(true); return; }
  if(t.id==='btnExport'){ location.href='/api/export'; return; }
  if(t.id==='btnPerm'){ if(!('Notification' in window)){alert('此浏览器不支持通知');return;}
    var pp=await Notification.requestPermission();
    alert('浏览器通知权限：'+pp+(pp==='granted'?'（页面打开时会弹出通知）':'（若被拒绝，需在浏览器站点设置里重新允许）')); return; }
  if(t.id==='btnAdd'){
    var n=prompt('站点名称'); if(!n)return;
    var u=prompt('列表页网址'); if(!u)return;
    await post('/api/sites',{action:'add',name:n,url:u}); await refresh(true); return; }
  if(t.id==='btnSaveSites'){
    var sites=S.sites.map(function(s){return {id:s.id,name:s.name,url:s.url,enabled:s.enabled};});
    var changed=false;
    document.querySelectorAll('[data-f]').forEach(function(inp){
      var id=inp.dataset.id,f=inp.dataset.f,s=sites.find(function(x){return x.id===id;});
      if(!s)return;
      if(f==='enabled'){ if(s.enabled!==inp.checked){s.enabled=inp.checked;changed=true;} }
      else { if(s[f]!==inp.value){s[f]=inp.value;changed=true;} }
    });
    if(!changed){alert('没有改动');return;}
    await post('/api/sites',{action:'save',sites:sites}); await refresh(true); alert('站点已保存'); return; }
  if(t.dataset&&t.dataset.del){
    if(!confirm('删除站点「'+t.dataset.del+'」？'))return;
    await post('/api/sites',{action:'del',id:t.dataset.del}); await refresh(true); return; }
  if(t.id==='btnRebase'){ if(!confirm('把当前所有条目重新标记为已读基线？'))return;
    await post('/api/rebase',{}); await refresh(true); return; }
});

document.addEventListener('change',function(e){
  var inp=e.target; if(!inp.dataset||!inp.dataset.f)return;
  var s=S.sites.find(function(x){return x.id===inp.dataset.id;}); if(!s)return;
  if(inp.dataset.f==='enabled')s.enabled=inp.checked; else s[inp.dataset.f]=inp.value;
});

(async function init(){ await refresh(true); setInterval(function(){ refresh(false); },8000); })();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    watcher: Watcher
    store: Store

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    # -- helpers
    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    # -- routes
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            self._send(200, UI_HTML, "text/html; charset=utf-8")
        elif path == "/api/state":
            d = self.store.data
            self._json({
                "version": APP_VERSION,
                "status": {"running": self.watcher.running,
                           "last_run": self.watcher.last_run,
                           "next_run": self.watcher.next_run},
                "sites": d["sites"],
                "unread": d["unread"],
                "latest": d["latest"],
                "settings": d["settings"],
                "pending_notify": PENDING,
                "log": d["log"],
            })
        elif path == "/api/export":
            body = json.dumps(self.store.data, ensure_ascii=False, indent=1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Disposition", 'attachment; filename="campus_watcher_data.json"')
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        b = self._body()
        try:
            if path == "/api/check":
                if not self.watcher.running:
                    threading.Thread(target=self.watcher.check_all,
                                     kwargs={"reason": "manual"}, daemon=True).start()
                self._json({"ok": True})
            elif path == "/api/read":
                d = self.store.data
                if b.get("all"):
                    d["unread"] = []
                else:
                    d["unread"] = [u for u in d["unread"]
                                   if not (u["site"] == b.get("site") and u["key"] == b.get("key"))]
                self.store.save()
                self._json({"ok": True})
            elif path == "/api/rebase":
                d = self.store.data
                d["unread"] = []
                for s in d["sites"]:
                    s["baselined"] = False
                self.store.save()
                threading.Thread(target=self.watcher.check_all,
                                 kwargs={"reason": "manual"}, daemon=True).start()
                self._json({"ok": True})
            elif path == "/api/settings":
                d = self.store.data["settings"]
                for k in ("interval_min", "notify", "keywords", "port", "auto_open",
                          "notify_mode", "notify_channel", "webhook_url", "webhook_type",
                          "notify_cooldown_min", "wecom_corpid", "wecom_secret",
                          "wecom_agentid", "wecom_touser", "qmsg_qq"):
                    if k in b:
                        d[k] = b[k]
                if "notify_mode" in b:
                    NOTIFY_MODE["v"] = b["notify_mode"]
                for k, g in (("notify_channel", NOTIFY_CHANNEL),
                             ("webhook_url", WEBHOOK_URL),
                             ("webhook_type", WEBHOOK_TYPE)):
                    if k in b:
                        g["v"] = b[k]
                for k in ("corpid", "secret", "agentid", "touser"):
                    if "wecom_" + k in b:
                        WECOM_APP[k] = b["wecom_" + k]
                if "qmsg_qq" in b:
                    QMSG_QQ["v"] = b["qmsg_qq"]
                self.store.save()
                self.watcher.schedule_next()
                self._json({"ok": True})
            elif path == "/api/sites":
                act = b.get("action")
                sites = self.store.data["sites"]
                if act == "add":
                    sid = re.sub(r"[^a-z0-9]", "", (b.get("name") or "site").lower())[:12] or "site"
                    base = sid
                    i = 2
                    while self.store.site(sid):
                        sid = base + str(i)
                        i += 1
                    sites.append({"id": sid, "name": b.get("name") or sid,
                                  "url": b.get("url"), "enabled": True, "baselined": False,
                                  "last_check": None, "last_ok": None,
                                  "last_error": None, "last_count": None})
                elif act == "del":
                    self.store.data["sites"] = [s for s in sites if s["id"] != b.get("id")]
                    self.store.data["unread"] = [u for u in self.store.data["unread"]
                                                 if u["site"] != b.get("id")]
                elif act == "save":
                    for upd in b.get("sites") or []:
                        s = self.store.site(upd.get("id"))
                        if not s:
                            continue
                        for k in ("name", "url", "enabled"):
                            if k in upd:
                                s[k] = upd[k]
                self.store.save()
                self._json({"ok": True})
            elif path == "/api/test-notify":
                ok, msg = notify("校园公告监测", "这是一条测试通知，说明通知通道可用。")
                self.store.log("测试通知：%s（%s）" % ("成功" if ok else "失败", msg),
                               "ok" if ok else "warn")
                self._json({"ok": ok, "msg": msg, "detail": notify_diag()})
            elif path == "/api/notify-ack":
                PENDING.clear()
                self._json({"ok": True})
            else:
                self._json({"error": "not found"}, 404)
        except Exception as e:  # noqa: BLE001
            self._json({"ok": False, "error": str(e)}, 500)


def is_termux() -> bool:
    """判断是否在 Android Termux 环境中运行。"""
    if os.environ.get("TERMUX_VERSION"):
        return True
    prefix = os.environ.get("PREFIX", "")
    if prefix.startswith("/data/data/com.termux"):
        return True
    return os.path.isdir("/data/data/com.termux/files/usr")


def open_url(url: str) -> bool:
    """打开浏览器。Termux 下用 termux-open-url，其余走 webbrowser。"""
    if is_termux():
        import shutil
        exe = shutil.which("termux-open-url") or shutil.which("termux-open")
        if exe:
            try:
                args = [exe, url] if exe.endswith("termux-open-url") else [exe, url]
                subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return True
            except Exception:
                pass
    try:
        return bool(webbrowser.open(url))
    except Exception:
        return False


def make_server(store: Store, watcher: Watcher, port: int):
    cls = type("H", (Handler,), {"store": store, "watcher": watcher})
    for p in [port] + list(range(port + 1, port + 20)):
        try:
            return ThreadingHTTPServer(("127.0.0.1", p), cls), p
        except OSError:
            continue
    raise RuntimeError("端口 %d~%d 都被占用" % (port, port + 19))


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main():
    ap = argparse.ArgumentParser(description="示例大学公告监测器")
    ap.add_argument("--port", type=int, default=None, help="Web 服务端口")
    ap.add_argument("--once", action="store_true", help="只检测一次并打印结果")
    ap.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    ap.add_argument("--interval", type=int, default=None, help="覆盖轮询间隔（分钟）")
    ap.add_argument("--version", action="version",
                    version="%s %s" % (APP_NAME, APP_VERSION))
    args = ap.parse_args()

    store = Store(DATA_FILE)
    if args.interval:
        store.data["settings"]["interval_min"] = args.interval
    if args.port:
        store.data["settings"]["port"] = args.port
    NOTIFY_MODE["v"] = store.data["settings"].get("notify_mode", "auto")
    NOTIFY_CHANNEL["v"] = store.data["settings"].get("notify_channel", "auto")
    WEBHOOK_URL["v"] = store.data["settings"].get("webhook_url", "")
    WEBHOOK_TYPE["v"] = store.data["settings"].get("webhook_type", "auto")
    for k in ("corpid", "secret", "agentid", "touser"):
        WECOM_APP[k] = store.data["settings"].get("wecom_" + k, "") or (WECOM_APP[k])
    QMSG_QQ["v"] = store.data["settings"].get("qmsg_qq", "") or ""
    store.log("数据文件：%s" % DATA_FILE)

    watcher = Watcher(store)

    if args.once:
        watcher.check_all(reason="manual")
        unread = store.data["unread"]
        print("\n" + "=" * 60)
        for s in store.data["sites"]:
            if not s.get("enabled", True):
                continue
            flag = "OK  " if not s.get("last_error") else "FAIL"
            print("[%s] %-20s 条目=%-4s %s" %
                  (flag, s["name"], s.get("last_count"), s.get("last_error") or ""))
        print("-" * 60)
        print("本次未读：%d 条" % len(unread))
        for u in unread:
            print("  * [%s] %s (%s)\n    %s" % (u["site_name"], u["title"], u["date"], u["url"]))
        print("=" * 60)
        store.save()
        return 0

    port = int(store.data["settings"].get("port") or DEFAULT_PORT)
    httpd, port = make_server(store, watcher, port)
    if port != store.data["settings"].get("port"):
        store.data["settings"]["port"] = port
        store.save()

    url = "http://127.0.0.1:%d/" % port
    print("=" * 58)
    print("  校园公告监测器已启动")
    print("  管理界面：%s" % url)
    print("  数据文件：%s" % DATA_FILE)
    if is_termux():
        print("  Android 提示：请保持 Termux 在前台/锁定后台，锁屏后被清理会导致轮询暂停")
        print("  停止程序：Ctrl+C")
    else:
        print("  关闭此窗口即可停止程序")
    print("=" * 58, flush=True)

    watcher.schedule_next()
    # 启动后若有站点尚无基线，或距上次检测已超过间隔，则补检一次
    need = (not store.data["seen"]) or any(
        not s.get("baselined") for s in store.data["sites"] if s.get("enabled", True))
    last = watcher.last_run
    if need or last is None or (time.time() - last) > store.data["settings"]["interval_min"] * 60:
        threading.Thread(target=watcher.check_all, kwargs={"reason": "manual"}, daemon=True).start()

    if not args.no_browser and store.data["settings"].get("auto_open", True):
        if not open_url(url):
            print("无法自动打开浏览器，请手动访问：%s" % url, flush=True)

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出。")
    finally:
        store.save()
    return 0


if __name__ == "__main__":
    sys.exit(main())
