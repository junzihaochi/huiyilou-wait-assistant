"""活动聚集模型：把「活动前 30 分钟到场的人」视为潜在熟人

用户洞察（原话）：
  「我某个周五在汇意楼等团体活动开始，距离开始只有20分钟，也不想见到熟人，
    如果见到熟人又会忙于焦虑和别人打招呼聊天社交。」

核心推理：
  用户在活动开始前到场且想躲人 —— 那么他要躲的就是【这场活动的其他参与者】。
  活动参与者天然是同一圈子的人，熟人密度远高于楼内随机人流。

因此无需获取任何熟人名单：
  活动开始前 T 分钟内进入该建筑的人，按概率视为同场活动参与者，
  即潜在熟人。这是一个【基于到场时间的统计推断】，不是身份识别。

隐私性质：
  - 不需要知道任何人是谁
  - 不需要社交关系图
  - 不需要通讯录或好友列表
  - 只需要「此刻该区域有多少人」这一个聚合数字
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import simulate as S

# ============ 活动聚集参数 ============

GATHER_WINDOW = 30      # 活动前多少分钟内到场者视为参与者（分钟）
PEAK_OFFSET = -10       # 到场人数峰值出现在活动前几分钟
ACQUAINTANCE_RATE = 0.6  # 活动参与者中熟人占比（同圈子，远高于随机人流）
RANDOM_RATE = 0.03      # 楼内随机人流中熟人占比（= P_FLOW）


def arrival_curve(t_rel_min):
    """到场人数分布：活动前 t_rel_min 分钟的相对到场率

    t_rel_min 为负值表示活动开始前。
    现实规律：提前很早来的人少，临近开始时集中到场，开始后仍有迟到者。
    """
    if t_rel_min < -GATHER_WINDOW:
        return 0.05          # 很早到场，极少
    if t_rel_min > 10:
        return 0.05          # 活动已开始，仅零星迟到
    # 以 PEAK_OFFSET 为峰的三角分布
    dist = abs(t_rel_min - PEAK_OFFSET)
    span = GATHER_WINDOW + 10
    return max(0.05, 1.0 - dist / span)


def gathering_density(event_start_min, now_min, expected_attendees):
    """返回 (已到场人数, 其中潜在熟人数)

    event_start_min  : 活动开始时刻（分钟计，当日 0 点起算）
    now_min          : 当前时刻
    expected_attendees : 预期参与总人数
    """
    t_rel = now_min - event_start_min
    # 累计到场比例：对到场曲线做粗略积分
    arrived_ratio = 0.0
    step = 1
    for m in range(-GATHER_WINDOW, int(t_rel) + 1, step):
        arrived_ratio += arrival_curve(m) * step
    norm = sum(arrival_curve(m) for m in range(-GATHER_WINDOW, 11))
    arrived_ratio = min(1.0, arrived_ratio / norm) if norm else 0.0
    arrived = expected_attendees * arrived_ratio
    acquaintances = arrived * ACQUAINTANCE_RATE
    return arrived, acquaintances


def effective_acquaintance_rate(event_start_min, now_min,
                                expected_attendees, ambient_flow):
    """综合熟人概率 p_eff

    楼内此刻的人分两类：
      1. 活动参与者（熟人率 ACQUAINTANCE_RATE）
      2. 常规人流（熟人率 RANDOM_RATE）
    p_eff 为两者按人数加权的熟人概率。
    """
    arrived, acq = gathering_density(event_start_min, now_min,
                                     expected_attendees)
    total = arrived + ambient_flow
    if total <= 0:
        return RANDOM_RATE
    return (acq + ambient_flow * RANDOM_RATE) / total


# ============ 传感器层（仿真）============
#
# 设计前提（用户重构后的方案）：
#   楼内的人被提前告知，开启蓝牙时会询问是否授权广播位置，用于本功能。
#   激励是互惠的 —— 不想被熟人看见的人，同样需要知道哪里人少。
#   因此这不是单向定位，而是【互相回避协议】。
#
# 隐私设计（三条硬约束）：
#   1. 只广播匿名计数，不广播身份。系统与用户都不知道「谁」在哪。
#   2. k-匿名下限：区域人数低于 K_FLOOR 时不报具体数字，只报「极少」。
#      否则在小样本下，「那里有 1 个人」加上背景知识可能反推出是谁。
#   3. 仅作排除法：传感器用于把高密度区域剔除，不用于定位特定个体。
#      统计层（课表 + 空间结构）始终是主路径，传感器是精化层。

K_FLOOR = 5          # k-匿名下限：低于此人数不报精确值
NOISE_SCALE = 1.0    # 拉普拉斯噪声尺度（差分隐私）


def sensor_count(true_count, add_noise=True, seed=None):
    """返回可对外披露的区域人数

    low  : 是否低于 k-匿名下限
    value: 可披露值（低于下限时为 None）
    """
    import random
    if seed is not None:
        random.seed(seed)
    if true_count < K_FLOOR:
        return dict(low=True, value=None, label="极少（低于披露下限）")
    v = true_count
    if add_noise:
        # 拉普拉斯噪声
        u = random.random() - 0.5
        lap = -NOISE_SCALE * (1 if u >= 0 else -1) * \
              __import__("math").log(1 - 2 * abs(u))
        v = max(K_FLOOR, true_count + lap)
    return dict(low=False, value=round(v, 1), label=f"约 {round(v)} 人")


def opt_in_coverage(participation_rate, arrived):
    """授权覆盖率的现实折扣

    并非所有人都会开启蓝牙授权。未授权者对系统不可见，
    因此传感器层只能看到一部分真实人流 —— 这是它只能做排除法的原因。
    """
    visible = arrived * participation_rate
    return dict(visible=visible, hidden=arrived - visible,
                coverage=participation_rate)


def spread_factor(point_dist_m, decay_m=25.0):
    """熟人扩散系数：活动参与者聚在集合点附近，不会均匀散布全楼

    这是模型最关键的一步 —— 若忽略它，会把「全楼熟人比例」
    直接当成「每个点位的撞见概率」，导致所有点位都显示 98% 以上，
    推荐就失去区分度（这正是第一版的错误）。

    point_dist_m : 该点位到活动集合点的路径距离（米）
    decay_m      : 衰减尺度，超过此距离熟人出现概率显著下降
    """
    import math
    return math.exp(-point_dist_m / decay_m)


def point_encounter_risk(event_start_min, now_min, expected_attendees,
                         ambient_flow_per_min, point_dist_m,
                         dwell_min=20.0):
    """某个点位在某时刻的撞见熟人概率

    分两路叠加：
      1. 活动参与者：聚在集合点，按距离衰减
      2. 常规人流：均匀分布，熟人率低（RANDOM_RATE）
    """
    _, acq = gathering_density(event_start_min, now_min, expected_attendees)
    # 该点位实际可能出现的熟人数
    acq_here = acq * spread_factor(point_dist_m)
    # 常规人流在停留时长内经过的人次
    ambient_passes = ambient_flow_per_min * dwell_min
    # 两路独立，取不相遇的补
    p_no_acq = (1 - ACQUAINTANCE_RATE) ** acq_here if acq_here > 0 else 1.0
    p_no_amb = (1 - RANDOM_RATE) ** ambient_passes
    return 1 - p_no_acq * p_no_amb


def demo():
    print("=" * 64)
    print("活动聚集模型 · 用户真实场景复现")
    print("=" * 64)
    print("场景：周五在汇意楼等团体活动，距开始 20 分钟，不想见熟人")
    print("      （见到熟人会忙于焦虑和打招呼聊天社交，20 分钟就没了）\n")

    start = 19 * 60          # 活动 19:00 开始
    attendees = 40           # 团体活动预期 40 人

    print("【一】全楼聚集情况")
    print(f"{'时刻':>7} {'距开始':>7} {'已到场':>8} {'潜在熟人':>9}")
    print("-" * 40)
    for d in (-30, -20, -10, 0):
        now = start + d
        arrived, acq = gathering_density(start, now, attendees)
        hh, mm = divmod(now, 60)
        print(f"{hh:02d}:{mm:02d} {d:>+7d} {arrived:>8.1f} {acq:>9.1f}")

    print("\n【二】距集合点远近决定撞见概率（距开始 20 分钟时）")
    print(f"{'到集合点距离':>12} {'扩散系数':>9} {'该点熟人数':>11} "
          f"{'撞见概率':>9}")
    print("-" * 50)
    for dist in (0, 10, 25, 50, 80):
        sf = spread_factor(dist)
        _, acq = gathering_density(start, start - 20, attendees)
        risk = point_encounter_risk(start, start - 20, attendees,
                                    2.0, dist, dwell_min=20)
        print(f"{dist:>10} m {sf:>9.3f} {acq*sf:>11.2f} {risk*100:>8.1f}%")

    print("\n→ 同一时刻，距集合点 0 米与 80 米的撞见概率差异显著")
    print("→ 这个差异才是推荐的依据；若忽略扩散，所有点位都是 98%，无法排序")

    print("\n" + "=" * 64)
    print("传感器层 · 隐私机制验证")
    print("=" * 64)
    for n in (2, 4, 5, 8, 20):
        r = sensor_count(n, add_noise=True, seed=42)
        print(f"  真实 {n:>2} 人 → 对外披露：{r['label']}")
    print(f"\n  k-匿名下限 K={K_FLOOR}：低于此值只报『极少』，不给精确数字")
    print("  原因：小样本下精确计数可能被反推身份")

    print(f"\n  授权覆盖率的影响：")
    for rate in (0.3, 0.6, 0.9):
        c = opt_in_coverage(rate, 24)
        print(f"    授权率 {rate:.0%} → 可见 {c['visible']:.0f} 人，"
              f"不可见 {c['hidden']:.0f} 人")
    print("  => 永远有人不授权，所以传感器只能做排除法，不能做定位")


if __name__ == "__main__":
    demo()
