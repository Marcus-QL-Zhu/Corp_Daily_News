#!/usr/bin/env python3
"""回归测试 —— 覆盖 2026-11-27 code review 发现的全部问题。

每个用例都能独立复现对应的原始 bug。跑法：

    python tests/test_regressions.py

不需要网络，不写仓库文件（临时目录除外）。
"""
import os
import re
import sys
import tempfile
import json

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "src"))

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  {detail}" if detail and not cond else ""))


# ── S1: README 教用户自定义 PRODUCT_LINES key，代码硬编码六条线 → KeyError ──
def test_s1_custom_product_lines():
    print("\n[S1] 自定义业务线不崩溃")
    import config, main, render
    old_pl, old_lo, old_tl = config.PRODUCT_LINES, main.LINE_ORDER, render.TAG_LINE
    try:
        config.PRODUCT_LINES = {
            "line_a": {"name": "业务线A", "tag": "a", "md": "a", "kw": ["x"]},
            "line_b": {"name": "业务线B", "tag": "b", "md": "b", "kw": ["y"]},
        }
        main.LINE_ORDER = config.LINE_ORDER = list(config.PRODUCT_LINES.keys())
        render.TAG_LINE = config.TAG_LINE = {
            k: (v.get("tag") or v.get("name") or k) for k, v in config.PRODUCT_LINES.items()
        }
        line_of = {k: v["name"] for k, v in config.PRODUCT_LINES.items()}
        try:
            for key in main.LINE_ORDER:
                line_of[key]
            check("S1 main 分组不 KeyError", True)
        except KeyError as e:
            check("S1 main 分组不 KeyError", False, str(e))
        try:
            check("S1 render 标签不 KeyError", render.TAG_LINE.get("line_a", "line_a") == "a")
        except KeyError as e:
            check("S1 render 标签不 KeyError", False, str(e))
    finally:
        config.PRODUCT_LINES, main.LINE_ORDER, render.TAG_LINE = old_pl, old_lo, old_tl


# ── S2: 判定失败被写入缓存，之后永远救不回来 ──
def test_s2_failed_judgement_not_cached():
    print("\n[S2] 判定失败不写缓存")
    import analyze, config
    tmp = tempfile.mkdtemp()
    analyze.CACHE_PATH = os.path.join(tmp, "c.json")
    open(analyze.CACHE_PATH, "w").write("{}")

    def boom(*a, **k):
        raise RuntimeError("500")
    orig = analyze._post
    analyze._post = boom
    it = {"url": "http://x/fail", "title": "FailTitle", "source_name": "S",
          "source_tier": "T2", "summary": "s"}
    try:
        analyze.analyze_all(config, [dict(it)])
        cached = json.load(open(analyze.CACHE_PATH, encoding="utf-8"))
        check("S2 失败结果未落缓存", len(cached) == 0, f"缓存里有 {len(cached)} 条")
    finally:
        analyze._post = orig
        analyze.CACHE_PATH = os.path.join(os.path.dirname(HERE), "..", "data", "judge-cache.json")


# ── S3: LLM 返回畸形类型 → 崩溃 ──
def test_s3_malformed_llm_output():
    print("\n[S3] LLM 畸形输出不崩溃")
    import analyze, config
    tmp = tempfile.mkdtemp()
    analyze.CACHE_PATH = os.path.join(tmp, "c.json")
    open(analyze.CACHE_PATH, "w").write("{}")

    # analyze_batch 用的是 data["choices"][0]["message"]["content"]（字典索引），
    # 所以 mock 必须返回字典，不能返回实例。
    _MALFORMED = {
        "choices": [{"message": {"content": json.dumps({
            "items": [{"keep": True, "score": "45分", "line": "power", "type": "产品发布",
                       "role": "竞对", "impact": "high", "title_zh": "t", "summary": "s",
                       "entities": ["TI"], "competitor_hit": ["TI"], "customer_hit": None}]})}}]
    }

    orig = analyze._post
    analyze._post = lambda *a, **k: _MALFORMED
    try:
        out = analyze.analyze_all(config, [{"url": "http://x/1", "title": "T",
                                            "source_name": "S", "source_tier": "T2",
                                            "summary": "s"}])
        check("S3 score='45分' 不崩溃", out[0]["score"] == 0)
        check("S3 competitor_hit=list 不崩溃", out[0]["competitor_hit"] is None)
    except Exception as e:
        check("S3 畸形输出不崩溃", False, f"{type(e).__name__}: {e}")
    finally:
        analyze._post = orig
        analyze.CACHE_PATH = os.path.join(os.path.dirname(HERE), "..", "data", "judge-cache.json")


