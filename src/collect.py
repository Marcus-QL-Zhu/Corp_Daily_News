"""采集层：RSS + 网页列表，支持条件请求（ETag / Last-Modified）

只做抓取与解析，不做任何判断。
304 表示内容未变，不消耗流量、不判定、不报警。
"""
import re
import html as htmlmod
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}


def _cond_headers(etag=None, last_modified=None):
    h = dict(HEADERS)
    if etag:
        h["If-None-Match"] = etag
    if last_modified:
        h["If-Modified-Since"] = last_modified
    return h


def _clean(text):
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    text = htmlmod.unescape(text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_date(raw):
    if not raw:
        return None
    raw = raw.strip()
    try:
        dt = parsedate_to_datetime(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    # 2026-11-27 code review：原来的切片写法 raw[:len(fmt)+6] 对带毫秒的
    # ISO 时间戳会截错，导致解析失败返回 None（实测
    # "2026-11-27T10:00:00.123456+08:00" → None）。
    # 改成 fromisoformat 优先，它能处理任意精度的小数秒。
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        pass
    for fmt in ("%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d %H:%M:%S",
                "%Y-%m-%d", "%Y/%m/%d %H:%M", "%Y-%m-%dT%H:%M:%S.%f%z", "%b %d, %Y"):
        try:
            dt = datetime.strptime(raw, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except Exception:
            continue
    return None


def parse_rss(content, limit=30):
    """从 RSS/Atom 字节解析出条目。

    源站声明的编码与实际字节不一致时会整份解析失败。实测 DigiTimes 的
    daily.xml 声明 UTF-8，但正文里有 2 个非法 UTF-8 字节（0xa1 0xa6，
    本该是全角引号），ET.fromstring 直接抛 ParseError —— 整个源静默
    消失（poll.log 里天天报 [FAIL] digitimes），日报从此少一个信源。
    这里先按 UTF-8 宽松解码、替换非法字节，再交给 XML 解析器。
    """
    if isinstance(content, bytes):
        try:
            content = content.decode("utf-8")
        except UnicodeDecodeError:
            content = content.decode("utf-8", errors="replace")
    root = ET.fromstring(content)
    items = []
    for node in root.iter():
        if node.tag.split("}")[-1] not in ("item", "entry"):
            continue
        d = {}
        for ch in node:
            tag = ch.tag.split("}")[-1]
            if tag not in ("title", "link", "description", "summary", "pubDate",
                           "published", "updated", "content", "encoded"):
                continue
            val = ch.text or ""
            if tag == "link" and not val:
                val = ch.attrib.get("href", "")
            if not d.get(tag):
                d[tag] = val
        title = _clean(d.get("title"))
        url = (d.get("link") or "").strip()
        if not url or not title:
            continue
        summary = _clean(d.get("description") or d.get("summary") or
                         d.get("content") or d.get("encoded"))[:600]
        pub = _parse_date(d.get("pubDate") or d.get("published") or d.get("updated"))
        items.append({"title": title, "url": url, "summary": summary, "published": pub})
        if len(items) >= limit:
            break
    return items


def parse_web_list(src, text, limit=30):
    """按 src['pattern'] 匹配 href，抽出标题。

    src['must_match']（可选）：标题必须命中的正则。用于综合型列表页
    （新品频道/关键词检索页）——只留自家与核心竞对的条目，不把全站
    几十条无关内容送进评分，省 token 也压噪声。
    """
    pat = re.compile(src["pattern"])
    must = re.compile(src["must_match"]) if src.get("must_match") else None
    base = src.get("base", "")
    title_selector = src.get("title_selector")
    date_selector = src.get("date_selector")
    list_selector = src.get("list_selector")
    if list_selector:
        product_list = BeautifulSoup(text, "html.parser").select_one(list_selector)
        if product_list is None:
            raise ValueError("响应中找不到信源列表")
        text = str(product_list)
    out, seen = [], set()
    matched_href = False
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', text, re.S):
        href, inner = m.group(1), m.group(2)
        if not pat.search(href):
            continue
        matched_href = True
        published = None
        if title_selector:
            card = BeautifulSoup(inner, "html.parser")
            heading = card.select_one(title_selector)
            if heading is None:
                continue
            title = " ".join(heading.get_text(" ", strip=True).split())
            if date_selector:
                date = card.select_one(date_selector)
                if date:
                    published = _parse_date(date.get_text(" ", strip=True))
        else:
            title = _clean(inner)
        if src.get("title_strip"):
            title = re.sub(src["title_strip"], "", title).strip()
        if len(title) < 8 or (not title_selector and len(title) > 110):
            continue
        if must and not must.search(title):
            continue
        url = href if href.startswith("http") else base.rstrip("/") + "/" + href.lstrip("/")
        if url in seen:
            continue
        seen.add(url)
        out.append({"title": title, "url": url, "summary": "", "published": published})
        if len(out) >= limit:
            break
    if list_selector and not matched_href:
        raise ValueError("信源列表中没有匹配的文章链接")
    return out


def collect_one(src, etag=None, last_modified=None, timeout=None):
    """抓一个源。

    返回 {ok, not_modified, source, count, items, etag, last_modified, ms, error?}
    """
    t0 = time.time()
    timeout = src.get("request_timeout", 20) if timeout is None else timeout
    attempts = src.get("fetch_attempts", 1)
    headers = _cond_headers(etag, last_modified)
    try:
        for attempt in range(1, attempts + 1):
            try:
                r = requests.get(src["url"], headers=headers, timeout=timeout)
                break
            except (requests.exceptions.Timeout, requests.exceptions.ConnectionError) as e:
                if attempt == attempts or isinstance(e, requests.exceptions.SSLError):
                    raise
                time.sleep(attempt)
        if r.status_code == 304:
            if src.get("min_items") or src.get("list_selector"):
                raise ValueError("未返回完整列表，无法验证内容")
            return {"ok": True, "not_modified": True, "source": src["id"],
                    "count": 0, "items": [], "ms": int((time.time() - t0) * 1000)}
        r.raise_for_status()

        if src["kind"] == "rss":
            items = parse_rss(r.content)
            if src.get("must_match"):
                pat = re.compile(src["must_match"])
                items = [x for x in items if pat.search(x["title"]) or pat.search(x.get("summary") or "")]
        else:
            # 部分站点（如电子发烧友）响应头不带 charset，requests 会退回
            # ISO-8859-1，中文标题全成乱码。有 meta charset 时按内容猜。
            if "charset=" not in (r.headers.get("Content-Type") or "").lower():
                r.encoding = r.apparent_encoding or "utf-8"
            items = parse_web_list(src, r.text)

        minimum = src.get("min_items", 0)
        if len(items) < minimum:
            raise ValueError(f"解析到 {len(items)} 条新闻，低于预期最少 {minimum} 条")

        for it in items:
            it["source_id"] = src["id"]
            it["source_name"] = src["name"]
            it["source_tier"] = src["tier"]

        return {"ok": True, "not_modified": False, "source": src["id"],
                "count": len(items), "items": items,
                "etag": r.headers.get("ETag"),
                "last_modified": r.headers.get("Last-Modified"), "attempts": attempt,
                "ms": int((time.time() - t0) * 1000)}
    except Exception as e:
        return {"ok": False, "not_modified": False, "source": src["id"],
                "error": f"{type(e).__name__}: {e}", "count": 0, "items": [], "attempts": attempt,
                "ms": int((time.time() - t0) * 1000)}


def collect_all(sources, verbose=True, use_cache=False):
    """全量抓取。use_cache=True 时带条件请求（突发轮询用）。

    每次抓取都记进 source_health（成功清零 / 失败累加），
    供日报与飞书告警判断「哪个源坏了、坏了多久」。
    """
    import state
    out = []
    for src in sources:
        if not src.get("enabled", True):
            continue
        etag = lm = None
        # Configured content checks require a complete response.
        use_validators = use_cache and not (src.get("min_items") or src.get("list_selector"))
        if use_validators:
            etag, lm = state.get_http(src["id"])
        res = collect_one(src, etag, lm)
        # 健康度记账：304（未变更）也算「这个源活着」。
        # 解析失败 / 超时 / HTTP 错误都算失败。
        try:
            if res.get("ok"):
                state.record_source_ok(src["id"])
            else:
                state.record_source_fail(src["id"], res.get("error") or "")
        except Exception:
            pass
        if res.get("ok") and not res.get("not_modified"):
            if use_validators and (res.get("etag") or res.get("last_modified")):
                state.set_http(src["id"], res.get("etag"), res.get("last_modified"))
        if verbose:
            attempts = res.get("attempts", 1)
            retry = f"  请求 {attempts} 次" if attempts > 1 else ""
            if not res["ok"]:
                print(f"  [FAIL] {res['source']:16} {res['error'][:70]}{retry}")
            elif res.get("not_modified"):
                print(f"  [304]  {res['source']:16} 未变更")
            else:
                print(f"  [OK]   {res['source']:16} {res['count']:3d} 条  {res['ms']}ms{retry}")
        out.append(res)
    return out
