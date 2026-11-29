#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""wxradar — 微信公众号推文雷达（纯标准库，跨平台）

一条命令把「公众号有没有发新推文」变成：拉取 → 去重 → 抓正文 → 摘要 → 看板/通知。

常用：
  wxradar.py init                     初始化 config.json + data/
  wxradar.py doctor                   体检：每个号的数据源通不通
  wxradar.py discover                 用搜狗补 openid / biz
  wxradar.py fetch                    抓一轮，写入 store.json / feed.json
  wxradar.py digest [--json]          打印未读推文摘要（给智能体读）
  wxradar.py digest --ack             打印并把它们标记为已读
  wxradar.py watch --interval 300     循环抓取 + 打印 + 通知
  wxradar.py serve --port 8765        起本地看板（手机同局域网可看）
  wxradar.py article <url|id>         单篇正文 + 摘要
  wxradar.py from-html page.html      解析浏览器保存下来的页面（离线兜底）
  wxradar.py selftest                 离线自检（不需要网络）

设计原则：数据源可插拔。accounts[].source 指定，或按 source_order 自动探测。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import html as htmllib
import json
import os
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

VERSION = "1.0.0"
UA_MOBILE = ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
             "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36")
UA_DESKTOP = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# 微信 PC 客户端自己的 UA（mp 的 profile_ext 只认这个，普通浏览器 UA 会被踢去验证页）
MP_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
         "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 NetType/WIFI "
         "MicroMessenger/7.0.20.1781(0x6700143B) WindowsWechat(0x63090a13) "
         "UnifiedPCWindowsWechat(0xf254200d) XWEB/26134")
CST = timezone(timedelta(hours=8))

SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = SKILL_DIR / "config.json"
DEFAULT_DATA = SKILL_DIR / "data"

VERBOSE = False


# --------------------------------------------------------------------------
# 基础工具
# --------------------------------------------------------------------------
def log(*a):
    print(*a, file=sys.stderr)


def vlog(*a):
    if VERBOSE:
        log(*a)


def now():
    return datetime.now(CST)


def iso(dt=None):
    return (dt or now()).isoformat(timespec="seconds")


def load_json(path: Path, default):
    try:
        # utf-8-sig：记事本/PowerShell 存的带 BOM 的 json 也能读
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception as e:  # 坏文件不致命，但要喊一声
        log(f"! 读取 {path} 失败：{e}（用默认值继续）")
        return default


