"""推荐引擎：暴露度打分 + 反协调博弈

两层：
  1. 暴露度打分   E = αV + βT₀τᵢ(t) + γM(G,A)
  2. 反协调调整   已推荐出去的点位降权，避免多用户撞车

反协调博弈的必要性：
  点位容量普遍只有 1-2 人。若系统对所有查询都推同一个"最优点位"，
  该点位立刻失去隐蔽性 —— 推荐行为本身改变了被推荐对象的属性。
  这是 anti-coordination game（反协调博弈），与拥塞博弈同构。
  不需要定位任何人，系统只需知道自己推荐过什么。
"""
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import simulate as S

DATA = Path(__file__).resolve().parent / "data"

# ============ 打分权重 ============
# 由用户 10 条风险排序校准（见 data/教室容量与离场路径.txt）
ALPHA = 0.35   # 视线暴露 V
BETA = 0.45    # 动线暴露 T₀·τ(t)
GAMMA = 0.20   # 人群匹配 M(G,A)

P_FLOW = 0.03  # 单个路人是熟人的概率
Q_STAY = 0.30  # 单个逗留者是熟人的概率（逗留者全程在场，更易被认出）

# 身份权重（用户排序拟合，归一化 0-1）
IDENTITY_W = {
    "老师": 1.00, "不太熟": 0.80, "点头之交": 0.70,
    "非同级": 0.60, "风云人物": 0.50, "朋友": 0.40, "熟人朋友": 0.20,
}

# 我方状态修正：休息时被撞见的难受程度是其他情形的 1.67 倍
STATE_MULT = {"休息": 1.67, "行走": 1.00}

# 反协调博弈参数
CONGEST_DECAY = 0.75   # 每多一个已推荐用户，该点位得分乘以此系数
RECENT_WINDOW = 1800   # 推荐记录有效期（秒）


def load_points(path=None):
    p = Path(path) if path else DATA / "点位数据_周六31点.txt"
    rows = []
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("点位编号"):
            continue
        f = [x.strip() for x in line.split("|")]
        if len(f) < 19:
            continue
        rows.append(dict(
            id=f[0], floor=f[1], loc=f[2], open_dirs=f[3], faces=f[4],
            block=f[5], light=f[6], cap=f[7], seat=f[8], power=f[9],
            noise=f[10], stay=f[11], adj=f[12], flow=f[13], stayn=f[14],
            horizon=f[15], vert=f[16], excl=f[17], note=f[18],
        ))
    return rows


def num(v, default=None):
    if v in ("?", "", None):
        return default
    try:
        return float(v)
    except ValueError:
        return default


def visual_exposure(p):
    """视线暴露 V（0-1）：开放方向 + 正对通道 + 水平纵深 + 垂直俯视"""
    d = num(p["open_dirs"], 2) / 6
    face = 1.0 if p["faces"] == "是" else 0.3
    hor = num(p["horizon"], 2) / 4
    v = p["vert"]
    vert = {"0": 0.0, "1": 0.5, "2+": 1.0}.get(v, 0.3)
    return min(1.0, 0.25 * d + 0.3 * face + 0.25 * hor + 0.2 * vert)


def crowd_match(p, avoid):
    """人群匹配风险 M（0-1）

    依据实地照片证据：
      A 区 = A201-A215 教师办公室长走廊（15 间），教师动线核心
      C205/C201 = 教室与报告厅，学生聚集
      电梯/楼梯 = 竖向交通核，实测承载约 50% 离场人流
    """
    txt = p["adj"] + p["note"] + p["loc"]
    risk = 0.0
    if "办公室" in txt or "教师" in txt or "A区" in txt or "A2" in txt:
        risk = max(risk, IDENTITY_W["老师"])
    if "教室" in txt or "报告厅" in txt or "C205" in txt or "C201" in txt:
        risk = max(risk, IDENTITY_W["不太熟"])
    if "电梯" in txt or "楼梯" in txt:
        risk = max(risk, IDENTITY_W["点头之交"])
    if "入口" in txt or "正门" in txt:
        risk = max(risk, IDENTITY_W["非同级"])
    # 用户指定回避对象时，与该点位的人群构成做匹配放大
    if avoid and avoid in IDENTITY_W:
        w = IDENTITY_W[avoid]
        # 回避老师时，A 区点位风险拉满；回避朋友时同类点位风险不放大
        if avoid == "老师" and ("办公室" in txt or "A区" in txt or "A2" in txt):
            risk = 1.0
        else:
            risk *= (0.4 + 0.6 * w)
    return min(1.0, risk)