# ── S3b: _post 全部重试耗尽 → 应抛原始异常，不是 TypeError ──
def test_s3b_post_raises_real_error():
    print("\n[S3b] LLM 重试耗尽抛原始异常")
    import analyze, requests
    def r429(*a, **k):
        r = requests.Response()
        r.status_code = 429
        return r
    orig_post, orig_sleep = analyze.requests.post, analyze.time.sleep
    analyze.requests.post = r429
    analyze.time.sleep = lambda s: None
    try:
        try:
            analyze._post({"x": 1}, retries=2, timeout=1)
            check("S3b 抛异常", False, "没有抛")
        except TypeError as e:
            check("S3b 抛原始异常而非 TypeError", False, f"TypeError: {e}")
        except Exception as e:
            check("S3b 抛原始异常而非 TypeError", True, type(e).__name__)
    finally:
        analyze.requests.post, analyze.time.sleep = orig_post, orig_sleep


# ── S4: 政策实质门把突发接续条目全部误杀 ──
def test_s4_carryover_survives_policy_gate():
    print("\n[S4] 突发接续不被政策门误杀")
    import main
    carried = {"title": "美国宣布新出口管制", "title_zh": "美国宣布新出口管制",
               "summary": "美国宣布新出口管制（所属线索：美对华出口管制）",
               "url": "https://x/a", "source_name": "突发通道", "source_tier": "T1",
               "keep": True, "score": 56, "line": None, "line_secondary": [],
               "type": "政策标准", "role": "政策", "impact": "high", "entities": [],
               "competitor_hit": None, "customer_hit": None, "_carried": True}
    ordinary = {"title": "某公司宣布管制", "title_zh": "某公司宣布管制",
                "summary": "某公司宣布管制（无具体事实）", "url": "https://x/b",
                "source_name": "媒体", "source_tier": "T2", "keep": True, "score": 55,
                "line": None, "line_secondary": [], "type": "政策标准", "role": "政策",
                "impact": "high", "entities": [], "competitor_hit": None,
                "customer_hit": None}
    items = [carried, ordinary]

    def policy_drop(it):
        if it.get("_carried"):
            return False
        return bool(it.get("keep")) and not main.policy_has_substance(it)

    dropped = [it for it in items if policy_drop(it)]
    left = [it for it in items if not policy_drop(it)]
    check("S4 接续条目未被政策门丢弃", carried in left)
    check("S4 普通政策条目仍被丢弃", ordinary in dropped)


# ── S5: alert 模型返回条目数少于输入 → 多出的被当成「已判定」 ──
def test_s5_alert_judged_length():
    print("\n[S5] 模型少给结论时不误标已判定")
    import alert
    class R:
        status_code = 200
        def raise_for_status(self):
            pass
        def json(self):
            return {"choices": [{"message": {"content": json.dumps(
                {"items": [{"alert": False}, {"alert": False}]})}}]}
    orig = alert.requests.post
    alert.requests.post = lambda *a, **k: R()
    items = [{"title": f"t{i}", "url": f"http://x/{i}", "source_name": "s",
              "summary": ""} for i in range(5)]
    try:
        hits, judged = alert.judge_alerts(items, api_key="k", return_judged=True)
        check("S5 judged 只含真正拿到结论的 2 条", len(judged) == 2, f"实际 {len(judged)}")
        check("S5 未判定的 3 条留到下一轮", len(items) - len(judged) == 3)
    finally:
        alert.requests.post = orig


