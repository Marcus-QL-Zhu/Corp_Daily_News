"""公司日报 — 配置加载层

════════════════════════════════════════════════════════════════════
加载顺序（先找到谁就用谁，后面的不再读）
════════════════════════════════════════════════════════════════════

  1. src/config_local.py     ← 你的私有配置（推荐，已 gitignore）
  2. src/config.example.py   ← 完整示例，clone 下来不改也能跑

所以你不需要删任何东西：

  - 想用示例配置直接跑 → 什么都不做
  - 想改成自己的公司     → cp config.example.py config_local.py，只改后者

为什么这样设计：如果让人直接改 config.example.py，下次 git pull 就会
冲突；而且一不小心会把带有真实公司信息的配置提交上去。用 config_local.py
隔离后，示例文件可以随版本更新，你的私有配置始终干净。

════════════════════════════════════════════════════════════════════
本文件的作用
════════════════════════════════════════════════════════════════════

把「原始配置」（公司名、产品线、竞对、信源…）计算成「派生配置」：
  COMPETITOR_SET / CUSTOMER_SET  —— 把分组 dict 拍平成扁平列表
  ENTITY_ALIAS / norm_entity     —— 实体名归一
  CN_VENDOR_RE                   —— 综合列表页的降噪正则
  VAULT / DB_PATH / ...          —— 从 BASE_DIR 推导所有存储路径

这样使用者只需要填原始值，不用关心派生逻辑。
"""

import importlib.util
import os
import re
import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent


def _load_file(path: Path):
    """按文件路径加载模块。

    不能用 importlib.import_module("config.example")——在本文件内部，
    `config` 会被当成包名去找子模块，直接 ModuleNotFoundError。
    """
    spec = importlib.util.spec_from_file_location(path.stem, str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_base():
    """优先私有配置，回退到示例配置。"""
    local = _HERE / "config_local.py"
    if local.exists():
        return _load_file(local), "config_local.py"
    example = _HERE / "config.example.py"
    if example.exists():
        return _load_file(example), "config.example.py"
    raise RuntimeError(
        f"找不到配置文件。请确认 {_HERE} 下存在 config.example.py，"
        f"或复制一份为 config_local.py 后填写。"
    )


_base, CONFIG_SOURCE = _load_base()

# ── 把原始配置搬进本模块命名空间 ────────────────────────────────────────
# 只搬全大写常量，避免把 os / re / sys 之类模块名也带进来。
for _name in dir(_base):
    if _name.isupper():
        globals()[_name] = getattr(_base, _name)

# ── 必填项校验：缺了就明确报错，而不是跑到 halfway 才炸 ──────────────────
_REQUIRED = ("COMPANY", "REPORT_NAME", "SELF_ALIASES", "PRODUCT_LINES", "SOURCES")
_missing = [k for k in _REQUIRED if k not in globals()]
if _missing:
    raise RuntimeError(
        f"{CONFIG_SOURCE} 缺少必填配置项：{', '.join(_missing)}。\n"
        f"请对照 src/config.example.py 补齐。"
    )

# ── 默认值：使用者没填就给合理默认 ──────────────────────────────────────
COMPANY_EN = globals().get("COMPANY_EN") or COMPANY
COMPANY_TICKER = globals().get("COMPANY_TICKER") or ""
INDUSTRY_NAME = globals().get("INDUSTRY_NAME") or "本行业"
# 简称：提示词里当主语用（「某某是…设计公司」而不是「某某科技是…」）。
# 没有单独配置时用全称 —— 措辞变了模型判定会漂移，所以不要随便改。
COMPANY_SHORT = globals().get("COMPANY_SHORT") or COMPANY
# 行业简称：alert 提示词里用（「模拟芯片设计」而不是「模拟与嵌入式芯片」）。
INDUSTRY_SHORT = globals().get("INDUSTRY_SHORT") or INDUSTRY_NAME
INDUSTRY_KW = globals().get("INDUSTRY_KW") or []

COMPETITORS = globals().get("COMPETITORS") or {}
CUSTOMERS = globals().get("CUSTOMERS") or {}
ENTITY_ALIAS = globals().get("ENTITY_ALIAS") or {}
ROLE_KW = globals().get("ROLE_KW") or {}

DISTRIBUTORS = globals().get("DISTRIBUTORS") or []
DISTRIBUTOR_ACTIONS = globals().get("DISTRIBUTOR_ACTIONS") or []

ALERT_CARRYOVER_HOURS = globals().get("ALERT_CARRYOVER_HOURS", 36)

# ── 信源健康度告警（2026-11-27）────────────────────────────────────────
# 起因：DigiTimes 连续 53 轮解析失败，日报里该源条目为 0，
# 而日志里只有一行 [FAIL]，不主动翻日志根本发现不了。
#
# SOURCE_FAIL_THRESHOLD：连续失败几轮算「这个源坏了」。
#   取 3 而不是 1：网络抖动是常态（实测 EDN 偶发一次 ConnectionReset、
#   eetrend_new 偶发一次 ReadTimeout，下一轮就恢复），阈值 1 会让这类
#   抖动每次都发飞书告警，很快就没人看告警了。
#   取 3 仍能抓住真故障：确定性解析错误会连挂几十轮，第 3 轮就告警
#   （约 30 分钟内发现）。
SOURCE_FAIL_THRESHOLD = globals().get("SOURCE_FAIL_THRESHOLD", 3)
# 同一故障的飞书告警去重窗口（小时）。坏了发一次，恢复发一次。
SOURCE_ALERT_COOLDOWN_H = globals().get("SOURCE_ALERT_COOLDOWN_H", 6)
ALERT_SCORE_FLOOR = globals().get("ALERT_SCORE_FLOOR", {"A": 62, "B": 56})

# ── keep 条件的措辞 ────────────────────────────────────────────────────
# 这段话直接决定模型判 keep=true/false，改动会让判定结果漂移。
# 各行业措辞不同（芯片公司写「与芯片无关的经营新闻」，通用行业写「与本公司
# 业务无关的终端发布」），所以做成配置项而不是写死在提示词里。
# KEEP_TRUE_COND 支持 {cn_lines} 占位符，会替换成中文数字的线数。
KEEP_TRUE_COND = globals().get("KEEP_TRUE_COND") or "与上述产品线或上下游有实质关联"
KEEP_FALSE_ITEMS = globals().get("KEEP_FALSE_ITEMS") or [
    "与本公司业务无关的终端发布", "招聘广告", "纯活动通知",
    "纯观点无事实", "明显软文通稿且无任何信息增量",
]
THRESHOLDS = globals().get("THRESHOLDS", {"T1": 40, "T1_5": 44, "T2": 44})
LOOKBACK_DAYS = globals().get("LOOKBACK_DAYS", 7)
TOP_N = globals().get("TOP_N", 5)

# OpenAI-compatible LLM provider. Existing DeepSeek configurations remain valid.
LLM_MODEL = os.environ.get("DAILY_LLM_MODEL") or globals().get("LLM_MODEL", "deepseek-chat")
LLM_BASE = os.environ.get("DAILY_LLM_BASE") or globals().get("LLM_BASE", "https://api.deepseek.com/v1")
LLM_API_KEY_ENV = os.environ.get("DAILY_LLM_API_KEY_ENV") or globals().get("LLM_API_KEY_ENV", "DEEPSEEK_API_KEY")
LLM_API_KEY_ENV_FALLBACK = globals().get("LLM_API_KEY_ENV_FALLBACK", "")
LLM_REASONING_EFFORT = os.environ.get("DAILY_LLM_REASONING_EFFORT") or globals().get("LLM_REASONING_EFFORT", "")
LLM_MAX_TOKENS = globals().get("LLM_MAX_TOKENS", 8000)

LLM_DEDUP = globals().get("LLM_DEDUP", True)
LLM_DEDUP_MODEL = globals().get("LLM_DEDUP_MODEL", "")
LLM_DEDUP_TIMEOUT = globals().get("LLM_DEDUP_TIMEOUT", 60)
LLM_DEDUP_RETRIES = globals().get("LLM_DEDUP_RETRIES", 3)
LLM_DEDUP_ROUNDS = globals().get("LLM_DEDUP_ROUNDS", 3)
LLM_DEDUP_SNIPPET = globals().get("LLM_DEDUP_SNIPPET", 500)
LLM_DEDUP_BODY_TIMEOUT = globals().get("LLM_DEDUP_BODY_TIMEOUT", 10)

FRESHNESS_DAYS = globals().get("FRESHNESS_DAYS", 3)
GAP_CARRYOVER = globals().get("GAP_CARRYOVER", True)
SEND_WEEKDAYS = globals().get("SEND_WEEKDAYS", (0, 1, 2, 3, 4))


def is_send_day(day_str):
    from datetime import date
    return date.fromisoformat(str(day_str)[:10]).weekday() in SEND_WEEKDAYS

POLICY_FACT_RE = globals().get("POLICY_FACT_RE") or (
    r"(\d+(\.\d+)?\s*%|\d+\s*个?百分?点|"
    r"第[一二三四五六七八九十百\d]+条|条款|文号|号文|公告第|"
    r"\d{4}\s*年\s*\d{1,2}\s*月\s*\d{1,2}\s*日|\d{1,2}\s*月\s*\d{1,2}\s*日(生效|起)|"
    r"\d+\s*(亿|万|千)?\s*(美元|欧元|元|日元)|关税税率|加征\d|"
    r"(禁止|限制|豁免|许可|清单)(出口|进口|对华|范围)|实体清单)"
)

# ── 派生：业务线顺序与标签 ─────────────────────────────────────────────
# 2026-11-27：原来 main.py / mail.py / render.py 三处硬编码了六条线名。
# README 教使用者把 PRODUCT_LINES 改成 line_a / line_b，照做必然 KeyError。
# 现在全部从 PRODUCT_LINES 派生：顺序 = dict 插入顺序，标签 = 每条线的 tag 字段。
LINE_ORDER = list(PRODUCT_LINES.keys())
TAG_LINE = {k: (v.get("tag") or v.get("name") or k) for k, v in PRODUCT_LINES.items()}
# 产品线「名」与「标签」两种拼法，提示词里用：
#   analyze 用全名（电池管理、电源管理…），alert 用短标签（电池管理/电源管理…）
LINE_NAMES = [PRODUCT_LINES[k].get("name") or k for k in LINE_ORDER]
LINE_TAGS = [TAG_LINE[k] for k in LINE_ORDER]


def cn_number(n):
    """阿拉伯数字转中文数字。

    提示词里写「六条产品线」而不是「6 条产品线」——
    两者对模型的说服力不同，改动会让判定结果漂移。
    改配置导致线数变化时，用这个保持措辞一致。
    """
    d = "零一二三四五六七八九"
    if n < 10:
        return d[n]
    if n < 20:
        return "十" + (d[n % 10] if n % 10 else "")
    if n < 100:
        return d[n // 10] + "十" + (d[n % 10] if n % 10 else "")
    return str(n)
LINE_NAME = {k: (v.get("name") or k) for k, v in PRODUCT_LINES.items()}

# ── 派生：分组 dict → 扁平列表 ──────────────────────────────────────────
COMPETITOR_SET = [x.strip() for v in COMPETITORS.values() for x in v if x and x.strip()]
CUSTOMER_SET = [x.strip() for v in CUSTOMERS.values() for x in v if x and x.strip()]


def keep_true_cond():
    """keep 条件的完整措辞（把 {cn_lines} 换成中文数字的线数）。"""
    return KEEP_TRUE_COND.replace("{cn_lines}", cn_number(len(PRODUCT_LINES)))


def norm_entity(name):
    """实体名归一：同一家公司有多种叫法时统一，避免建出多个条目。

    LLM 可能返回非字符串（数组、数字），这里一律当无效处理返回 None，
    不能让它在 .strip() 上抛 AttributeError 把整条日报打挂。
    """
    if not name or not isinstance(name, str):
        return None
    name = name.strip()
    if not name:
        return None
    return ENTITY_ALIAS.get(name, name)


# ── 派生：综合列表页降噪正则 ────────────────────────────────────────────
# 使用者可以在配置文件里自己给 CN_VENDOR_RE；没给就自动拼。
# 关键：必须 re.escape。公司名里的 "." "+" "(" 在正则里是元字符，
# 不转义会变成通配符（例如 "STMicro" 里的点会匹配任意字符）。
#
# 另外：ASCII 短名（如 "ST"、"TI"）必须加词边界，否则会匹配到单词内部
# ——实测 "BEST Semiconductors Reports" 会因为含 "ST" 被误判为自家/竞对条目。
def _build_vendor_re(names):
    parts = []
    for x in names:
        x = x.strip()
        if not x:
            continue
        esc = re.escape(x)
        # 纯 ASCII 且较短 → 加词边界，避免嵌在别的单词里
        if len(x) <= 3 and x.isascii():
            parts.append(rf"(?<![A-Za-z0-9]){esc}(?![A-Za-z0-9])")
        else:
            parts.append(esc)
    return "|".join(parts)


CN_VENDOR_RE = globals().get("CN_VENDOR_RE") or _build_vendor_re(
    list(SELF_ALIASES) + COMPETITOR_SET
)

# 配置里可以用占位符引用这个正则：SOURCES 写成 "must_match": VENDOR_RE_TOKEN，
# 这里统一替换成真正的正则。直接写正则也可以，两者不冲突。
_VENDOR_TOKEN = globals().get("VENDOR_RE_TOKEN")
if _VENDOR_TOKEN:
    for _src in globals().get("SOURCES", []):
        if _src.get("must_match") == _VENDOR_TOKEN:
            _src["must_match"] = CN_VENDOR_RE

# ── 派生：存储路径 ──────────────────────────────────────────────────────
BASE_DIR = globals().get("BASE_DIR") or os.path.dirname(str(_HERE))
VAULT = os.path.join(BASE_DIR, "vault")
DB_PATH = os.path.join(BASE_DIR, "data", "state.db")
CACHE_PATH = os.path.join(BASE_DIR, "data", "judge-cache.json")
LOG_DIR = os.path.join(BASE_DIR, "logs")
PITCH_PATH = os.path.join(BASE_DIR, "pitch", "company-pitch.md")

# ── 播报目标 ────────────────────────────────────────────────────────────
MAIL_TO = globals().get("MAIL_TO") or os.environ.get("DAILY_MAIL_TO", "")
FEISHU_OPEN_ID = globals().get("FEISHU_OPEN_ID") or os.environ.get("DAILY_FEISHU_OPEN_ID", "")
FEISHU_APP_ID = globals().get("FEISHU_APP_ID") or os.environ.get("FEISHU_APP_ID", "")
FEISHU_APP_SECRET = (globals().get("FEISHU_APP_SECRET")
                      or os.environ.get("FEISHU_APP_SECRET", ""))
SMTP_DIR = globals().get("SMTP_DIR") or os.environ.get("DAILY_SMTP_DIR", "")

# ── 启动自检：第一次跑的人最常错的三件事，直接说出来 ────────────────────
def check(verbose=False):
    """返回 (ok, 问题列表)。run_daily 启动时会调。"""
    problems = []
    if not PRODUCT_LINES:
        problems.append("PRODUCT_LINES 为空：日报没有分栏依据，请填你的业务线")
    if not COMPETITOR_SET:
        problems.append("COMPETITORS 为空：所有公司都会被判成「行业」，竞对加分失效")
    if not SOURCES:
        problems.append("SOURCES 为空：没有信源可抓")
    if not MAIL_TO or "@" not in MAIL_TO:
        problems.append(f"MAIL_TO 未配置有效邮箱（当前 {MAIL_TO!r}），邮件发不出去")
    if verbose:
        print(f"配置来源: {CONFIG_SOURCE}")
        print(f"公司    : {COMPANY} / {REPORT_NAME}")
        print(f"业务线  : {len(PRODUCT_LINES)} 条 {list(PRODUCT_LINES)}")
        print(f"竞对/客户: {len(COMPETITOR_SET)} / {len(CUSTOMER_SET)}")
        print(f"信源    : {len(SOURCES)} 个（启用 {sum(1 for s in SOURCES if s.get('enabled', True))}）")
        print(f"输出目录: {BASE_DIR}")
    return (not problems), problems
