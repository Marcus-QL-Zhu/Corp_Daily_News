"""LLM 判重质量门（2026-12-04）

词面相似度（dedup.same_event）只能挡住「标题几乎一样」的重复；
「同事件换标题/换措辞」它抓不到：

  2026-12-04 兆易 GD32H7 两条 —— sim=0.5333，差 0.0167 没过 0.55 门槛；
  2026-12-04 长电 XDFOI / XDIPE —— sim=0.333，但同公司同一天同一场大会。

这里把「全部待发稿」按顺序编号一次性交给模型（标题 + 正文前 N 字），
让模型找出重复组，并**指定每组保留哪一条**（信息密度更高、更客观描述
事实的那条）。本地按编号删除，删完再跑一轮校验，返回空组才算收敛。

鲁棒性（Marcus 定，2026-12-04）：
  - 模型输出不合法 → 本轮作废，走重试，绝不让流水线卡住/崩掉
  - 单次调用有读超时；幂等重试 N 次（temperature=0）
  - N 次都失败 → **带着可能重复的稿件照常发报**，只记日志（degraded）
  - 任何情况下都不会把待发列表删空
"""
import json
import os
import re
import time

import analyze
import config as _config

# 兼容：从 analyze 复用 HTTP 层（同一 base/model/key，含 429/5xx 退避）
DEFAULT_MODEL = analyze.MODEL

SYSTEM_PROMPT = """你在为一家半导体公司的内部新闻日报做发布前的判重质检。

输入是当天**全部待发新闻**，按顺序编号，每条给「标题」与「正文前若干字」。
你的任务是找出**报道同一件事**的重复条目（同一事件被多家媒体、多个来源、
换标题或换措辞重发都算），把每组归并，并决定保留哪一条。

判定「同一件事」的口径：
- 同一主体（公司/机构）+ 同一动作/事件，即使标题措辞差异很大，也算同一件事。
  例：「A公司发布X平台」与「A公司X平台取得新进展」如果指的是同一天同一场
  发布会上的同一件事，算重复。
- 同一场发布会/同一份公告/同一笔交易被拆成两篇报道，算重复。
  **这条要严格执行**：只要两篇的「主体 + 日期 + 场合（哪场大会/哪份公告/
  哪笔交易）」相同，就归为一组，不管它们分别讲了当场发布的哪个子平台、
  哪个子产品。读者关心的是「这家公司这天宣布了什么」，拆成两条就是重复。
- 只是同一家公司、同一产品线，但**不同时间、不同场合**的不同事件，不算重复。
- 同一公司同一天但是**不同的独立事件**（不同客户、不同交易），不算重复。
- 判断前先看每条内容里的日期与场合信息；看不到日期/场合时，宁可不合并。
- 拿不准时**不要合并**（漏合并只是重复，错合并会丢真新闻）。

优先遵守以下保护规则：
- 标为【已推突发】的稿件必须保留，严禁把它的编号放入 remove。
- 同组同时有已推突发和普通稿时，keep 必须是已推突发，remove 只能列普通稿。
- 两条已推突发均须保留，不要提议用其中一条替换另一条。
- 两组不得共用任何稿件编号。

普通稿之间决定保留哪一条（同组只保留一条）：
- 优先**信息密度更高**的：有具体型号/参数/金额/时间/客户名/数字的。
- 优先**更客观描述事实**的：少形容词、少营销腔、少"引领/赋能/重磅"这类通稿话术。
- 二者冲突时，信息密度优先。
- 若一组里的两条各自覆盖了对方没有的关键事实、合并会显著丢信息，
  仍要合并（只留一条），但保留那条要选**覆盖面更广、事实更多**的。
- 其余条目的编号放进 remove。

只输出 JSON 对象，不要任何解释：
{"groups": [{"keep": 3, "remove": [1, 7], "reason": "同一发布会的两篇报道"}]}

没有重复时输出 {"groups": []}。
编号必须是输入里出现过的编号；keep 不能出现在同一组的 remove 里。"""