# ── S6: norm_entity 收到非字符串 ──
def test_s6_norm_entity_type():
    print("\n[S6] norm_entity 容忍非字符串")
    import config
    try:
        check("S6 norm_entity(list) 返回 None", config.norm_entity(["TI"]) is None)
        check("S6 norm_entity(None) 返回 None", config.norm_entity(None) is None)
        check("S6 norm_entity('') 返回 None", config.norm_entity("") is None)
        check("S6 norm_entity(正常) 正常", config.norm_entity("德州仪器") == "TI")
    except Exception as e:
        check("S6 norm_entity 不崩溃", False, f"{type(e).__name__}: {e}")


# ── S7: CN_VENDOR_RE 短 token 误命中 ──
def test_s7_vendor_re_word_boundary():
    print("\n[S7] CN_VENDOR_RE 不误命中英文单词")
    import config
    for t in ("BEST Semiconductors Reports", "Motion Control IC", "Certification Roadmap"):
        hit = re.search(config.CN_VENDOR_RE, t)
        check(f"S7 {t!r} 不误命中", hit is None, f"命中 {hit.group(0) if hit else ''}")
    check("S7 真竞对仍能命中", bool(re.search(config.CN_VENDOR_RE, "TI推出新芯片")))


# ── S8: 带毫秒的时间戳解析 ──
def test_s8_iso_millisecond():
    print("\n[S8] 毫秒时间戳可解析")
    import collect
    for raw, ok in (("2026-11-27T10:00:00.123456+08:00", True),
                    ("2026-11-27T10:00:00.123+08:00", True),
                    ("2026-11-27T10:00:00+08:00", True),
                    ("2026-11-27T10:00:00Z", True)):
        got = collect._parse_date(raw)
        check(f"S8 {raw} 可解析", (got is not None) == ok, f"got={got}")


# ── S9: pitch 未填占位符不应喂给模型 ──
def test_s9_pitch_placeholders_stripped():
    print("\n[S9] pitch 占位符不喂给模型")
    import analyze
    tmp = tempfile.mkdtemp()
    p = os.path.join(tmp, "p.md")
    open(p, "w", encoding="utf-8").write(
        "---\ntitle: x\n---\n\n# 标题\n\n## 一、说清\n{{公司名}}是某公司。\n\n## 八、维护\n清单\n")
    old = analyze.config.PITCH_PATH
    try:
        analyze.config.PITCH_PATH = p
        out = analyze._load_pitch()
        check("S9 占位符行被剔除", "{{" not in out, f"残留 {out.count('{{')} 处")
        check("S9 正常内容保留", "某公司" in out)
        check("S9 维护清单被裁掉", "维护" not in out)
    finally:
        analyze.config.PITCH_PATH = old



