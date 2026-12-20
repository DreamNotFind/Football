"""SoccerSim strategy entry point and primary match logic.

Structure, from high level to low level:
- main.py (this file): match strategy. ``play()`` dispatches through the Phase
  state machine to ``_act_*`` functions. Each function selects an attacker,
  usually the player nearest the ball, and invokes Player actions directly.
- player.py: Player control handle and high-level actions such as ``attack``,
  ``take_kickoff``, ``move_to_position``, and ``walk_to``. Add new skills there.
- utils/: movement, geometry, and obstacle-avoidance helpers such as
  ``opponent_goal``, ``dist``, and ``angle_to``.
- framework/: platform plumbing that users normally do not modify.

To change the playing style, primarily edit the Phase state machine, ``_act_*``
behaviors, and positioning formulas in this file.
"""

from __future__ import annotations

import logging
import math
from enum import Enum

from booster_agent_framework import AgentBase

from .framework.agent import SoccerAgentMixin
from .framework.types import KICKING_TEAM_NONE, Context, GameState, SetPlay
from .param import *
from .player import Player
from .utils import angle_to, clamp_inside_field, dist, opponent_goal, own_goal
from .utils.shot_recorder import ShotRecorder


_log = logging.getLogger(__name__)


# ======================================================================
# Phase state machine: match phase classification
# ======================================================================


class Phase(Enum):
    """Top-level match phase controlling normal play, restarts, and stops."""
    NORMAL = "normal"              # Normal contest while PLAYING
    OUR_KICKOFF = "our_kickoff"    # Our kickoff during early SET/PLAYING
    OPP_KICKOFF = "opp_kickoff"    # Opponent kickoff; keep clear
    OUR_SET_PLAY = "our_set_play"  # Our free kick, corner, or goal kick
    OPP_SET_PLAY = "opp_set_play"  # Opponent set play; keep clear
    READY = "ready"                # Move into READY positions
    STOPPED = "stopped"            # Non-kickoff SET, INITIAL, FINISHED, or stopped


def get_phase(context: Context) -> Phase:
    """Determine the current phase from the GameController state."""
    g = context.game
    if g is None:
        return Phase.STOPPED

    state = g.state

    # READY: move to ready positions.
    if state == GameState.READY:
        return Phase.READY

    # PLAYING: normal play or an active kickoff/set play.
    if state == GameState.PLAYING and not g.stopped:
        # For a set play, kicking_team identifies the team taking it.
        if g.set_play != SetPlay.NONE and g.kicking_team != KICKING_TEAM_NONE:
            our_team = context.team_id
            if g.kicking_team == our_team:
                return Phase.OUR_SET_PLAY
            else:
                return Phase.OPP_SET_PLAY

        # During the kickoff countdown, kicking_team identifies the taker.
        if g.secondary_time > 0 and g.kicking_team != KICKING_TEAM_NONE:
            our_team = context.team_id
            if g.kicking_team == our_team:
                return Phase.OUR_KICKOFF
            else:
                return Phase.OPP_KICKOFF

        # Normal play.
        return Phase.NORMAL

    # Remain stationary during SET, INITIAL, FINISHED, or a stoppage.
    return Phase.STOPPED

def get_set_play_type(context: Context) -> SetPlay:
    """Return the active set-play type, or ``SetPlay.NONE`` when unavailable.

    This reads the GameController's ``set_play`` field without identifying the
    taking team. :func:`get_phase` distinguishes OUR_SET_PLAY from OPP_SET_PLAY;
    this function only identifies the type.

    The seven possible values from framework.types.SetPlay are:
    - ``NONE``: no set play, such as normal play or a kickoff
    - ``DIRECT_FREE_KICK``: a direct free kick that may score immediately
    - ``INDIRECT_FREE_KICK``: another player must touch the ball before a goal
    - ``PENALTY_KICK``: a penalty kick
    - ``THROW_IN``: a kick-in from touch
    - ``GOAL_KICK``: a goal kick
    - ``CORNER_KICK``: a corner kick
    """
    g = context.game
    if g is None:
        return SetPlay.NONE
    return g.set_play


# ======================================================================
# Agent entry point
# ======================================================================