def _snippet(it, n):
    """取「正文前 n 字」。优先用采集层原文摘要，退化到模型摘要。"""
    for k in ("_raw_summary", "summary"):
        s = (it.get(k) or "").strip()
        if s and len(s) >= 20:
            return s[:n]
    s = (it.get("summary") or it.get("title") or "").strip()
    return s[:n]


# ── 正文抓取兜底（2026-12-04）────────────────────────────────────────
# 实测 laoyaoba 的 RSS description 是空串：两条长电新闻采到的 summary=0 字。
# 只拿标题喂模型等于让它凭「XDFOI 平台进展」和「发布 XDIPE 平台」两个
# 不同的词猜，判不出重复。所以摘要不足时回退去抓原文正文前 N 字。
# 约束：单条超时、总并发上限、结果落盘缓存（同一 URL 只抓一次）。
BODY_CACHE_PATH = os.path.join(os.path.dirname(_config.DB_PATH), "llm-dedup-bodies.json")
_BODY_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
NOISE_RE = re.compile(
    r"(登录|注册|下载APP|扫码|关注我们|版权归|未经授权|免责声明|广告)")


def _load_body_cache():
    try:
        with open(BODY_CACHE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_body_cache(c):
    try:
        os.makedirs(os.path.dirname(BODY_CACHE_PATH), exist_ok=True)
        tmp = BODY_CACHE_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(c, f, ensure_ascii=False)
        os.replace(tmp, BODY_CACHE_PATH)
    except Exception:
        pass


def _clean_html(html):
    html = re.sub(r"<script.*?</script>|<style.*?</style>", " ", html,
                  flags=re.S | re.I)
    html = re.sub(r"<[^>]+>", " ", html)
    html = html.replace("&nbsp;", " ").replace("&amp;", "&")
    html = html.replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    return re.sub(r"\s+", " ", html).strip()


def _fetch_body(url, n, timeout):
    """抓原文，返回前 n 字正文。失败返回空串（不回退整个流程）。"""
    if not url:
        return ""
    try:
        import requests
        r = requests.get(url, timeout=timeout, headers={"User-Agent": _BODY_UA})
        if r.status_code != 200:
            return ""
        r.encoding = r.apparent_encoding or r.encoding
        html = r.text or ""
        # 先试 og:description / description（最干净）
        cands = re.findall(
            r'<meta[^>]+(?:name|property)=["\'](?:og:)?description["\'][^>]+'
            r'content=["\']([^"\']{20,})', html, re.I)
        for c in sorted(cands, key=len, reverse=True):
            c = _clean_html(c)
            if len(c) >= 40 and not NOISE_RE.search(c):
                return c[:n]
        body = _clean_html(html)
        # 去掉导航/版权噪声：按句切开，跳过短句与噪声句
        parts, buf = [], ""
        for sent in re.split(r"(?<=[。！？；])", body):
            s = sent.strip()
            if len(s) < 12 or NOISE_RE.search(s):
                continue
            buf += s
            if len(buf) >= n:
                break
        return buf[:n]
    except Exception:
        return ""


def _prepare_snippets(items, n, timeout, log):
    """为每条补齐可送入模型的正文片段（就地写 _llm_snippet）。

    只对「摘要不足 n*0.4」的条目抓原文，其余直接用摘要，避免无谓请求。
    有并发上限：模型调用本来就慢，抓正文不能成为新的长尾。
    """
    cache = _load_body_cache()
    need = []
    for it in items:
        s = _snippet(it, n)
        if len(s) >= n * 0.4:
            it["_llm_snippet"] = s
            continue
        k = it.get("_url_key") or ""
        if k and cache.get(k):
            it["_llm_snippet"] = (cache[k] or s)[:n]
            if len(it["_llm_snippet"]) >= n * 0.4:
                continue
        need.append(it)
    if not need:
        return 0

    from concurrent.futures import ThreadPoolExecutor
    fetched = 0

    def work(it):
        url = it.get("url") or ""
        body = _fetch_body(url, n, timeout)
        return it, body

    with ThreadPoolExecutor(max_workers=4) as ex:
        for it, body in ex.map(work, need):
            base = _snippet(it, n)
            best = body if len(body) > len(base) else base
            it["_llm_snippet"] = best[:n]
            if body:
                fetched += 1
                k = it.get("_url_key")
                if k:
                    cache[k] = body[:n]
    _save_body_cache(cache)
    log(f"      正文抓取：{len(need)} 条缺摘要，抓回 {fetched} 条")
    return fetched


def build_payload(cfg, items, snippet_len):
    lines = []
    for i, it in enumerate(items, 1):
        title = (it.get("title_zh") or it.get("title") or "").strip()
        body = it.get("_llm_snippet") or _snippet(it, snippet_len)
        tag = "【已推突发】" if it.get("_breaking_alert") else "【普通稿】"
        line = f"{i}. {tag} 标题：{title}\n   内容：{body}"
        if it.get("_breaking_alert") and it.get("summary"):
            line += f"\n   已推事实：{it['summary'][:snippet_len]}"
        lines.append(line)
    return (
        f"今天共有 {len(items)} 条待发新闻，按顺序编号如下：\n\n"
        + "\n\n".join(lines)
        + "\n\n请找出重复组并按指定 JSON 格式输出。"
    )


def _extract_json(text):
    """从模型输出里抠 JSON。容忍 ```json 包裹、前后废话。"""
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"^```(?:json)?\s*", "", t)
    t = re.sub(r"\s*```$", "", t)
    try:
        return json.loads(t)
    except Exception:
        pass
    m = re.search(r"\{.*\}", t, re.S)
    if m:
        try:
            return json.loads(m.group(0))
        except Exception:
            return None
    return None