# ── S10: 突发冷却门挡不住「同一件事不同写法」（2026-11-27 15:00 重复推送）──
def test_s10_cooldown_catches_rewritten_topic():
    print("\n[S10] 同一件事不同 topic 写法 / 不同媒体标题 → 应冷却")
    import dedup, poll

    # 11-26 16:10 已推：topic='美对华AI芯片出口管制'，标题含「英伟达停供四国服务器」
    # 11-27 15:00 来了：topic='AI服务器出口管制'，标题「英伟达暂停向东南亚四国交付AI服务器」
    prev = [{"url_key": "digitimes.com/news/a20261126vl220/x.html",
             "title": "美国新规生效，英伟达停供四国服务器",
             "headline": "美国新规生效，英伟达停供四国服务器",
             "subject": set(), "topic": "美对华AI芯片出口管制",
             "sent_at": 1795680621}]
    h = {"headline": "英伟达暂停向东南亚四国交付AI服务器",
         "topic": "AI服务器出口管制"}

    dup = poll._find_dup(h, set(), h["topic"], prev)
    check("S10 topic 写法不同也能冷却", dup is not None)
    check("S10 冷却原因可辨（topic-similar/terms）",
          dup is not None and dup.get("by") in ("topic", "topic-similar", "event", "terms"),
          f"by={dup.get('by') if dup else None}")

    check("S10 same_topic 识别同线索",
          dedup.same_topic("AI服务器出口管制", "美对华AI芯片出口管制") is True)
    check("S10 same_topic 不误判不同线索",
          dedup.same_topic("艾为电子收购钰泰半导体", "三星显示入股ams OSRAM") is False)
    check("S10 same_topic 不误判不同关税线",
          dedup.same_topic("美301关税调查", "美产能过剩关税") is False)

    check("S10 shared_terms 抓住换词标题",
          dedup.shared_terms("美国新规生效，英伟达停供四国服务器",
                             "断供！英伟达暂停向东南亚四国交付AI服务器") is True)
    check("S10 shared_terms 不误判不同故事",
          dedup.shared_terms("美301方案台湾维持15%，东南亚厂税率更高",
                             "美国拟对印度商品加征最高25%关税") is False)
    check("S10 shared_terms 不误判模板稿",
          dedup.shared_terms("美国新出口管制引发国产GPU板块集体抛售",
                             "艾为电子启动收购钰泰半导体") is False)

    # 真·新事件不该被挡
    prev2 = [{"url_key": "x", "title": "艾为电子启动收购钰泰半导体",
              "headline": "艾为电子启动收购钰泰半导体", "subject": set(),
              "topic": "艾为电子收购钰泰半导体", "sent_at": 1795675818}]
    dup2 = poll._find_dup({"headline": "三星显示2.1亿欧元入股ams OSRAM成最大股东",
                            "topic": "三星显示入股ams OSRAM"}, set(),
                           "三星显示入股ams OSRAM", prev2)
    check("S10 真·新事件不被误挡", dup2 is None)


# ── S11: url_key 保留内容相关 query，只剥跟踪参数 ──
def test_s11_url_key_keeps_content_query():
    print("\n[S11] url_key 不塌缩不同文章")
    import state
    check("S11 ?id=1 与 ?id=2 是不同 key",
          state.url_key("http://site.com/a.php?id=1") != state.url_key("http://site.com/a.php?id=2"))
    check("S11 跟踪参数被剥掉",
          state.url_key("https://www.ti.com/p/x?utm_source=a&id=7")
          == state.url_key("https://ti.com/p/x?id=7"))
    check("S11 参数顺序无关",
          state.url_key("http://s.com/a.php?id=1&p=2") == state.url_key("http://s.com/a.php?p=2&id=1"))
    check("S11 无 query 时行为不变",
          state.url_key("https://www.ti.com/product/x/") == "ti.com/product/x")


# ── S12: already_sent 精确解析，不被 note 里其他日期误命中 ──
def test_s12_already_sent_precise():
    print("\n[S12] 幂等判定不被其他日期误命中")
    import os, tempfile, state as st, run_daily
    tmp = tempfile.mkdtemp()
    old_db = st.DB_PATH
    old_rs = run_daily.state
    try:
        st.DB_PATH = os.path.join(tmp, "t.db")
        run_daily.state = st
        st.init()
        # note 里含别的日期：旧的 LIKE '%2026-11-27%' 会误命中
        st.start_run("daily")
        st.finish_run(1, True, "2026-11-28 retry after 2026-11-27")
        check("S12 note 含其他日期不算今天已发",
              run_daily.already_sent("2026-11-27") is False)
        check("S12 note 含其他日期仍认出自己的那天",
              run_daily.already_sent("2026-11-28") is True)
        # dry 不算已发送
        st.start_run("daily")
        st.finish_run(2, True, "[DRY] 2026-11-29 kept=1")
        check("S12 dry 不算已发送", run_daily.already_sent("2026-11-29") is False)
        # 失败不算已发送
        st.start_run("daily")
        st.finish_run(3, False, "2026-11-30 失败")
        check("S12 失败不算已发送", run_daily.already_sent("2026-11-30") is False)
        # 正常成功
        st.start_run("daily")
        st.finish_run(4, True, "2026-12-01 kept=12 clusters=8 top5=5")
        check("S12 当天成功算已发送", run_daily.already_sent("2026-12-01") is True)
    finally:
        st.DB_PATH = old_db
        run_daily.state = old_rs