class SoccerSimAgent(SoccerAgentMixin, AgentBase):
    """3v3 SoccerSim agent."""

    player_class = Player

    def init_store(self, store) -> None:
        _log.info("init_store called")
        store.prev_phase = None       # Previous phase, used to detect transitions
        store.cur_phase = None
        store.kickoff_taker = None    # Locked taker ID, reselected for each kickoff
        store.kickoff_receiver = None # Locked wing receiver ID for our kickoff pass
        # 我方开球：前跑/延迟出脚/提前量传球（跨帧记忆）
        store.kickoff_start_t = 0.0
        store.kickoff_kick_t = 0.0
        store.kickoff_passed = False
        store.kickoff_pass_done = False
        store.kickoff_pass_aim = None
        store.kickoff_origin = None
        store.normal_attacker = None

        # 传球状态机（跨帧记忆）
        store.pass_passer_id = None
        store.pass_target_id = None
        store.pass_start_t = 0.0
        store.pass_origin = None
        store.pass_released = False
        store.pass_release_t = 0.0
        store.pass_cooldown_until = 0.0
        store.cur_set_play = None
        # 我方定位球传球跑位（跨帧记忆）
        store.set_play_pass_type = None
        store.set_play_done = False
        store.set_play_passer_id = None
        store.set_play_receiver_id = None
        store.set_play_target = None
        store.set_play_origin = None
        # 上一帧球位置与估计球速，用于判定传球是否出脚及接应跑位前瞻。
        store.ball_prev = None
        store.ball_vel = (0.0, 0.0)

        # 射门数据记录：后台线程写 shots.jsonl，play() 内只做内存采样。
        store.shot_recorder = ShotRecorder()

    def on_agent_close(self) -> None:
        """关闭时把未写完的射门数据刷盘，再交给框架收尾。"""
        try:
            store = getattr(self.runtime, "_store", None)
            recorder = getattr(store, "shot_recorder", None) if store else None
            if recorder is not None:
                recorder.close()
        except Exception:
            _log.warning("shot_recorder close skipped", exc_info=True)
        super().on_agent_close()

    @staticmethod
    def play(context: Context, players: list[Player], store) -> None:
        phase = get_phase(context)
        store.prev_phase = store.cur_phase
        store.cur_phase = phase
        _update_ball_motion(context, store)

        # 离开常规/我方定位球阶段时清空传球状态；我方定位球类型切换也清空。
        if phase not in (Phase.NORMAL, Phase.OUR_SET_PLAY):
            _clear_pass_state(store)
            store.cur_set_play = None
        elif phase == Phase.OUR_SET_PLAY:
            set_play = get_set_play_type(context)
            if getattr(store, "cur_set_play", None) != set_play:
                _clear_pass_state(store)
            store.cur_set_play = set_play
        else:
            store.cur_set_play = None

        # 每帧采样射门数据（纯内存操作；开关见 SHOT_RECORD_ENABLED）。
        recorder = getattr(store, "shot_recorder", None)
        if recorder is not None:
            recorder.observe(context, players, store, phase.value)

        # Draw per-frame visualizations.
        _analyze_and_draw(context, players, store)

        # Draw the current phase as a label just outside the field.
        from .framework import debugdraw
        g = context.game
        game_state = g.state.value if g is not None else "none"
        set_play = g.set_play.value if g is not None else "none"
        secondary_time = g.secondary_time if g is not None else 0.0
        debugdraw.text(
            0.0, context.field.width / 2.0 + 0.2,
            f"phase={phase.value} state={game_state} set={set_play} secondary={secondary_time:.1f}",
            rgb=(1.0, 1.0, 0.0), ns="phase",
        )

        # Handle readiness and retain only players that can act this frame.
        # ensure_ready asynchronously gets up or switches to walk mode without
        # moving. Penalized players also prepare so they can rejoin immediately.
        # Penalized or unready players are excluded from role assignment to avoid
        # selecting an attacker who cannot move.
        active: list[Player] = []
        for p in players:
            # 让 Player 把实际下发的踢球指令直接交给记录器。
            if recorder is not None:
                p.recorder = recorder
            ready = p.ensure_ready()
            if p.is_penalized:
                p.action = "penalized"     # May prepare, but cannot move
                p.stop()
            elif not ready:
                p.action = "fallen" if p.is_fallen else "switching_mode"
            elif p.pose is None:
                p.action = "no_pose"       # Exclude players with unknown positions
                p.stop()
            else:
                active.append(p)

        # Dispatch the team once per phase; _act_* owns team-wide role assignment.
        if phase == Phase.NORMAL:
            _act_normal(context, active, store)
        elif phase == Phase.OUR_KICKOFF:
            _clear_normal_sticky(store)
            _act_our_kickoff(context, active, store)
        elif phase == Phase.OPP_KICKOFF:
            _clear_normal_sticky(store)
            _act_opp_kickoff(context, active)
        elif phase == Phase.OUR_SET_PLAY:
            _clear_normal_sticky(store)
            _act_our_set_play(context, active, store)
        elif phase == Phase.OPP_SET_PLAY:
            _clear_normal_sticky(store)
            _act_opp_set_play(context, active, store)
        elif phase == Phase.READY:
            _clear_normal_sticky(store)
            _act_ready(context, active)
        elif phase == Phase.STOPPED:
            _clear_normal_sticky(store)
            for p in active:
                p.action = "stopped"
                p.stop()

        # Draw every teammate last, including penalized, unready, and stopped
        # players, so markers remain visible during states such as SET.
        for p in players:
            _draw_teammate_marker(p)


def _clear_normal_sticky(store) -> None:
    store.normal_attacker = None


def _player_dist_to_position(p: Player, target: tuple[float, float]) -> float:
    """Return infinity when the player's position is unknown."""
    pose = p.pose
    if pose is None:
        return math.inf
    return dist(pose.x, pose.y, *target)


def _player_dist_to_ball(context: Context, p: Player) -> float:
    """Return a player's distance to the ball's current position."""
    ball = context.ball
    return (
        _player_dist_to_position(p, (ball.x, ball.y)) + _fallen_time_cost(p)
        if ball is not None else math.inf
    )


def _fallen_time_cost(p: Player) -> float:
    return FALLEN_COST if p.is_fallen else 0.0


def _select_closest_attacker(
    context: Context,
    players: list[Player],
    preferred_id: int | None = None,
) -> Player:
    """Select the player with the lowest effective distance to the ball.

    ``players`` must be nonempty, ready, and have known poses. Normal play and
    kickoffs share this selection logic.
    """
    ranked = [(p, _player_dist_to_ball(context, p)) for p in players]
    best, best_dist = min(ranked, key=lambda item: item[1])
    preferred = next((item for item in ranked if item[0].id == preferred_id), None)
    if (
        preferred is not None
        and preferred[1] <= best_dist + ATTACKER_KEEP_DIST_MARGIN_M
    ):
        return preferred[0]
    return best


