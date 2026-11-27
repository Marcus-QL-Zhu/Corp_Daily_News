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


def generic_probe(text):
    """演练用：模拟上游新增的通用函数。"""
    return (text or "").strip()