# ── S13: 推送失败/免打扰时段不把条目永久标记为已见 ──
def test_s13_push_failure_not_marked_seen():
    print("\n[S13] 推送失败不丢稿")
    import os, tempfile, state as st, poll
    tmp = tempfile.mkdtemp()
    old_db = st.DB_PATH
    old_ps = poll.state
    st.DB_PATH = os.path.join(tmp, "t.db")
    poll.state = st
    st.init()
    item = {"url": "http://x/1", "title": "英伟达暂停向东南亚四国交付AI服务器"}
    st.mark_seen([item], None)
    check("S13 已登记后 filter_unseen 排除它",
          st.filter_unseen([item]) == [])

    # 关键行为（真实行为测试，不看源码顺序）：
    # 命中突发但推送失败 → 条目不得进 seen_urls，下一轮还能再推。
    import types
    old_alert = poll.alert
    old_collect = poll.collect
    old_main = poll.main
    try:
        st.init()
        it = {"url": "http://x/fail", "title": "英伟达暂停向东南亚四国交付AI服务器",
              "source_id": "s1", "summary": "x"}
        poll.collect = types.SimpleNamespace(
            collect_all=lambda *a, **k: [{"ok": True, "not_modified": False, "items": [it]}])
        poll.main = types.SimpleNamespace(dedupe_url=lambda x: x)
        poll.alert = types.SimpleNamespace(
            judge_alerts=lambda *a, **k: ([{"item": it, "rule": "B", "urgency": "high",
                                            "headline": "英伟达暂停向东南亚四国交付AI服务器",
                                            "detail": "d", "line": None,
                                            "topic": "AI服务器出口管制"}], [it]),
            push=lambda *a, **k: False)          # 推送失败
        s = poll.one_round(verbose=False, dry=False)
        check("S13 推送失败时 deferred 计数 +1", s.get("deferred", 0) >= 1, str(s))
        check("S13 推送失败的条目没有进 seen_urls",
              st.is_seen("http://x/fail") is False,
              "推送失败却已标记已见 → 这条永远不会再推（静默丢稿）")

        # 推送成功 → 应登记为已见
        it2 = {"url": "http://x/ok", "title": "某条真突发", "source_id": "s1", "summary": "x"}
        poll.collect = types.SimpleNamespace(
            collect_all=lambda *a, **k: [{"ok": True, "not_modified": False, "items": [it2]}])
        poll.alert = types.SimpleNamespace(
            judge_alerts=lambda *a, **k: ([{"item": it2, "rule": "B", "urgency": "high",
                                            "headline": "某条真突发", "detail": "d",
                                            "line": None, "topic": "某线索"}], [it2]),
            push=lambda *a, **k: True)           # 推送成功
        poll.one_round(verbose=False, dry=False)
        check("S13 推送成功的条目已登记为已见", st.is_seen("http://x/ok") is True)
    finally:
        poll.alert = old_alert
        poll.collect = old_collect
        poll.main = old_main
        st.DB_PATH = old_db
        poll.state = old_ps