def _clear_pass_state(store) -> None:
    """Reset the cross-frame passing state without touching the cooldown."""
    store.pass_passer_id = None
    store.pass_target_id = None
    store.pass_start_t = 0.0
    store.pass_origin = None
    store.pass_released = False
    store.pass_release_t = 0.0


def _clear_set_play_state(store) -> None:
    """Reset cross-frame state for our set-play pass routine."""
    store.set_play_pass_type = None
    store.set_play_done = False
    store.set_play_passer_id = None
    store.set_play_receiver_id = None
    store.set_play_target = None
    store.set_play_origin = None


def _end_pass(store, context: Context, *, failed: bool) -> None:
    """Finish the current pass attempt and start the cooldown."""
    _clear_pass_state(store)
    store.pass_cooldown_until = context.now + PASS_COOLDOWN_S


def _update_ball_motion(context: Context, store) -> None:
    """Estimate ball velocity from consecutive frames for pass logic."""
    ball = context.ball
    now = context.now
    if ball is None:
        store.ball_prev = None
        store.ball_vel = (0.0, 0.0)
        return
    prev = getattr(store, "ball_prev", None)
    if prev is None:
        store.ball_prev = (ball.x, ball.y, now)
        store.ball_vel = (0.0, 0.0)
        return
    px, py, pt = prev
    dt = now - pt
    if dt > 0.5:
        store.ball_vel = (0.0, 0.0)
    elif dt > 1e-4:
        store.ball_vel = ((ball.x - px) / dt, (ball.y - py) / dt)
    store.ball_prev = (ball.x, ball.y, now)


def _point_to_segment_info(
    px: float, py: float, ax: float, ay: float, bx: float, by: float,
) -> tuple[float, float]:
    """Return (distance, distance along the segment from A) for a point."""
    vx, vy = bx - ax, by - ay
    length2 = vx * vx + vy * vy
    if length2 < 1e-9:
        return dist(px, py, ax, ay), 0.0
    raw_t = ((px - ax) * vx + (py - ay) * vy) / length2
    t = max(0.0, min(1.0, raw_t))
    qx, qy = ax + vx * t, ay + vy * t
    return dist(px, py, qx, qy), t * math.sqrt(length2)


def _pass_lane_clear(
    context: Context, start: tuple[float, float], end: tuple[float, float],
) -> bool:
    """Return whether no opponent blocks the pass segment outside the ball area."""
    length = dist(start[0], start[1], end[0], end[1])
    if length < 1e-6:
        return False
    for r in context.opponents.values():
        pose = r.pose
        if pose is None:
            continue
        d, along = _point_to_segment_info(
            pose.x, pose.y, start[0], start[1], end[0], end[1],
        )
        if along < PASS_LANE_START_IGNORE_M or along > length:
            continue
        if d < PASS_LANE_CLEARANCE_M:
            return False
    return True


def _nearest_opponent_dist(context: Context, x: float, y: float) -> float:
    best = math.inf
    for r in context.opponents.values():
        pose = r.pose
        if pose is None:
            continue
        best = min(best, dist(x, y, pose.x, pose.y))
    return best


def _select_pass_receiver(
    context: Context,
    players: list[Player],
    attacker: Player,
    guard: Player | None,
) -> Player | None:
    """Select an eligible pass receiver among non-attacker, non-guard teammates."""
    ball = context.ball
    if ball is None:
        return None
    best: tuple[float, Player] | None = None
    for p in players:
        if p is attacker or p is guard or p.pose is None:
            continue
        rx, ry = p.pose.x, p.pose.y
        d = dist(ball.x, ball.y, rx, ry)
        if d < PASS_MIN_DIST_M or d > PASS_MAX_DIST_M:
            continue
        if _nearest_opponent_dist(context, rx, ry) < PASS_RECEIVER_OPEN_M:
            continue
        if not _pass_lane_clear(context, (ball.x, ball.y), (rx, ry)):
            continue
        # Prefer the most advanced receiver when multiple candidates exist.
        if best is None or rx > best[0]:
            best = (rx, p)
    return None if best is None else best[1]


def _maybe_start_pass(
    context: Context,
    players: list[Player],
    attacker: Player,
    guard: Player | None,
    store,
) -> bool:
    """Start a pass attempt when the attacker has the ball and an outlet is open."""
    ball = context.ball
    if ball is None or attacker.pose is None:
        return False
    if context.now < getattr(store, "pass_cooldown_until", 0.0):
        return False
    if dist(attacker.pose.x, attacker.pose.y, ball.x, ball.y) > PASS_TRIGGER_DIST_M:
        return False
    vx, vy = getattr(store, "ball_vel", (0.0, 0.0))
    if math.hypot(vx, vy) > PASS_TRIGGER_MAX_BALL_SPEED_MPS:
        return False
    gx, gy = opponent_goal(context)
    if dist(ball.x, ball.y, gx, gy) <= PASS_SHOOT_ZONE_DIST_M:
        return False

    receiver = _select_pass_receiver(context, players, attacker, guard)
    if receiver is None:
        return False

    store.pass_passer_id = attacker.id
    store.pass_target_id = receiver.id
    store.pass_start_t = context.now
    store.pass_origin = (ball.x, ball.y)
    store.pass_released = False
    store.pass_release_t = 0.0
    return True


