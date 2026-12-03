"""事件级去重：字面相似度 + 主体硬门。

日报（main.py）与突发轮询（poll.py）共用同一套「是不是同一事件」的判断，
避免两边各写一份、口径不一致。这也是 SPEC §0.2 那条「同一事件多家媒体
重复报道只出一条」红线的唯一实现点。
"""
import re

SIM_THRESHOLD = 0.55

# 主体双方都为空时的阈值。中文财经标题高度模板化
# （"XX发布2026年三季报"、"某某公司宣布量产新一代产品"），
# 字面相似度最高的恰恰是模板稿，误合并风险最大。
# 有主体时用 SIM_THRESHOLD；没主体时要求更严。
NO_SUBJECT_SIM_THRESHOLD = 0.80


def bigrams(s):
    s = re.sub(r"\s+", "", s or "")
    chars = list(s)
    return set("".join(chars[i:i + 2]) for i in range(len(chars) - 1))


def lexical(a, b):
    g, h = bigrams(a), bigrams(b)
    if not g or not h:
        return 0.0
    return len(g & h) / min(len(g), len(h))


def subject_key(it):
    """从实体与命中项推主体签名，用于主体一致硬门。"""
    parts = []
    for k in ("competitor_hit", "customer_hit"):
        if it.get(k):
            parts.append(it[k])
    for e in (it.get("entities") or []):
        parts.append(e)
    return set(p.strip() for p in parts if p and p.strip())


# 同线索（topic）判定阈值。模型给同一件事的 topic 标签并不稳定：
# 同一轮「美国对 AI 芯片出口管制」被标成过「美对华AI芯片出口管制」
# 「AI服务器出口管制」「美对华两用物项出口管制」三种写法。
# 精确相等挡不住跨写法的重复推送 —— 实测 2026-11-27 15:00 就因为
# 「AI服务器出口管制」≠「美对华AI芯片出口管制」而把 11-26 已经推过的
# 「英伟达停供四国服务器」又推了一遍。
TOPIC_SIM_THRESHOLD = 0.45


def same_topic(topic_a, topic_b, min_sim=TOPIC_SIM_THRESHOLD):
    """两个 topic 标签是否指同一条线索。"""
    a = (topic_a or "").strip()
    b = (topic_b or "").strip()
    if not a or not b:
        return False
    if a == b:
        return True
    return lexical(a, b) >= min_sim


def shared_terms(title_a, title_b, min_shared=4, min_sim=0.25):
    """两个标题是否共享足够多的实词片段。

    同一件事的不同媒体标题字面往往差很远（「美国新规生效，英伟达停供四国服务器」
    vs「断供！英伟达暂停向东南亚四国交付AI服务器」，字面相似度只有 0.312，
    低于 same_event 的 0.55 门槛），但会共享「英伟达」「四国」「服务器」
    这类实词片段。共享 ≥4 个 bigram 且字面相似度 ≥0.25 才算命中，
    避免把「不同公司发布新一代产品」这类模板稿误判成同一事件。
    """
    a = (title_a or "").strip()
    b = (title_b or "").strip()
    if not a or not b:
        return False
    g, h = bigrams(a), bigrams(b)
    if not g or not h:
        return False
    if len(g & h) < min_shared:
        return False
    return lexical(a, b) >= min_sim


def same_event(subj_a, title_a, subj_b, title_b, min_sim=SIM_THRESHOLD):
    """同事件判定：主体有交集（两边都有主体时）+ 标题字面相似度达阈值。

    主体语义：
    - 两边都有主体且无交集 → 一定不是同一事件（硬门）
    - 两边都有主体且有交集 → 按 min_sim 判
    - 任一侧没有主体 → 只比字面，但阈值提到 NO_SUBJECT_SIM_THRESHOLD。
      原因是 LLM 漏判 entities 时，中文模板标题（不同公司的三季报）
      字面相似度高达 0.73~0.83，用 0.55 会把三家不同公司的新闻合并成一条，
      直接吃掉两条真新闻。宁可漏合并（重复，读者能看出来），不可错合并。
    """
    a, b = set(subj_a or []), set(subj_b or [])
    if a and b and not (a & b):
        return False
    threshold = min_sim if (a and b) else max(min_sim, NO_SUBJECT_SIM_THRESHOLD)
    return lexical(title_a, title_b) >= threshold

