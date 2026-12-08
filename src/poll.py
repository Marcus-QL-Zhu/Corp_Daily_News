"""突发即时轮询（每 10 分钟一次）

流程：
  1. 对 11 个源做条件请求（ETag / If-Modified-Since）
  2. 304 → 直接跳过，0 成本
  3. 200 → 与 state 里的已见 URL 比对，只有新 URL 进下一步
  4. LLM 判定是否突发（只判新条目）
  5. 命中 → 飞书推送；已推过的不再推

单独跑一次：python3 poll.py
常驻循环：python3 poll.py --loop 600
"""
import os
import re
import sys
import time
import traceback
from datetime import date, datetime

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import alert
import collect
import config
import dedup
import main
import state

OPEN_ID = config.FEISHU_OPEN_ID
INTERVAL = 600  # 10 分钟


def _policy_action_date(hit):
    """接受能在标题或摘要中逐字核对的新政策动作及日期。"""
    if hit.get("rule") != "B":
        return None
    item = hit["item"]
    published = item.get("published")
    quote = hit.get("policy_action_quote")
    if not published or not isinstance(quote, str) or len(quote.strip()) < 12:
        return None
    quote = " ".join(quote.split())
    if not any(quote in " ".join((item.get(k) or "").split()) for k in ("title", "summary")):
        return None
    try:
        action = date.fromisoformat(hit.get("policy_action_date") or "")
    except (TypeError, ValueError):
        return None
    date_patterns = (
        rf"\b{action.year}[-/]0?{action.month}[-/]0?{action.day}\b",
        rf"(?<!\d)0?{action.month}月\s*0?{action.day}日",
        rf"\b(?:{action:%B}|{action:%b})\.?\s+0?{action.day}\b",
        rf"\b0?{action.day}\s+(?:{action:%B}|{action:%b})\b",
    )
    if not any(re.search(pattern, quote, re.IGNORECASE) for pattern in date_patterns):
        return None
    article_day = published.astimezone(main.BJ).date()
    if not 0 <= (article_day - action).days <= 3:
        return None
    return action


def _find_dup(hit, subject, topic, history):
    """永久比较同一事件，同一政策有可核对的后续动作时允许另报。"""
    headline = hit.get("headline") or ""
    action = _policy_action_date(hit)
    for prev in history:
        if dedup.same_topic(topic, prev.get("topic")):
            by = "topic" if topic == prev.get("topic") else "topic-similar"
        elif dedup.same_event(subject, headline, prev.get("subject"), prev.get("headline") or ""):
            by = "event"
        elif dedup.shared_terms(headline, prev.get("headline") or ""):
            by = "terms"
        else:
            continue
        if action and action > datetime.fromtimestamp(prev["sent_at"], main.BJ).date():
            continue
        return {**prev, "by": by}
    return None


