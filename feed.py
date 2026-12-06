"""帖子推荐：和陪聊彻底分开的一条链路

为什么要分开
------------
原来帖子是陪聊顺带产出的：检索词 = TOPIC[情绪状态]，结果被塞进对话流。
实测问题：用户说「我想刷帖子」→ 判为「无聊」→ 检索词
「碎片时间 几十分钟 可以做什么」→ 召回的是「别再刷手机浪费时间」这类
自我提升说教。等于用户想放松，系统反过来教育他。

根因是两件事被混在一个检索词里：
  1. 陪聊要的是「回应这个人现在的情绪」
  2. 刷帖子要的是「这段时间里读起来轻松的东西」
这两者的最优检索词几乎没有交集，所以这里独立成一条链路：
  - 主键是剩余时间（决定能读多长、给几条）
  - 情绪只作为偏移（而且不把人预设成病人）
  - 外加一层「说教/规训」过滤，把浪费时间、自律、戒手机那类挡掉
"""
from __future__ import annotations

import random
import re
from typing import Any, Dict, List, Optional

from companion_http import _cache_key, _cget, _cput, call_search

# ---------------------------------------------------------------- 时间分档
# 主键：剩余多少分钟。能读多长、给几条，都由它定。
BUCKETS = (
    # (上限分钟, 档位key, 面向用户的说法, 条数, 检索词池)
    (8, "glance", "就快开始了，一条看完就走", 1, (
        "有意思的冷知识",
        "一句话冷知识",
        "小众但有趣的事实",
    )),
    (20, "short", "二十分钟，够看两条短的", 2, (
        "有趣的冷知识 生活",
        "有意思的小众爱好",
        "好玩的科普 短",
        "让人会心一笑的小事",
    )),
    (45, "mid", "小半小时，可以读点有意思的", 3, (
        "值得一看的有趣回答",
        "小众爱好 入门 有意思",
        "有趣的城市观察",
        "好玩的冷门知识",
        "看完心情会好一点的回答",
    )),
    (10 ** 6, "long", "时间还宽裕，适合读长一点的", 3, (
        "值得反复读的长回答",
        "有意思的长篇科普",
        "好看的真实经历 温和",
        "小众领域 深度科普",
    )),
)

# ---------------------------------------------------------------- 情绪偏移
# 只做偏移，不接管。刻意避开「调节/缓解/克服/治愈」这类词：
# 用户明确要求不要把人预设成病人，那类词召回的恰恰是病化内容。
MOOD_SHIFT = {
    "社交耗竭": ("一个人待着的乐趣", "独处 安静 爱好", "不用说话的消遣"),
    "无聊": ("有意思的冷知识", "好玩的冷门事实", "有趣的小发现"),
    "焦虑": ("等场间隙 看点轻松的", "分散注意力 有趣", "轻松的小故事"),
    "委屈": ("看完心情会好点的回答", "温和的小故事", "治愈系 日常"),
    "被拒绝": ("有趣的事 换个心情", "轻松的日常观察", "好玩的小众爱好"),
}

# ---------------------------------------------------------------- 说教过滤
# companion_http._is_safe 挡的是惊悚、敌意、病化。
# 刷帖子还要再挡一类：规训式的自我提升内容。
# 这正是用户踩到的那条「刷手机浪费时间」。
PREACHY_PATTERNS = (
    r"浪费(时间|生命|青春)",
    r"自律|他律|自控力|意志力",
    r"戒(掉|除|断)|沉迷|上瘾|成瘾|依赖症",
    r"刷(手机|短视频|视频)|短视频(的危害|成瘾)",
    r"内耗|空虚|虚度|荒废|堕落|废掉|毁掉自己",
    r"自我提升|变优秀|变强|逼自己|管理自己",
    r"时间管理|效率(提升|翻倍)|高效",
    r"拖延|拖延症|懒惰",
    r"后悔|悔不当初|早知道",
    r"认知(升级|觉醒)|思维(升级|跃迁)|顶层思维",
    r"你(就是|之所以).{0,6}(废|差|穷|不行)",
    r"底层逻辑|人生必读|改变命运",
)
_PREACHY_RE = re.compile("|".join(PREACHY_PATTERNS))


def _is_light(item: Dict[str, Any]) -> bool:
    """轻松愉快门槛：标题或摘要命中说教词根就不要"""
    text = f"{item.get('title','')} {item.get('excerpt','')}"
    return not _PREACHY_RE.search(text)


def bucket_for(minutes_left: int) -> Dict[str, Any]:
    for limit, key, label, n, queries in BUCKETS:
        if minutes_left <= limit:
            return {"key": key, "label": label, "count": n, "queries": queries}
    last = BUCKETS[-1]
    return {"key": last[1], "label": last[2], "count": last[3],
            "queries": last[4]}


def pick_query(minutes_left: int, state: Optional[str] = None,
               seed: Optional[int] = None) -> str:
    """检索词 = 时间档位词池，情绪有偏移时用偏移词池。
    seed 换一批时传不同值，避免每次点都是同一条。"""
    b = bucket_for(minutes_left)
    pool = list(b["queries"])
    if state and state in MOOD_SHIFT:
        pool = list(MOOD_SHIFT[state]) + pool[:1]
    rnd = random.Random(seed)
    return rnd.choice(pool)


def feed(minutes_left: int, state: Optional[str] = None,
         seed: Optional[int] = None,
         exclude: Optional[List[str]] = None) -> Dict[str, Any]:
    """按剩余时间给帖子。exclude 传已看过的 url，用来换一批时去重。"""
    b = bucket_for(minutes_left)
    want = b["count"]
    q = pick_query(minutes_left, state, seed)
    seen = set(exclude or [])

    ck = _cache_key("feed", q, str(want))
    cached = _cget(ck)
    if cached is not None:
        raw = cached
        from_cache = True
    else:
        # 多取：说教过滤会再砍一轮，所以要留余量
        sr = call_search(q, max(want * 3, 6))
        if not sr.get("ok"):
            return {"ok": False, "reason": sr.get("reason", "unknown"),
                    "bucket": b["key"], "label": b["label"],
                    "query": q, "items": []}
        raw = sr["items"]
        _cput(ck, raw)
        from_cache = False

    light = [c for c in raw if _is_light(c)]
    preachy_dropped = len(raw) - len(light)
    fresh = [c for c in light if c.get("url") not in seen]
    picked = fresh[:want] or light[:want]

    if not picked:
        return {"ok": False, "reason": "all_filtered", "bucket": b["key"],
                "label": b["label"], "query": q, "items": [],
                "preachy_dropped": preachy_dropped}

    return {"ok": True, "bucket": b["key"], "label": b["label"],
            "query": q, "items": picked, "state": state,
            "preachy_dropped": preachy_dropped, "from_cache": from_cache}


if __name__ == "__main__":
    import json
    import sys
    m = int(sys.argv[1]) if len(sys.argv) > 1 else 40
    s = sys.argv[2] if len(sys.argv) > 2 else None
    print(json.dumps(feed(m, s), ensure_ascii=False, indent=1))