class InvalidDedupResult(ValueError):
    """模型输出违反判重格式或保护规则。"""


def _validate(obj, items):
    """验证整个响应，通过后才允许修改候选集合。"""
    if not isinstance(obj, dict) or not isinstance(obj.get("groups"), list):
        raise InvalidDedupResult('必须返回含 groups 数组的 JSON 对象，例如 {"groups": []}。')
    out = []
    used = set()
    for pos, group in enumerate(obj["groups"], 1):
        if not isinstance(group, dict):
            raise InvalidDedupResult(f"第 {pos} 组必须是对象。")
        keep, remove = group.get("keep"), group.get("remove")
        if not isinstance(remove, list) or not remove:
            raise InvalidDedupResult(f"第 {pos} 组的 remove 必须是非空编号数组。")
        members = [keep, *remove]
        if any(type(num) is not int or not 1 <= num <= len(items) for num in members):
            raise InvalidDedupResult(f"第 {pos} 组的编号必须是 1 到 {len(items)} 之间的整数。")
        protected = [num for num in remove if items[num - 1].get("_breaking_alert")]
        if protected:
            nums = "、".join(str(num) for num in protected)
            raise InvalidDedupResult(
                f"第 {pos} 组的 remove 含已推突发 {nums}。保留已推突发，"
                "同组只删除重复的普通稿；若该组没有普通稿，请去掉该组。"
            )
        if len(set(members)) != len(members) or used.intersection(members):
            raise InvalidDedupResult(f"第 {pos} 组有组内或跨组重复编号，每条稿件只能出现一次。")
        used.update(members)
        out.append((keep - 1, [num - 1 for num in remove]))
    return out


def _call(cfg, items, snippet_len, model, timeout, log, feedback=None):
    # 退回 analyze._payload：统一 model / reasoning_effort / max_tokens。
    # MiniMax-M3.1-Flash 是推理模型，不压推理会被 reasoning_content
    # 吃光 max_tokens，content 为空 → 每一轮都判失败、白白降级。
    prompt = build_payload(cfg, items, snippet_len)
    if feedback:
        prompt += f"\n\n上次输出已被拒绝：{feedback}\n请按相同稿件编号重新返回完整 JSON。"
    payload = analyze._payload(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": prompt},
        ],
        0,
        int(getattr(cfg, "LLM_MAX_TOKENS", 8000)),
    )
    payload["model"] = model
    t0 = time.time()
    data = analyze._post(payload, retries=1, timeout=timeout)
    text = analyze._msg_text(data)
    obj = _extract_json(text)
    groups = _validate(obj, items)
    log(f"      LLM 判重 {len(items)} 条，返回 {len(groups)} 组"
        f"（{time.time() - t0:.1f}s）")
    return groups


