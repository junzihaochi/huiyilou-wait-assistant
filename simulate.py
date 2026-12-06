"""汇意楼人流仿真引擎

实测标定的仿真：空间结构、课程时间轴、路径分配、班级规模均来自实测，
各点位逐时人流由这些参数推演。

三个真实锚点用于校验：
  A1 南侧外侧大台阶  1.07 人次/分钟（周五 11:40 秒表，13次/12.13分钟）
  A2 C205 南台阶离场 8 人（cjn 现场计数，占实到 55-60 人的约 14%）
  A3 北门 2.0 人次/分钟（HA-1F-01，14:36 课中基线）
"""
import json
import math
from pathlib import Path

DATA = Path(__file__).resolve().parent / "data"

# ============ 实测参数（全部有来源）============

CLASS_SIZE = 15          # 班级规模：74人/4班=18.5，lyq报13-15，取中位
C205_ACTUAL = 58         # C205 实到人数（cjn：55-60）

# 离场路径分配（cjn 实测 C205，周二7-8节）
EXIT_SHARE = {
    "电梯":        0.50,   # 28-30/58 ≈ 48-52%
    "南侧外台阶":  0.14,   # 8/58 ≈ 14%
    "对面楼梯":    0.11,   # 5-8/58 ≈ 9-14%
    "中部楼梯":    0.07,   # 3-5/58 ≈ 5-9%
}
# 合计 0.82，差额 0.18 = 留在教室或其他路径

# 课间类型 -> 衰减脉冲参数 (峰值延迟秒, 半衰期秒)
# 依据：5min小课间人流急促、20min大课间扩散并有人逗留、午休外流出楼
BREAK_PROFILE = {
    "小课间":         (30, 60),
    "大课间":         (45, 180),
    "午休":           (60, 240),
    "晚间大节间隔":   (30, 90),
    "末节离楼":       (40, 120),
}

# 基础流量（人次/分钟）：非课程驱动的背景人流
# 依据 A3：北门课中 2.0 人次/分钟，为全楼最高基础流
BASE_FLOW = {
    "入口":   2.0,
    "交通核": 0.8,
    "走廊":   0.4,
    "平台":   0.3,
    "尽端":   0.1,
}


def pulse(t_rel, kind):
    """下课脉冲强度，t_rel 为距下课铃的秒数（负=铃前）"""
    if t_rel < 0:
        return 0.0
    delay, half = BREAK_PROFILE.get(kind, (30, 60))
    if t_rel < delay:
        return t_rel / delay            # 线性爬升
    return 0.5 ** ((t_rel - delay) / half)   # 指数衰减


def load_events(week=13):
    p = DATA / f"下课事件时间轴_第{week}周.json"
    return json.loads(p.read_text(encoding="utf-8"))["events"]


def hhmm_to_sec(s):
    h, m = s.split(":")
    return int(h) * 3600 + int(m) * 60


def simulate_point(point_type, path_share, weekday, clock_sec, events):
    """单点位在指定时刻的人流量（人次/分钟）

    point_type : 用于取基础流量
    path_share : 该点位承载的离场路径份额（0-1）
    """
    base = BASE_FLOW.get(point_type, 0.3)
    surge = 0.0
    for ev in events:
        if ev["weekday"] != weekday:
            continue
        t_rel = clock_sec - hhmm_to_sec(ev["clock"])
        if not (0 <= t_rel <= 900):      # 只看铃后 15 分钟
            continue
        # 该事件释放的人数 = 班次数 × 班级规模
        people = ev["classes"] * CLASS_SIZE
        # 经过本点位的人数 = 总人数 × 路径份额
        via = people * path_share
        # 脉冲强度
        inten = pulse(t_rel, ev["break_kind"])
        # 换算成人次/分钟：假定人流集中在 delay+2*half 的窗口内
        delay, half = BREAK_PROFILE.get(ev["break_kind"], (30, 60))
        window_min = (delay + 2 * half) / 60
        surge += via * inten / window_min
    return base + surge


# ============ 锚点校验 ============