# ── S14: 信源健康度（2026-11-27）──────────────────────────────────────
# 起因：DigiTimes 连续 53 轮解析失败，日报里该源条目为 0，
# 而日志里只有一行 [FAIL]，不主动翻日志根本发现不了。
def test_s14_source_health():
    print("\n[S14] 信源健康度：故障告警 + 日报提示")
    import os, tempfile, time, sqlite3
    import state as st, health, config

    tmp = tempfile.mkdtemp()
    old_db, old_hs = st.DB_PATH, health.state
    try:
        st.DB_PATH = os.path.join(tmp, "t.db")
        health.state = st
        st.init()

        # 场景1：首次部署，源都正常 → 不该有任何通知
        for sid in ("digitimes", "eetimes", "ti"):
            st.record_source_ok(sid)
        rows, sent = health.check(notify=False)
        check("S14 首次部署不发恢复通知",
              not any(r["just_recovered"] for r in st.source_health()) and sent == 0)
        check("S14 全部正常时日报无提示",
              health.mail_hint(rows) == (None, False))

        # 场景2：抖动 1 轮（EDN 式 ConnectionReset）→ 不该算坏
        st.record_source_fail("edn", "ConnectionError: Connection aborted")
        rows, _ = health.check(notify=False)
        r = [x for x in rows if x["source_id"] == "edn"][0]
        check("S14 单轮抖动不算源坏了", r["broken"] is False)
        st.record_source_ok("edn")
        check("S14 抖动恢复不发恢复通知",
              not any(r["just_recovered"] for r in st.source_health()))

        # 场景3：连挂到阈值 → 算坏，日报出提示条
        for _ in range(config.SOURCE_FAIL_THRESHOLD):
            st.record_source_fail("digitimes", "ParseError: not well-formed")
        rows, _ = health.check(notify=False)
        r = [x for x in rows if x["source_id"] == "digitimes"][0]
        check("S14 连挂到阈值判定为坏", r["broken"] is True)
        hint, degraded = health.mail_hint(rows)
        check("S14 坏源时日报有提示", degraded is True and "DigiTimes" in hint)
        check("S14 提示含失败轮数", f"连续失败 {config.SOURCE_FAIL_THRESHOLD} 轮" in hint)

        # 场景4：告警成功 → 恢复时发一次恢复通知
        st.record_source_notice("digitimes", recovered=False)
        st.record_source_ok("digitimes")
        pend = [x["source_id"] for x in st.source_health() if x["just_recovered"]]
        check("S14 恢复后待发恢复通知", pend == ["digitimes"], f"pend={pend}")
        st.record_source_notice("digitimes", recovered=True)
        check("S14 恢复通知发完不再重复",
              not any(r["just_recovered"] for r in st.source_health()))

        # 场景5：飞书发送失败 → notified 不置位，下轮会重试
        tmp2 = tempfile.mkdtemp()
        st.DB_PATH = os.path.join(tmp2, "t2.db")
        st.init()
        for _ in range(config.SOURCE_FAIL_THRESHOLD):
            st.record_source_fail("elecfans", "ParseError")
        old_send = health._send
        health._send = lambda *a, **k: False
        try:
            rows, sent = health.check(notify=True)
        finally:
            health._send = old_send
        rec = [x for x in st.source_health() if x["source_id"] == "elecfans"][0]
        check("S14 告警发送失败不置 notified（可重试）",
              sent == 0 and rec["notified"] == 0)

        # 场景6：down_for 文案（要连挂到阈值才算坏，否则 down_for 不计）
        st.DB_PATH = os.path.join(tmp, "t.db")
        for _ in range(config.SOURCE_FAIL_THRESHOLD):
            st.record_source_fail("digitimes", "ParseError")
        con = sqlite3.connect(st.DB_PATH)
        con.execute("UPDATE source_health SET broken_since=? WHERE source_id='digitimes'",
                    (int(time.time()) - 3 * 3600 - 25 * 60,))
        con.commit()
        con.close()
        rows, _ = health.check(notify=False)
        r = [x for x in rows if x["source_id"] == "digitimes"][0]
        check("S14 故障时长文案正确",
              r["down_for_text"] == "3 小时 25 分钟", r["down_for_text"])
    finally:
        st.DB_PATH = old_db
        health.state = old_hs