def point_type(p):
    """推断点位类型，用于取基础流量

    注意匹配顺序：先判更具体的空间类型。「入口」必须匹配
    完整词（入口/正门/门洞/出口），不能用单字「口」——
    否则「厕所」会被误判为入口（实测导致 18/31 点位误分类）。
    """
    t = p["adj"] + p["loc"] + p["note"]

    # 先判架空层/庭院这类低流量空间
    if "架空层" in t:
        return "尽端"
    if "平台" in t or "庭院" in t:
        return "平台"

    # 入口只认完整词
    if any(w in t for w in ("入口", "正门", "门洞", "出口", "闸机")):
        return "入口"
    if "电梯" in t or "楼梯" in t:
        return "交通核"
    if any(w in t for w in ("尽头", "尽端", "末尾", "角落")):
        return "尽端"
    return "走廊"


def path_share(p):
    """推断该点位承载的离场路径份额"""
    t = p["adj"] + p["loc"]
    if "电梯" in t:
        return S.EXIT_SHARE["电梯"]
    if "台阶" in t or "平台" in t:
        return S.EXIT_SHARE["南侧外台阶"]
    if "楼梯" in t:
        return S.EXIT_SHARE["对面楼梯"]
    return 0.03


class Recommender:
    def __init__(self, points=None):
        self.points = points or load_points()
        self.events = S.load_events()
        self.issued = defaultdict(list)   # point_id -> [发放时刻]

    def score(self, p, weekday, clock_sec, avoid=None, state="休息",
              budget_min=30):
        """返回 (总分, 明细)。分数越高越推荐。"""
        # 硬过滤
        if p["excl"] == "Y":
            return None, "已排除（消防/疏散/通行要道）"
        if budget_min > 10 and p["seat"] in ("无", "?"):
            return None, f"时间预算 {budget_min} 分钟需座位，此处无座"
        cap = num(p["cap"], 0)
        if cap < 1:
            return None, "容量不足"

        V = visual_exposure(p)
        flow = S.simulate_point(point_type(p), path_share(p),
                                weekday, clock_sec, self.events)
        T = min(1.0, flow / 12.0)           # 归一化，12人次/分钟为满档
        M = crowd_match(p, avoid)
        E = ALPHA * V + BETA * T + GAMMA * M
        E *= STATE_MULT.get(state, 1.0)

        # 撞见概率（3 分钟窗口）
        n3 = flow * 3
        risk = 1 - (1 - P_FLOW) ** n3

        # 反协调调整
        recent = len([t for t in self.issued[p["id"]]
                      if abs(t - clock_sec) < RECENT_WINDOW])
        congest = CONGEST_DECAY ** recent

        base = (1 - min(1.0, E)) * congest
        detail = dict(V=V, flow=flow, T=T, M=M, E=E, risk=risk,
                      recent=recent, congest=congest)
        return base, detail

    def recommend(self, weekday, clock, avoid=None, state="休息",
                  budget_min=30, top=3, issue=True):
        sec = S.hhmm_to_sec(clock)
        scored, rejected = [], []
        for p in self.points:
            s, d = self.score(p, weekday, sec, avoid, state, budget_min)
            if s is None:
                rejected.append((p, d))
            else:
                scored.append((s, p, d))
        scored.sort(key=lambda x: -x[0])
        out = scored[:top]
        if issue:
            for _, p, _ in out:
                self.issued[p["id"]].append(sec)
        return out, rejected


