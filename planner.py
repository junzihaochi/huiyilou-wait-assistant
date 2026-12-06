"""推荐引擎适配层

单一事实来源：static/points.js（前端与后端读同一份点位）
单一打分公式：与 static/index.html 里的 rescore() 逐项同源

之所以这么写：
  早先前端用 -E + 0.9·适合度 - 0.18·到达，后端用 (1-E)·congest，
  两套公式会给出两个不同的第一名。评委在左栏点「给我一个方案」看到的
  和 /api/plan 返回的对不上，是不可接受的。现在只保留一套。

引擎（simulate/recommend/gathering）仍然保留，负责给出
人流系数 τ 与撞见概率这些可解释的量，但排序由本文件统一决定。
"""
from __future__ import annotations

import json
import pathlib
import re
import sys
from typing import Any, Dict, List, Optional

BASE = pathlib.Path(__file__).parent
sys.path.insert(0, str(BASE))

import gathering as G          # noqa: E402
import recommend as R          # noqa: E402
import simulate as S           # noqa: E402

R.DATA = BASE / "data"
POINTS_JS = BASE / "static" / "points.js"

# 与前端完全一致的常量
# 与前端 AVOID 表保持一致（回避对象的熟人先验 π）
# 注意：这张表是「回避对象出现的先验」，
# 与用户给的 10 条身份难受度权重（老师 1.00 … 熟人朋友 0.20）不是同一层，
# 后者在 data/点位数据 的 M 项里体现，不要混用。
AVOID_PI = {
    "本专业同学": 0.35, "社团成员": 0.20,
    "师长": 0.05, "泛泛熟人": 0.45,
    "老师": 0.05, "点头之交": 0.30,
    "非同级": 0.20, "风云人物": 0.10, "朋友": 0.25, "熟人朋友": 0.45,
}
ALPHA_BASE = 1.0
STATE_EXH = {"被拒绝": 0.7, "焦虑": 0.3, "社交耗竭": 1.0, "无聊": 0.1, "委屈": 0.8}

# 不开放楼层（与前端 CLOSED_FLOORS 一致）：只作位置参照，不进推荐池
CLOSED_FLOORS = {3, 5}

_points: Optional[List[Dict[str, Any]]] = None


# ---------------------------------------------------------------- 数据

def load_points() -> List[Dict[str, Any]]:
    global _points
    if _points is not None:
        return _points
    raw = POINTS_JS.read_text(encoding="utf-8")
    i, j = raw.index("["), raw.rindex("]")
    _points = json.loads(raw[i:j + 1])
    return _points


def _shots_for(pid: str) -> List[str]:
    key = pid.replace("HY-", "").lower()
    d = BASE / "static" / "shots"
    if not d.exists():
        return []
    return [f"{key}-{m}.jpg" for m in ("a", "b", "c") if (d / f"{key}-{m}.jpg").exists()]