# ── 事件门索引（2026-12-03）────────────────────────────────────────────
# 跨期去重改成「全量历史」后，软门要面对一年 7000 条、十年 7 万条历史。
# 原实现是每个新条目扫一遍全部历史（O(N×H)）：一年 0.54s、十年 6.1s，
# 可接受但不必要；历史再涨一年就会成为瓶颈。
#
# 索引由两层组成：
#   1. 主体桶：只比「同主体」的历史条目 —— 主体硬门本来就排除了异主体，
#      所以异主体条目进了桶也是白扫。
#   2. bigram 倒排：召回「至少共享 1 个 bigram」的历史条目。
#      这是必要条件：sim = |g∩h| / min(|g|,|h|) ≥ 0.55 必然意味着 |g∩h| ≥ 1，
#      所以按 bigram 召回不会漏掉任何真匹配。
# 两层合并后再套 same_event 的阈值判定，语义与原来逐条全扫完全一致。

# 单次查询的候选上限。真匹配的 bigram 重叠数远高于噪声，按重叠数排序后
# 截断不会切掉真匹配，只是给最坏情况兜个底。
CANDIDATE_CAP = 2000

# 主体桶长度上限。某个巨头（英飞凌 / TI）可能一年发上百条，桶会长到
# 几千条，单次查询退化成线性扫（实测桶=8000 时 200 条新条目耗时 33s）。
# 桶超限时只取最新的 N 条 —— 新条目最可能与「近期」的历史同事件，
# 而近期条目已经排在桶尾，按倒序取即可。
SUBJECT_BUCKET_CAP = 800


class EventIndex:
    """事件门索引：主体桶 + bigram 倒排。

    用法：
        idx = EventIndex(history)
        hit = idx.find(title, subject)     # 命中返回 (历史标题, day)，否则 None
    """

    def __init__(self, history):
        self.entries = []          # [(title, subject_set, bigram_set, day)]
        self.by_subject = {}       # subject -> [idx]
        self.no_subject = []       # 无主体的历史条目 idx
        self.bigram_index = {}     # bigram -> [idx]
        for h in history:
            title = (h.get("title") or "").strip()
            subj = set(h.get("subject") or [])
            g = bigrams(title)
            i = len(self.entries)
            self.entries.append((title, subj, g, h.get("day")))
            for b in g:
                self.bigram_index.setdefault(b, []).append(i)
            if subj:
                for s in subj:
                    self.by_subject.setdefault(s, []).append(i)
            else:
                self.no_subject.append(i)

    def find(self, title, subject, min_sim=SIM_THRESHOLD,
             no_subject_sim=NO_SUBJECT_SIM_THRESHOLD):
        """找同事件的历史条目。返回 (历史标题, day) 或 None。

        判定语义与 same_event 一致：
          - 两边都有主体 → 必须有主体交集，且字面相似度 ≥ min_sim
          - 任一侧无主体 → 只比字面，阈值提到 no_subject_sim
        """
        title = (title or "").strip()
        s = set(subject or [])
        g = bigrams(title)
        if not g:
            return None

        # ── 候选集 ──
        cand = set()
        if s:
            # 同主体的历史条目（异主体被硬门排除，不进候选）
            for x in s:
                bucket = self.by_subject.get(x, ())
                if len(bucket) > SUBJECT_BUCKET_CAP:
                    # 桶超限 → 只取最近 SUBJECT_BUCKET_CAP 条（entries 按时间升序）
                    bucket = bucket[-SUBJECT_BUCKET_CAP:]
                cand.update(bucket)
            # 历史里「无主体」的条目也要比 —— 阈值更高
            cand.update(self.no_subject)
        else:
            # 新条目无主体 → 只能靠字面，召回 bigram 候选
            cand.update(self._recall_bigram(g))
        if not cand:
            return None

        # ── 判定 + 排序 ──
        scored = []
        for i in cand:
            t2, s2, g2, _day = self.entries[i]
            if not g2:
                continue
            if s and s2 and not (s & s2):
                continue                      # 主体硬门
            overlap = len(g & g2)
            if not overlap:
                continue
            sim = overlap / min(len(g), len(g2))
            thr = min_sim if (s and s2) else no_subject_sim
            if sim >= thr:
                scored.append((overlap, i))
        if not scored:
            return None
        # 真匹配的重叠数远高于噪声；按重叠数降序取最优
        scored.sort(key=lambda kv: (-kv[0], kv[1]))
        best = scored[0][1]
        t2, _s2, _g2, day = self.entries[best]
        return t2, day

    def _recall_bigram(self, g):
        """按 bigram 召回候选，返回候选 idx 集合。"""
        counts = {}
        for b in g:
            for i in self.bigram_index.get(b, ()):
                counts[i] = counts.get(i, 0) + 1
        if not counts:
            return set()
        # 按重叠数降序取前 CANDIDATE_CAP 个，给最坏情况兜底
        ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return {i for i, _n in ranked[:CANDIDATE_CAP]}