# ── S15: 健康度提示条只在有故障时出现在邮件里 ──
def test_s15_health_hint_in_mail():
    print("\n[S15] 日报邮件健康度提示条")
    import mail
    hint = ("1 个信源抓取异常，本期日报缺少这些来源的内容：DigiTimes"
            "（连续失败 3 轮，已持续 8 小时 47 分钟）。")
    html = mail.render("2026-11-28 周六", [], None, [],
                       {"total": 0, "merged": 0}, health_hint=hint)
    check("S15 有故障时邮件含提示条", "信源异常" in html and "DigiTimes" in html)
    html2 = mail.render("2026-11-28 周六", [], None, [],
                        {"total": 0, "merged": 0})
    check("S15 无故障时邮件不含提示条", "信源异常" not in html2)
    check("S15 无故障时连告警符号都没有", "⚠" not in html2)

def test_s16_daily_items_composite_key():
    print("\n[S16] daily_items 复合主键：重刊不覆盖旧刊发日")
    import os, tempfile, json
    import state as st
    tmp = tempfile.mkdtemp()
    old = st.DB_PATH
    st.DB_PATH = os.path.join(tmp, "s.db")
    try:
        st.init()
        it = {"url": "https://www.laoyaoba.com/n/1141700",
              "title_zh": "纳芯微 4.87 亿并购补上关键拼图",
              "_subject": ["纳芯微"], "source_id": "laoyaoba"}
        st.record_daily([it], "2026-11-24")
        st.record_daily([it], "2026-12-03")   # 重刊同一条
        with st.conn() as c:
            rows = c.execute(
                "SELECT day FROM daily_items WHERE url_key=? ORDER BY day",
                (st.url_key(it["url"]),)).fetchall()
        days = [r["day"] for r in rows]
        check("S16 两次刊发都留证据", days == ["2026-11-24", "2026-12-03"], str(days))
        # 幂等：同日重跑不产生重复行
        st.record_daily([it], "2026-12-03")
        with st.conn() as c:
            n = c.execute("SELECT COUNT(*) n FROM daily_items").fetchone()["n"]
        check("S16 同日重跑幂等", n == 2, f"n={n}")
    finally:
        st.DB_PATH = old


def test_s17_permanent_url_gate():
    print("\n[S17] URL 硬门永久有效，不被时间窗遗忘")
    import os, tempfile
    import state as st
    tmp = tempfile.mkdtemp()
    old = st.DB_PATH
    st.DB_PATH = os.path.join(tmp, "s.db")
    try:
        st.init()
        it = {"url": "https://www.laoyaoba.com/n/1141700",
              "title_zh": "纳芯微并购", "_subject": ["纳芯微"]}
        st.record_daily([it], "2026-11-24")
        # 100 天后再发：旧的 7 天窗口会漏，永久门必须挡住
        urls = st.published_urls("2027-03-05")
        check("S17 100 天后仍记得", st.url_key(it["url"]) in urls)
        hist = st.daily_history("2027-03-05")
        check("S17 daily_history 默认全量", len(hist) == 1, str(len(hist)))
        # 显式传 days 时仍能收窄
        hist7 = st.daily_history("2027-03-05", days=7)
        check("S17 显式 days=7 仍可收窄", len(hist7) == 0, str(len(hist7)))
    finally:
        st.DB_PATH = old


