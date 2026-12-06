#!/usr/bin/env python3
"""等待间隙 · 陪聊智能体（可部署版，纯 HTTP，无本机依赖）

与 companion.py 的区别：
  companion.py      调用本机 zhida Skill 脚本 + zhihu-cli.exe  -> 只能本地跑
  companion_http.py 直接请求知乎开放平台 HTTPS 接口            -> 可部署到 Railway

只用 Python 标准库，不需要 requests，不需要装任何东西。

环境变量（在 Railway 的 Variables 里设置）：
  ZHIHU_ACCESS_SECRET   必填，开放平台 Access Secret
  COMPANION_CACHE_TTL   可选，缓存秒数，默认 1800

接口：
  https://developer.zhihu.com/v1/chat/completions              直答（POST）
  https://developer.zhihu.com/api/v1/content/zhihu_search      知乎搜索（GET）
  https://developer.zhihu.com/api/v1/quota                     额度查询（GET）
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

BASE = os.getenv("ZHIHU_OPENAPI_BASE_URL", "https://developer.zhihu.com").rstrip("/")
ZHIDA_URL = f"{BASE}/v1/chat/completions"
SEARCH_URL = f"{BASE}/api/v1/content/zhihu_search"
QUOTA_URL = f"{BASE}/api/v1/quota"
TIMEOUT = 60
CACHE_TTL = int(os.getenv("COMPANION_CACHE_TTL", "1800"))

_CACHE: Dict[str, Dict[str, Any]] = {}   # 进程内缓存，重启即清空

# ---------------------------------------------------------------- 情绪状态机

STATES: Dict[str, Dict[str, Any]] = {
    "被拒绝": {
        "label": "社交受挫",
        "strategy": "先承认对方的感受是合理的，不要分析原因、不要给社交技巧建议。"
                    "用两句话之内完成共情，然后把注意力引回到当下可做的小事。",
        "need_content": False, "exhaustion": 0.7,
    },
    "焦虑": {
        "label": "即将上场",
        "strategy": "给出可立刻执行的三项检查（仪容、要带的东西、第一句话怎么说），"
                    "语气稳定、不渲染紧张。不要说「别紧张」。",
        "need_content": True, "exhaustion": 0.3,
    },
    "社交耗竭": {
        "label": "不想见人",
        "strategy": "正当化对方不想社交的意愿，明确说明独处是合理选择而非回避缺陷。"
                    "不要鼓励对方去社交，不要安排社交任务。",
        "need_content": False, "exhaustion": 1.0,
    },
    "无聊": {
        "label": "纯等待",
        "strategy": "不做情绪处理，直接给一件能在剩余时间内做完的小事。语气轻快。",
        "need_content": True, "exhaustion": 0.1,
    },
    "委屈": {
        "label": "累积性低落",
        "strategy": "承认多件小事叠加本身就足以让人难受，不要逐件评价、不要说「这都是小事」。"
                    "结尾给一个具体的自我照顾动作。",
        "need_content": False, "exhaustion": 0.8,
    },
}

# 各状态对应的检索词
#
# 原则：
#   「无聊」默认态不检索情绪内容 —— 用户只是在等，不要一上来
#     就推「社交恐惧」这类标题，那等于给人贴标签。
#   「焦虑」才给准备类内容（对应用户原话：帮我看看着装齐不齐整）。
#   被拒绝/社交耗竭/委屈 三态 need_content=False，本来就不推内容，
#     此处留词仅为日后手动指定 topic 时兜底。
STATE_QUERY = {
    "无聊": "冷知识 有意思的事",
    "焦虑": "面试前 怎么准备 实用",
    "社交耗竭": "一个人待着 挺好的",
    "被拒绝": "别人也遇到过 真实经历",
    "委屈": "今天不顺 真实经历",
}

KEYWORDS = {
    "被拒绝": ("拒绝", "推开", "不理我", "没理我", "没人陪", "被无视", "不搭理我"),
    "焦虑": ("面试", "紧张", "怕", "马上要", "上场", "答辩", "手心出汗", "心跳"),
    "社交耗竭": ("不想见", "不想社交", "累", "烦", "想一个人", "不想说",
                 "不想跟人", "不想搭理", "人太多", "太吵", "站了一天",
                 "腿都软", "走不动", "社死", "耗光", "没电了"),
    "委屈": ("委屈", "难受", "不开心", "想哭", "倒霉", "白等"),
    "无聊": ("无聊", "干等", "没事做", "等着", "发呆"),
}

FALLBACK: Dict[str, str] = {
    "被拒绝": "刚才那下挺不好受的，这种事换谁都会愣一会儿。"
              "先不用急着再去找人，坐一会儿，等呼吸平下来再说。",
    "焦虑": "上场前就按三件事过一遍：衣领和头发、要带的东西、第一句话说什么。"
            "过完这三样就够了，剩下的交给现场。",
    "社交耗竭": "今天不想跟人说话，这不是什么需要克服的毛病。"
                "你已经在场了，这就够了，剩下的时间归你自己。",
    "无聊": "还有点时间，找个不被打扰的角落把手机里那条没看完的东西看完。",
    "委屈": "一天里碰上这么多件小事，叠起来当然会难受，不用拿「这都是小事」压自己。"
            "先去把眼镜擦干净，喝口水，这件事到这里为止。",
}

DEGRADE = {
    "insufficient_quota": "知乎直答今日额度已用完，先用离线话术陪你。额度明天恢复。",
    "rate_limit_error": "请求太频繁，稍等一下再试。",
    "no_results": "这个主题今天没搜到合适的内容，就不硬凑了。",
    "timeout": "网络有点慢，先用离线话术顶一下。",
    "no_secret": "服务端未配置 Access Secret，当前为离线模式。",
}

CRISIS_MARKERS = ("不想活", "自杀", "活不下去", "伤害自己", "结束生命")


# ---------------------------------------------------------------- 工具

def _secret() -> str:
    return os.getenv("ZHIHU_ACCESS_SECRET", "").strip()


def _headers() -> Dict[str, str]:
    return {
        "Authorization": f"Bearer {_secret()}",
        "X-Request-Timestamp": str(int(time.time())),
        "Content-Type": "application/json",
    }


def _scrub(text: str) -> str:
    """任何对外文本都先脱敏，防止 Secret 随错误体泄漏到前端或日志。"""
    s = _secret()
    return text.replace(s, "***") if s else text


def _err_code(body_text: str) -> str:
    try:
        b = json.loads(body_text)
    except json.JSONDecodeError:
        return "bad_response"
    e = b.get("error")
    if isinstance(e, dict):
        return e.get("code") or e.get("type") or "api_error"
    if b.get("Code") not in (0, None):
        return f"code_{b.get('Code')}"
    return "api_error"


def _cache_key(*parts: str) -> str:
    return hashlib.sha256("||".join(parts).encode("utf-8")).hexdigest()[:24]


def _cget(key: str) -> Optional[Any]:
    e = _CACHE.get(key)
    if e and time.time() - e["ts"] < CACHE_TTL:
        return e["v"]
    return None


def _cput(key: str, v: Any) -> None:
    _CACHE[key] = {"ts": time.time(), "v": v}


# ---------------------------------------------------------------- 接口调用

def call_zhida(prompt: str, model: str = "zhida-fast-1p5") -> Dict[str, Any]:
    if not _secret():
        return {"ok": False, "reason": "no_secret"}
    data = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
    }, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(ZHIDA_URL, data=data,
                                 headers=_headers(), method="POST")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return {"ok": False, "reason": _err_code(e.read().decode("utf-8", "replace"))}
    except (urllib.error.URLError, TimeoutError):
        return {"ok": False, "reason": "timeout"}
    try:
        b = json.loads(body)
    except json.JSONDecodeError:
        return {"ok": False, "reason": "bad_response"}
    ch = b.get("choices") or []
    if not ch:
        return {"ok": False, "reason": _err_code(body)}
    txt = ((ch[0].get("message") or {}).get("content") or "").strip()
    return {"ok": True, "text": _scrub(txt)} if txt else {"ok": False,
                                                          "reason": "empty_content"}


# ------------------------------------------------- 内容安全过滤
#
# 两类要挡掉的内容：
#   1. 惊悚/猎奇/负能量 —— 用户在等活动，不该被推这些
#   2. 把用户预设为病人 —— "克服社交恐惧""熟人羞耻症"这类
#      与产品立场直接冲突：我们认为独处是合理选择，不是缺陷
#
# 过滤发生在拿到结果之后、交给前端之前，所以不影响检索召回量。

BLOCK_WORDS = (
    # 惊悚猎奇
    "恐怖", "猎奇", "灵异", "鬼", "凶", "尸", "血腥", "惊悚", "诡异",
    "都市传说", "细思极恐", "毛骨悚然", "吓",
    # 敌意与伤害（用词根，避免「坑你」漏掉「坑害」这类变形）
    "暗害", "报复", "整死", "弄死", "害人", "坑害", "坑你", "被坑",
    "提防", "防备", "小心身边", "人心险恶", "被害", "阴招", "套路",
    "算计", "防止被", "识破", "提防身边",
    # 极端负面
    "绝望", "崩塌", "毁了", "完蛋", "无望", "自毁",
    # 病化叙事：把正常状态命名为病症或要求"克服"
    "社交恐惧症", "社恐症", "羞耻症", "病态", "心理疾病", "抑郁症",
    "焦虑症", "障碍", "诊断", "治愈你", "矫正",
)

# 标题里出现"克服/改掉/摆脱 + 社交类词"属于病化叙事
CORRECTIVE_PAIRS = (
    ("克服", "社交"), ("克服", "社恐"), ("改掉", "社交"),
    ("摆脱", "社恐"), ("治好", "社交"), ("纠正", "性格"),
)

# 正则层：枚举词表追不上中文变形（「坑你/坑害/被坑」「害人/害你/想害」
# 「坏人坏事/坏心思」），所以再加一层词根正则。
# 实测教训：只用固定词表时，「熟人想害你前的三个征兆」与
# 「如何挡掉大多数的坏人坏事」都能漏过。
BLOCK_PATTERNS = (
    r"[想要会]?害[你我人他她们]",          # 害你 / 想害人
    r"坑[你我他她害]|被坑",                # 坑你 / 坑害 / 被坑
    r"坏人|坏事|坏心|恶意|居心",
    r"征兆|识人|看穿|看透[人其]",          # 「翻脸前的征兆」类
    r"提防|戒备|留一手|留后手",
    r"翻脸|背刺|捅刀|使坏",
    r"防[止备被小]|如何挡掉|怎么对付|防人",
    r"小人|心机|城府|勾心|内斗|站队",
    r"不能(轻易)?[给对跟和].{0,3}[说讲]|不能轻易|别轻易|千万不要[说讲]",
    r"克服.{0,4}(社交|社恐|内向)",
    r"(治好|改掉|矫正|摆脱).{0,4}(社交|社恐|内向|性格)",
)

_BLOCK_RE = None


def _block_re():
    global _BLOCK_RE
    if _BLOCK_RE is None:
        import re
        _BLOCK_RE = re.compile("|".join(BLOCK_PATTERNS))
    return _BLOCK_RE


def _is_safe(item: Dict[str, Any]) -> bool:
    """标题与摘要都不含屏蔽词、不命中屏蔽正则，才放行"""
    text = f"{item.get('title','')} {item.get('excerpt','')}"
    if any(w in text for w in BLOCK_WORDS):
        return False
    if _block_re().search(text):
        return False
    title = item.get("title", "")
    if any(a in title and b in title for a, b in CORRECTIVE_PAIRS):
        return False
    return True


def call_search(topic: str, count: int = 2) -> Dict[str, Any]:
    if not _secret():
        return {"ok": False, "reason": "no_secret"}
    # 多取一些，过滤后仍有足够结果
    fetch = max(count * 4, 8)
    qs = urllib.parse.urlencode({"Query": topic, "Count": min(10, fetch)})
    req = urllib.request.Request(f"{SEARCH_URL}?{qs}",
                                 headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            body = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return {"ok": False, "reason": _err_code(e.read().decode("utf-8", "replace"))}
    except (urllib.error.URLError, TimeoutError):
        return {"ok": False, "reason": "timeout"}
    try:
        b = json.loads(body)
    except json.JSONDecodeError:
        return {"ok": False, "reason": "bad_response"}
    if b.get("Code") not in (0, None):
        return {"ok": False, "reason": f"code_{b.get('Code')}"}
    items = ((b.get("Data") or {}).get("Items")) or []
    cand = [{
        "title": it.get("Title") or "",
        "author": it.get("AuthorName") or "",
        "url": it.get("Url") or "",
        "excerpt": (it.get("ContentText") or "")[:120],
        "votes": it.get("VoteUpCount") or 0,
    } for it in items]
    safe = [c for c in cand if _is_safe(c)]
    blocked = len(cand) - len(safe)
    picked = safe[:count]
    if not picked:
        return {"ok": False,
                "reason": "all_filtered" if blocked else "no_results"}
    return {"ok": True, "items": picked, "blocked": blocked}


def call_quota() -> Dict[str, Any]:
    """可选：部署后自检用，确认 Secret 在服务端生效。"""
    if not _secret():
        return {"ok": False, "reason": "no_secret"}
    req = urllib.request.Request(QUOTA_URL, headers=_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            b = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return {"ok": False, "reason": type(e).__name__}
    return {"ok": True, "items": b.get("Data") or []}


# ---------------------------------------------------------------- 主逻辑

def granularity(minutes_left: int) -> Dict[str, Any]:
    if minutes_left <= 10:
        return {"tier": "hot", "limit": 80, "items": 0,
                "note": "时间太短，只给一句话，不推内容"}
    if minutes_left <= 25:
        return {"tier": "short", "limit": 150, "items": 2, "note": "给短回答 2 条"}
    return {"tier": "long", "limit": 220, "items": 1, "note": "给 1 篇长回答深读"}


def infer_state(text: str) -> str:
    for k, words in KEYWORDS.items():
        if any(w in text for w in words):
            return k
    return "无聊"


def build_prompt(state_key: str, utterance: str, occasion: str,
                 gran: Dict[str, Any], minutes_left: int) -> str:
    st = STATES[state_key]
    return (
        f"你是校园等待间隙里的陪聊助手，正在陪一个学生度过活动开始前的空档。\n"
        f"场合：{occasion}。对方还要等约 {minutes_left} 分钟。\n"
        f"对方的状态：{st['label']}。\n"
        f"回应要求：{st['strategy']}\n"
        f"硬性约束：不超过 {gran['limit']} 字；用第二人称；不要列条目；"
        f"不要反问对方问题；不要给医疗或心理诊断结论；不要提「AI」「模型」这类词。\n"
        f"对方刚说的话：{utterance}"
    )


def respond(utterance: str, minutes_left: int, occasion: str = "等活动开始",
            state_key: Optional[str] = None,
            topic: Optional[str] = None) -> Dict[str, Any]:
    if any(m in utterance for m in CRISIS_MARKERS):
        return {
            "ok": True, "mode": "crisis", "state": "crisis",
            "state_label": "转人工求助", "tier": "none",
            "tier_note": "高危表达，未调用任何外部接口",
            "reply": "你说的这些我很重视。这超出了我能陪你处理的范围，"
                     "请立刻联系你信任的人，或拨打心理援助热线 12356。"
                     "深大学生心理健康教育与咨询中心也可以直接预约。",
            "reply_source": "local_guard", "content": [], "degraded": [],
            "exhaustion": 1.0, "alpha_multiplier": 1.8, "from_cache": False,
        }

    if state_key not in STATES:
        state_key = infer_state(utterance)
    st = STATES[state_key]
    gran = granularity(minutes_left)
    degraded: List[str] = []

    ck = _cache_key(state_key, utterance, gran["tier"])
    hit = _cget(ck)
    if hit:
        out = dict(hit)
        out["from_cache"] = True
        return out

    zd = call_zhida(build_prompt(state_key, utterance, occasion, gran, minutes_left))
    if zd["ok"]:
        reply, source = zd["text"], "zhida"
    else:
        reply, source = FALLBACK[state_key], "fallback"
        degraded.append(DEGRADE.get(zd["reason"],
                                    f"接口暂时不可用（{zd['reason']}），已切换离线话术。"))

    content: List[Dict[str, Any]] = []
    if st["need_content"] and gran["items"] > 0:
        # 按状态定检索词，不要拼 occasion —— 实测把「等活动开始」
        # 拼进检索词会检出「如何筹办大型活动」这类办活动攻略，
        # 用户是在等，不是在办。
        q = topic or STATE_QUERY.get(state_key, "值得一读 有意思")
        sk = _cache_key("search", q, gran["tier"])
        cached = _cget(sk)
        if cached is not None:
            content = cached
        else:
            sr = call_search(q, gran["items"])
            if sr["ok"]:
                content = sr["items"]
                _cput(sk, content)
            else:
                degraded.append(DEGRADE.get(sr["reason"],
                                            f"内容检索不可用（{sr['reason']}）。"))

    result = {
        "ok": True, "mode": "normal", "state": state_key,
        "state_label": st["label"], "tier": gran["tier"],
        "tier_note": gran["note"], "reply": reply, "reply_source": source,
        "content": content, "degraded": degraded,
        "exhaustion": st["exhaustion"],
        "alpha_multiplier": round(1 + 0.8 * st["exhaustion"], 2),
        "from_cache": False,
    }
    _cput(ck, result)
    return result


if __name__ == "__main__":
    import sys
    args = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {}
    if args.get("quota"):
        print(json.dumps(call_quota(), ensure_ascii=False, indent=1))
    else:
        print(json.dumps(respond(
            utterance=args.get("utterance", "还有四十分钟，现在不想见人"),
            minutes_left=int(args.get("minutes_left", 40)),
            occasion=args.get("occasion", "等活动开始"),
            state_key=args.get("state"), topic=args.get("topic"),
        ), ensure_ascii=False, indent=1))