def _receive_target(
    context: Context, receiver: Player, store,
) -> tuple[float, float] | None:
    """Pick a point slightly ahead of the rolling ball for the receiver to meet."""
    ball = context.ball
    if ball is None or receiver.pose is None:
        return None
    vx, vy = getattr(store, "ball_vel", (0.0, 0.0))
    speed = math.hypot(vx, vy)
    if speed > 0.2:
        to_receiver = dist(ball.x, ball.y, receiver.pose.x, receiver.pose.y)
        lead = min(PASS_RECEIVE_LEAD_S, 0.5 * to_receiver / max(speed, 1e-6))
        tx = ball.x + vx * lead
        ty = ball.y + vy * lead
    else:
        tx, ty = ball.x, ball.y
    return clamp_inside_field(context, tx, ty, margin=PASS_FIELD_MARGIN_M)


def _run_pass_state(context: Context, players: list[Player], store) -> bool:
    """Advance the passing state machine and assign roles; True if owned."""
    target_id = getattr(store, "pass_target_id", None)
    if target_id is None:
        return False

    passer = next(
        (p for p in players if p.id == getattr(store, "pass_passer_id", None)),
        None,
    )
    receiver = next((p for p in players if p.id == target_id), None)
    ball = context.ball
    if receiver is None or ball is None:
        _end_pass(store, context, failed=True)
        return False

    now = context.now
    if not getattr(store, "pass_released", False):
        # 等待出脚：传球者瞄准接应者当前站位，接应者原地等待。
        if (
            passer is None
            or now - store.pass_start_t > PASS_PENDING_TIMEOUT_S
        ):
            _end_pass(store, context, failed=True)
            return False
        origin = store.pass_origin
        moved = (
            origin is not None
            and dist(ball.x, ball.y, origin[0], origin[1]) >= PASS_RELEASE_DIST_M
        )
        if not moved:
            passer.action = "pass"
            if receiver.pose is not None:
                passer.pass_to((receiver.pose.x, receiver.pose.y))
            else:
                passer.stop()
            receiver.action = "pass:wait"
            receiver.stop()
            rest = [p for p in players if p is not passer and p is not receiver]
            if rest:
                gx, gy = own_goal(context)
                guard = min(
                    rest, key=lambda p: _player_dist_to_position(p, (gx, gy)),
                )
                guard.guard()
                for p in rest:
                    if p is not guard:
                        p.action = "support"
                        p.support()
            return True
        store.pass_released = True
        store.pass_release_t = now

    # 已出脚：接应者跑去接应来球。
    if now - store.pass_release_t > PASS_FLIGHT_TIMEOUT_S:
        _end_pass(store, context, failed=True)
        return False

    d_recv = (
        dist(receiver.pose.x, receiver.pose.y, ball.x, ball.y)
        if receiver.pose is not None else math.inf
    )
    if d_recv <= PASS_RECEIVE_DIST_M:
        _end_pass(store, context, failed=False)
        return False
    opp_d = _nearest_opponent_dist(context, ball.x, ball.y)
    if opp_d <= PASS_INTERCEPT_DIST_M and opp_d < d_recv:
        _end_pass(store, context, failed=True)
        return False

    receiver.action = "receive"
    receiver.receive_pass(_receive_target(context, receiver, store))

    if passer is not None and passer is not receiver:
        passer.action = "support"
        passer.support()
    rest = [
        p for p in players
        if p is not receiver and (passer is None or p is not passer)
    ]
    if rest:
        gx, gy = own_goal(context)
        guard = min(rest, key=lambda p: _player_dist_to_position(p, (gx, gy)))
        guard.guard()
        for p in rest:
            if p is not guard:
                p.action = "support"
                p.support()
    return True


def _act_normal(
    context: Context, players: list[Player], store, allow_pass: bool = True,
) -> None:
    """Assign attacker/guard/outlet and run the passing state machine.

    ``players`` contains ready players with known poses. The remaining player
    moves ahead as a pass outlet while we have the ball, otherwise supports.
    ``allow_pass=False`` forces shooting set plays (direct free kick, penalty)
    to shoot instead of passing.
    """
    if not players:
        return

    if allow_pass and _run_pass_state(context, players, store):
        return

    attacker = _select_closest_attacker(
        context, players, getattr(store, "normal_attacker", None),
    )
    store.normal_attacker = attacker.id

    # The remaining player nearest our goal becomes the guard.
    rest = [p for p in players if p is not attacker]
    guard = None
    if rest:
        gx, gy = own_goal(context)
        guard = min(rest, key=lambda p: _player_dist_to_position(p, (gx, gy)))
        rest = [p for p in rest if p is not guard]

    # 先尝试发起传球；成功则本帧直接进入传球状态机。
    if allow_pass and _maybe_start_pass(context, players, attacker, guard, store):
        if _run_pass_state(context, players, store):
            return

    if guard is not None:
        guard.guard()

    ball = context.ball
    can_offer = (
        allow_pass
        and ball is not None
        and attacker.pose is not None
        and dist(attacker.pose.x, attacker.pose.y, ball.x, ball.y)
        <= PASS_POSSESSION_DIST_M
    )
    for p in rest:
        if can_offer:
            p.action = "outlet"
            p.offer_pass()
        else:
            p.action = "support"
            p.support()

    attacker.action = "attack"
    attacker.attack()


