"""策略统一配置中心：所有可调的速度、力度、阈值、距离集中定义在这里。

单位约定：
- 长度 m，角度 rad，线速度 m/s，角速度 rad/s，时间 s
- 坐标为本队视角：+x 指向对方球门，-x 指向己方球门，中心 (0, 0)
- "位置" 指场地坐标，"距离" 指两点或点到球的直线距离

调参优先级：先改这里的数值，再改逻辑（main.py / player.py）。
策略代码通过 ``from .param import *`` 使用这些常量，不要在逻辑里写魔法数字。
注释里的 "使用点" 说明该参数在哪些函数中生效，便于定位影响范围。
"""

from __future__ import annotations

import math


# ======================================================================
# 踢球力度 Kick power
# ======================================================================

# 力度标称范围（无量纲，SDK 风格 1~10，当前取 2~10）。
# Player.kick() 会把 power 钳制到该区间；超范围可能让机器人摔倒。
KICK_POWER_MIN = 1.0
KICK_POWER_MAX = 10.0

# 兜底射门力度：只有拿不到场地信息（context 为空）时才会用到，
# 也是一般位置的参考力度。使用点：Player._shot_kick_power() 的兜底分支。
KICK_POWER_DEFAULT = 7.0
# 本方半场解围力度。普通射门已改为按位置梯度取值（SHOT_POWER_*），
# 该值当前未被调用，保留给解围类动作使用。参见 Player._in_backfield()。
KICK_POWER_BACKFIELD = 7.0
# 我方开球时开球机器人的兜底踢球力度（场上没有边路接应队友时，朝对方球门方向开球）。
# 使用点：main._act_our_kickoff()。
# 不要把开球力度调得过小，否则球滚不出 0.5 m，我方进球会被判无效。
KICK_POWER_OUR_KICKOFF = 5.0
# 我方开球传给边路队友时的传球参数见下方 KICKOFF_*（提前量、固定力度、固定跑位）。

# ---- 普通射门力度梯度：按球的纵向位置分档 ----
# 分界为两侧大禁区线 edge = length/2 - penalty_area_length（ADULT 场为 4.0 m）：
#   -edge <= ball.x <= edge（含两端禁区前沿、整个中场带） -> SHOT_POWER_MIDFIELD
#   球落在己方或对方禁区、球门区一侧                     -> SHOT_POWER_OTHER
# 使用点：Player._shot_kick_power()，仅用于普通对攻射门。
SHOT_POWER_MIDFIELD = 7.0       # 中场区间内的普通射门力度（= KICK_POWER_MAX 上限）
SHOT_POWER_OTHER = 5.0           # 禁区/球门区一侧的普通射门力度

# ---- 各类定位球力度：每种定位球单独控制，互不影响 ----
# 使用点：Player._set_play_kick_power()。只有我方（kicking_team == 本队）
# 罚这些定位球时才生效，对方定位球不会用到这些值。
SET_PLAY_POWER_THROW_IN = 6.0            # 界外球（边线开球，距离短，避免直接踢出底线）
SET_PLAY_POWER_CORNER_KICK = 5.0        # 角球（要把球送到门前）
SET_PLAY_POWER_GOAL_KICK = 7.0          # 球门球（要解围到前场）
SET_PLAY_POWER_DIRECT_FREE_KICK = 7.0   # 直接任意球（可以直接射门）
SET_PLAY_POWER_INDIRECT_FREE_KICK = 8.0  # 间接任意球（需队友先触球，先做传球/推进）
SET_PLAY_POWER_PENALTY_KICK = 7.0        # 点球（距离短，力度过大会顶高/顶飞）


# ======================================================================
# 机器人移动控制 Player movement control
# ======================================================================

