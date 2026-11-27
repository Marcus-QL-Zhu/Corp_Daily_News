"""信源健康度（2026-11-27）

起因：DigiTimes 连续 53 轮解析失败，日报里该源条目为 0，
而日志里只有一行 [FAIL]，不主动翻日志根本发现不了。

职责：
1. 判断哪些源当前处于故障状态（连续失败 ≥ 阈值）
2. 故障首次跨过阈值 → 飞书告警；恢复 → 飞书告知
   （同一故障有去重窗口，不反复打扰）
3. 给日报邮件提供一行健康度提示

不负责：抓取本身（collect.py 负责记账）、推送突发（alert.py 负责）。
"""

import time
from datetime import datetime, timedelta, timezone

import config
import state

BJ = timezone(timedelta(hours=8))

_SRC_NAME = {}


def _name_of(source_id):
    """信源中文名。查不到就用 id。"""
    if source_id in _SRC_NAME:
        return _SRC_NAME[source_id]
    for s in config.SOURCES:
        if s.get("id") == source_id:
            _SRC_NAME[source_id] = s.get("name") or source_id
            return _SRC_NAME[source_id]
    _SRC_NAME[source_id] = source_id
    return source_id


def _dur(seconds):
    """把秒数说成人话：'8 小时 47 分钟' / '23 分钟'。"""
    if not seconds or seconds < 0:
        return ""
    h, rem = divmod(int(seconds), 3600)
    m = rem // 60
    if h and m:
        return f"{h} 小时 {m} 分钟"
    if h:
        return f"{h} 小时"
    return f"{m} 分钟"


def check(notify=True):
    """检查信源健康度。

    返回 (health_rows, alerts_sent)。health_rows 是给日报用的结构：
      [{'source_id','name','consecutive','total','error','down_for','broken'}]
    alerts_sent 是这次发出去几条飞书（0 = 没发）。
    """
    threshold = getattr(config, "SOURCE_FAIL_THRESHOLD", 3)
    open_id = getattr(config, "FEISHU_OPEN_ID", "") or ""
    now = int(time.time())

    rows = []
    for h in state.source_health():
        broken = h["consecutive"] >= threshold
        down_for = 0
        if broken and h.get("broken_since"):
            down_for = now - h["broken_since"]
        rows.append({
            "source_id": h["source_id"],
            "name": _name_of(h["source_id"]),
            "consecutive": h["consecutive"],
            "total": h["total"],
            "error": h.get("last_error") or "",
            "last_ok_at": h.get("last_ok_at"),
            "down_for": down_for,
            "down_for_text": _dur(down_for) if broken else "",
            "broken": broken,
        })

    broken_rows = [r for r in rows if r["broken"]]
    healthy_rows = [r for r in rows if not r["broken"]]

    sent = 0
    if notify and open_id:
        # ── 故障告警：连续失败 ≥ 阈值且还没告警过 → 发一次 ──
        # 条件是「>= 阈值 且 notified=0」，不是「== 阈值」：
        # 若飞书发送失败（比如 token 过期），notified 不会置 1，
        # 用 == 阈值的话下一轮就再也不会重试，告警彻底丢失。
        for r in broken_rows:
            if r["consecutive"] < threshold:
                continue
            rec = next((x for x in state.source_health()
                        if x["source_id"] == r["source_id"]), None)
            if rec and rec.get("notified"):
                continue
            ok = _send(open_id, _render_broken(r))
            if ok:
                state.mark_notified(r["source_id"], 1)
                sent += 1

        # ── 恢复告知：从坏转好 → 发一次 ──
        # 用 just_recovered 标记，而不是靠「last_ok_at 很新」判断 ——
        # 首次部署时所有源都没有失败历史，但 last_ok_at 也是新的，
        # 靠时间新鲜度会给每个源各发一条「已恢复」，纯属噪音。
        for rec in state.pending_recoveries():
            r = next((x for x in rows if x["source_id"] == rec["source_id"]), None)
            if r is None:
                continue
            ok = _send(open_id, _render_recovered(r))
            if ok:
                state.mark_notified(r["source_id"], 0)
                state.clear_recovery(r["source_id"])
                sent += 1

    return rows, sent


def _send(open_id, text):
    """发飞书。失败不抛 —— 告警失败不能反过来搞崩日报。"""
    try:
        import alert
        alert.send_text(open_id, text)
        print(f"  [健康度] 已发飞书告警")
        return True
    except Exception as e:
        print(f"  [健康度] 飞书告警失败（不影响日报）: {type(e).__name__}: {str(e)[:80]}")
        return False


def _render_broken(r):
    lines = [
        f"**信源故障 · {r['name']}**",
        "",
        f"已连续失败 **{r['consecutive']}** 轮"
        + (f"（持续 {r['down_for_text']}）" if r["down_for_text"] else ""),
    ]
    if r["error"]:
        lines += ["", f"报错：`{r['error'][:150]}`"]
    lines += ["", "<font color=\"grey\">该源的内容已从日报中消失（其余源不受影响）"
              "。修复后会自动恢复并另行通知。</font>"]
    return "\n".join(lines)


def _render_recovered(r):
    lines = [
        f"**信源恢复 · {r['name']}**",
        "",
        f"该源已恢复正常抓取（累计失败 {r['total']} 次）。",
        "", "<font color=\"grey\">内容会重新进入日报。</font>",
    ]
    return "\n".join(lines)


def mail_hint(rows):
    """给日报邮件用的健康度提示。返回 (提示文本, 是否有故障)。

    没有故障时返回 (None, False)，邮件不显示这一段 —— 正常时不添噪音。
    """
    broken = [r for r in rows if r["broken"]]
    if not broken:
        return None, False
    names = "、".join(
        f"{r['name']}（连续失败 {r['consecutive']} 轮"
        + (f"，已持续 {r['down_for_text']}" if r["down_for_text"] else "") + "）"
        for r in broken)
    return (f"{len(broken)} 个信源抓取异常，本期日报缺少这些来源的内容：{names}。"
            f"已单独发飞书告警，修复后自动恢复。"), True