def _kickoff_pass_aim(
    context: Context, receiver: Player,
) -> tuple[float, float] | None:
    """Return the lead point for our kickoff pass to the running receiver.

    The receiver runs toward the fixed ``KICKOFF_RECEIVER_TARGET``; the pass
    aims ``KICKOFF_RECEIVER_SPEED_MPS * KICKOFF_PASS_LEAD_S`` ahead of its
    current position along that direction, capped at the target so it never
    overshoots the receiving spot.
    """
    pose = receiver.pose
    if pose is None:
        return None
    tx, ty = clamp_inside_field(
        context,
        KICKOFF_RECEIVER_TARGET[0],
        KICKOFF_RECEIVER_TARGET[1],
        margin=KICKOFF_RECEIVER_FIELD_MARGIN_M,
    )
    dx, dy = tx - pose.x, ty - pose.y
    remaining = math.hypot(dx, dy)
    if remaining <= 1e-6:
        return (tx, ty)
    lead = min(
        remaining,
        KICKOFF_RECEIVER_SPEED_MPS * KICKOFF_PASS_LEAD_S,
    )
    return (
        pose.x + dx / remaining * lead,
        pose.y + dy / remaining * lead,
    )


def _act_our_kickoff(context: Context, players: list[Player], store) -> None:
    """Run the wing receiver forward before kickoff, then pass with lead.

    Timeline inside ``OUR_KICKOFF``:
    1. For ``KICKOFF_RECEIVER_LEAD_S`` seconds the receiver runs to the fixed
       own-half staging point while the taker waits; the guard stays home.
    2. The taker then passes with fixed power toward the computed lead point
       (frozen once per kickoff). The receiver keeps waiting at the legal
       staging point until the ball actually moves.
    3. Once the ball leaves the kickoff spot the generic pass state machine
       makes the receiver chase the pass, and continues in normal play if the
       kickoff phase ends first.
    """
    if not players:
        return

    active_ids = {p.id for p in players}
    if store.prev_phase != Phase.OUR_KICKOFF or store.kickoff_taker not in active_ids:
        # New kickoff: lock roles and reset the pre-run / lead-pass state.
        store.kickoff_taker = _select_closest_attacker(context, players).id
        store.kickoff_receiver = None
        store.kickoff_start_t = context.now
        store.kickoff_kick_t = context.now
        store.kickoff_passed = False
        store.kickoff_pass_done = False
        store.kickoff_pass_aim = None
        ball = context.ball
        store.kickoff_origin = (ball.x, ball.y) if ball is not None else None

    attacker_id = store.kickoff_taker
    attacker = next((p for p in players if p.id == attacker_id), None)
    if attacker is None:
        return

    rest = [p for p in players if p is not attacker]
    guard = None
    if rest:
        gx, gy = own_goal(context)
        guard = min(rest, key=lambda p: _player_dist_to_position(p, (gx, gy)))
        rest = [p for p in rest if p is not guard]

    # 边路接应者：READY 时站在边路站位点 (-1.5, circle_radius) 的队友。
    # 进入开球阶段后锁定人选，避免传球方向在帧间抖动。
    receiver = next(
        (p for p in rest if p.id == getattr(store, "kickoff_receiver", None)),
        None,
    )
    if receiver is None and rest:
        # 注意：这里的 slot 必须与 _act_ready() 中我方开球 players[2] 的站位
        # （同样为 (-1.5, circle_radius)）保持一致。若改了 READY 阶段的边路站位，
        # 这里也要同步修改，否则会按旧位置识别接应者，而接应者已站在新位置。
        slot = (-1.5, context.field.circle_radius)
        receiver = min(rest, key=lambda p: _player_dist_to_position(p, slot))
    store.kickoff_receiver = receiver.id if receiver is not None else None

    ball = context.ball
    origin = getattr(store, "kickoff_origin", None)

    # 没有边路接应队友（1/2 人）或看不到球：保留原来的保底开球。
    if receiver is None or ball is None or receiver.pose is None:
        if guard is not None:
            guard.guard()
        attacker.action = "kickoff"
        attacker.kick(0.1, KICK_POWER_OUR_KICKOFF)
        for p in rest:
            p.action = "stay"
            p.stop()
        return

    # 球已离开开球点：转为通用接应状态机，接应队友跑去追球。
    if (
        not getattr(store, "kickoff_passed", False)
        and origin is not None
        and dist(ball.x, ball.y, origin[0], origin[1]) >= PASS_RELEASE_DIST_M
    ):
        store.kickoff_passed = True

    if getattr(store, "kickoff_passed", False):
        if getattr(store, "kickoff_pass_done", False):
            _act_normal(context, players, store, allow_pass=False)
            return
        store.pass_passer_id = attacker.id
        store.pass_target_id = receiver.id
        store.pass_origin = origin
        store.pass_start_t = getattr(store, "kickoff_kick_t", context.now)
        store.pass_released = True
        store.pass_release_t = context.now
        if _run_pass_state(context, players, store):
            return
        store.kickoff_pass_done = True
        _act_normal(context, players, store, allow_pass=False)
        return

    if guard is not None:
        guard.guard()

    stage = clamp_inside_field(
        context,
        KICKOFF_RECEIVER_STAGE[0],
        KICKOFF_RECEIVER_STAGE[1],
        margin=KICKOFF_RECEIVER_FIELD_MARGIN_M,
    )
    elapsed = context.now - getattr(store, "kickoff_start_t", context.now)

    if elapsed < KICKOFF_RECEIVER_LEAD_S:
        # 开球前：接应队友先跑到固定前跑点，主罚者原地等待。
        attacker.action = "kickoff:wait"
        attacker.stop()
        receiver.action = "kickoff:run"
        receiver.move_to_position(stage)
    else:
        # 出脚：方向按第一次计算的提前量落点冻结，力度固定。
        if getattr(store, "kickoff_pass_aim", None) is None:
            store.kickoff_pass_aim = _kickoff_pass_aim(context, receiver)
            store.kickoff_kick_t = context.now
        aim = store.kickoff_pass_aim
        attacker.action = "kickoff:pass"
        if aim is not None:
            attacker.pass_to(aim, KICKOFF_PASS_POWER)
        else:
            attacker.stop()
        # 球真正离脚前，接应队友保持在合规的前跑点，不能进中圈/越半场。
        receiver.action = "kickoff:receive"
        receiver.move_to_position(stage)
        # 预登记本次开球传球：若阶段在球移动判定前就切到 NORMAL，
        # 由 _act_normal() 的传球状态机继续让接应队友追球。
        store.pass_passer_id = attacker.id
        store.pass_target_id = receiver.id
        store.pass_origin = origin
        store.pass_start_t = getattr(store, "kickoff_kick_t", context.now)
        store.pass_released = True
        store.pass_release_t = context.now

    for p in rest:
        if p is not receiver:
            p.action = "stay"
            p.stop()