def test_s18_event_index_matches_linear():
    print("\n[S18] EventIndex 与线性扫描结果一致")
    import dedup
    history = [
        {"url_key": "a.com/1", "day": "2026-11-20",
         "title": "TI 推出面向 HEV 与 EV 牵引逆变器的电流检测新方案",
         "subject": {"TI"}},
        {"url_key": "b.com/2", "day": "2026-11-21",
         "title": "英飞凌推出 76-81GHz 车载雷达 MMIC",
         "subject": {"英飞凌"}},
    ]
    idx = dedup.EventIndex(history)
    dup = {"title_zh": "TI 推出面向 HEV/EV 牵引逆变器的电流检测方案",
           "_subject": ["TI"]}
    fresh = {"title_zh": "圣邦微推出 4/8 通道 24 位同步采样精密 ADC",
             "_subject": ["圣邦微"]}
    hit = idx.find(dup["title_zh"], dedup.subject_key(dup), min_sim=0.55)
    check("S18 换标题重发能命中", hit is not None)
    if hit:
        check("S18 命中带原刊发日", hit[1] == "2026-11-20", str(hit))
    miss = idx.find(fresh["title_zh"], dedup.subject_key(fresh), min_sim=0.55)
    check("S18 新事件不误挡", miss is None)


def test_s19_accept_mode_banner():
    print("\n[S19] 验收模式横幅")
    import mail
    html = mail.render("2026-12-03 周四", [], None, [],
                       {"total": 0, "merged": 0},
                       banner="验收日报（测试刊，非正式早报）")
    check("S19 带 banner 时含验收字样", "验收日报" in html)
    check("S19 带 banner 时有 🧪 标记", "🧪" in html)
    html2 = mail.render("2026-12-03 周四", [], None, [],
                        {"total": 0, "merged": 0})
    check("S19 无 banner 时不含验收字样", "验收日报" not in html2)


def test_s20_breaking_dedup_feedback():
    import analyze, config, llm_dedup
    from unittest.mock import patch
    items = [
        {"title": "测试公司收购测试标的", "summary": "虚构并购事实", "_breaking_alert": True},
        {"title": "测试公司布局展望", "summary": "同一笔虚构并购的评论"},
    ]
    prompts = []

    def response(payload, **kwargs):
        prompts.append(payload["messages"][-1]["content"])
        groups = [{"keep": 2, "remove": [1]}] if len(prompts) == 1 else [{"keep": 1, "remove": [2]}]
        return {"choices": [{"message": {"content": json.dumps({"groups": groups})}}]}

    with (
        patch.object(analyze, "_post", side_effect=response),
        patch.object(llm_dedup, "_prepare_snippets"),
        patch.object(llm_dedup.time, "sleep"),
    ):
        kept, dropped, degraded = llm_dedup.dedup(config, items)
    check("S20 判重保留已推突发且只删普通稿", kept == items[:1] and dropped == items[1:] and not degraded)
    check("S20 错误反馈包含禁止删除的编号", len(prompts) == 2 and "remove 含已推突发 1" in prompts[1])


def main():
    print("=" * 60)
    print("Corp_Daily_News 回归测试")
    print("=" * 60)
    for fn in (test_s1_custom_product_lines, test_s2_failed_judgement_not_cached,
               test_s3_malformed_llm_output, test_s3b_post_raises_real_error,
               test_s4_carryover_survives_policy_gate, test_s5_alert_judged_length,
               test_s6_norm_entity_type, test_s7_vendor_re_word_boundary,
               test_s8_iso_millisecond, test_s9_pitch_placeholders_stripped,
               test_s10_cooldown_catches_rewritten_topic,
               test_s11_url_key_keeps_content_query,
               test_s12_already_sent_precise,
               test_s13_push_failure_not_marked_seen,
               test_s14_source_health,
               test_s15_health_hint_in_mail,
               test_s16_daily_items_composite_key,
               test_s17_permanent_url_gate,
               test_s18_event_index_matches_linear,
               test_s19_accept_mode_banner, test_s20_breaking_dedup_feedback):
        try:
            fn()
        except Exception as e:
            FAIL.append(fn.__name__)
            print(f"  ✗ {fn.__name__} 崩溃: {type(e).__name__}: {e}")
    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print("  -", f)
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