# 到达判定阈值：与目标点距离小于该值即认为已到位，
# 到位后停止平移、按需原地转向。使用点：Player.walk_to()。
ARRIVE_DIST = 0.15             # 到位阈值 (m)
# 距离小于该值时改用全向平移（边走边转），大于则用"先转-再走-再转"
# 的两段式走位。使用点：Player.walk_to()。
OMNI_DIST = 1.0                # 全向走位切换距离 (m)
# 远距离走位时，航向误差超过该值就先原地转向再前进。使用点：Player.walk_to()。
TURN_THRESHOLD = 0.5           # 原地转向的航向误差阈值 (rad)
# 前进线速度上限（对 vx/vy 合成的速度幅值同样限制）。使用点：Player.walk_to()。
MAX_LINEAR = 3.0               # 最大前进线速度 (m/s)
# 角速度上限，_angular() 会把比例输出钳制到 [-MAX_ANGULAR, MAX_ANGULAR]。
# 使用点：Player._angular()、face_to()、walk_to()。
MAX_ANGULAR = 3.0              # 最大角速度 (rad/s)
# 线速度比例增益：vx = LINEAR_GAIN * 位置误差。数值越大追点越快、越容易过冲。
# 使用点：Player.walk_to()。
LINEAR_GAIN = 2.5              # 平移 P 增益 (1/s)
# 角速度比例增益：vyaw = ANGULAR_GAIN * 航向误差。数值越大转向越急、越易抖动。
# 使用点：Player._angular()。
ANGULAR_GAIN = 2.5             # 旋转 P 增益


# ======================================================================
# 踢球与射门规划 Player kicking and shot planning
# ======================================================================

# 踢球状态迟滞：距球小于 ENTER 进入踢球，大于 EXIT 才退出，
# 中间区域保持上一帧状态，避免阈值附近反复切换。使用点：Player.attack()。
KICK_ENTER_M = 2.0             # 进入踢球状态的球距 (m)
KICK_EXIT_M = 2.5              # 退出踢球状态的球距 (m)
# 追球时站位在"球—瞄准点"连线上、球后方该距离处，
# 使机器人到位时自然正对出球方向。使用点：Player.attack() → _behind_ball()。
CHASE_BEHIND_M = 0.35          # 追球时位于球后方的距离 (m)


# ======================================================================
# 个人技能参数：守门与支援 Guarding and support
# ======================================================================

# 门将是否始终面向球（True 时按球的方向计算朝向）。
# 使用点：Player.guard()。
GUARD_FACE_BALL = True
# 守门威胁判定的 x 迟滞（进入/退出），当前策略未使用，
# 预留给"球进入该区域才出击"的战术分支（单位 m，负值表示己方半场）。
GUARD_THREAT_ENTER_X = -1.0
GUARD_THREAT_EXIT_X = -0.7

# 支援球员站在"球—己方球门"连线上、距球该距离处，兼做拦截屏障。
# 使用点：Player.support()。
SUPPORT_DIST_M = 3.0           # 支援站位距球距离 (m)


# ======================================================================
# 射门数据记录 Shot recording（用于赛后还原与分析每次射门）
# ======================================================================

# 总开关：关闭后完全不采样、不写文件，零开销。
SHOT_RECORD_ENABLED = True
# 输出目录。留空时按顺序挑第一个可写的：
#   SOCCER_SHOT_LOG_DIR -> /var/log/booster_agent/soccer_shots
#   -> /run/3v3_runner/soccer_shots -> /tmp/soccer_shots -> 系统临时目录。
# 注意：比赛沙箱里的 /tmp 是临时文件系统，比赛一结束就销毁，所以默认写在
# agent 自己的日志目录（3v3 运行器会把它挂载到容器内长期保留）。
# 启动时日志会打印最终目录，按该路径取回 shots.jsonl。
SHOT_RECORD_DIR = ""
# 射门前预录帧数（30 Hz 下 45 帧约 1.5 s），用于还原射门前的助跑与站位。
SHOT_RECORD_PREROLL_FRAMES = 45
# 射门动作结束后继续记录的帧数，用于观察球飞出后的轨迹。
SHOT_RECORD_POSTROLL_FRAMES = 60
# 单次射门最多记录帧数（30 Hz 下 900 帧 = 30 s），防止异常情况无限增长。
SHOT_RECORD_MAX_FRAMES = 900
# 单个数据文件大小上限 (MB)，超过后自动滚动到 shots_0002.jsonl。
SHOT_RECORD_MAX_MB = 64
# 每次射门结束时向日志输出一行摘要，便于用 Studio 日志快速定位。
SHOT_RECORD_SUMMARY_LOG = True