def _act_opp_kickoff(context: Context, players: list[Player]) -> None:
    """Guard with one player while the others wait outside the center circle."""
    if not players:
        return
    gx, gy = own_goal(context)
    guard = min(players, key=lambda p: _player_dist_to_position(p, (gx, gy)))
    guard.guard()

    rest = [p for p in players if p is not guard]
    r = context.field.circle_radius
    slots = [(-r - 0.5, 0.0), (-r - 2.0, 0.5)]
    for p, target in zip(rest, slots):
        p.action = "opp_kickoff:ready"
        p.walk_to(target, avoid_ball=True, avoid_robots=True)


def _set_play_target_open(
    context: Context, ball, target: tuple[float, float] | None,
) -> bool:
    """Return whether ``target`` is open and its pass lane from the ball is clear."""
    if target is None or ball is None:
        return False
    if _nearest_opponent_dist(context, target[0], target[1]) < SET_PLAY_RECEIVER_OPEN_M:
        return False
    return _pass_lane_clear(context, (ball.x, ball.y), target)


def _pick_set_play_target(
    context: Context, ball,
) -> tuple[float, float] | None:
    """Pick an open forward target for the set-play receiver.

    Samples a fan from the ball toward the opponent goal. Candidates with a
    clear pass lane and no opponent nearby are preferred; among them the one
    nearest the opponent goal (most forward) wins. If none is fully open, the
    best fallback (clear lane, then largest opponent gap) is returned so the
    receiver still advances and re-evaluates next frame.
    """
    if ball is None:
        return None
    gx, gy = opponent_goal(context)
    base = angle_to(ball.x, ball.y, gx, gy)
    spread = math.radians(SET_PLAY_RECEIVER_ANGLE_SPREAD_DEG)
    step = max(SET_PLAY_RECEIVER_ANGLE_STEP_DEG, 1e-3)
    fan_steps = max(1, int(round(2.0 * SET_PLAY_RECEIVER_ANGLE_SPREAD_DEG / step)))
    best_open: tuple[float, float] | None = None
    best_open_key = None
    best_any: tuple[float, float] | None = None
    best_any_key = None
    radius = SET_PLAY_RECEIVER_MIN_DIST_M
    while radius <= SET_PLAY_RECEIVER_MAX_DIST_M + 1e-6:
        for i in range(fan_steps + 1):
            offset = -spread + 2.0 * spread * (i / fan_steps)
            cx = ball.x + radius * math.cos(base + offset)
            cy = ball.y + radius * math.sin(base + offset)
            cx, cy = clamp_inside_field(
                context, cx, cy, margin=SET_PLAY_RECEIVER_FIELD_MARGIN_M,
            )
            d = dist(ball.x, ball.y, cx, cy)
            if (
                d < SET_PLAY_RECEIVER_MIN_DIST_M - 1e-6
                or d > SET_PLAY_RECEIVER_MAX_DIST_M + 1e-6
            ):
                continue
            goal_d = dist(cx, cy, gx, gy)
            lane = _pass_lane_clear(context, (ball.x, ball.y), (cx, cy))
            opp = _nearest_opponent_dist(context, cx, cy)
            if lane and opp >= SET_PLAY_RECEIVER_OPEN_M:
                key = (-goal_d, -d)
                if best_open_key is None or key > best_open_key:
                    best_open_key = key
                    best_open = (cx, cy)
            else:
                key = (1.0 if lane else 0.0, min(opp, SET_PLAY_RECEIVER_OPEN_M), -goal_d)
                if best_any_key is None or key > best_any_key:
                    best_any_key = key
                    best_any = (cx, cy)
        radius += SET_PLAY_RECEIVER_RADIUS_STEP_M
    return best_open if best_open is not None else best_any