def one_round(verbose=True, dry=False):
    """跑一轮。返回 {'new': n, 'alerts': n, 'pushed': n, 'errors': n, ...}

    关键顺序（2026-11-26 修）：先判定、后登记。
    原流程是 state.mark_seen() 先标已见再判定，导致
      ① judge_alerts 内部 max_n 截断的余量
      ② 判定抛错的那一批
    全部永久沉底 —— 标记为已见但从未判定，下一轮不会再进来。
    实测已静默丢失 25 条，含纳芯微并购、锴威特收购两条 A 类。
    """
    t0 = time.time()
    res = collect.collect_all(config.SOURCES, verbose=verbose, use_cache=True)

    raw_new = []
    errors = 0
    not_mod = 0
    for r in res:
        if not r["ok"]:
            errors += 1
            continue
        if r.get("not_modified"):
            not_mod += 1
            continue
        raw_new.extend(r["items"])

    fresh = main.dedupe_url(raw_new) if raw_new else []
    fresh = state.filter_unseen(fresh)

    summary = {"new": len(fresh), "alerts": 0, "pushed": 0, "errors": errors,
               "not_modified": not_mod, "deferred": 0, "cooldown": 0,
               "ms": int((time.time() - t0) * 1000)}

    if not fresh:
        if verbose:
            print(f"  本轮无新条目（304={not_mod}, 错误={errors}, {summary['ms']}ms）")
        return summary

    if verbose:
        print(f"  新条目 {len(fresh)} 条，进入突发判定")

    candidates, judged = alert.judge_alerts(fresh, return_judged=True)
    hits = [h for h in candidates if h.get("urgency") == "high"]
    daily = [h["item"] for h in candidates if h.get("urgency") != "high"]
    if daily:
        if not dry:
            state.queue_daily_candidates(daily)
        if verbose:
            print(f"    日报候选 {len(daily)} 条")
    summary["alerts"] = len(hits)

    # 判定过的才登记为已见；未判定的留在下一轮（不写 seen_urls）
    if len(judged) < len(fresh):
        summary["deferred"] = len(fresh) - len(judged)
        if verbose:
            print(f"    本轮只判定 {len(judged)}/{len(fresh)} 条，"
                  f"余 {summary['deferred']} 条留到下一轮")
    # 高紧急度的条目先不登记为已见：推送可能失败（免打扰时段 / 飞书报错），
    # 一旦登记就等于永久丢弃。原流程在这里把 hits 全部 mark_seen，
    # 结果 22:00-07:00 之间的突发判定被系统性吞掉（静默丢稿）。
    # 判定结束并存入日报候选的条目可登记为已见。高紧急度条目在推送成功或去重后登记。
    judged_keys = {state.url_key(it.get("url")) for it in judged if it.get("url")}
    hit_keys = {state.url_key(h["item"].get("url")) for h in hits if h["item"].get("url")}
    settled = judged_keys - hit_keys      # 已判定且无需即时推送
    if not dry and settled:
        state.mark_seen([it for it in judged
                         if state.url_key(it.get("url")) in settled], None)

    # 查询全部已推历史，同一事件换链接仍会去重。
    history = state.alert_history() if hits else []
    for h in hits:
        it = h["item"]
        if state.already_alerted(it.get("url")):
            if verbose:
                print(f"    跳过（已推送过）：{h['headline'][:30]}")
            state.mark_seen([it], None)     # 早前已推送过：登记为已见
            continue
        subj = dedup.subject_key(it)
        topic = (h.get("topic") or "").strip()
        dup = _find_dup(h, subj, topic, history)
        if dup:
            summary["cooldown"] += 1
            if verbose:
                ts = datetime.fromtimestamp(dup["sent_at"]).strftime("%m-%d %H:%M")
                why = {"topic": "同线索", "topic-similar": "同线索(近似)",
                       "event": "同事件", "terms": "共享关键词"}.get(
                           dup.get("by"), "同事件")
                print(f"    历史去重（{why}，已于 {ts} 推过 "
                      f"「{(dup.get('topic') or dup['headline'])[:16]}」）："
                      f"{h['headline'][:24]}")
            if not dry:
                state.mark_seen([it], None)
                state.mark_judged(it.get("url"))
            continue
        if dry:
            summary["pushed"] += 1
            history.insert(0, {"url_key": it.get("url"), "headline": h.get("headline") or "",
                           "subject": subj, "topic": topic,
                           "sent_at": int(time.time())})
            if verbose:
                print(f"    [DRY] 会推送：{h['headline'][:44]}")
            continue
        ok = alert.push(h, OPEN_ID)
        if ok:
            state.record_alert(it.get("url"), h.get("rule") or "",
                               it.get("title", ""), headline=h.get("headline"),
                               detail=h.get("detail"), urgency=h.get("urgency"),
                               subject=subj, source_id=it.get("source_id"),
                               topic=topic)
            state.mark_seen([it], None)     # 推送成功：登记为已见
            state.mark_judged(it.get("url"))
            summary["pushed"] += 1
            history.insert(0, {"url_key": it.get("url"), "headline": h.get("headline") or "",
                           "subject": subj, "topic": topic,
                           "sent_at": int(time.time())})
            # 多推几条时间隔一下，避免飞书限流
            time.sleep(1.5)
        else:
            # 推送失败（免打扰时段 / 飞书异常）：不登记为已见，
            # 下一轮还能再判定再推。静默丢弃是最坏结果。
            summary["deferred"] += 1
            if verbose:
                print(f"    推送未成功，不登记已见，下轮重试：{h['headline'][:24]}")

    return summary


def tick(verbose=True, dry=False):
    """跑一轮并写入 runs 记录（cron 走这里，保证可观测）。"""
    if dry:
        return one_round(verbose=verbose, dry=True)
    run_id = state.start_run("poll")
    try:
        s = one_round(verbose=verbose)
        state.finish_run(
            run_id, True,
            f"new={s['new']} alerts={s['alerts']} pushed={s['pushed']} "
            f"cool={s['cooldown']} defer={s['deferred']}")
        return s
    except Exception as e:
        tb = traceback.format_exc()
        state.finish_run(run_id, False, f"{type(e).__name__}: {e}")
        print(f"  !! 本轮异常：{type(e).__name__}: {e}")
        print(tb[-500:])
        raise


def loop(interval=INTERVAL):
    """常驻循环。单轮失败不退出。"""
    print(f"=== 突发轮询启动，间隔 {interval}s ===")
    while True:
        started = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        print(f"\n[{started}] 轮询")
        try:
            s = tick(verbose=True)
            print(f"  完成：新 {s['new']} / 命中 {s['alerts']} / 推送 {s['pushed']} "
                  f"/ 冷却 {s['cooldown']} / 顺延 {s['deferred']} ({s['ms']}ms)")
        except Exception:
            pass
        time.sleep(interval)


if __name__ == "__main__":
    state.init()
    if "--loop" in sys.argv:
        i = sys.argv.index("--loop")
        iv = int(sys.argv[i + 1]) if len(sys.argv) > i + 1 else INTERVAL
        loop(iv)
    elif "--dry" in sys.argv:
        s = tick(verbose=True, dry=True)
        print(s)
    else:
        s = tick(verbose=True)
        print(s)