# 会话结束时用逐帧球轨迹确认“确实完成了射门”的阈值；不满足的会话直接丢弃，
# 不写入 shots.jsonl（避免踢球任务空转、只轻碰/带球、或记录重叠产生幽灵记录）。
# 判定：本机在击球前贴近球，球速相对上一帧突增，且随后窗口内峰值达到下限。
SHOT_RECORD_SHOT_CONTACT_M = 0.75       # 击球前踢球者离球的最大距离 (m)
SHOT_RECORD_SHOT_MIN_SPEED_MPS = 1.5    # 击球后球速至少达到该值 (m/s)
SHOT_RECORD_SHOT_MIN_ACCEL_MPS2 = 1.0   # 击球帧相对上一帧的最小提速 (m/s)
SHOT_RECORD_SHOT_MIN_PEAK_MPS = 2.0     # 击球后峰值球速下限，排除轻碰/拨球 (m/s)
SHOT_RECORD_SHOT_PEAK_WINDOW_S = 0.9    # 统计峰值球速的时间窗 (s)


# ======================================================================
# 传球策略 Passing strategy
# （运动战走 main._act_normal；我方定位球除直接任意球、点球外用定位球传球跑位）
# ======================================================================

# 传球力度：按球到接球点的距离线性估算，再钳制到上下限（满足 KICK_POWER_MIN/MAX）。
# 使用点：Player.pass_to()。
PASS_POWER_BASE = 0.0            # 基础力度 (power)
PASS_POWER_PER_M = 0.5           # 每米增加的力度 (power/m)
PASS_POWER_MIN = 2.5             # 最小传球力度 (power)
PASS_POWER_MAX = 6.5             # 最大传球力度 (power)

# 进攻者距球不超过该值时可发起传球（与 KICK_ENTER_M 对齐，避免射门先出脚）。
PASS_TRIGGER_DIST_M = 2.0
# 球距对方球门小于该值时优先射门，不传球。
PASS_SHOOT_ZONE_DIST_M = 4.5
# 可发起传球时球的最大移动速度，球已在飞行/滚动中不重新组织传球 (m/s)。
PASS_TRIGGER_MAX_BALL_SPEED_MPS = 1.5
# 传球距离下限/上限 (m)。
PASS_MIN_DIST_M = 1.5
PASS_MAX_DIST_M = 8.5

# 传球线路避让：对手离球到接球点连线小于该值视为线路被封堵 (m)。
PASS_LANE_CLEARANCE_M = 0.8
# 线路检查时忽略球附近该长度内的对手（贴脚逼抢不算封堵整条线路）(m)。
PASS_LANE_START_IGNORE_M = 0.6
# 接球点附近该距离内没有对手才算空位 (m)。
PASS_RECEIVER_OPEN_M = 1.0

# 进攻者控球判定：距球不超过该值时，其余非门将队友前插为传球接应点；
# 否则按原来的 support() 站位防守。使用点：main._act_normal()。
PASS_POSSESSION_DIST_M = 2.0
# 接应点相对球的前插距离与横向偏移（向场地中心方向偏移）(m)。
PASS_OFFER_AHEAD_M = 2.5
PASS_OFFER_SIDE_M = 1.2
# 接应点/接球目标与对方球门线、场地边界保留的余量 (m)。
PASS_OFFER_GOAL_MARGIN_M = 1.0
PASS_FIELD_MARGIN_M = 0.4

# 传球状态机时限与判定：
PASS_PENDING_TIMEOUT_S = 1.5     # 等待出脚的最长时间 (s)
PASS_RELEASE_DIST_M = 0.45       # 球离开传球起点超过该值视为已出脚 (m)
PASS_FLIGHT_TIMEOUT_S = 3.0      # 出脚后到接球队友接应的最长时间 (s)
PASS_RECEIVE_DIST_M = 0.8        # 接球者离球小于该值视为接应完成 (m)
PASS_INTERCEPT_DIST_M = 0.7      # 对手贴球小于该值且更近，视为传球被断 (m)
PASS_RECEIVE_LEAD_S = 0.25       # 接应跑位时按球速前瞻的时间 (s)
PASS_COOLDOWN_S = 1.2            # 一次传球结束后的冷却，防止原地反复短传 (s)


# ---- 我方定位球传球（界外球、角球、球门球、间接任意球）----
# 接应队友先跑到对方球门方向的开阔位置，到位后主罚者再传球。
# 候选点以球为圆心、朝对方球门方向扇形采样，优先选离对方球门最近且
# 无人封堵线路的点。使用点：main._pick_set_play_target()。
SET_PLAY_RECEIVER_MIN_DIST_M = 2.0       # 接应目标距球最小距离 (m)
SET_PLAY_RECEIVER_MAX_DIST_M = 7.0       # 接应目标距球最大距离 (m)
SET_PLAY_RECEIVER_RADIUS_STEP_M = 1.0    # 采样半径步长 (m)
SET_PLAY_RECEIVER_ANGLE_SPREAD_DEG = 75.0  # 相对朝对方球门方向的扇形半角 (度)
SET_PLAY_RECEIVER_ANGLE_STEP_DEG = 15.0    # 扇形角度采样步长 (度)
SET_PLAY_RECEIVER_OPEN_M = 1.2           # 接应目标附近无对手的判定距离 (m)
SET_PLAY_RECEIVER_ARRIVE_M = 0.3         # 接应者距目标小于该值视为到位 (m)
SET_PLAY_RECEIVER_FIELD_MARGIN_M = 0.5   # 接应目标离边线的余量 (m)