def _act_our_set_play_pass(
    context: Context, players: list[Player], store, set_play: SetPlay,
) -> None:
    """Our set play via pass: receiver runs to an open forward spot, then pass."""
    same_session = (
        getattr(store, "prev_phase", None) == Phase.OUR_SET_PLAY
        and getattr(store, "set_play_pass_type", None) == set_play
    )
    if not same_session:
        _clear_set_play_state(store)
        store.set_play_pass_type = set_play
    elif getattr(store, "set_play_done", False):
        # 本定位球已发球，后续帧交给常规对攻逻辑，直到裁判清空定位球状态。
        _act_normal(context, players, store)
        return

    ball = context.ball
    if not players or ball is None:
        for p in players:
            p.action = "set_play:wait"
            p.stop()
        return

    origin = getattr(store, "set_play_origin", None)
    if origin is None:
        store.set_play_origin = (ball.x, ball.y)
    elif dist(ball.x, ball.y, origin[0], origin[1]) >= PASS_RELEASE_DIST_M:
        # 已发球：交给常规对攻逻辑，直到裁判清空定位球状态。
        store.set_play_done = True
        _act_normal(context, players, store)
        return

    active_ids = {p.id for p in players}
    if getattr(store, "set_play_passer_id", None) not in active_ids:
        store.set_play_passer_id = _select_closest_attacker(context, players).id
        store.set_play_receiver_id = None
        store.set_play_target = None
    passer = next(p for p in players if p.id == store.set_play_passer_id)

    others = [p for p in players if p is not passer]
    guard: Player | None = None
    candidates = others
    if len(others) >= 2:
        gx, gy = own_goal(context)
        guard = min(others, key=lambda p: _player_dist_to_position(p, (gx, gy)))
        candidates = [p for p in others if p is not guard]

    if not candidates:
        # 没有接应队友：退回常规进攻（仍按定位球力度出脚）。
        _clear_set_play_state(store)
        _act_normal(context, players, store, allow_pass=False)
        return

    receiver = next(
        (p for p in candidates if p.id == getattr(store, "set_play_receiver_id", None)),
        None,
    )
    if receiver is None:
        receiver = next((p for p in candidates if p.pose is not None), candidates[0])
        store.set_play_receiver_id = receiver.id
        store.set_play_target = None

    target = getattr(store, "set_play_target", None)
    if target is None or not _set_play_target_open(context, ball, target):
        target = _pick_set_play_target(context, ball)
        store.set_play_target = target

    if guard is not None:
        guard.guard()

    if target is None or receiver.pose is None:
        passer.action = "set_play:wait"
        passer.stop()
        receiver.action = "set_play:wait"
        receiver.stop()
        return

    arrived = (
        dist(receiver.pose.x, receiver.pose.y, target[0], target[1])
        <= SET_PLAY_RECEIVER_ARRIVE_M
    )
    if arrived and _set_play_target_open(context, ball, target):
        # 接应者到位且目标仍开阔，主罚者再传球。
        passer.action = "set_play:pass"
        passer.pass_to((receiver.pose.x, receiver.pose.y))
        receiver.action = "set_play:ready"
        receiver.stop()
    else:
        # 等待接应者跑位到位；发球前主罚者原地不动。
        passer.action = "set_play:wait"
        passer.stop()
        receiver.action = "set_play:run"
        receiver.move_to_position(target)


def _act_our_set_play(context: Context, players: list[Player], store) -> None:
    """Dispatch our set play by type.

    Direct free kicks and penalty kicks shoot; throw-ins, corners, goal kicks
    and indirect free kicks pass after the receiver reaches an open spot.
    """
    set_play = get_set_play_type(context)
    if set_play in (SetPlay.DIRECT_FREE_KICK, SetPlay.PENALTY_KICK):
        _clear_set_play_state(store)
        _act_normal(context, players, store, allow_pass=False)
        return
    if set_play in (
        SetPlay.THROW_IN,
        SetPlay.CORNER_KICK,
        SetPlay.GOAL_KICK,
        SetPlay.INDIRECT_FREE_KICK,
    ):
        _act_our_set_play_pass(context, players, store, set_play)
        return
    _act_normal(context, players, store)


def _act_opp_set_play(context: Context, players: list[Player], store) -> None:
    """Retreat directly from the ball; wait until the official phase changes."""
    ball = context.ball
    # Account for walk_to's arrival tolerance when targeting the 1.5 m boundary.
    radius = OPP_SET_PLAY_CLEARANCE_M + ARRIVE_DIST
    half_l = context.field.length / 2.0 - OPP_SET_PLAY_FIELD_MARGIN_M
    half_w = context.field.width / 2.0 - OPP_SET_PLAY_FIELD_MARGIN_M
    for p in players:
        pose = p.pose
        p.action = "opp_set:wait"
        if ball is None or pose is None:
            p.stop()
            continue
        if dist(pose.x, pose.y, ball.x, ball.y) >= OPP_SET_PLAY_CLEARANCE_M:
            p.stop()
            continue

        # The radial exit is shortest. At the field edge, also consider the
        # retreat circle's intersections with the in-field boundary.
        outward = angle_to(ball.x, ball.y, pose.x, pose.y)
        candidates = [(
            ball.x + math.cos(outward) * radius,
            ball.y + math.sin(outward) * radius,
        )]
        for x in (-half_l, half_l):
            remaining = radius ** 2 - (x - ball.x) ** 2
            if remaining >= 0.0:
                offset = math.sqrt(remaining)
                candidates.extend((x, ball.y + sign * offset) for sign in (-1.0, 1.0))
        for y in (-half_w, half_w):
            remaining = radius ** 2 - (y - ball.y) ** 2
            if remaining >= 0.0:
                offset = math.sqrt(remaining)
                candidates.extend((ball.x + sign * offset, y) for sign in (-1.0, 1.0))
        candidates = [
            t for t in candidates
            if t == clamp_inside_field(context, *t, margin=OPP_SET_PLAY_FIELD_MARGIN_M)
        ]
        if not candidates:
            p.stop()
            continue

        px, py = pose.x, pose.y
        target = min(candidates, key=lambda t: dist(px, py, *t))
        # Short omnidirectional steps follow the retreat line directly.
        # Do not invoke path avoidance: the movement is away from the ball.
        length = dist(pose.x, pose.y, *target)
        ratio = min(1.0, OMNI_DIST / (2.0 * length))
        step = (
            pose.x + (target[0] - pose.x) * ratio,
            pose.y + (target[1] - pose.y) * ratio,
        )
        p.action = "opp_set:retreat"
        p.walk_to(step, face=angle_to(pose.x, pose.y, ball.x, ball.y))