def point_brief(p: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(p)
    out["shots"] = _shots_for(p["id"])
    return out


def all_points() -> List[Dict[str, Any]]:
    return [point_brief(p) for p in load_points()]


def find_point(pid: str) -> Optional[Dict[str, Any]]:
    for p in load_points():
        if p["id"].lower() == pid.lower():
            return p
    return None


# ---------------------------------------------------------------- 打分
# 这一节要和 static/index.html 的 visionCost / tauCoef / risk /
# suitability / arriveMin 保持一致。改一处就要改另一处。

def _f(v, d=0.0) -> float:
    if v in ("", None, "?", "2+"):
        return 2.0 if v == "2+" else d
    try:
        return float(v)
    except (TypeError, ValueError):
        return d


def _floor_num(s: Any) -> int:
    try:
        return int(str(s)[0])
    except (ValueError, IndexError):
        return 1


def vision_cost(p: Dict[str, Any]) -> float:
    v = (_f(p.get("open")) * 0.9 + _f(p.get("depth"), 1) * 0.7
         + _f(p.get("overlook")) * 0.8
         + (1.2 if p.get("facing") == "是" else 0))
    covers = len(re.findall(r"柱子|绿植|隔断|墙面|楼梯板|展板|玻璃墙框",
                            p.get("cover", "")))
    v -= covers * 0.45
    return max(0.3, v)


def tau_coef(p: Dict[str, Any], room: Dict[str, Any]) -> float:
    df = abs(_floor_num(p.get("floor")) - _floor_num(room.get("floor")))
    t = 1.0 if df == 0 else (0.55 if df == 1 else 0.25)
    if p.get("stay") == "通行要道":
        t *= 1.6
    if p.get("facing") == "是":
        t *= 1.25
    return max(0.2, t)


def encounter(p: Dict[str, Any], room: Dict[str, Any], pi: float, mu: int) -> float:
    q = min(0.35, 0.012 * tau_coef(p, room) * max(1.0, _f(p.get("cap"), 1)))
    return 1 - (1 - pi * q) ** mu


def suitability(p: Dict[str, Any], act: str) -> float:
    stay = p.get("stay")
    s = 2.2 if stay == "可久留" else (-1.0 if stay == "会被提醒" else -1.6)
    if p.get("seat") != "无":
        s += 1.3
    if act == "补个觉" and p.get("seat") == "长椅":
        s += 1.0
    if act == "看点东西" and p.get("light") == "明亮":
        s += 0.6
    if _f(p.get("cap")) >= 2:
        s += 0.4
    return s


def arrival(p: Dict[str, Any], room: Dict[str, Any]) -> float:
    return 1 + abs(_floor_num(p.get("floor")) - _floor_num(room.get("floor"))) * 1.4


# ---------------------------------------------------------------- 推荐

def recommend(weekday: int = 5, clock: str = "18:40", minutes: int = 20,
              avoid: Optional[str] = None, event_start: Optional[str] = None,
              attendees: int = 40, exhaustion: float = 0.0,
              top: int = 3, room_id: str = "C205",
              act: str = "安静待着", state: str = "休息",
              mu: Optional[int] = None,
              **_ignored: Any) -> Dict[str, Any]:
    """出点位方案。exhaustion 来自右栏对话，用来放大视线暴露权重。"""
    room = {"id": room_id, "floor": "2F"}
    m = re.match(r"[A-Za-z]*(\d)", room_id)
    if m:
        room["floor"] = f"{m.group(1)}F"

    pi = AVOID_PI.get(avoid or "本专业同学", 0.35)
    # 未同意共享位置的队列成员数：前端能算出准确值时以它为准
    mu = mu if mu else max(1, round(attendees * 0.6))

    alpha = ALPHA_BASE * (1 + 0.8 * max(0.0, min(1.0, exhaustion)))

    scored = []
    excluded = []
    for p in load_points():
        if p.get("excluded"):
            excluded.append(p["id"])
            continue
        # 不开放楼层不进推荐池，与前端同一条规则
        if _floor_num(p.get("floor")) in CLOSED_FLOORS:
            excluded.append(p["id"])
            continue
        Rk = encounter(p, room, pi, mu)
        E = alpha * vision_cost(p) * 0.55 + 4.2 * Rk
        walk = arrival(p, room)
        S_ = -E + 0.9 * suitability(p, act) - 0.18 * walk
        scored.append({
            "p": p, "S": S_, "R": Rk, "E": E, "walk": walk,
            "stay_min": max(0.0, minutes - walk - 3),
        })

    scored.sort(key=lambda x: -x["S"])
    items = []
    for o in scored[:max(1, top)]:
        p = point_brief(o["p"])
        p.update({
            "score": round(o["S"], 3),
            "risk": round(o["R"] * 100, 1),
            "E": round(o["E"], 3),
            "walk": round(o["walk"], 1),
            "stay_min": round(o["stay_min"]),
            "why": p.get("why", ""),
        })
        items.append(p)

    gather = None
    if event_start:
        try:
            sec = S.hhmm_to_sec(clock)
            now_min, st_min = sec // 60, S.hhmm_to_sec(event_start) // 60
            arrived, acq = G.gathering_density(st_min, now_min, attendees)
            gather = {"arrived": round(arrived, 1),
                      "acquaintances": round(acq, 1), "start": event_start}
        except Exception:
            gather = None

    return {
        "ok": bool(items), "items": items, "gather": gather,
        "filtered": len(excluded), "minutes": minutes,
        "exhaustion": exhaustion, "alpha": round(alpha, 2),
        "mu": mu, "pi": pi, "room": room_id,
        "pool": len(scored),
    }


if __name__ == "__main__":
    import pprint
    pprint.pprint(recommend(exhaustion=float(sys.argv[1]) if len(sys.argv) > 1 else 0.0,
                            top=5))