def _judge_round(cfg, items, log):
    """跑一轮（含幂等重试）。失败返回 None，成功返回 groups。"""
    retries = max(1, int(getattr(cfg, "LLM_DEDUP_RETRIES", 3)))
    timeout = float(getattr(cfg, "LLM_DEDUP_TIMEOUT", 60))
    snippet_len = int(getattr(cfg, "LLM_DEDUP_SNIPPET", 500))
    model = getattr(cfg, "LLM_DEDUP_MODEL", "") or DEFAULT_MODEL
    feedback = None
    for attempt in range(1, retries + 1):
        try:
            return _call(cfg, items, snippet_len, model, timeout, log, feedback)
        except Exception as e:
            if isinstance(e, InvalidDedupResult):
                feedback = str(e)
            log(f"      ! 第 {attempt}/{retries} 次判重失败："
                f"{type(e).__name__}: {str(e)[:120]}")
            if attempt < retries:
                time.sleep(2 * attempt)
    return None


def dedup(cfg, items, log=print, force=False):
    """LLM 判重。返回 (kept, dropped, degraded)。

    degraded=True 表示至少有一轮重试耗尽、带重复放行。
    保证 kept 至少 1 条（不会把待发列表删空）。
    """
    if not force and not getattr(cfg, "LLM_DEDUP", True):
        return items, [], False
    if len(items) < 2:
        return items, [], False

    kept = list(items)
    dropped = []
    degraded = False
    rounds = max(1, int(getattr(cfg, "LLM_DEDUP_ROUNDS", 3)))
    snippet_len = int(getattr(cfg, "LLM_DEDUP_SNIPPET", 500))

    # 准备送入模型的正文：摘要不足的补抓原文（只抓一次，多轮复用）
    try:
        import state as _state
        for it in kept:
            if not it.get("_url_key"):
                it["_url_key"] = _state.url_key(it.get("url"))
        _prepare_snippets(kept, snippet_len,
                          float(getattr(cfg, "LLM_DEDUP_BODY_TIMEOUT", 10)), log)
    except Exception as e:
        log(f"      ! 正文预取失败（用现有摘要继续）：{type(e).__name__}: {str(e)[:80]}")

    for rnd in range(1, rounds + 1):
        log(f"    [判重第 {rnd} 轮] 待判 {len(kept)} 条")
        groups = _judge_round(cfg, kept, log)
        if groups is None:
            degraded = True
            log("      ! 判重失败（重试用尽），带重复放行")
            break
        if not groups:
            log("      ✓ 无重复，收敛")
            break

        # 校验通过的组互不重叠，且仅可删除普通稿。
        remove_idx = {index for _, remove in groups for index in remove}

        newly = []
        survivors = []
        for i, it in enumerate(kept):
            if i in remove_idx:
                it["_llm_dup"] = True
                newly.append(it)
            else:
                survivors.append(it)
        dropped.extend(newly)

        for keep_idx, rem in groups:
            kn = kept[keep_idx].get("title_zh") if 0 <= keep_idx < len(kept) else "?"
            rn = "、".join(kept[i].get("title_zh", "?")[:18] for i in rem
                           if 0 <= i < len(kept))
            if rn:
                log(f"      保留《{kn}》，去掉：{rn}")
        log(f"      → 删 {len(newly)} 条，剩 {len(survivors)} 条，进入校验")
        kept = survivors
        if len(kept) < 2:
            log("      剩 1 条，无需继续校验")
            break
    else:
        log(f"      ! 达到最大轮数 {rounds}，仍有重复，带重复放行")
        degraded = True

    return kept, dropped, degraded