def _act_ready(context: Context, players: list[Player]) -> None:
    """Move each player to a ready position."""
    game = context.game
    our_kickoff = game is not None and game.kicking_team == context.team_id
    field = context.field
    # Our kickoff priority: center-circle edge, goal-area center, then left side.
    if our_kickoff:
        if len(players) >= 1:
            p1 = players[0]
            p1.action = "ready"
            p1.walk_to(
                (-field.circle_radius, 0.0),
                face=0.0,
                avoid_ball=True,
                avoid_robots=True,
            )
        if len(players) >= 2:
            p2 = players[1]
            p2.action = "ready"
            p2.walk_to(
                (-field.length / 2.0 + field.goal_area_length, 0.0),
                face=0.0,
                avoid_ball=True,
                avoid_robots=True,
            )
        if len(players) >= 3:
            p3 = players[2]
            p3.action = "ready"
            p3.walk_to(
                # 我方开球边路站位：必须与 _act_our_kickoff() 中识别接应者的
                # slot 保持一致，改这里时请同步修改那边。
                (-1.5, field.circle_radius),
                face=0.0,
                avoid_ball=True,
                avoid_robots=True,
            )
    # Opponent kickoff priority: outside center circle, goal area, then penalty area.
    else:
        if len(players) >= 1:
            p1 = players[0]
            p1.action = "ready"
            p1.walk_to(
                (-field.circle_radius - 0.5, 0.0),
                face=0.0,
                avoid_ball=True,
                avoid_robots=True,
            )
        if len(players) >= 2:
            p2 = players[1]
            p2.action = "ready"
            p2.walk_to(
                (-field.length / 2.0 + field.goal_area_length, 0.0),
                face=0.0,
                avoid_ball=True,
                avoid_robots=True,
            )
        if len(players) >= 3:
            p3 = players[2]
            p3.action = "ready"
            p3.walk_to(
                (-field.length / 2.0 + field.penalty_area_length, 0.0),
                face=0.0,
                avoid_ball=True,
                avoid_robots=True,
            )



# ======================================================================
# Match visualization: ball position and each player's distance to the ball
# ======================================================================

def _draw_teammate_marker(p: Player) -> None:
    """Draw teammates in red, using cubes while kicking and spheres otherwise.

    This runs for every player each frame regardless of phase, penalty, or
    readiness. The label contains the player ID and current high-level action
    (``p.action``), with ``[KICK]`` appended while kicking. Shape also indicates
    whether the player is in the kicking state.
    """
    from .framework import debugdraw

    pose = p.pose
    if pose is None:
        return
    red = (1.0, 0.2, 0.2)
    if p.is_kicking:
        debugdraw.cube(pose.x, pose.y, rgb=red, scale=0.38, ns="teammate")
    else:
        debugdraw.point(pose.x, pose.y, rgb=red, scale=0.3, ns="teammate")
    kick_tag = " [KICK]" if p.is_kicking else ""
    label = f"{p.id}:{p.action}{kick_tag}"
    debugdraw.text(pose.x, pose.y, label, rgb=(1.0, 0.9, 0.6), ns="teammate_id")


def _analyze_and_draw(context: Context, players: list[Player], store) -> None:
    """Calculate player-to-ball distances and draw them each frame.

    This no longer depends on the analysis module; distances use the ball's
    current position.
    """
    from .framework import debugdraw

    ball = context.ball

    # Nothing can be drawn when the ball is not visible.
    if ball is None:
        return

    # 1. Draw the ball's current position as a green point.
    debugdraw.point(ball.x, ball.y, rgb=(0.0, 1.0, 0.0), scale=0.2, ns="ball_current")

    # 2. Draw distance labels: red for teammates and blue for opponents.
    for p in players:
        pose = p.pose
        if pose is None:
            continue
        d = dist(pose.x, pose.y, ball.x, ball.y)
        debugdraw.text(
            pose.x + 0.3, pose.y - 0.3, f"{d:.1f}m",
            rgb=(1.0, 0.6, 0.6), ns="dist_ours",
        )
    for r in context.opponents.values():
        pose = r.pose
        if pose is None:
            continue
        d = dist(pose.x, pose.y, ball.x, ball.y)
        debugdraw.text(
            pose.x + 0.3, pose.y - 0.3, f"{d:.1f}m",
            rgb=(0.6, 0.6, 1.0), ns="dist_opp",
        )