def show(title, out, rejected=None, show_rej=0):
    print(f"\n{'='*64}\n{title}\n{'='*64}")
    if not out:
        print("  无可推荐点位")
    for i, (s, p, d) in enumerate(out, 1):
        print(f"\n[{i}] {p['id']}  得分 {s:.3f}   {p['loc'][:30]}")
        print(f"    楼层 {p['floor']}  容量 {p['cap']}  座位 {p['seat']}  "
              f"照明 {p['light']}")
        print(f"    视线暴露 V={d['V']:.2f}  人流 {d['flow']:.2f}/分钟 "
              f"T={d['T']:.2f}  人群 M={d['M']:.2f}")
        print(f"    综合暴露 E={d['E']:.2f}  撞见概率 {d['risk']*100:.1f}%")
        if d["recent"]:
            print(f"    ⚠ 反协调：近期已推荐 {d['recent']} 次，"
                  f"得分 ×{d['congest']:.2f}")
    if show_rej and rejected:
        print(f"\n  —— 被过滤 {len(rejected)} 个，示例 ——")
        for p, why in rejected[:show_rej]:
            print(f"    {p['id']}: {why}")


def main():
    r = Recommender()
    print(f"载入点位 {len(r.points)} 个")

    # 场景1：周五 11:40 下课峰值，40分钟预算，避开老师
    out1, rej1 = r.recommend(5, "11:41", avoid="老师", budget_min=40, issue=False)
    show("场景1 · 周五11:41（下课峰值）· 40分钟 · 避开老师", out1, rej1, 4)

    # 场景2：同一时刻，但只有5分钟 —— 座位不再是硬约束
    out2, _ = r.recommend(5, "11:41", avoid="老师", budget_min=5, issue=False)
    show("场景2 · 同一时刻 · 仅5分钟（无需座位）", out2)

    # 场景3：周一14:00 全楼无课
    out3, _ = r.recommend(1, "14:00", avoid="老师", budget_min=40, issue=False)
    show("场景3 · 周一14:00（全楼无课）· 40分钟", out3)

    # 场景4：反协调演示 —— 连续三个用户同一时刻查询
    print(f"\n{'='*64}\n场景4 · 反协调博弈：三个用户同时查询\n{'='*64}")
    r2 = Recommender()
    sec = S.hhmm_to_sec("14:00")
    for u in range(1, 4):
        # 先看当前全部候选的得分（不发放）
        pre, _ = r2.recommend(1, "14:00", avoid="老师", budget_min=40,
                              top=3, issue=False)
        line = "  ".join(f"{p['id']}={s:.3f}"
                         f"{'↓' if d['recent'] else ''}" for s, p, d in pre)
        # 再发放 top1
        out, _ = r2.recommend(1, "14:00", avoid="老师", budget_min=40,
                              top=1, issue=True)
        if out:
            s, p, d = out[0]
            print(f"\n  用户{u} 查询时候选排名：{line}")
            print(f"  用户{u} → 分配 {p['id']}  {p['loc'][:24]}")

    # 验证降权确实生效
    final, _ = r2.recommend(1, "14:00", avoid="老师", budget_min=40,
                            top=5, issue=False)
    print(f"\n  三次发放后各点位状态：")
    for s, p, d in final:
        mark = f"  已发{d['recent']}次 ×{d['congest']:.2f}" if d["recent"] else ""
        print(f"    {p['id']:<12} {s:.3f}{mark}")
    print("\n  机制：每发放一次，该点位得分 ×0.75，自动让位给次优点位")
    print("  若无此机制，三人会被推到同一点位（容量仅 1-2 人）")


if __name__ == "__main__":
    main()