# ======================================================================
# 常规对攻阶段 Normal-phase strategy
# ======================================================================

# 进攻者锁定的距离余量：仅当新候选比当前进攻者近超过该值时才换人，
# 避免两人距离接近时角色来回抖动、打断跨帧动作。使用点：main._select_closest_attacker()。
ATTACKER_KEEP_DIST_MARGIN_M = 0.3  # 换人滞回余量 (m)

# 倒地球员在选攻击手时附加的等效距离惩罚，让它自动不参与竞争。
# 使用点：main._fallen_time_cost()。
FALLEN_COST = 10.0  # 倒地球员的距离惩罚 (m)


# ======================================================================
# 开球与定位球策略 Kickoff and set-play strategy
# ======================================================================

# 开球：主罚球员先绕到球后方 KICKOFF_STAGE_M 处待命，
# 再用 FRONT_MARGIN / LATERAL_TOL 判定自己是否已站到球后、可开始助跑踢球。
# 使用点：Player.take_kickoff()。注意当前 main._act_our_kickoff() 直接用
# kick(0.1, ...) 开球、未调用 take_kickoff，改走该技能时这三个参数才生效。
KICKOFF_STAGE_M = 2.0          # 开球助跑站位距球距离 (m)
KICKOFF_FRONT_MARGIN = 0.1     # 允许的"超前于球"的纵向误差 (m)
KICKOFF_LATERAL_TOL = 0.35     # 允许的横向偏差 (m)

# ---- 我方开球：边路接应前跑 + 固定点传球 ----
# 开球窗口开始时接应队友先跑的时间 (s)；0 表示进入开球阶段即出脚，不等待前跑。
# 使用点：main._act_our_kickoff()。
KICKOFF_RECEIVER_LEAD_S = 0.0
# READY 阶段我方开球主罚者站位：比原中圈边缘站位更靠前（仍在本方半场）。
# 使用点：main._act_ready() 的 players[0] 站位。
KICKOFF_TAKER_READY_POS = (-0.8, 0.0)
# READY 阶段我方开球边路接应者站位：在本方半场内且中圈外（距中心约 2.04 m），
# 同时比主罚者更靠前，避免触发“持球者在最前方直接射门”。
# 使用点：main._act_ready() 的 players[2] 站位、main._act_our_kickoff() 识别接应者。
KICKOFF_RECEIVER_READY_POS = (-1.5, 2.0)
# 开球前（球未出脚时）接应队友的固定前跑点（对方半场边路）。
KICKOFF_RECEIVER_STAGE = (5.0, 2.05)
# 开球传球的固定踢球目标点（不再按接应队友位置算提前量）。
KICKOFF_RECEIVER_TARGET = (5.0, 2.2)
# 接应目标/前跑点与场地边界的保留余量 (m)。
KICKOFF_RECEIVER_FIELD_MARGIN_M = 0.4
# 开球传球的固定踢球力度（无量纲 power，经 Player.kick 钳制到 KICK_POWER_MIN/MAX）。
KICKOFF_PASS_POWER = 1.0

# 开球点的判定半径：球心离开该距离才算"已开球"。
# 当前策略未使用，预留给我方开球后放行射门的规则判断（m）。
CENTER_LEAVE_DIST_M = 0.15     # 判球已移动的距中心距离 (m)

# 对方开球时的封堵距离。当前策略未使用，预留给人墙/封堵站位（m）。
OPP_SET_WALL_DIST_M = 2.0      # 对方开球时的封堵距离 (m)

# 对方定位球/开球期间必须退出到的半径。规则要求距球 >1.45 m，
# 这里取 1.5 m 留余量（walk_to 到位容差已另加 ARRIVE_DIST）。使用点：main._act_opp_set_play()。
OPP_SET_PLAY_CLEARANCE_M = 1.5
# 后退时在场边保留的边界余量，保证目标点仍在场内。使用点：main._act_opp_set_play()。
OPP_SET_PLAY_FIELD_MARGIN_M = 0.3