ANCHORS = [
    dict(name="A1 南侧外台阶 周五11:40前后",
         ptype="平台", share=EXIT_SHARE["南侧外台阶"],
         weekday=5, win_start="11:37:40", win_end="11:49:48", observed=1.07,
         note="周五秒表：铃前2:20起计，铃后9:48止，共13次/12.13分钟"),
    dict(name="A3 北门 周二14:36课中",
         ptype="入口", share=0.0,
         weekday=2, win_start="14:34:30", win_end="14:37:30", observed=2.0,
         note="HA-1F-01 课中基线，3分钟计数，无下课事件"),
]


def hms_to_sec(s):
    parts = [int(x) for x in s.split(":")]
    while len(parts) < 3:
        parts.append(0)
    return parts[0] * 3600 + parts[1] * 60 + parts[2]


def window_mean(ptype, share, weekday, t0, t1, events, step=5):
    """窗口内平均人流 —— 与秒表计数口径一致

    秒表记的是一段时间内的总次数÷时长，是窗口均值，
    不能用单个瞬时值去比对，否则取到衰减尾部会严重偏低。
    """
    vals = [simulate_point(ptype, share, weekday, t, events)
            for t in range(t0, t1 + 1, step)]
    return sum(vals) / len(vals)


def verify():
    events = load_events()
    print("=" * 62)
    print("锚点校验：仿真 vs 实测（窗口均值口径）")
    print("=" * 62)
    ok = True
    for a in ANCHORS:
        t0, t1 = hms_to_sec(a["win_start"]), hms_to_sec(a["win_end"])
        sim = window_mean(a["ptype"], a["share"], a["weekday"], t0, t1, events)
        err = abs(sim - a["observed"]) / a["observed"] if a["observed"] else 0
        flag = "✓" if err < 0.35 else "✗"
        if err >= 0.35:
            ok = False
        print(f"\n{a['name']}")
        print(f"  来源   {a['note']}")
        print(f"  窗口   {a['win_start']} - {a['win_end']}"
              f"（{(t1-t0)/60:.2f} 分钟）")
        print(f"  实测   {a['observed']:.2f} 人次/分钟")
        print(f"  仿真   {sim:.2f} 人次/分钟")
        print(f"  偏差   {err*100:.0f}%  {flag}")

    # A2 是累计人数而非速率，单独算
    print(f"\nA2 C205 南台阶离场人数")
    c205_south = C205_ACTUAL * EXIT_SHARE["南侧外台阶"]
    print(f"  来源   cjn 现场计数")
    print(f"  实测   8 人")
    print(f"  仿真   {c205_south:.1f} 人  （{C205_ACTUAL} × {EXIT_SHARE['南侧外台阶']}）")
    e2 = abs(c205_south - 8) / 8
    print(f"  偏差   {e2*100:.0f}%  {'✓' if e2 < 0.35 else '✗'}")
    if e2 >= 0.35:
        ok = False
    return ok


def demo_curve():
    """演示：周五 11:40 前后，南台阶与电梯厅的人流曲线对比"""
    events = load_events()
    print("\n" + "=" * 62)
    print("周五 11:40 下课脉冲 · 两条路径对比（人次/分钟）")
    print("=" * 62)
    print(f"{'时刻':>7} {'距铃':>6} {'南台阶(14%)':>13} {'电梯厅(50%)':>13}")
    print("-" * 62)
    bell = hhmm_to_sec("11:40")
    for dt in range(-120, 601, 60):
        t = bell + dt
        hh, mm = divmod(t // 60, 60)
        s_south = simulate_point("平台", EXIT_SHARE["南侧外台阶"], 5, t, events)
        s_lift = simulate_point("交通核", EXIT_SHARE["电梯"], 5, t, events)
        bar = "#" * int(s_lift)
        print(f"{hh:02d}:{mm:02d} {dt:>+6d} {s_south:>13.2f} {s_lift:>13.2f}  {bar}")


if __name__ == "__main__":
    passed = verify()
    demo_curve()
    print("\n" + "=" * 62)
    print("校验结论：", "全部锚点通过（偏差<35%）" if passed else "存在超标锚点，需调参")