def save_json(path: Path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def sha1(s: str) -> str:
    return hashlib.sha1(s.encode("utf-8", "ignore")).hexdigest()


def strip_html(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = re.sub(r"(?is)</(p|div|li|h\d|tr|section)>", "\n", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    s = htmllib.unescape(s)
    s = s.replace("\u00a0", " ").replace("\u3000", " ")
    s = re.sub(r"[ \t\r\f\v]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


def clip(s: str, n: int) -> str:
    s = (s or "").strip()
    return s if len(s) <= n else s[: n - 1].rstrip() + "…"


def norm_key(url: str, title: str = "") -> str:
    """去重键：优先 __biz+mid+idx，其次去掉跟踪参数的 URL，最后标题兜底。"""
    if url:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
        if "mid" in q and ("__biz" in q or "biz" in q):
            return f"{q.get('__biz', q.get('biz'))[0]}:{q['mid'][0]}:{q.get('idx', ['1'])[0]}"
        m = re.search(r"/s/([A-Za-z0-9_-]{6,})", url)
        if m:
            return "s:" + m.group(1)
        clean = re.sub(r"[?&](from|isappinstalled|scene|subscene|clicktime|enterid|chksm|sessionid)=[^&]*", "", url)
        return "u:" + sha1(clean)
    return "t:" + sha1(title)


def parse_any_time(v) -> str:
    """把 时间戳 / '2024-01-05' / '3天前' 统一成 ISO（本地时区 CST）。"""
    if v is None or v == "":
        return ""
    if isinstance(v, (int, float)) or (isinstance(v, str) and v.isdigit()):
        ts = int(v)
        if ts > 10**12:
            ts //= 1000
        try:
            return datetime.fromtimestamp(ts, CST).isoformat(timespec="seconds")
        except Exception:
            return ""
    s = str(v).strip()
    m = re.match(r"^(\d+)\s*天前", s)
    if m:
        return (now() - timedelta(days=int(m.group(1)))).isoformat(timespec="seconds")
    m = re.match(r"^(\d+)\s*(小时|分钟)前", s)
    if m:
        delta = timedelta(hours=int(m.group(1))) if m.group(2) == "小时" else timedelta(minutes=int(m.group(1)))
        return (now() - delta).isoformat(timespec="seconds")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ",
                "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d", "%Y/%m/%d %H:%M", "%Y/%m/%d",
                "%Y年%m月%d日 %H:%M", "%Y年%m月%d日", "%a, %d %b %Y %H:%M:%S %z",
                "%a, %d %b %Y %H:%M:%S %Z"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=CST)
            return dt.astimezone(CST).isoformat(timespec="seconds")
        except ValueError:
            continue
    return ""


# --------------------------------------------------------------------------
# 微信客户端（Windows，截图 + Windows.Media.Ocr）
# --------------------------------------------------------------------------
WEIXIN_TIME_RE = re.compile(
    r"(\d+\s*(?:分钟|小时|天)前|昨天(?:\s*\S{0,8})?|星期[一二三四五六日天]|前天|"
    r"\d{1,2}\s*[/／]\s*\d{1,2})")


def _norm_ocr(s: str) -> str:
    """OCR 出来的字之间常带空格，去掉空白再比对。"""
    s = re.sub(r"\s+", "", s or "")
    return s.strip("．.·。…“”\"'|")


def parse_weixin_time(t: str) -> str:
    """'23 小时前' / '11／22' / '昨天 20:31' / '星期二' → ISO。"""
    t = _norm_ocr(t).replace("：", ":")
    if not t:
        return ""
    m = re.match(r"^(\d{1,2})[/／](\d{1,2})$", t)
    if m:
        n = now()
        try:
            dt = n.replace(month=int(m.group(1)), day=int(m.group(2)),
                           hour=0, minute=0, second=0, microsecond=0)
        except ValueError:
            return ""
        if dt > n + timedelta(days=1):
            try:
                dt = dt.replace(year=dt.year - 1)
            except ValueError:
                return ""
        return dt.isoformat(timespec="seconds")
    if t.startswith("前天"):
        return (now() - timedelta(days=2)).isoformat(timespec="seconds")
    if t.startswith("昨天"):
        return (now() - timedelta(days=1)).isoformat(timespec="seconds")
    m = re.match(r"^星期([一二三四五六日天])$", t)
    if m:
        idx = "一二三四五六日".find(m.group(1))  # 周一=0
        if m.group(1) in ("天", "日"):
            idx = 6
        back = (now().weekday() - idx) % 7 or 7
        return (now() - timedelta(days=back)).isoformat(timespec="seconds")
    return parse_any_time(t)


def _match_account(txt: str, names: list[str]) -> str:
    """OCR 的号名可能被截断/尾字识别坏，按前缀最长匹配。"""
    if len(txt) < 3:
        return ""
    for n in names:  # names 已按长度降序
        if txt == n or txt.startswith(n):
            return n
        if len(n) >= 5 and len(txt) >= 4 and txt[:4] == n[:4]:
            return n
        # 「中国民航大学」不能当成「中国民航大学教务处」：只差 2 个字以内才算同一号
        if len(txt) >= 4 and n.startswith(txt) and len(txt) >= len(n) - 2:
            return n
    return ""


def parse_weixin_cards(lines: list[dict], wanted: list[str]) -> list[dict]:
    """OCR 行 → 推文卡片。

    微信「公众号」页面一张卡的结构（像素行）：
      号名(y)   ……     时间(同一行右侧)
      标题(y+30~45，字号更大)
      其它小字（几个朋友看过 等，字号小，过滤掉）
    """
    ls = [dict(text=l.get("text", ""), x=int(l.get("x", 0)), y=int(l.get("y", 0)),
               w=int(l.get("w", 0)), h=int(l.get("h", 0))) for l in lines]
    ls.sort(key=lambda l: (l["y"], l["x"]))
    names = sorted({_norm_ocr(n) for n in wanted if _norm_ocr(n)}, key=len, reverse=True)
    # 「常看的号」是公众号面板的表头：它右边的区域才是推文卡片流，
    # 左边是会话列表（第一行也是「号名：标题…」，不排掉会误判成一整张卡）
    panel_x0 = 0
    panel_y0 = 0
    for l in ls:
        if _norm_ocr(l["text"]) in ("常看的号", "常看的號"):
            panel_x0 = max(0, l["x"] - 40)
            panel_y0 = l["y"]
            break
    if not panel_x0:
        return []          # 没有「常看的号」锚点，说明当前不在「公众号」信息流，交给主页解析器
    out: list[dict] = []
    for i, l in enumerate(ls):
        txt = _norm_ocr(l["text"])
        if panel_x0 and l["x"] < panel_x0:
            continue
        if "：" in l["text"] or ":" in l["text"]:
            continue  # 会话列表的「号名：预览」不是卡片头
        acct = _match_account(txt, names)
        if not acct:
            continue
        # 时间：同一水平带、明显靠右
        stamp = ""
        for l2 in ls:
            if abs(l2["y"] - l["y"]) > 24:
                continue
            if l2["x"] < l["x"] + 150:
                continue
            m = WEIXIN_TIME_RE.search(_norm_ocr(l2["text"]))
            if m:
                stamp = m.group(1)
                break
        # 标题：往下 25~95px，左边对齐，字号比说明文字大
        parts: list[str] = []
        for l2 in ls[i + 1:]:
            dy = l2["y"] - l["y"]
            if dy < 24:
                continue
            if dy > 95:
                break
            if abs(l2["x"] - l["x"]) > 80:
                continue
            if l2["h"] < 18:
                continue
            t2 = _norm_ocr(l2["text"])
            if not t2 or WEIXIN_TIME_RE.fullmatch(t2):
                continue
            parts.append(t2)
            if len("".join(parts)) >= 12:
                break
        title = _norm_ocr("".join(parts))
        if len(title) < 4:
            continue
        out.append({
            "title": title,
            "account": acct,
            "url": "",
            "published": parse_weixin_time(stamp),
            "digest": "",
            "kind": "weixin-card",
        })
    seen = set()
    uniq = []
    for a in out:
        k = (a["account"], a["title"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(a)
    return uniq


PROFILE_DATE_RE = re.compile(
    r"^(置顶|昨天|前天|星期[一二三四五六日天]|\d{1,2}月\d{1,2}日|\d{4}年\d{1,2}月\d{1,2}日)$")
PROFILE_NOISE = {"已关注", "私信", "全部", "贴图", "文章", "视频号", "展开", "更多"}


def parse_weixin_profile(lines: list[dict], wanted: list[str]) -> list[dict]:
    """微信「公众号主页」→ 文章列表。

    版面（右栏）：
      号名(大字) → 认证主体名 → 简介 → 数字行 → 已关注/私信 → tab 行(全部 贴图 文章 视频号)
      → 合集 chips → 「置顶」/「昨天」/「3月5日」这样的日期分组 → 每篇：封面、标题(大字)、阅读 xx 赞 xx
    日期分组那行 OCR 经常认不出来（「昨天」被吃成「、01」），认不出就按 published=None 记，
    新不新靠 store 里的标题去重判断。
    """
    ls = [dict(text=l.get("text", ""), x=int(l.get("x", 0)), y=int(l.get("y", 0)),
               w=int(l.get("w", 0)), h=int(l.get("h", 0))) for l in lines]
    if not ls:
        return []
    right = max(l["x"] + l["w"] for l in ls)
    pane = [l for l in ls if l["x"] > right * 0.58]
    if not pane:
        return []
    tabs = None
    for l in pane:
        t = _norm_ocr(l["text"])
        if "全部" in t and "文章" in t:
            tabs = l
            break
    if not tabs:
        return []          # 不是公众号主页，交给别的解析器
    names = sorted({_norm_ocr(n) for n in wanted if _norm_ocr(n)}, key=len, reverse=True)
    acct = ""
    for l in pane:
        if l["y"] >= tabs["y"]:
            break
        if l["h"] < 20:
            continue
        hit = _match_account(_norm_ocr(l["text"]), names)
        if hit:
            acct = hit
            break
    body = sorted([l for l in pane if l["y"] > tabs["y"] + 10], key=lambda l: (l["y"], l["x"]))
    # tab 行下面紧跟着的是合集 chips（「○ 党史·青春·信仰 ○ CAUC·青年大学习」），不是文章
    chips_y = None
    for l in body:
        t = _norm_ocr(l["text"])
        if t.startswith("0") and ("．" in t or "." in t or "·" in t):
            chips_y = max(chips_y or 0, l["y"])
    if chips_y:
        body = [l for l in body if l["y"] > chips_y + 40]
    out: list[dict] = []
    cur = ""
    pinned = False
    last = None
    for l in body:
        t = _norm_ocr(l["text"])
        if not t:
            continue
        m = PROFILE_DATE_RE.match(t)
        if m:
            cur = t
            pinned = t == "置顶"
            last = None
            continue
        if t in PROFILE_NOISE:
            continue
        if t.startswith("0") and ("．" in t or "." in t or "·" in t):
            continue
        if t.startswith("阅读") or (t.startswith("阅读") is False and "个朋友看过" in t and len(t) < 24):
            continue
        if l["h"] < 19 or l["w"] < 40:
            continue      # 合集 chips / 小字说明
        if last is not None and abs(l["y"] - last["y"]) <= 6:
            last["title"] += t        # 同一行被 OCR 拆成两段
            continue
        last = {"title": t, "y": l["y"]}
        out.append({
            "title": t,
            "account": acct,
            "url": "",
            "published": None if pinned else parse_weixin_time(cur),
            "digest": "",
            "kind": "weixin-profile",
            "pinned": pinned,
        })
    for a in out:
        a.pop("y", None)
    seen, uniq = set(), []
    for a in out:
        k = (a["account"], a["title"])
        if k in seen or len(a["title"]) < 4:
            continue
        seen.add(k)
        uniq.append(a)
    return uniq


def run_weixin_ocr(timeout: int = 60, restore: bool = False, scroll: int = 0) -> dict:
    """调 PowerShell 截图 + OCR，返回 {ok, lines, reason}。

    restore=False（默认）不还原、不激活微信窗口，后台跑也不会打扰用户。
    scroll：正数往下滚 N 档、负数往上，0 = 不动（只在窗口内滚动，不点任何东西）。
    """
    if os.name != "nt":
        raise SourceBlocked("微信客户端源只在 Windows 上能用")
    ps1 = SKILL_DIR / "scripts" / "weixin_ocr.ps1"
    if not ps1.exists():
        raise SourceBlocked(f"缺 {ps1.name}，重装一次 skill")
    out = SKILL_DIR / ".weixin-ocr.json"
    try:
        if out.exists():
            out.unlink()
    except OSError:
        pass
    powershell = os.environ.get("WXRADAR_POWERSHELL") or "powershell.exe"
    args = [powershell, "-NoProfile", "-ExecutionPolicy", "Bypass",
            "-File", str(ps1), "-OutFile", str(out)]
    if restore:
        args.append("-Restore")
    if scroll:
        args += ["-Scroll", str(int(scroll))]
    try:
        cp = subprocess.run(args, capture_output=True, timeout=timeout)
    except FileNotFoundError:
        raise SourceBlocked("找不到 powershell.exe")
    except subprocess.TimeoutExpired:
        raise SourceBlocked(f"OCR 超时（{timeout}s）")
    if not out.exists():
        err = (cp.stderr or b"").decode("utf-8", "replace").strip()
        raise SourceBlocked(f"OCR 没产出结果：{clip(err, 200) or '微信可能没开'}")
    try:
        return json.loads(out.read_text(encoding="utf-8"))
    except Exception as e:
        raise SourceBlocked(f"OCR 结果不是合法 JSON：{e}")


def human_age(iso_s: str) -> str:
    if not iso_s:
        return ""
    try:
        dt = datetime.fromisoformat(iso_s)
    except ValueError:
        return iso_s
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=CST)
    sec = (now() - dt).total_seconds()
    if sec < 0:
        return dt.strftime("%m-%d %H:%M")
    if sec < 3600:
        return f"{int(sec // 60)} 分钟前"
    if sec < 86400:
        return f"{int(sec // 3600)} 小时前"
    if sec < 86400 * 7:
        return f"{int(sec // 86400)} 天前"
    return dt.strftime("%Y-%m-%d")


# --------------------------------------------------------------------------
# HTTP
# --------------------------------------------------------------------------
class HttpError(Exception):
    def __init__(self, url, status, msg=""):
        super().__init__(f"HTTP {status} {msg} @ {url}")
        self.url, self.status, self.msg = url, status, msg


class SourceBlocked(Exception):
    """被反爬/验证码挡住——重试没意义，要换源或补 cookie。"""


_PROXY = {"value": ""}


def set_proxy(p: str | None):
    _PROXY["value"] = p or ""


def http_get(url: str, headers: dict | None = None, timeout: int = 25,
             cookie: str = "", retries: int = 2, referer: str = "") -> tuple[str, str]:
    """返回 (正文, 最终URL)。失败重试，被拦抛 SourceBlocked。"""
    h = {
        "User-Agent": UA_MOBILE,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
    }
    if referer:
        h["Referer"] = referer
    if cookie:
        h["Cookie"] = cookie
    if headers:
        h.update(headers)

    proxy = _PROXY["value"] or os.environ.get("WXRADAR_PROXY") or ""
    handlers = []
    if proxy:
        handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    else:
        handlers.append(urllib.request.ProxyHandler({}))
    ctx = ssl.create_default_context()
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    opener = urllib.request.build_opener(*handlers)

    last = None
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=h)
        try:
            with opener.open(req, timeout=timeout) as r:
                raw = r.read()
                enc = r.headers.get_content_charset() or "utf-8"
                try:
                    text = raw.decode(enc, "replace")
                except LookupError:
                    text = raw.decode("utf-8", "replace")
                final = r.geturl()
                if _looks_blocked(text, final):
                    raise SourceBlocked(f"被验证码/风控拦截：{_blocked_hint(text)}")
                return text, final
        except SourceBlocked:
            raise
        except urllib.error.HTTPError as e:
            last = HttpError(url, e.code, e.reason)
            if e.code in (403, 429, 500, 502, 503):
                time.sleep(1.5 * (attempt + 1))
                continue
            break
        except Exception as e:  # 网络层
            last = e
            if attempt < retries:
                time.sleep(1.2 * (attempt + 1))
                continue
    raise last if isinstance(last, Exception) else HttpError(url, 0, "unknown")


def _looks_blocked(text: str, final: str) -> bool:
    if "wappoc_appmsgcaptcha" in final or "appmsgcaptcha" in final:
        return True
    if "antispider" in final or "antispider" in text[:4000]:
        return True
    head = text[:3000]
    return ("环境异常" in head and "验证" in head) or ("请输入验证码" in head)


def _blocked_hint(text: str) -> str:
    if "antispider" in text[:4000]:
        return "搜狗反爬（antispider），需补 cookie 或换源"
    return "mp 环境异常验证"


def http_post_json(url: str, payload: dict, headers: dict | None = None, timeout: int = 20):
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    h = {"Content-Type": "application/json", "User-Agent": UA_DESKTOP}
    if headers:
        h.update(headers)
    handlers = [urllib.request.ProxyHandler({})]
    proxy = _PROXY["value"] or os.environ.get("WXRADAR_PROXY") or ""
    if proxy:
        handlers = [urllib.request.ProxyHandler({"http": proxy, "https": proxy})]
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    with opener.open(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


# --------------------------------------------------------------------------
# 解析器：RSS / 搜狗 / mp profile_ext / 文章正文
# --------------------------------------------------------------------------
def parse_rss(xml: str) -> list[dict]:
    items = []
    # RSS 2.0
    for m in re.finditer(r"(?is)<item\b[^>]*>(.*?)</item>", xml):
        block = m.group(1)

        def grab(tag):
            mm = re.search(rf"(?is)<{tag}\b[^>]*>(.*?)</{tag}>", block)
            if not mm:
                return ""
            v = mm.group(1)
            v = re.sub(r"(?is)^\s*<!\[CDATA\[(.*?)\]\]>\s*$", r"\1", v)
            return htmllib.unescape(strip_html(v)) if "<" in v else htmllib.unescape(v).strip()

        link = grab("link")
        if not link:
            mm = re.search(r'(?is)<link[^>]*href="([^"]+)"', block)
            link = mm.group(1) if mm else ""
        items.append({
            "title": grab("title"),
            "url": link.strip(),
            "published": parse_any_time(grab("pubDate") or grab("dc:date") or grab("published")),
            "digest": strip_html(grab("description") or grab("summary")),
        })
    if items:
        return items
    # Atom
    for m in re.finditer(r"(?is)<entry\b[^>]*>(.*?)</entry>", xml):
        block = m.group(1)
        t = re.search(r"(?is)<title\b[^>]*>(.*?)</title>", block)
        l = re.search(r'(?is)<link[^>]*href="([^"]+)"', block)
        p = re.search(r"(?is)<(?:published|updated)\b[^>]*>(.*?)</", block)
        s = re.search(r"(?is)<(?:summary|content)\b[^>]*>(.*?)</(?:summary|content)>", block)
        items.append({
            "title": htmllib.unescape(strip_html(t.group(1))) if t else "",
            "url": (l.group(1).strip() if l else ""),
            "published": parse_any_time(p.group(1).strip() if p else ""),
            "digest": strip_html(s.group(1)) if s else "",
        })
    return items


def parse_sogou_accounts(page: str) -> list[dict]:
    """搜狗『公众号搜索』结果页 → 账号候选。"""
    out = []
    # 结构化：结果块里同时有 gzh?openid= 和账号名
    for m in re.finditer(r'(?is)<a[^>]+href="([^"]*?gzh\?[^"]*openid=([^"&]+)[^"]*)"[^>]*>(.*?)</a>', page):
        href, openid, inner = m.group(1), m.group(2), m.group(3)
        name = strip_html(inner)
        if name and len(name) <= 40:
            out.append({"name": name, "openid": urllib.parse.unquote(openid),
                        "href": urllib.parse.urljoin("https://weixin.sogou.com/", htmllib.unescape(href))})
    # 兜底：任何 gzh?openid= 链接 + 其前后的 td class="txt-box" 内标题
    if not out:
        for m in re.finditer(r'(?s)<div class="txt-box">(.*?)</div>', page):
            block = m.group(1)
            a = re.search(r'href="([^"]*gzh\?[^"]*openid=([^"&]+)[^"]*)"', block)
            if not a:
                continue
            out.append({"name": strip_html(block)[:40], "openid": urllib.parse.unquote(a.group(2)),
                        "href": urllib.parse.urljoin("https://weixin.sogou.com/", htmllib.unescape(a.group(1)))})
    seen, uniq = set(), []
    for o in out:
        if o["openid"] in seen:
            continue
        seen.add(o["openid"])
        uniq.append(o)
    return uniq


def sogou_verdict(page: str, cands: list[dict]) -> str:
    """搜狗搜索页的判定：ok / empty（真没这个号）/ blocked（静默拦截）。

    搜狗被拦时不返回 403，而是 HTTP 200 + 一个几乎空白的页面，
    光看"候选为 0"分不清"没这个号"和"IP 被抓了"。
    """
    if cands:
        return "ok"
    if "antispider" in page[:20000] or "请输入验证码" in page:
        return "blocked"
    if any(m in page for m in ("没有找到相关的微信公众号", "抱歉，没有找到", "暂无相关", "搜索结果为空")):
        return "empty"
    # 正常结果页哪怕没命中，也有一大坨框架 HTML；太短就是被静默拦了
    if len(page) < 4000:
        return "blocked"
    return "empty"


def parse_sogou_gzh(page: str) -> list[dict]:
    """搜狗『公众号主页』/文章列表页 → 文章条目。链接可能是 /link?url= 需二次跳转。"""
    items = []
    # 主结构：<h3><a href="/link?url=...">标题</a></h3>
    for m in re.finditer(r'(?is)<h3[^>]*>\s*<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', page):
        href, title = m.group(1), strip_html(m.group(2))
        if not title or len(title) < 2:
            continue
        tail = page[m.end(): m.end() + 600]
        dt = ""
        dm = re.search(r'(?is)<span class="s2">([^<]{2,40})</span>', tail)
        if dm:
            dt = parse_any_time(htmllib.unescape(dm.group(1)))
        items.append({"title": title, "url": urllib.parse.urljoin("https://weixin.sogou.com/", htmllib.unescape(href)),
                      "published": dt, "digest": ""})
    # 支付宝/其他模板兜底：div class="news-box" 里 a + 文本
    if not items:
        for m in re.finditer(r'(?is)<div[^>]+class="[^"]*news(-box)?[^"]*"[^>]*>(.*?)</div>\s*</div>', page):
            block = m.group(2)
            a = re.search(r'(?is)<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block)
            if not a:
                continue
            title = strip_html(a.group(2))
            if title:
                items.append({"title": title, "url": urllib.parse.urljoin(
                    "https://weixin.sogou.com/", htmllib.unescape(a.group(1))),
                    "published": "", "digest": ""})
    return items


def resolve_sogou_link(page: str) -> str:
    """搜狗 /link?url= 页面用 JS 拼接真实地址，这里照样拼。"""
    chunks = re.findall(r"url\s*\+=\s*'([^']*)'", page)
    if not chunks:
        return ""
    u = "".join(chunks).replace("@", "")
    if u.startswith("http"):
        return u
    if u.startswith("/"):
        return "https://mp.weixin.qq.com" + u
    return "https://mp.weixin.qq.com/" + u


def _mp_url(u: str) -> str:
    """统一成 https 的 mp 链接，顺手补全 /s? 相对地址。"""
    if not u:
        return ""
    if u.startswith("/"):
        u = "https://mp.weixin.qq.com" + u
    if u.startswith("http://mp.weixin.qq.com"):
        u = "https://" + u[len("http://"):]
    return u


def parse_mp_msgs(page: str) -> list[dict]:
    """mp.weixin.qq.com/mp/profile_ext 的 var msgList = '{...}'。"""
    m = re.search(r"var\s+msgList\s*=\s*'(\{.*?\})'\s*;?", page, re.S)
    if not m:
        m = re.search(r'var\s+msgList\s*=\s*"(\{.*?\})"\s*;?', page, re.S)
    if not m:
        return []
    raw = m.group(1).replace("\\'", "'").replace('\\"', '"')
    raw = htmllib.unescape(raw)
    try:
        data = json.loads(raw)
    except Exception:
        raw2 = raw.replace("\\/", "/")
        try:
            data = json.loads(raw2)
        except Exception as e:
            vlog(f"msgList JSON 解析失败：{e}")
            return []
    items = []

    def push(it):
        info = it.get("app_msg_ext_info") or {}
        common = it.get("comm_msg_info") or {}
        if not info:
            return
        url = _mp_url(htmllib.unescape(info.get("content_url") or ""))
        items.append({
            "title": strip_html(info.get("title") or ""),
            "url": url,
            "published": parse_any_time(common.get("datetime")),
            "digest": strip_html(info.get("digest") or ""),
            "author": strip_html(info.get("author") or ""),
        })
        for sub in (info.get("multi_app_msg_item_list") or []):
            surl = _mp_url(htmllib.unescape(sub.get("content_url") or ""))
            items.append({
                "title": strip_html(sub.get("title") or ""),
                "url": surl,
                "published": items[-1]["published"] if items else "",
                "digest": strip_html(sub.get("digest") or ""),
                "author": strip_html(sub.get("author") or ""),
            })

    for it in data.get("list", []) or []:
        push(it)
    return [i for i in items if i["title"] and i["url"]]


def _json_after(text: str, marker: str) -> dict | None:
    """抓 marker 之后第一个括号平衡的 JSON 对象（跳过字符串里的花括号）。"""
    i = text.find(marker)
    if i < 0:
        return None
    j = text.find("{", i + len(marker))
    if j < 0:
        return None
    depth, k, in_str, esc = 0, j, False, False
    while k < len(text):
        ch = text[k]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
        elif ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                try:
                    return json.loads(text[j:k + 1])
                except Exception as e:
                    vlog(f"内嵌 JSON 解析失败：{e}")
                    return None
        k += 1
    return None


def parse_mp_profile_json(page: str) -> dict:
    """解析 profile_ext 的 `f=json` 响应。

    返回 {"ret", "errmsg", "nickname", "articles", "next_offset", "can_continue"}。
    `general_msg_list` 是一段被转义的 JSON 字符串，里面才是消息列表；
    每条 `app_msg_ext_info` 是头条，`multi_app_msg_item_list` 是同日附条。
    """
    out = {"ret": None, "errmsg": "", "nickname": "", "articles": [],
           "next_offset": 0, "can_continue": False}
    try:
        data = json.loads(page)
    except Exception:
        out["errmsg"] = "不是 JSON"
        return out
    if not isinstance(data, dict):
        out["errmsg"] = "JSON 顶层不是对象"
        return out
    out["ret"] = data.get("ret")
    out["errmsg"] = data.get("errmsg") or ""
    out["nickname"] = (data.get("bizinfo") or {}).get("nickname") or ""
    out["next_offset"] = data.get("next_offset") or 0
    out["can_continue"] = bool(data.get("can_msg_continue"))
    raw = data.get("general_msg_list") or data.get("msg_list") or ""
    lst = []
    if raw:
        try:
            lst = json.loads(raw).get("list") or []
        except Exception:
            vlog("general_msg_list 解析失败")
    arts = []
    for it in lst:
        if not isinstance(it, dict):
            continue
        when = (it.get("comm_msg_info") or {}).get("datetime")
        ext = it.get("app_msg_ext_info") or {}
        groups = []
        if ext.get("title"):
            groups.append(ext)
        for sub in (ext.get("multi_app_msg_item_list") or []):
            if isinstance(sub, dict):
                groups.append(sub)
        for g in groups:
            title = htmllib.unescape(g.get("title") or "").strip()
            if not title:
                continue
            url = _mp_url(htmllib.unescape(g.get("content_url") or ""))
            arts.append({
                "title": title,
                "url": url,
                "published": parse_any_time(when),
                "digest": htmllib.unescape(g.get("digest") or ""),
                "account": out["nickname"],
                "kind": "mp",
            })
    out["articles"] = arts
    return out


def parse_mp_homepage(page: str) -> list[dict]:
    """mp.weixin.qq.com/mp/homepage 的 var data={appmsg_list:[...], cate_list:[...]}。

    这是公众号主页/合集页，不需要 cookie 也不弹验证，但拿到的是合集里排好序的文章，
    不等于「最新一条」。适合验证 biz 对不对、拿历史文章。
    """
    data = _json_after(page, "var data")
    if not data:
        return []
    buckets = [data.get("appmsg_list") or []]
    for c in (data.get("cate_list") or []):
        if isinstance(c, dict):
            buckets.append(c.get("appmsg_list") or [])
    items, seen = [], set()
    for lst in buckets:
        for it in lst:
            if not isinstance(it, dict):
                continue
            title = strip_html(it.get("title") or "")
            url = _mp_url(htmllib.unescape((it.get("link") or "").replace("#wechat_redirect", "")))
            if not title or not url:
                continue
            key = norm_key(url, title)
            if key in seen:
                continue
            seen.add(key)
            items.append({
                "title": title,
                "url": url,
                "published": parse_any_time(it.get("sendtime")),
                "digest": strip_html(it.get("digest") or ""),
                "author": strip_html(it.get("author") or ""),
            })
    return items


def parse_article(page: str) -> dict:
    """mp 文章正文页 → 标题 / 公众号 / 时间 / 正文。"""
    def var(name):
        m = re.search(rf"var\s+{name}\s*=\s*(?:'([^']*)'|\"([^\"]*)\")", page)
        return (m.group(1) or m.group(2)) if m else ""

    title = var("msg_title") or ""
    if not title:
        m = re.search(r'(?is)<meta[^>]+property="og:title"[^>]+content="([^"]*)"', page)
        title = htmllib.unescape(m.group(1)) if m else ""
    if not title:
        m = re.search(r"(?is)<h1[^>]*>(.*?)</h1>", page)
        title = strip_html(m.group(1)) if m else ""

    nickname = var("nickname")
    if not nickname:
        m = re.search(r'(?is)<meta[^>]+property="og:article:author"[^>]+content="([^"]*)"', page)
        nickname = htmllib.unescape(m.group(1)) if m else ""
    if not nickname:
        m = re.search(r'(?is)id="js_name"[^>]*>(.*?)</', page)
        nickname = strip_html(m.group(1)) if m else ""

    ct = var("ct")
    published = parse_any_time(ct)

    body = ""
    m = re.search(r'id="js_content"[^>]*>', page)
    if m:
        rest = page[m.end():]
        cut = len(rest)
        for marker in ("<script", 'class="rich_media_tool', 'id="js_article_bottom',
                       'class="qr_code_pc', 'id="js_pc_qr_code'):
            i = rest.find(marker)
            if i != -1:
                j = rest.rfind("<", 0, i)   # 退回到标签开头，别把半个 <div 留在正文里
                cut = min(cut, j if j != -1 else i)
        body = strip_html(rest[:cut])
    if not body:
        m = re.search(r'(?is)<div[^>]+class="rich_media_content[^"]*"[^>]*>(.*?)</div>', page)
        body = strip_html(m.group(1)) if m else ""

    read_num = ""
    m = re.search(r'(?is)<span[^>]+class="read_num"[^>]*>(\d+)', page)
    if m:
        read_num = m.group(1)

    return {"title": strip_html(title), "account": strip_html(nickname),
            "published": published, "body": body, "read_num": read_num}


# --------------------------------------------------------------------------
# 摘要
# --------------------------------------------------------------------------
CUE_WORDS = ("报名", "截止", "时间", "地点", "考试", "选课", "讲座", "比赛", "竞赛", "奖学金",
             "招聘", "公示", "通知", "活动", "招募", "面试", "开课", "停课", "放假", "成绩",
             "要求", "注意", "提醒", "名额", "扫码", "咨询", "主讲", "对象", "安排")

POINT_PATTERNS = {
    "时间": r"(?:时间|日期|举办时间|活动时间)\s*[：:]\s*([^\n。；]{2,40})",
    "地点": r"(?:地点|地址|举办地点|活动地点)\s*[：:]\s*([^\n。；]{2,40})",
    "截止": r"(?:截止(?:时间|日期)?|报名截止|截止至?)\s*[：:]?\s*([^\n。；]{2,40})",
    "报名": r"(?:报名(?:方式|入口|链接)?|参与方式)\s*[：:]\s*([^\n。；]{2,40})",
    "对象": r"(?:面向对象|参与对象|活动对象)\s*[：:]\s*([^\n。；]{2,40})",
    "主讲": r"(?:主讲人|主讲|嘉宾)\s*[：:]\s*([^\n。；]{2,40})",
}


def split_sentences(text: str) -> list[str]:
    parts = re.split(r"(?<=[。！？!?；;])\s*|\n{1,}", text or "")
    return [p.strip() for p in parts if p and len(p.strip()) >= 8]


def extract_points(text: str) -> dict:
    out = {}
    for k, pat in POINT_PATTERNS.items():
        m = re.search(pat, text or "")
        if m:
            v = re.sub(r"\s+", " ", m.group(1)).strip(" ，,。;；")
            v = re.sub(r"^(为|是|至|于|在)\s*", "", v)
            if 1 < len(v) <= 40:
                out[k] = v
    m = re.search(r"(\d{1,2}\s*月\s*\d{1,2}\s*日(?:[（(]?周[一二三四五六日天][）)]?)?"
                  r"(?:\s*\d{1,2}\s*[：:]\s*\d{2})?)", text or "")
    if m and "时间" not in out:
        out["时间"] = re.sub(r"\s+", "", m.group(1))
    return out


def summarize_local(title: str, body: str, limit: int = 220) -> str:
    """抽取式摘要：挑 1~4 句信息量最大的，按原文顺序拼。不需要任何 API。"""
    body = body or ""
    if not body:
        return ""
    sents = split_sentences(body)
    if not sents:
        return clip(body, limit)
    scored = []
    for i, s in enumerate(sents[:120]):
        score = 0.0
        if i < 3:
            score += 1.2 - 0.2 * i
        score += min(len(s), 80) / 80.0
        score += 0.8 * sum(1 for w in CUE_WORDS if w in s)
        if re.search(r"\d", s):
            score += 0.5
        if re.search(r"(报名|截止|务必|请|注意|重要)", s):
            score += 0.6
        if len(s) > 160:
            score -= 0.8
        if s.endswith("："):
            score -= 0.4
        scored.append((score, i, s))
    picked = sorted(sorted(scored, key=lambda t: -t[0])[:4], key=lambda t: t[1])
    text = "".join(s for _, _, s in picked)
    if len(text) < 40:
        text = "".join(sents[:2])
    return clip(text, limit)


def summarize_api(title: str, body: str, cfg: dict) -> str | None:
    s = (cfg.get("summary") or {})
    base = os.environ.get("WXRADAR_API_BASE") or s.get("api_base") or ""
    key = os.environ.get("WXRADAR_API_KEY") or s.get("api_key") or ""
    model = os.environ.get("WXRADAR_API_MODEL") or s.get("model") or "deepseek-chat"
    if not (base and key):
        return None
    body = clip(body, 4000)
    prompt = (
        "你是校园通知助手。用中文把下面这篇公众号推文压缩成 3 条要点（每条不超过 30 字），"
        "再单独一行写「截止/时间」，没有就写「无」。不要客套，不要重复标题。\n\n"
        f"标题：{title}\n正文：{body}"
    )
    try:
        raw = http_post_json(
            base.rstrip("/") + "/chat/completions",
            {"model": model, "messages": [{"role": "user", "content": prompt}],
             "temperature": 0.3, "max_tokens": 400},
            headers={"Authorization": f"Bearer {key}"}, timeout=45)
        data = json.loads(raw)
        return (data["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:
        log(f"! LLM 摘要失败：{e}")
        return None


def build_summary(title: str, body: str, cfg: dict) -> tuple[str, str]:
    """返回 (摘要文本, 模式)。"""
    mode = ((cfg.get("summary") or {}).get("mode") or "local").lower()
    limit = int((cfg.get("summary") or {}).get("max_chars") or 220)
    if mode in ("api", "llm"):
        got = summarize_api(title, body, cfg)
        if got:
            return got, "api"
        return summarize_local(title, body, limit), "local(fallback)"
    return summarize_local(title, body, limit), "local"


# --------------------------------------------------------------------------
# 数据源适配
# --------------------------------------------------------------------------
class Sources:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.sogou_cookie = os.environ.get("WXRADAR_SOGOU_COOKIE") or (cfg.get("cookies") or {}).get("sogou") or ""
        self.mp_cookie = os.environ.get("WXRADAR_MP_COOKIE") or (cfg.get("cookies") or {}).get("mp") or ""
        self.mp_key = os.environ.get("WXRADAR_MP_KEY") or (cfg.get("cookies") or {}).get("mp_key") or ""
        self.timeout = int(cfg.get("timeout_sec") or 25)

    # ---- rss ----
    def rss(self, acct: dict) -> list[dict]:
        url = (acct.get("rss") or "").strip()
        if not url:
            raise ValueError("未配置 rss")
        headers = {"User-Agent": UA_DESKTOP}
        page, _ = http_get(url, headers=headers, timeout=self.timeout)
        items = parse_rss(page)
        return items

    # ---- sogou ----
    def sogou_accounts(self, name: str) -> list[dict]:
        q = urllib.parse.quote(name)
        url = f"https://weixin.sogou.com/weixin?type=1&ie=utf8&query={q}"
        page, _ = http_get(url, headers={"User-Agent": UA_DESKTOP, "Referer": "https://weixin.sogou.com/"},
                           cookie=self.sogou_cookie, timeout=self.timeout)
        cands = parse_sogou_accounts(page)
        verdict = sogou_verdict(page, cands)
        if verdict == "blocked":
            raise SourceBlocked(
                "搜狗返回空页（HTTP 200 但无内容），IP 被判成非浏览器流量；"
                "配 cookies.sogou 或换住宅网络，见 references/sources.md")
        return cands

    def sogou(self, acct: dict) -> list[dict]:
        openid = acct.get("openid") or ""
        if not openid:
            cands = self.sogou_accounts(acct.get("sogou") or acct["name"])
            if not cands:
                raise SourceBlocked("搜狗账号搜索无结果（可能需要 cookie 或验证码）")
            exact = [c for c in cands if acct["name"] in c["name"] or c["name"] in acct["name"]]
            pick = exact[0] if exact else cands[0]
            openid = pick["openid"]
            acct["openid"] = openid
            acct["_sogou_name"] = pick["name"]
            vlog(f"discover {acct['name']} -> {pick['name']} openid={openid}")
        page, _ = http_get(f"https://weixin.sogou.com/gzh?openid={urllib.parse.quote(openid)}",
                           headers={"User-Agent": UA_DESKTOP, "Referer": "https://weixin.sogou.com/"},
                           cookie=self.sogou_cookie, timeout=self.timeout)
        items = parse_sogou_gzh(page)
        # /link?url= 逐条还原真实地址（最多 5 条，省时间）
        for it in items[:5]:
            if "/link?url=" in it["url"]:  # sogou 中转
                try:
                    p2, _ = http_get(it["url"], headers={"User-Agent": UA_DESKTOP,
                                                         "Referer": "https://weixin.sogou.com/"},
                                     cookie=self.sogou_cookie, timeout=self.timeout)
                    real = resolve_sogou_link(p2)
                    if real:
                        it["url"] = real
                except Exception as e:
                    vlog(f"还原链接失败：{e}")
        return items

    # ---- mp profile_ext ----
    def mp_profile(self, acct: dict) -> list[dict]:
        biz = acct.get("biz") or ""
        if not biz:
            raise ValueError("未配置 biz")
        ck = self.cfg.get("cookies") or {}
        uin = os.environ.get("WXRADAR_MP_UIN") or ck.get("mp_uin") or ""
        pt = os.environ.get("WXRADAR_MP_PASS_TICKET") or ck.get("mp_pass_ticket") or ""
        if not (uin and self.mp_key):
            raise SourceBlocked("mp 时间线要 cookies.mp_uin / mp_key / mp_pass_ticket 三样（跑 scripts\\grab_key.py 抓一次，几小时有效）")
        pages = int((self.cfg.get("mp") or {}).get("pages", 1) or 1)
        arts: list[dict] = []
        offset = 0
        for _ in range(max(1, min(pages, 12))):
            qs = ("action=" + ("home" if offset == 0 else "getmsg") +
                  "&__biz=" + biz.replace("==", "%3D%3D") +
                  "&scene=124&uin=" + uin + "&key=" + self.mp_key + "&pass_ticket=" + pt +
                  "&wxtoken=&devicetype=UnifiedPCWindows&version=f254200d&clientversion=f254200d&x5=0&f=json")
            if offset:
                qs += "&offset=" + str(offset) + "&count=10&is_ok=1"
            url = "https://mp.weixin.qq.com/mp/profile_ext?" + qs
            page, _ = http_get(url, headers={"User-Agent": MP_UA, "Referer": "https://mp.weixin.qq.com/"},
                               timeout=self.timeout)
            got = parse_mp_profile_json(page)
            if got["articles"]:
                for a in got["articles"]:
                    a.setdefault("account", acct.get("name") or "")
                arts.extend(got["articles"])
            if not got["articles"] and not arts:
                if got["ret"] == -3:
                    raise SourceBlocked("mp 回 no session：先在微信里点开「%s」的任意一篇（给它建会话），再重试"
                                        % (acct.get("name") or biz))
                if got["ret"] == 0:
                    raise SourceBlocked("这个号这轮没返回消息（可能真没更新）")
                raise SourceBlocked("profile_ext 失败：ret=%s %s" % (got["ret"], got["errmsg"]))
            nxt = got.get("next_offset") or 0
            if not got.get("can_continue") or not nxt or nxt == offset:
                break
            offset = nxt
        seen, out = set(), []
        for a in arts:
            k = norm_key(a.get("url") or "", a.get("title") or "")
            if k in seen:
                continue
            seen.add(k)
            out.append(a)
        out.sort(key=lambda a: a.get("published") or "", reverse=True)
        return out

    # ---- mp homepage（主页/合集页，免 cookie）----
    def mp_homepage(self, acct: dict) -> list[dict]:
        biz = acct.get("biz") or ""
        if not biz:
            raise ValueError("未配置 biz")
        hid = acct.get("hid") or "1"
        url = f"https://mp.weixin.qq.com/mp/homepage?__biz={urllib.parse.quote(biz)}&hid={hid}&cid=0&scene=124"
        page, _ = http_get(url, headers={"User-Agent": UA_MOBILE, "Referer": "https://mp.weixin.qq.com/"},
                           cookie=self.mp_cookie, timeout=self.timeout)
        items = parse_mp_homepage(page)
        if not items:
            if "验证" in page[:3000] or "环境异常" in page[:3000]:
                raise SourceBlocked("mp homepage 落到验证页；换 cookies.mp 或等一会儿再试")
            raise SourceBlocked("homepage 里没有 appmsg_list（biz 不对，或该号没做主页合集）")
        items.sort(key=lambda i: i.get("published") or "", reverse=True)
        return items

    # ---- 微信 PC 客户端（截图 + OCR，微信得开着）----
    def weixin(self, acct: dict) -> list[dict]:
        data = None
        for attempt in (1, 2):
            try:
                data = run_weixin_ocr(timeout=30)
                break
            except SourceBlocked as e:
                # 截图偶发卡住（同时开了好几个 PowerShell 时见过），重试一次就好
                if attempt == 1 and "超时" in str(e):
                    time.sleep(1.5)
                    continue
                raise
        data = data or {}
        if not data.get("ok"):
            reason = data.get("reason") or "unknown"
            if reason == "no-wechat":
                raise SourceBlocked("微信客户端没开着（这条源要求微信在运行，且停在「公众号」页面）")
            if reason == "minimized":
                raise SourceBlocked("微信窗口最小化在托盘里，先把它点开一次，卡片才读得到")
            if reason == "no-ocr-engine":
                raise SourceBlocked("系统没装中文 OCR 引擎：设置 → 时间和语言 → 语言 → 添加中文(简体)的「光学字符识别」")
            raise SourceBlocked(f"微信截图/OCR 失败：{reason}")
        if any("进入微信" in (l.get("text") or "") for l in (data.get("lines") or [])):
            raise SourceBlocked("微信还停在「进入微信」登录确认页，先点进去（点一下就好，之后别再退出登录）")
        names_all = [_norm_ocr(a.get("name", "")) for a in (self.cfg.get("accounts") or [])]
        name = _norm_ocr(acct.get("name", ""))
        mine: dict[tuple, dict] = {}
        for c in self._weixin_scan(data, names_all):
            if c["account"] == name:
                mine.setdefault((c["account"], c["title"]), c)
        if not mine:
            raise SourceBlocked(
                f"微信窗口里没看到「{acct.get('name')}」的推文："
                "要么切到「公众号」页面让它的卡片露出来，要么把它自己的「公众号主页」开着（那页有文章列表），"
                "两种版面都能读")
        out = list(mine.values())
        out.sort(key=lambda i: i.get("published") or "", reverse=True)
        return out

    def _weixin_scan(self, data: dict, names_all: list[str]) -> list[dict]:
        """先读当前屏，再往下滚几屏继续读（只滚不点），读完滚回原位。

        「公众号」信息流一次只露两三张卡，只有滚下去才看得到别的号。
        """
        conf = self.cfg.get("weixin") or {}
        passes = max(1, int(conf.get("passes", 3)))
        step = int(conf.get("scroll", 3))
        cards: dict[tuple, dict] = {}

        def take(payload):
            if not payload or not payload.get("ok"):
                return
            lines = payload.get("lines") or []
            got = parse_weixin_cards(lines, names_all) or parse_weixin_profile(lines, names_all)
            for c in got:
                cards.setdefault((c["account"], c["title"]), c)

        take(data)
        if passes <= 1:
            return list(cards.values())
        moved = 0
        try:
            for _ in range(1, passes):
                try:
                    take(run_weixin_ocr(timeout=30, scroll=step))
                    moved += step
                except SourceBlocked:
                    break
        finally:
            if moved:
                try:
                    run_weixin_ocr(timeout=30, scroll=-moved)
                except SourceBlocked:
                    pass
        return list(cards.values())

    # ---- 离线 html ----
    @staticmethod
    def parse_page(page: str) -> list[dict]:
        """任意页面 → 统一条目：列表页给多条，文章页给一条（带正文）。"""
        for fn in (parse_mp_msgs, parse_mp_homepage, parse_sogou_gzh, parse_rss):
            items = fn(page)
            if items:
                return items
        art = parse_article(page)
        if art.get("title") and (art.get("body") or "").strip():
            return [{
                "title": art["title"],
                "account": art.get("account", ""),
                "url": "",
                "published": art.get("published", ""),
                "digest": clip(re.sub(r"[ \t]*\n+[ \t]*", " ", art["body"]).strip(), 220),
                "body": art["body"],
                "kind": "article",
                "read_num": art.get("read_num", ""),
            }]
        return []

    @staticmethod
    def from_html_file(path: str) -> list[dict]:
        p = Path(path)
        page = p.read_text(encoding="utf-8", errors="replace")
        return Sources.parse_page(page)

    def fetch(self, acct: dict) -> tuple[list[dict], str]:
        order = acct.get("source") or self.cfg.get("source_order") or ["rss", "sogou", "mp_profile"]
        if isinstance(order, str):
            order = [order]
        errors = []
        for src in order:
            try:
                if src == "rss" and acct.get("rss"):
                    return self.rss(acct), "rss"
                if src == "sogou" and (acct.get("openid") or acct.get("sogou") or acct.get("name")):
                    return self.sogou(acct), "sogou"
                if src in ("mp_profile", "mp") and acct.get("biz"):
                    return self.mp_profile(acct), "mp_profile"
                if src in ("homepage", "mp_homepage") and acct.get("biz"):
                    return self.mp_homepage(acct), "homepage"
                if src in ("weixin", "wechat", "weixin_client", "client"):
                    return self.weixin(acct), "weixin"
            except SourceBlocked as e:
                errors.append(f"{src}: 被拦({e})")
            except Exception as e:
                errors.append(f"{src}: {type(e).__name__}: {e}")
        raise SourceBlocked("; ".join(errors) or "无可用数据源")


# --------------------------------------------------------------------------
# 存储
# --------------------------------------------------------------------------
class Store:
    def __init__(self, data_dir: Path):
        self.dir = data_dir
        self.path = data_dir / "store.json"
        self.db = load_json(self.path, {"articles": [], "seen": {}, "runs": []})
        self.by_id = {a["id"]: a for a in self.db["articles"]}

    def known(self, key: str) -> bool:
        return key in self.db["seen"]

    def add(self, acct: str, item: dict, summary: str, mode: str, source: str) -> dict:
        key = norm_key(item.get("url", ""), item.get("title", ""))
        art = {
            "id": sha1(key)[:12],
            "key": key,
            "account": acct,
            "title": item.get("title", ""),
            "url": item.get("url", ""),
            "published": item.get("published") or "",
            "fetched_at": iso(),
            "digest": item.get("digest", ""),
            "summary": summary,
            "summary_mode": mode,
            "source": source,
            "state": "new",
            "points": item.get("points") or {},
        }
        self.db["seen"][key] = {"first_seen": iso(), "title": art["title"][:80]}
        self.db["articles"].append(art)
        self.by_id[art["id"]] = art
        return art

    def trim(self, keep: int = 800):
        arts = self.db["articles"]
        if len(arts) > keep:
            arts.sort(key=lambda a: a.get("published") or a.get("fetched_at") or "", reverse=True)
            drop = arts[keep:]
            self.db["articles"] = arts[:keep]
            for a in drop:
                self.by_id.pop(a["id"], None)

    def save(self):
        self.trim()
        save_json(self.path, self.db)
        recent = [a for a in self.db["articles"] if within_window(a)]
        feed = sorted(recent, key=lambda a: (a.get("published") or a.get("fetched_at") or ""),
                      reverse=True)[:120]
        save_json(self.dir / "feed.json", {
            "generated_at": iso(),
            "window_days": WINDOW_DAYS,
            "accounts": sorted({a["account"] for a in recent}),
            "articles": feed,
            "unread": sum(1 for a in feed if a.get("state") == "new"),
        })

    def new_articles(self) -> list[dict]:
        arts = [a for a in self.db["articles"] if a.get("state") == "new"]
        return sorted(arts, key=lambda a: (a.get("published") or a.get("fetched_at") or ""), reverse=True)

    def ack(self, ids: list[str]):
        for i in ids:
            if i in self.by_id:
                self.by_id[i]["state"] = "read"


# --------------------------------------------------------------------------
# 呈现
# --------------------------------------------------------------------------
def focus_hits(a: dict, focus: list[str]) -> list[str]:
    """这篇推文命中了哪些关注词（标题 + 摘要一起看）。"""
    blob = f"{a.get('title', '')} {a.get('summary', '')} {a.get('digest', '')}"
    return [w for w in (focus or []) if w and w in blob]


def render_digest(articles: list[dict], show_body: bool = False, focus: list[str] | None = None) -> str:
    if not articles:
        return "（没有新推文）"
    focus = [w for w in (focus or []) if w]
    lines = [f"## 新推文 {len(articles)} 篇 · {now().strftime('%m-%d %H:%M')}", ""]
    hot = [(a, focus_hits(a, focus)) for a in articles] if focus else []
    hot = [(a, h) for a, h in hot if h]
    if hot:
        lines.append(f"### 命中关注词（{len(hot)}）")
        for a, h in hot:
            lines.append(f"- {a['account']}｜{a['title']}　（{'、'.join(h)}）")
        lines.append("")
    cur = None
    for a in articles:
        if a["account"] != cur:
            cur = a["account"]
            lines.append(f"### {cur}")
        when = human_age(a.get("published") or "") if a.get("published") else "时间没读出来"
        mark = "　★" if focus and focus_hits(a, focus) else ""
        lines.append(f"- **{a['title']}**　`{when}`{mark}")
        if a.get("summary"):
            for ln in str(a["summary"]).splitlines():
                ln = ln.strip()
                if ln:
                    lines.append(f"  - {ln}")
        if a.get("points"):
            pts = "，".join(f"{k}：{v}" for k, v in a["points"].items())
            lines.append(f"  - 要点：{pts}")
        if a.get("url"):
            lines.append(f"  - 原文：{a['url']}")
        elif a.get("source") == "weixin" or str(a.get("kind", "")).startswith("weixin"):
            lines.append("  - 原文：没有链接（微信客户端里读到的标题，OCR 出来的）")
        lines.append("")
    return "\n".join(lines).strip()


DASHBOARD_TMPL = """<!DOCTYPE html>
<html lang="zh-CN"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>公众号推文雷达</title>
<style>
:root{--bg:#f7f8fa;--card:#fff;--ink:#16181d;--dim:#6b7280;--line:#e5e7eb;--accent:#0f62fe;--new:#e11d48}
@media (prefers-color-scheme:dark){:root{--bg:#0f1115;--card:#171a21;--ink:#e8eaed;--dim:#9aa3af;--line:#262b34;--accent:#6ea8ff;--new:#ff5c7a}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);
font:15px/1.65 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}
header{position:sticky;top:0;z-index:9;background:color-mix(in srgb,var(--bg) 88%,transparent);
backdrop-filter:blur(12px);border-bottom:1px solid var(--line);padding:14px 18px}
h1{margin:0;font-size:16px;font-weight:650;letter-spacing:.2px}
h1 span{color:var(--dim);font-weight:400;font-size:12px;margin-left:8px}
.bar{display:flex;gap:8px;flex-wrap:wrap;margin-top:10px}
.chip{border:1px solid var(--line);background:transparent;color:var(--dim);border-radius:999px;
padding:3px 11px;font-size:12px;cursor:pointer}
.chip[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}
main{max-width:760px;margin:0 auto;padding:14px 14px 60px}
.card{background:var(--card);border:1px solid var(--line);border-radius:14px;padding:14px 16px;margin-bottom:10px}
.meta{display:flex;gap:8px;align-items:center;font-size:12px;color:var(--dim);margin-bottom:6px}
.tag{background:color-mix(in srgb,var(--accent) 12%,transparent);color:var(--accent);
padding:1px 8px;border-radius:6px;font-weight:600}
.dot{width:7px;height:7px;border-radius:50%;background:var(--new);display:inline-block}
h2{font-size:15.5px;margin:0 0 6px;font-weight:650;line-height:1.45}
h2 a{color:inherit;text-decoration:none}
p.sum{margin:0;color:var(--dim);font-size:13.5px;white-space:pre-line}
.pts{margin-top:8px;font-size:12.5px;color:var(--accent)}
.mode{margin-top:8px;font-size:11px;color:var(--dim);opacity:.7}
.empty{text-align:center;color:var(--dim);padding:60px 0}
</style></head><body>
<header><h1>公众号推文雷达<span id="upd">加载中</span></h1>
<div class="bar" id="bar"></div></header>
<main id="list"><div class="empty">读取中…</div></main>
<script>
let ALL=[],filter='';
const esc=s=>(s||'').replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
function ago(t){if(!t)return '';const d=new Date(t);if(isNaN(d))return t;
const s=(Date.now()-d)/1000;if(s<3600)return Math.max(1,Math.floor(s/60))+' 分钟前';
if(s<86400)return Math.floor(s/3600)+' 小时前';if(s<604800)return Math.floor(s/86400)+' 天前';
return t.slice(0,10);}
function draw(){
  const accs=[...new Set(ALL.map(a=>a.account))];
  document.getElementById('bar').innerHTML=[''].concat(accs).map(a=>
    `<button class="chip" aria-pressed="${filter===a}" onclick="setF('${esc(a)}')">${a||'全部'}</button>`).join('');
  const rows=ALL.filter(a=>!filter||a.account===filter);
  if(!rows.length){document.getElementById('list').innerHTML='<div class="empty">暂时没有推文</div>';return;}
  document.getElementById('list').innerHTML=rows.map(a=>{
    const pts=a.points&&Object.keys(a.points).length?Object.entries(a.points).map(([k,v])=>k+'：'+esc(v)).join('　'):'';
    return `<article class="card">
      <div class="meta"><span class="tag">${esc(a.account)}</span>
        ${a.state==='new'?'<span class="dot"></span>':''}<span>${a.published?ago(a.published):'时间没读出来'}</span></div>
      <h2>${a.url?`<a href="${esc(a.url)}" target="_blank" rel="noopener">${esc(a.title)}</a>`:esc(a.title)}</h2>
      ${a.summary?`<p class="sum">${esc(a.summary)}</p>`:''}
      ${pts?`<div class="pts">${pts}</div>`:''}
      ${srcTag(a.source)?`<div class="mode">${srcTag(a.source)}</div>`:''}
      ${sumMode(a.summary_mode)?`<div class="mode">${sumMode(a.summary_mode)}</div>`:''}</article>`;}).join('');
}
function setF(a){filter=(a===filter?'':a);draw();}
const sumMode=m=>{if(!m||m==='local')return '';return m==='api'?'AI 摘要':'摘要：'+m;};
const srcTag=s=>s==='weixin'?'微信客户端（OCR 标题）':'';
async function tick(){
  try{const r=await fetch('feed.json?t='+Date.now(),{cache:'no-store'});
    if(!r.ok)throw 0;const j=await r.json();ALL=j.articles||[];
    document.getElementById('upd').textContent=`${ALL.length} 篇 · 更新于 ${(j.generated_at||'').slice(11,16)}`;
    draw();}catch(e){document.getElementById('upd').textContent='等待 data/feed.json…';}
}
tick();setInterval(tick,60000);
</script></body></html>
"""


def write_dashboard(data_dir: Path, cfg: dict):
    p = data_dir / "dashboard.html"
    p.write_text(DASHBOARD_TMPL, encoding="utf-8")
    return p


# --------------------------------------------------------------------------
# 通知
# --------------------------------------------------------------------------
def notify(url: str, text: str, title: str = "公众号推文") -> bool:
    if not url:
        return False
    try:
        if "sctapi.ftqq.com" in url:
            data = urllib.parse.urlencode({"title": title[:32], "desp": text}).encode()
            req = urllib.request.Request(url, data=data, method="POST")
        elif "api.day.app" in url:
            data = json.dumps({"title": title, "body": text[:800]}).encode()
            req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
        elif "ntfy.sh" in url or "ntfy" in url:
            req = urllib.request.Request(url, data=text.encode("utf-8"),
                                         headers={"Title": title.encode("utf-8").decode("latin-1", "ignore"),
                                                  "Content-Type": "text/plain; charset=utf-8"})
        elif "feishu" in url or "larksuite" in url:
            body = {"msg_type": "text", "content": {"text": f"{title}\n{text}"}}
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        elif "dingtalk" in url:
            body = {"msgtype": "markdown", "markdown": {"title": title, "text": text}}
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        else:  # 企业微信 / 通用 markdown
            body = {"msgtype": "markdown", "markdown": {"content": f"**{title}**\n{text}"}}
            req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=15) as r:
            ok = 200 <= r.status < 300
            vlog(f"notify -> {r.status}")
            return ok
    except Exception as e:
        log(f"! 通知失败：{e}")
        return False


# --------------------------------------------------------------------------
# 命令
# --------------------------------------------------------------------------
EXAMPLE_ACCOUNTS = [
    {"name": "中国民航大学", "sogou": "中国民航大学", "biz": "", "openid": "", "rss": "", "tag": "学校"},
    {"name": "中国民航大学教务处", "sogou": "中国民航大学教务处", "biz": "", "openid": "", "rss": "", "tag": "教务"},
    {"name": "航大学工", "sogou": "航大学工", "biz": "", "openid": "", "rss": "", "tag": "学工"},
    {"name": "航大青年", "sogou": "航大青年", "biz": "", "openid": "", "rss": "", "tag": "青年"},
    {"name": "空管青年", "sogou": "空管青年", "biz": "", "openid": "", "rss": "", "tag": "空管"},
]


def default_config() -> dict:
    return {
        "version": VERSION,
        "accounts": EXAMPLE_ACCOUNTS,
        "source_order": ["rss", "sogou", "mp_profile"],
        "interval_sec": 300,
        "timeout_sec": 25,
        "window_days": 30,
        "summary": {"mode": "local", "max_chars": 220},
        "focus": ["选课", "考试", "报名", "截止", "讲座", "招聘", "成绩", "奖学金", "放假", "停课"],
        "article_fetch": {"enabled": True, "max_per_run": 6, "max_chars": 2400},
        "cookies": {"sogou": "", "mp": "", "mp_key": ""},
        "proxy": "",
        "notify": {"webhook": "", "on": "new"},
    }


def ensure_config(cfg_path: Path) -> dict:
    cfg = load_json(cfg_path, None)
    if cfg is None:
        cfg = default_config()
        save_json(cfg_path, cfg)
        log(f"+ 已生成配置 {cfg_path}（把 5 个号的 rss 或 cookie 填上，或直接跑 discover）")
        set_window(cfg)
        return cfg
    base = default_config()
    for k, v in base.items():
        cfg.setdefault(k, v)
    set_window(cfg)
    return cfg


WINDOW_DAYS = 30


def set_window(cfg: dict):
    """只看最近 N 天的推文（config.window_days，0 = 不限制）。"""
    global WINDOW_DAYS
    try:
        v = cfg.get("window_days")
        WINDOW_DAYS = 30 if v is None else int(v)
    except (TypeError, ValueError):
        WINDOW_DAYS = 30


def within_window(a: dict, days: int | None = None) -> bool:
    """发布时间在最近 N 天内。时间读不出来（OCR 漏了日期）的留着，否则会凭空消失。"""
    d = WINDOW_DAYS if days is None else days
    try:
        d = int(d or 0)
    except (TypeError, ValueError):
        d = 0
    if d <= 0:
        return True
    p = a.get("published")
    if not p:
        return True
    try:
        dt = datetime.fromisoformat(str(p))
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=now().tzinfo)
    return dt >= now() - timedelta(days=d)


def cmd_init(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    data_dir.mkdir(parents=True, exist_ok=True)
    for f in ("store.json",):
        if not (data_dir / f).exists():
            save_json(data_dir / f, {"articles": [], "seen": {}, "runs": []})
    write_dashboard(data_dir, cfg)
    print(f"OK 配置 {cfg_path}")
    print(f"OK 数据 {data_dir}")
    print(f"OK 看板 {data_dir / 'dashboard.html'}")
    print("下一步：python wxradar.py doctor")


def cmd_doctor(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    proxy = args.proxy or cfg.get("proxy") or ""
    set_proxy(proxy)
    if proxy:
        print(f"代理：{proxy}")
    src = Sources(cfg)
    print(f"{'账号':<22}{'数据源':<12}{'状态'}")
    print("-" * 60)
    ok_any = False
    for acct in cfg["accounts"]:
        if args.account and args.account not in acct["name"]:
            continue
        row = None
        picked = (acct.get("source") or "").strip().lower()
        if picked in ("weixin", "wechat", "weixin_client", "client"):
            try:
                items = src.weixin(acct)
                row = ("weixin", f"OK {len(items)} 条")
                ok_any = True
            except SourceBlocked as e:
                row = ("weixin", f"BLOCKED {clip(str(e), 40)}")
            except Exception as e:
                row = ("weixin", f"FAIL {clip(str(e), 34)}")
        elif picked in ("homepage", "mp_homepage"):
            try:
                items = src.mp_homepage(acct)
                row = ("homepage", f"OK {len(items)} 条")
                ok_any = True
            except SourceBlocked as e:
                row = ("homepage", f"BLOCKED {clip(str(e), 40)}")
            except Exception as e:
                row = ("homepage", f"FAIL {clip(str(e), 34)}")
        elif picked == "rss" and (acct.get("rss") or "").strip():
            try:
                items = src.rss(acct)
                row = ("rss", f"OK {len(items)} 条")
                ok_any = True
            except Exception as e:
                row = ("rss", f"FAIL {clip(str(e), 40)}")
        elif picked == "sogou":
            try:
                items = src.sogou(acct)
                row = ("sogou", f"OK {len(items)} 条")
                ok_any = True
            except SourceBlocked as e:
                row = ("sogou", f"BLOCKED {clip(str(e), 34)}")
            except Exception as e:
                row = ("sogou", f"FAIL {clip(str(e), 34)}")
        elif picked in ("mp_profile", "mp"):
            try:
                items = src.mp_profile(acct)
                row = ("mp_profile", f"OK {len(items)} 条")
                ok_any = True
            except Exception as e:
                row = ("mp_profile", f"FAIL {clip(str(e), 34)}")
        if row is None and (acct.get("rss") or "").strip():
            try:
                items = src.rss(acct)
                row = ("rss", f"OK {len(items)} 条")
                ok_any = True
            except Exception as e:
                row = ("rss", f"FAIL {clip(str(e), 40)}")
        if row is None and (acct.get("openid") or acct.get("sogou")):
            try:
                items = src.sogou(acct)
                row = ("sogou", f"OK {len(items)} 条" + (f" (openid={acct['openid'][:10]}…)" if acct.get("openid") else ""))
                ok_any = True
            except SourceBlocked as e:
                row = ("sogou", f"BLOCKED {clip(str(e), 34)}")
            except Exception as e:
                row = ("sogou", f"FAIL {clip(str(e), 34)}")
        if row is None and acct.get("biz"):
            try:
                items = src.mp_profile(acct)
                row = ("mp_profile", f"OK {len(items)} 条")
                ok_any = True
            except Exception as e:
                row = ("mp_profile", f"FAIL {clip(str(e), 34)}")
        if row is None:
            row = ("-", "无配置")
        print(f"{acct['name']:<22}{row[0]:<12}{row[1]}")
    print("-" * 60)
    bare = [a["name"] for a in cfg["accounts"]
            if not (a.get("rss") or "").strip() and not a.get("openid") and not a.get("biz")
            and (a.get("source") or "") not in ("weixin", "wechat", "weixin_client", "client")]
    if bare:
        print(f"未配数据源：{('、'.join(bare))}（补 rss / openid / biz 任何一个都行）")
    if os.name == "nt":
        try:
            probe = run_weixin_ocr(timeout=45)
            if probe.get("ok"):
                print(f"微信客户端：窗口读到了（{len(probe.get('lines') or [])} 行文字，OCR {probe.get('lang','?')}）")
            else:
                print(f"微信客户端：不可用（{probe.get('reason')}）——这条源要求微信开着并停在「公众号」页面")
        except SourceBlocked as e:
            print(f"微信客户端：{clip(str(e), 60)}")
    else:
        print("微信客户端源只支持 Windows")
    ck = cfg.get("cookies") or {}
    if not (ck.get("sogou") or "").strip():
        print("cookies.sogou 为空：搜狗这条路大概率被静默拦成空页")
    if not ((ck.get("mp") or "").strip() and (ck.get("mp_key") or "").strip()):
        print("cookies.mp / mp_key 未配：mp 直连用不了（Key 几小时就过期，别指望它长期顶）")
    if not ((ck.get("mp_uin") or "").strip() and (ck.get("mp_key") or "").strip()
            and (ck.get("mp_pass_ticket") or "").strip()):
        print("mp 时间线要三样：mp_uin / mp_key / mp_pass_ticket —— 跑 "
              "py -3 scripts\\grab_key.py --install-ca 然后 --grab（微信点开一篇文章就抓到了）")
    elif not ok_any:
        print("mp 三样都有但上面还是红的：Key 多半过期了，重跑 grab_key.py --grab 抓一份")
    if not ok_any:
        print("全部不通。看 references/sources.md：①抓一次 mp key ②微信客户端 OCR ③给 RSS ④浏览器导出 html。")
    return 0 if ok_any else 2


def cmd_discover(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    set_proxy(args.proxy or cfg.get("proxy") or "")
    src = Sources(cfg)
    changed = 0
    for acct in cfg["accounts"]:
        if args.account and args.account not in acct["name"]:
            continue
        q = acct.get("sogou") or acct["name"]
        print(f"· {acct['name']} … 搜索「{q}」", end="", flush=True)
        try:
            cands = src.sogou_accounts(q)
        except Exception as e:
            print(f" 失败：{clip(str(e), 60)}")
            continue
        if not cands:
            print(" 无结果")
            continue
        best = next((c for c in cands if c["name"] == acct["name"]), None) or \
               next((c for c in cands if acct["name"] in c["name"] or c["name"] in acct["name"]), None) or cands[0]
        acct["openid"] = best["openid"]
        changed += 1
        others = "、".join(c["name"] for c in cands[:3] if c["name"] != best["name"])
        print(f" → {best['name']}（openid={best['openid'][:12]}…）" + (f"　其他候选：{others}" if others else ""))
    if changed:
        save_json(cfg_path, cfg)
        print(f"已写入 {cfg_path}（{changed} 个号）")
    else:
        print("没有补到任何 openid。")
    return 0


def _fetch_one(cfg, store, acct, limit, want_body=True) -> list[dict]:
    src = Sources(cfg)
    items, used = src.fetch(acct)
    items = [i for i in items if i.get("title")]
    items.sort(key=lambda i: i.get("published") or "", reverse=True)
    new = []
    budget = int((cfg.get("article_fetch") or {}).get("max_per_run") or 6)
    maxchars = int((cfg.get("article_fetch") or {}).get("max_chars") or 2400)
    for i in items:
        if len(new) >= limit:
            break
        key = norm_key(i.get("url", ""), i.get("title", ""))
        if store.known(key):
            continue
        body = ""
        if want_body and (cfg.get("article_fetch") or {}).get("enabled", True) and budget > 0:
            budget -= 1
            try:
                page, _ = http_get(i["url"], headers={"User-Agent": UA_MOBILE,
                                                      "Referer": "https://mp.weixin.qq.com/"})
                art = parse_article(page)
                body = clip(art["body"], maxchars)
                if not i.get("published") and art.get("published"):
                    i["published"] = art["published"]
                if art.get("title") and len(art["title"]) > len(i.get("title", "")):
                    pass  # 列表页标题通常已够，保留原样避免错位
            except SourceBlocked as e:
                vlog(f"正文被拦：{e}")
            except Exception as e:
                vlog(f"正文抓取失败：{e}")
        summary, mode = build_summary(i["title"], body or i.get("digest", ""), cfg)
        i["points"] = extract_points(body or i.get("digest", ""))
        new.append(store.add(acct["name"], i, summary, mode, used))
    return new


def cmd_fetch(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    set_proxy(args.proxy or cfg.get("proxy") or "")
    store = Store(data_dir)
    total, errs = [], []
    for acct in cfg["accounts"]:
        if args.account and args.account not in acct["name"]:
            continue
        if getattr(args, "source", ""):
            acct["source"] = args.source          # 临时指定源，不改 config
        try:
            got = _fetch_one(cfg, store, acct, args.limit)
            total.extend(got)
            print(f"{acct['name']}: +{len(got)} 新")
        except Exception as e:
            errs.append(f"{acct['name']}: {clip(str(e), 80)}")
            print(f"{acct['name']}: 失败 {clip(str(e), 60)}")
    store.db.setdefault("runs", []).append({"at": iso(), "new": len(total), "errors": errs})
    store.db["runs"] = store.db["runs"][-50:]
    store.save()
    write_dashboard(data_dir, cfg)
    print(f"共 {len(total)} 条新推文，数据已写入 {data_dir}")
    if errs and len(errs) == len(cfg["accounts"]):
        return 2
    return 0


def _focus_list(cfg: dict, arg_focus: str = "") -> list[str]:
    if arg_focus:
        return [w.strip() for w in re.split(r"[,，、\s]+", arg_focus) if w.strip()]
    return [w for w in (cfg.get("focus") or []) if w]


def cmd_digest(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    store = Store(data_dir)
    focus = _focus_list(cfg, getattr(args, "focus", "") or "")
    arts = store.new_articles() if not args.all else sorted(
        store.db["articles"], key=lambda a: (a.get("published") or a.get("fetched_at") or ""), reverse=True)
    days = getattr(args, "days", None)
    if days is None:
        days = WINDOW_DAYS
    arts = [a for a in arts if within_window(a, days)]
    if args.account:
        arts = [a for a in arts if args.account in a["account"]]
    if getattr(args, "only_focus", False) and focus:
        arts = [a for a in arts if focus_hits(a, focus)]
    arts = arts[: args.limit]
    if args.json:
        out = []
        for a in arts:
            b = dict(a)
            if focus:
                b["focus_hits"] = focus_hits(a, focus)
            out.append(b)
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        print(render_digest(arts, focus=focus))
    if args.ack and arts:
        store.ack([a["id"] for a in arts])
        store.save()
        write_dashboard(data_dir, cfg)
        if not args.json:
            log(f"（已标记 {len(arts)} 条为已读）")
    return 0


def cmd_report(args, cfg_path, data_dir):
    """把最近 N 天的推文汇总成一份 markdown 日报。"""
    cfg = ensure_config(cfg_path)
    store = Store(data_dir)
    focus = _focus_list(cfg, getattr(args, "focus", "") or "")
    days = int(args.days if getattr(args, "days", None) is not None else (WINDOW_DAYS or 30))
    days = max(1, days)
    since = now() - timedelta(days=days)
    arts = []
    for a in store.db["articles"]:
        try:
            t = datetime.fromisoformat(a.get("published") or a.get("fetched_at") or "")
        except ValueError:
            continue
        if t.tzinfo is None:
            t = t.replace(tzinfo=CST)
        if t >= since:
            arts.append(a)
    if args.account:
        arts = [a for a in arts if args.account in a["account"]]
    arts.sort(key=lambda a: (a.get("published") or a.get("fetched_at") or ""), reverse=True)

    by_acct: dict[str, list[dict]] = {}
    for a in arts:
        by_acct.setdefault(a["account"], []).append(a)
    out = [f"# 公众号推文汇总（近 {days} 天）", "",
           f"生成：{now().strftime('%Y-%m-%d %H:%M')}　共 {len(arts)} 篇　"
           f"{len(by_acct)} 个号", ""]
    if focus:
        hot = [(a, focus_hits(a, focus)) for a in arts]
        hot = [(a, h) for a, h in hot if h]
        if hot:
            out.append(f"## 值得先看（{len(hot)}）")
            for a, h in hot:
                out.append(f"- **{a['title']}**（{a['account']}·{'、'.join(h)}）　{a['url']}")
            out.append("")
    for acct, items in sorted(by_acct.items(), key=lambda kv: -len(kv[1])):
        out.append(f"## {acct}（{len(items)} 篇）")
        for a in items:
            when = (a.get("published") or a.get("fetched_at") or "")[:10]
            out.append(f"- **{a['title']}**　`{when}`")
            if a.get("summary"):
                out.append(f"  {clip(str(a['summary']).replace(chr(10), ' '), 120)}")
            if a.get("points"):
                out.append("  要点：" + "，".join(f"{k}：{v}" for k, v in a["points"].items()))
            out.append(f"  {a['url']}")
        out.append("")
    text = "\n".join(out).strip() + "\n"
    if args.out:
        p = Path(args.out)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        print(f"已写入 {p}（{len(arts)} 篇）")
    else:
        print(text)
    return 0 if arts else 1


def cmd_watch(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    set_proxy(args.proxy or cfg.get("proxy") or "")
    interval = args.interval or int(cfg.get("interval_sec") or 300)
    rounds = 0
    print(f"开始盯梢：{len(cfg['accounts'])} 个号，每 {interval}s 一轮，Ctrl+C 停。")
    while True:
        rounds += 1
        store = Store(data_dir)
        fresh = []
        for acct in cfg["accounts"]:
            try:
                got = _fetch_one(cfg, store, acct, args.limit)
                fresh.extend(got)
            except Exception as e:
                log(f"! {acct['name']}：{clip(str(e), 90)}")
        if fresh:
            store.save()
            write_dashboard(data_dir, cfg)
            print("\n" + render_digest(fresh, focus=_focus_list(cfg)) + "\n")
            hook = (cfg.get("notify") or {}).get("webhook") or ""
            if hook:
                notify(hook, render_notify_text(fresh), title=f"新推文 {len(fresh)} 篇")
        else:
            vlog(f"第 {rounds} 轮：无新推文")
        if args.once:
            return 0
        time.sleep(interval)


def render_notify_text(articles: list[dict]) -> str:
    out = []
    for a in articles[:5]:
        out.append(f"**{a['account']}**｜{a['title']}")
        if a.get("summary"):
            out.append(clip(a["summary"].replace("\n", " "), 120))
        out.append(a["url"])
    return "\n".join(out)


def cmd_serve(args, cfg_path, data_dir):
    import functools
    import http.server
    import socketserver

    ALLOWED_FILES = {"dashboard.html", "feed.json"}

    cfg = ensure_config(cfg_path)
    store = Store(data_dir)
    store.save()
    write_dashboard(data_dir, cfg)

    class Handler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, fmt, *a):
            vlog("serve: " + fmt % a)

        def do_GET(self):
            path = self.path.split("?", 1)[0].split("#", 1)[0]
            # 首页直接给看板，不暴露目录列表
            if path in ("/", "/index.html", "/radar", "/radar/"):
                self.path = "/dashboard.html"
            elif path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
                return None
            elif path.lstrip("/") not in ALLOWED_FILES:
                # 白名单之外一律 404：别把 store.json 这种内部文件晾在局域网上
                self.send_error(404, "Not Found")
                return None
            return super().do_GET()

        def list_directory(self, p):
            self.send_error(403, "Forbidden")
            return None

    handler = functools.partial(Handler, directory=str(data_dir))
    port = args.port
    with socketserver.ThreadingTCPServer(("0.0.0.0", port), handler) as httpd:
        httpd.allow_reuse_address = True
        ips = []
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            ips.append(s.getsockname()[0])
            s.close()
        except Exception:
            pass
        print(f"看板已开：http://127.0.0.1:{port}/")
        for ip in ips:
            print(f"手机同网：http://{ip}:{port}/")
        print("数据每轮 fetch 后自动更新，页面 60s 自动刷新。Ctrl+C 停。")

        # --idle-exit N：N 秒没人看就自己退出，别在后台白占内存（按钮打开的那种用法）
        idle = int(getattr(args, "idle_exit", 0) or 0)
        if idle > 0:
            last = {"t": time.time()}

            def _touch(*_a):
                last["t"] = time.time()

            orig_get = Handler.do_GET

            def do_GET(self):
                _touch()
                return orig_get(self)

            Handler.do_GET = do_GET

            def _watch():
                while True:
                    time.sleep(5)
                    if time.time() - last["t"] > idle:
                        vlog(f"看板 {idle}s 没人访问，自己退出")
                        os._exit(0)

            threading.Thread(target=_watch, daemon=True).start()
            print(f"{idle} 秒没人看就自动关掉（--idle-exit 可调）。")
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("bye")
    return 0


def cmd_article(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    set_proxy(args.proxy or cfg.get("proxy") or "")
    target = args.target
    url = target
    if not target.startswith("http"):
        store = Store(data_dir)
        a = store.by_id.get(target)
        if not a:
            log(f"找不到 id={target}")
            return 1
        url = a["url"]
    page, final = http_get(url, headers={"User-Agent": UA_MOBILE, "Referer": "https://mp.weixin.qq.com/"})
    art = parse_article(page)
    text = art["body"] or strip_html(page)
    summary, mode = build_summary(art["title"] or target, text, cfg)
    pts = extract_points(text)
    if args.json:
        print(json.dumps({**art, "url": final, "summary": summary, "points": pts,
                          "summary_mode": mode, "body": clip(text, args.max_chars)}, ensure_ascii=False, indent=2))
    else:
        print(f"# {art['title']}")
        print(f"- 公众号：{art['account']}　时间：{art.get('published', '')}　阅读：{art.get('read_num', '')}")
        print(f"- 链接：{final}")
        print(f"\n## 摘要（{mode}）\n{summary}")
        if pts:
            print("\n## 要点\n" + "\n".join(f"- {k}：{v}" for k, v in pts.items()))
        print(f"\n## 正文（前 {args.max_chars} 字）\n{clip(text, args.max_chars)}")
    return 0


def cmd_from_html(args, cfg_path, data_dir):
    cfg = ensure_config(cfg_path)
    target = Path(args.file)
    files = [target]
    if target.is_dir():
        files = sorted([p for p in target.rglob("*") if p.suffix.lower() in (".html", ".htm", ".mhtml")])
        if not files:
            print(f"{target} 里没有 .html/.htm 文件。")
            return 1
    items, flat = [], []
    for p in files:
        try:
            got = Sources.from_html_file(p)
        except Exception as e:
            log(f"! 跳过 {p.name}：{e}")
            continue
        for it in got:
            it.setdefault("account", "")
            flat.append(it)
    items = flat
    if not items:
        print("没解析出文章。确认保存的是公众号列表页/文章页，而不是登录页。")
        return 1
    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
        return 0
    if len(items) == 1 and items[0].get("kind") == "article":
        it = items[0]
        print(f"# {it['title']}")
        if it.get("account"):
            print(f"公众号：{it['account']}　发布：{it.get('published') or '未标出'}")
        pts = extract_points(it.get("body", ""))
        print(f"\n摘要（{len(it.get('digest', ''))} 字）：\n{it.get('digest', '')}")
        if pts:
            print("\n要点：")
            for k, v in pts.items():
                print(f"- {k}：{v}")
        return 0
    print(f"解析到 {len(items)} 条：")
    for i in items:
        tag = "（文章正文）" if i.get("kind") == "article" else ""
        line = f"- {i['title']}　{i.get('published') or ''}{tag}"
        print(line)
        if i.get("digest"):
            print(f"  {i['digest']}")
        if i.get("url"):
            print(f"  {i['url']}")
    return 0


def cmd_selftest(args, cfg_path, data_dir):
    """离线自检：解析器 / 摘要 / 去重 / 看板，全用内置样例，不需要网络。"""
    fx = SKILL_DIR / "tests" / "fixtures"
    fails = []

    def check(name, cond, detail=""):
        print(("  OK  " if cond else "  FAIL") + f" {name}" + (f"  {detail}" if detail and not cond else ""))
        if not cond:
            fails.append(name)

    print("1) RSS 解析")
    rss = (fx / "feed.xml").read_text(encoding="utf-8")
    items = parse_rss(rss)
    check("条目数 = 3", len(items) == 3, str(len(items)))
    check("标题正确", items and items[0]["title"] == "选课通知：2026 春季学期", items[0]["title"] if items else "")
    check("时间解析", bool(items and items[0]["published"]), items[0]["published"] if items else "")

    print("2) 搜狗账号搜索页解析")
    page = (fx / "sogou_accounts.html").read_text(encoding="utf-8")
    cands = parse_sogou_accounts(page)
    check("找到 2 个候选", len(cands) == 2, str(cands))
    check("openid 正确", cands and cands[0]["openid"] == "oIWsFt9testOPENID001")

    print("3) 搜狗文章列表页解析")
    gzh = (fx / "sogou_gzh.html").read_text(encoding="utf-8")
    arts = parse_sogou_gzh(gzh)
    check("条数 = 2", len(arts) == 2, str(len(arts)))
    check("第一条标题", arts and "讲座" in arts[0]["title"], arts[0]["title"] if arts else "")

    print("4) 搜狗跳转还原")
    link_page = (fx / "sogou_link.html").read_text(encoding="utf-8")
    real = resolve_sogou_link(link_page)
    check("拼出 mp 链接", real.startswith("https://mp.weixin.qq.com/s?"), real)

    print("5) mp profile_ext msgList 解析")
    mp = (fx / "mp_profile.html").read_text(encoding="utf-8")
    msgs = parse_mp_msgs(mp)
    check("条数 = 3（2 主 + 1 多图文）", len(msgs) == 3, str(len(msgs)))
    check("链接以 https 开头", msgs and msgs[0]["url"].startswith("https://mp.weixin.qq.com/s?"), msgs[0]["url"] if msgs else "")

    print("6) 文章正文解析")
    artp = (fx / "article.html").read_text(encoding="utf-8")
    art = parse_article(artp)
    check("标题", "选课" in art["title"], art["title"])
    check("公众号名", art["account"] == "中国民航大学教务处", art["account"])
    check("正文长度 > 100", len(art["body"]) > 100, str(len(art["body"])))
    check("正文不含标签", "<" not in art["body"])
    check("时间戳解析", bool(art["published"]), art["published"])

    print("7) 摘要与要点")
    s = summarize_local(art["title"], art["body"], 220)
    check("摘要非空且 ≤ 220", 0 < len(s) <= 220, f"{len(s)}")
    pts = extract_points(art["body"])
    check("抽到『时间』", "时间" in pts, str(pts))
    check("抽到『截止』", "截止" in pts, str(pts))

    print("8) 去重键")
    k1 = norm_key("https://mp.weixin.qq.com/s?__biz=MzA1&mid=100&idx=1&sn=abc")
    k2 = norm_key("https://mp.weixin.qq.com/s?__biz=MzA1&mid=100&idx=1&sn=abc&scene=21")
    k3 = norm_key("https://mp.weixin.qq.com/s?__biz=MzA1&mid=101&idx=1&sn=def")
    check("同文同键", k1 == k2, f"{k1} vs {k2}")
    check("异文异键", k1 != k3)

    print("9) 存储 + 看板")
    import shutil
    td = SKILL_DIR / ".selftest-tmp"
    if td.exists():
        shutil.rmtree(td, ignore_errors=True)
    td.mkdir(parents=True, exist_ok=True)
    try:
        st = Store(td)
        cfg = default_config()
        it = {"title": items[0]["title"], "url": items[0]["url"], "published": items[0]["published"]}
        a = st.add("中国民航大学教务处", it, s, "local", "rss")
        st.add("中国民航大学教务处", it, s, "local", "rss")
        check("id 稳定", a["id"] == sha1(norm_key(it["url"], it["title"]))[:12])
        st.save()
        feed = json.loads((td / "feed.json").read_text(encoding="utf-8"))
        check("feed.json 有数据", len(feed["articles"]) >= 1)
        write_dashboard(td, cfg)
        dash = (td / "dashboard.html").read_text(encoding="utf-8")
        check("看板含 fetch(feed.json)", "feed.json" in dash)
        check("看板是合法 HTML", dash.startswith("<!DOCTYPE html") and dash.rstrip().endswith("</html>"))
    finally:
        shutil.rmtree(td, ignore_errors=True)

    print("10) 摘要文本渲染")
    d = render_digest([a])
    check("digest 含标题", a["title"] in d)
    check("digest 含链接", a["url"] in d)

    print("11) from-html 单篇兜底")
    art_page = (fx / "article.html").read_text(encoding="utf-8")
    page_items = Sources.parse_page(art_page)
    check("文章页识别为 1 条", len(page_items) == 1, f"实际 {len(page_items)}")
    if page_items:
        check("文章页标题", "选课" in page_items[0]["title"], page_items[0]["title"])
        check("文章页带摘要", len(page_items[0]["digest"]) > 10)
    list_items = Sources.parse_page((fx / "sogou_gzh.html").read_text(encoding="utf-8"))
    check("列表页仍识别为多条", len(list_items) >= 2, f"实际 {len(list_items)}")

    print("12) 搜狗空页判定")
    check("真无结果", sogou_verdict("…没有找到相关的微信公众号…", []) == "empty")
    check("静默拦截", sogou_verdict("<html><body>short</body></html>", []) == "blocked")
    check("antispider 拦截", sogou_verdict("x" * 5000 + "antispider", []) == "blocked")
    check("有候选=ok", sogou_verdict("whatever", [{"name": "a", "openid": "b"}]) == "ok")

    print("13) 关注词 + 日报")
    fa = {"account": "中国民航大学教务处", "title": "关于2026年春季学期选课的通知",
          "summary": "12 月 1 日开始选课，12 月 5 日截止。", "digest": "", "points": {},
          "url": "https://mp.weixin.qq.com/s/abc", "published": iso(), "state": "new", "id": "x1"}
    fb = {"account": "航大青年", "title": "校园摄影比赛征稿", "summary": "记录校园里的春天。",
          "digest": "", "points": {}, "url": "https://mp.weixin.qq.com/s/def",
          "published": iso(), "state": "new", "id": "x2"}
    check("命中选课", focus_hits(fa, ["选课", "考试"]) == ["选课"])
    check("不命中", focus_hits(fb, ["选课"]) == [])
    dig = render_digest([fa, fb], focus=["选课"])
    check("digest 有重点块", "命中关注词（1）" in dig)
    check("digest 有星标", "★" in dig)
    check("无关注词时不加重点块", "命中关注词" not in render_digest([fa, fb]))

    print("14) report 生成")
    td2 = SKILL_DIR / ".selftest-tmp2"
    if td2.exists():
        shutil.rmtree(td2, ignore_errors=True)
    td2.mkdir(parents=True, exist_ok=True)
    try:
        st2 = Store(td2)
        st2.add("中国民航大学教务处", {"title": fa["title"], "url": fa["url"], "published": iso()}, s, "local", "rss")
        st2.add("航大青年", {"title": fb["title"], "url": fb["url"], "published": iso()}, "摄影比赛", "local", "rss")
        st2.save()
        rep = td2 / "report.md"
        rc = cmd_report(argparse.Namespace(days=7, account=None, out=str(rep), focus=""),
                        td2 / "cfg.json", td2)
        txt = rep.read_text(encoding="utf-8") if rep.exists() else ""
        check("report 返回 0", rc == 0, f"rc={rc}")
        check("report 有文件", rep.exists())
        check("report 含两个号", "中国民航大学教务处" in txt and "航大青年" in txt)
        check("report 含标题", "选课" in txt)
    finally:
        shutil.rmtree(td2, ignore_errors=True)

    print("15) mp homepage 合集页解析")
    hp_file = fx / "mp_homepage.html"
    if hp_file.exists():
        hp = parse_mp_homepage(hp_file.read_text(encoding="utf-8", errors="replace"))
        check("有条目", len(hp) >= 3, f"={len(hp)}")
        check("标题非空", bool(hp and hp[0]["title"]))
        check("链接是 https", bool(hp and hp[0]["url"].startswith("https://mp.weixin.qq.com/s")))
        check("链接不含 #wechat_redirect", all("#wechat_redirect" not in i["url"] for i in hp))
        check("有发布时间", bool(hp and hp[0]["published"]))
        check("去重", len({i["url"].split("&sn=")[0] for i in hp}) == len(hp) or len(hp) < 3)
        check("空页不炸", parse_mp_homepage("<html>nothing</html>") == [])
    else:
        check("homepage fixture 存在", False)

    print("16) 微信客户端 OCR 卡片解析")
    ocr_file = fx / "weixin_ocr.json"
    if ocr_file.exists():
        ocr = json.loads(ocr_file.read_text(encoding="utf-8"))
        wk = parse_weixin_cards(ocr["lines"], ["中航大创新创业", "宁夏图书馆", "航大青年",
                                               "中国民航大学", "方林装饰"])
        check("解析出卡片", len(wk) >= 2, f"={len(wk)}")
        check("没把会话列表当卡片", all("文件传输" not in c["title"] for c in wk))
        check("号名认得准", any(c["account"] == "中航大创新创业" for c in wk))
        check("标题带全『创遇空间站』", any("创遇空间站" in c["title"] for c in wk))
        check("拿到发布时间", any(c["published"] for c in wk))
        check("空输入不炸", parse_weixin_cards([], ["航大青年"]) == [])
        check("时间『23 小时前』",
              parse_weixin_time("23 小时前")[:13] == (now() - timedelta(hours=23)).isoformat()[:13])
        check("时间『11／22』", parse_weixin_time("11／22").endswith("T00:00:00+08:00"),
              parse_weixin_time("11／22"))
        check("时间『昨天』", bool(parse_weixin_time("昨天 20:31")))
    else:
        check("weixin fixture 存在", False)

    print("17) 微信「公众号主页」解析")
    prof_file = fx / "weixin_profile.json"
    if prof_file.exists():
        prof = json.loads(prof_file.read_text(encoding="utf-8"))
        pl = parse_weixin_profile(prof["lines"], ["航大青年", "中国民航大学", "中国民航大学教务处"])
        check("解析出文章", len(pl) >= 2, f"={len(pl)}")
        check("号名对", all(p["account"] == "航大青年" for p in pl),
              str({p["account"] for p in pl}))
        check("没把合集 chips 当文章", all("党史" not in p["title"] for p in pl))
        check("没把所在地当文章", all("天津东丽" not in p["title"] for p in pl))
        check("标题含『科创』", any("科创" in p["title"] for p in pl))
        check("时间认不出留空", all(p["published"] in (None, "") for p in pl))
        check("不是主页时返回空", parse_weixin_profile(
            [{"text": "公众号", "x": 10, "y": 10, "w": 60, "h": 20}], ["航大青年"]) == [])
    else:
        check("profile fixture 存在", False)

    print()
    print("18) mp 时间线（profile_ext f=json）")
    mpp = fx / "mp_profile.json"
    if mpp.exists():
        got = parse_mp_profile_json(mpp.read_text(encoding="utf-8"))
        check("ret=0", got["ret"] == 0, str(got["ret"]))
        check("号名 = 航大青年", got["nickname"] == "航大青年", got["nickname"])
        check("解析出 ≥8 条", len(got["articles"]) >= 8, f"={len(got['articles'])}")
        check("附条也进来了（wps 那条）",
              any("wps" in a["title"].lower() for a in got["articles"]))
        check("有真实链接", all(a["url"].startswith("https://mp.weixin.qq.com/s?")
                                for a in got["articles"]))
        check("时间是个真时间", all(a["published"] for a in got["articles"]))
        check("能继续翻页", got["can_continue"] is True)
        check("坏输入不炸", parse_mp_profile_json("<html>验证</html>")["articles"] == [])
        bad = parse_mp_profile_json('{"ret":-3,"errmsg":"no session"}')
        check("no session 认得出", bad["ret"] == -3 and bad["articles"] == [])
    else:
        check("mp_profile fixture 存在", False)

    print()
    if fails:
        print(f"自检失败 {len(fails)} 项：{', '.join(fails)}")
        return 1
    print("自检全过 ✔")
    return 0


def build_parser():
    p = argparse.ArgumentParser(prog="wxradar", description="微信公众号推文雷达")
    p.add_argument("--config", default=str(DEFAULT_CONFIG))
    p.add_argument("--data", default=str(DEFAULT_DATA))
    p.add_argument("--proxy", default="", help="HTTP 代理，如 http://127.0.0.1:7897")
    p.add_argument("-v", "--verbose", action="store_true")
    p.add_argument("--version", action="version", version=f"wxradar {VERSION}")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("init", help="初始化配置与数据目录")
    d = sub.add_parser("doctor", help="体检数据源")
    d.add_argument("--account")
    d = sub.add_parser("discover", help="搜狗补 openid")
    d.add_argument("--account")

    f = sub.add_parser("fetch", help="抓一轮")
    f.add_argument("--account")
    f.add_argument("--limit", type=int, default=8)
    f.add_argument("--source", default="",
                   help="临时指定所有号用同一个源（rss/weixin/sogou/mp_profile/homepage），不改 config")

    g = sub.add_parser("digest", help="打印新推文")
    g.add_argument("--all", action="store_true")
    g.add_argument("--account")
    g.add_argument("--limit", type=int, default=20)
    g.add_argument("--json", action="store_true")
    g.add_argument("--ack", action="store_true")
    g.add_argument("--focus", default="", help="关注词，逗号分隔，覆盖 config 里的 focus")
    g.add_argument("--only-focus", action="store_true", dest="only_focus", help="只列命中关注词的")
    g.add_argument("--days", type=int, default=None,
                   help="只看最近 N 天的推文，默认用 config.window_days（30），0 = 不限制")

    r = sub.add_parser("report", help="最近 N 天汇总成日报")
    r.add_argument("--days", type=int, default=None,
                   help="统计最近 N 天，默认用 config.window_days（30）")
    r.add_argument("--account")
    r.add_argument("--out", default="", help="写成文件，不给就打到屏幕")
    r.add_argument("--focus", default="")

    w = sub.add_parser("watch", help="循环盯梢")
    w.add_argument("--interval", type=int, default=0)
    w.add_argument("--limit", type=int, default=6)
    w.add_argument("--once", action="store_true")

    s = sub.add_parser("serve", help="本地看板服务")
    s.add_argument("--port", type=int, default=8765)
    s.add_argument("--idle-exit", dest="idle_exit", type=int, default=0,
                   help="多少秒没人访问就自动退出（0=一直开着）")

    a = sub.add_parser("article", help="单篇正文+摘要")
    a.add_argument("target", help="URL 或文章 id")
    a.add_argument("--json", action="store_true")
    a.add_argument("--max-chars", type=int, default=1500, dest="max_chars")

    h = sub.add_parser("from-html", help="解析本地保存的页面")
    h.add_argument("file")
    h.add_argument("--json", action="store_true")

    sub.add_parser("selftest", help="离线自检")
    return p


def main(argv=None):
    global VERBOSE
    args = build_parser().parse_args(argv)
    VERBOSE = bool(args.verbose)
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    cfg_path = Path(args.config).expanduser().resolve()
    data_dir = Path(args.data).expanduser().resolve()
    table = {
        "init": cmd_init, "doctor": cmd_doctor, "discover": cmd_discover,
        "fetch": cmd_fetch, "digest": cmd_digest, "watch": cmd_watch,
        "report": cmd_report,
        "serve": cmd_serve, "article": cmd_article, "from-html": cmd_from_html,
        "selftest": cmd_selftest,
    }
    fn = table.get(args.cmd)
    if not fn:
        log("未知命令")
        return 2
    if args.cmd != "init":
        ensure_config(cfg_path)
    try:
        return fn(args, cfg_path, data_dir) or 0
    except SourceBlocked as e:
        print(f"抓不到：{e}", file=sys.stderr)
        print("下一步：①换网络（手机热点）再试 ②配 rss ③用 from-html 解析导出的页面，见 references/sources.md",
              file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\n停了。", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())