# ======================================================================
# 站位与避让 Positioning and avoidance
# ======================================================================

# 对方重新开球时机器人的绕行避让半径。当前策略未使用，预留（m）。
OPPONENT_RESTART_AVOID_M = 1.65
# 中圈相关的安全余量。当前策略未使用，预留（m）。
CIRCLE_MARGIN_M = 0.3


# ======================================================================
# 射门瞄准点几何 Kick-target geometry
# ======================================================================

# 瞄准点越过对方门线的深度：opponent_goal() 返回 (length/2 + 该值, 0)，
# 让瞄准点落在门线之后，方向稳定、不因球正好在门前而抖动。
# 使用点：utils.geom.opponent_goal()（即所有默认瞄准点）。
GOAL_TARGET_DEPTH_M = 0.25              # 瞄准点越过门线的深度 (m)

# ======================================================================
# 障碍物几何 Obstacle geometry
# ======================================================================

# 障碍建模用的圆半径，用于 collect_obstacles() 的绕行与 A* 栅格扩张。
BALL_OBSTACLE_RADIUS = 0.5              # 球作为障碍的半径 (m)
OPPONENT_RADIUS = 0.55                  # 对方机器人半径 (m)
TEAMMATE_RADIUS = 0.48                  # 队友机器人半径 (m)
SAFETY_MARGIN = 0.22                    # 通用安全余量，叠加在障碍半径上 (m)

# 球门建模：门深、门柱半径，以及球网用采样圆逼近时的半径与采样间隔。
GOAL_DEPTH = 0.6                        # 建模用球门深度 (m)
POST_RADIUS = 0.18                      # 门柱半径 (m)
NET_RADIUS = 0.20                       # 球网采样圆半径 (m)
NET_STEP = 0.35                         # 球网采样间隔 (m)

# 旧局部绕行器忽略起点/终点附近障碍的距离，当前设为 0 表示不忽略（m）。
START_IGNORE = 0.0                      # 起点附近忽略障碍的距离 (m)
TARGET_IGNORE = 0.0                     # 终点附近忽略障碍的距离 (m)

# ======================================================================
# 全局路径规划 Global path planner (A* grid planner)
# ======================================================================

# 是否启用 A* 全局规划；关闭后回退到局部 VFH 方向扫描。使用点：Player.walk_to()。
USE_GLOBAL_PATH_PLANNER = True          # 关闭后使用局部 VFH
# 栅格边长：越小路径越细致但计算越慢。使用点：utils.path_planner。
GLOBAL_GRID_RESOLUTION_M = 0.35         # 栅格分辨率 (m)
# 规划区域相比场地边界内缩的距离，避免贴着边线规划。
GLOBAL_FIELD_MARGIN_M = 0.25            # 场地边界余量 (m)
# 在障碍半径之上再膨胀的距离，让路径与障碍保持间距。
GLOBAL_OBSTACLE_MARGIN_M = 0.10         # 障碍额外膨胀半径 (m)
# 沿规划路径向前取路点的距离，决定跟随路径的"前瞻"程度。使用点：Player._path_waypoint()。
GLOBAL_PATH_LOOKAHEAD_M = 0.9           # 路径前瞻距离 (m)

# ======================================================================
# 局部路径规划 Local path planner (VFH direction scan)
# ======================================================================

# 局部避障的探测射线长度：在该长度内统计候选方向的余隙。使用点：player._heading_clearance()。
PLAN_LOOKAHEAD = 1.2                    # 前向探测长度 (m)
# 候选方向可接受的最小余隙，低于该值视为不可通行。使用点：Player._plan_heading()。
PLAN_CLEARANCE = 0.35                   # 候选方向最小余隙 (m)
# 候选方向的扫描步长与最大偏转角，决定绕行搜索的精细度和灵活度。
PLAN_STEP = math.radians(15)            # 方向扫描步长 (rad)
PLAN_MAX_OFFSET = math.radians(100)     # 相对目标方向的最大偏转 (rad)

# ======================================================================
# 可视化 Visualization
# ======================================================================

# 调试画面上瞄准点 X 标记的臂长（仅影响显示）。使用点：Player._draw_kick_target()。
KICK_TARGET_MARK_SIZE_M = 0.18