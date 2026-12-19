"""无头 3v3 比赛：不打开仿真可视化窗口，直接跑 run.py + game-control 接口开赛。

为什么是"无头"
--------------
Booster 的 `football3v3_runner/run.py` 本身就是**只跑物理仿真 + 两个 agent
沙箱**的进程，它不包含任何可视化 viewer。可视化窗口是 Booster Studio 额外
打开的另一个 Webots 前端。所以"无头"就是：只启动 run.py，用容器内的
game-control HTTP 接口（默认 38383）开赛和读比分，前后端都不开。

前置条件（重要）
----------------
1. **仿真容器必须由 Booster Studio 启动并持有**。容器内置了租约检查
   （日志里的 `Studio owner lease expired; stopping simulator container`），
   手动 `docker start` 起来会被容器自己停掉。所以先在 Studio 里选虚拟机器人
   并启动容器。
2. 容器里必须有 3v3 运行栈（`run.py`、38383 接口、agents/extract 目录）。
   这些都是 Studio「运行」按钮注入的，容器重建后需要重新点一次。
   本脚本会逐项检查并给出明确报错。
3. game-control 的 38383 端口**只在容器内监听**，宿主机访问不到，所以所有
   HTTP 调用都通过 `docker exec ... curl` 完成。

用法
----
    # 默认：我方 vs 默认 AI，一直跑到仿真判定比赛结束
    python tools/headless_match.py

    # 加安全阀：最多跑 10 分钟，超时主动结束
    python tools/headless_match.py --max-seconds 600

    # 指定双方 agent 与容器
    python tools/headless_match.py --teams com.example.test1 com.booster.default3v3ai \
        --container flotk-k1

    # 只检查环境，不开赛
    python tools/headless_match.py --check

    # 跑完保留 runner（默认结束后会 POST /match/end 并清理进程）
    python tools/headless_match.py --keep-runner

输出
----
- 实时打印容器内 `/status` 的比分、比赛状态与剩余时间；
- 结束时打印最终比分，并把最近一场的 events 摘要落盘到
  `shot_plots/headless_events_<时间戳>.jsonl`（已 gitignore）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time

PROJECT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT_DIR = os.path.join(PROJECT_DIR, "shot_plots")

#: run.py 可能所在的位置（按优先级）。不同 Booster 版本路径不同，都探一遍。
RUNNER_DIRS = (
    "/usr/local/booster_agent/football3v3_runner",
    "/tmp/booster_agent_deploy/football3v3_runner",
)
AGENT_EXTRACT = "/opt/booster/booster_agent_data/data/agents/extract"
EVENTS_LOG = "/usr/local/booster_robot/booster_robocup_sim/logs/game-control/events.jsonl"
SIM_IMAGE_HINT = "virtual-robot/virtual-robot"

DEFAULT_TEAMS = ("com.example.test1", "com.booster.default3v3ai")


# ----------------------------------------------------------------------
# 基础工具
# ----------------------------------------------------------------------

def log(msg: str = "") -> None:
    print(msg, flush=True)


def run_docker(args: list[str], timeout: int = 20) -> tuple[int, str, str]:
    """执行 docker 命令，返回 (returncode, stdout, stderr)。不抛异常。"""
    try:
        proc = subprocess.run(
            ["docker", *args],
            capture_output=True, text=True, timeout=timeout,
            encoding="utf-8", errors="replace",
        )
        return proc.returncode, proc.stdout or "", proc.stderr or ""
    except FileNotFoundError:
        return 127, "", "找不到 docker 命令，请确认 Docker 已安装并在 PATH 中"
    except subprocess.TimeoutExpired:
        return 124, "", f"docker 命令超时({timeout}s): docker {' '.join(args)}"


def resolve_container(explicit: str | None) -> str:
    """定位仿真容器：显式指定 > 按镜像名自动探测（运行中的优先）。"""
    if explicit:
        return explicit
    code, out, _ = run_docker(
        ["ps", "-a", "--format", "{{.Image}}\t{{.Names}}\t{{.State}}"])
    if code != 0:
        return ""
    rows = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        image, name, state = parts[0], parts[1], parts[2]
        rows.append((image, name, state.strip().lower() == "running"))
    rows.sort(key=lambda r: 0 if r[2] else 1)      # running 优先
    for image, name, _running in rows:
        if SIM_IMAGE_HINT in image:
            return name
    return ""


def exec_sh(container: str, script: str, timeout: int = 30) -> tuple[int, str, str]:
    """在容器里执行一段 bash 脚本。"""
    return run_docker(["exec", container, "bash", "-lc", script], timeout)


def api_get(container: str, path: str, port: int, timeout: int = 8) -> str:
    """通过容器内 curl 访问 game-control API，返回原始响应文本。"""
    url = f"http://127.0.0.1:{port}{path}"
    code, out, err = exec_sh(
        container,
        f"curl -s --max-time {max(1, timeout - 2)} {url}",
        timeout=timeout,
    )
    return out.strip() if code == 0 else ""


def api_post(container: str, path: str, port: int, timeout: int = 15) -> bool:
    url = f"http://127.0.0.1:{port}{path}"
    code, _out, _err = exec_sh(
        container,
        f"curl -s -o /dev/null -w '%{{http_code}}' --max-time {max(1, timeout - 2)} "
        f"-X POST {url}",
        timeout=timeout,
    )
    return code == 0


def http_code(container: str, path: str, port: int) -> str:
    """只取 HTTP 状态码，用于诊断（不发 POST，无副作用）。"""
    url = f"http://127.0.0.1:{port}{path}"
    _code, out, _err = exec_sh(
        container,
        f"curl -s -o /dev/null -w '%{{http_code}}' --max-time 5 {url}", timeout=10)
    return out.strip()


# ----------------------------------------------------------------------
# 环境检查
# ----------------------------------------------------------------------

def find_runner_dir(container: str) -> str:
    """按候选路径找 run.py；找不到返回空串。

    不同 Booster 版本把 runner 放在不同位置（`/usr/local/booster_agent/...`
    或 Studio 运行时的 `/tmp/booster_agent_deploy/...`），所以逐个探测。
    """
    for d in RUNNER_DIRS:
        _code, out, _err = exec_sh(
            container, f"test -f {d}/run.py && echo yes || echo no", timeout=10)
        if out.strip() == "yes":
            return d
    return ""


def list_agents(container: str) -> list[str]:
    code, out, _ = exec_sh(container, f"ls {AGENT_EXTRACT} 2>/dev/null")
    if code != 0:
        return []
    return [s.strip() for s in out.splitlines() if s.strip()]


def check_env(container: str, teams: tuple[str, ...], port: int) -> tuple[bool, str]:
    """检查容器、runner、agent 是否齐备。返回 (ok, runner_dir)。"""
    code, out, _ = run_docker(["inspect", "-f", "{{.State.Running}}", container], 10)
    if code != 0:
        log(f"[错误] 找不到容器 {container}。用 --container 指定，或先在 Booster Studio 启动虚拟机器人。")
        return False, ""
    if out.strip() != "true":
        log(f"[错误] 容器 {container} 没有运行。")
        log("       仿真容器必须由 Booster Studio 启动（内置租约检查，手动 docker start 会被停掉）。")
        log("       请在 Studio 里选中虚拟机器人并启动容器后重试。")
        return False, ""

    runner = find_runner_dir(container)
    if not runner:
        log("[错误] 容器里没有 3v3 运行栈（找不到 run.py）。")
        log("       请先在 Booster Studio 里点一次「运行」按钮，让它注入 football3v3_runner。")
        return False, ""

    agents = list_agents(container)
    missing = [t for t in teams if t not in agents]
    if missing:
        log(f"[错误] 容器内缺少 agent：{', '.join(missing)}")
        log(f"       容器内现有：{', '.join(agents) or '(空)'}")
        log("       先把 agent 部署进容器（Studio 里运行一次，或用 Match Runner 上传）。")
        return False, runner

    log(f"[环境] 容器     : {container}")
    log(f"[环境] runner   : {runner}/run.py")
    log(f"[环境] 双方 agent: {teams[0]} (team1) vs {teams[1]} (team2)")
    return True, runner


# ----------------------------------------------------------------------
# 启停 runner
# ----------------------------------------------------------------------

def stop_runner(container: str) -> None:
    """只结束 3v3 runner 及其沙箱/agent 子进程。

    ⚠️ 绝不能 `pkill -9 -f football3v3`：容器里跑着**同名**的仿真主进程，
    这条命令会把容器本身杀掉（Studio 报 "Simulator process terminated by
    SIGKILL (exit code 137)"）。只按 cgroup 与精确的 `run.py ... --teams`
    命令行来清理。
    """
    log("[停止] 清理旧 runner 与残留 agent 进程...")
    exec_sh(container, (
        "for c in /sys/fs/cgroup/3v3_runner/team_1 /sys/fs/cgroup/3v3_runner/team_2; do "
        "[ -d \"$c\" ] && echo 1 > \"$c/cgroup.kill\" 2>/dev/null; done; "
        "sleep 1; "
        "pid=$(cat /tmp/booster_agent_deploy/football3v3_runner/run.pid 2>/dev/null); "
        "[ -n \"$pid\" ] && kill -9 \"$pid\" 2>/dev/null; "
        "ps -eo pid,args | grep -E 'python3? .*run[.]py .*--teams' | grep -v grep | "
        "awk '{print $1}' | xargs -r kill -9 2>/dev/null; "
        "sleep 1; true"
    ), timeout=20)
    # 清掉跑出 cgroup 的 ros2 launch / pyagent，保留系统守护进程与默认 demo agent
    exec_sh(container, (
        "ps -eo pid,args | grep -E 'ros2 launch|pyagent' | "
        "grep -vE 'booster_agent_manager|boosterobotics.*default|grep' | "
        "awk '{print $1}' | xargs -r kill -9 2>/dev/null; true"
    ), timeout=15)
    exec_sh(container, (
        "rmdir /sys/fs/cgroup/3v3_runner/team_1 /sys/fs/cgroup/3v3_runner/team_2 "
        "2>/dev/null; true"
    ), timeout=10)
    # 清掉历史遗留的沙箱目录（时间戳命名，如 20261219_193529_6220c041）。
    # /run 是 tmpfs，崩溃/中断的旧沙箱会一直堆着，占内存也干扰新比赛。
    exec_sh(container, (
        "find /run/3v3_runner /run/football_team_runner -maxdepth 1 -mindepth 1 "
        "-type d -name '20*' -exec rm -rf {} + 2>/dev/null; true"
    ), timeout=15)


def start_runner(container: str, runner_dir: str, teams: tuple[str, ...]) -> bool:
    """后台启动 run.py（无窗口）。"""
    team_args = " ".join(teams)
    wrapper = (
        "#!/bin/bash\n"
        f"cd {runner_dir}\n"
        f"exec python3 run.py --publish-logs --teams {team_args}\n"
    )
    # 用 base64 传输，避免引号/中文转义问题
    import base64
    b64 = base64.b64encode(wrapper.encode("utf-8")).decode("ascii")
    code, _out, err = exec_sh(
        container,
        f"echo {b64} | base64 -d > /tmp/_run3v3.sh && chmod +x /tmp/_run3v3.sh",
        timeout=15,
    )
    if code != 0:
        log(f"[错误] 写启动脚本失败: {err.strip()}")
        return False

    log(f"[启动] python3 run.py --publish-logs --teams {team_args}")
    code, _out, err = run_docker(
        ["exec", "-d", container, "bash", "/tmp/_run3v3.sh"], timeout=20)
    if code != 0:
        log(f"[错误] 启动 runner 失败: {err.strip()}")
        return False
    return True


def wait_health(container: str, port: int, timeout_sec: int = 90) -> bool:
    """轮询 /health 直到 ready 且两队都在。"""
    log(f"[等待] runner 就绪（最多 {timeout_sec}s）...")
    deadline = time.time() + timeout_sec
    last = ""
    while time.time() < deadline:
        raw = api_get(container, "/health", port, timeout=8)
        if raw:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                data = None
            if data:
                checks = data.get("checks") or {}
                ready = data.get("ready")
                last = f"ready={ready} checks={checks}"
                if ready and all(checks.values()):
                    log(f"[就绪] {last}")
                    return True
        log(f"  ... {last or '暂无响应'}（{int(deadline - time.time())}s 剩余）")
        time.sleep(5)
    log(f"[超时] runner 未在 {timeout_sec}s 内就绪。最后状态: {last or '无响应'}")
    log("       常见原因：容器重建后没重新点 Studio 的「运行」按钮；或 agent 包有问题。")
    return False


# ----------------------------------------------------------------------
# 比赛监控
# ----------------------------------------------------------------------

def parse_score(status: dict) -> tuple[str, str, bool, int]:
    """从 /status 提取 (比分文本, 状态文本, 是否结束, 剩余秒数)。"""
    match = status.get("match") or {}
    game = status.get("game") or {}
    score = match.get("score") or {}
    home = score.get("home", score.get("team1", "?"))
    away = score.get("away", score.get("team2", "?"))
    state = game.get("state") or match.get("state") or "?"
    finished = bool(match.get("isFinal")) or str(state).lower() == "finished"
    duration = match.get("durationSeconds")
    try:
        remaining = int(duration) if duration is not None else -1
    except (TypeError, ValueError):
        remaining = -1
    return f"{home}:{away}", str(state), finished, remaining


def monitor(container: str, port: int, max_seconds: int, poll: int = 3) -> tuple[str, bool]:
    """轮询比赛状态直到结束或超时。返回 (最终比分, 是否正常结束)。"""
    started = time.time()
    last_line = ""
    while True:
        elapsed = int(time.time() - started)
        raw = api_get(container, "/status", port, timeout=8)
        if raw:
            try:
                status = json.loads(raw)
            except json.JSONDecodeError:
                status = None
            if status:
                score, state, finished, dur = parse_score(status)
                line = f"[{elapsed:>4}s] 比分 {score}  状态 {state}"
                if dur >= 0:
                    line += f"  比赛时长 {dur}s"
                if line != last_line:
                    log(line)
                    last_line = line
                if finished:
                    return score, True
        if max_seconds > 0 and elapsed >= max_seconds:
            log(f"[结束] 达到 --max-seconds={max_seconds}，主动结束比赛")
            return score_of(container, port), False
        time.sleep(poll)


def score_of(container: str, port: int) -> str:
    raw = api_get(container, "/status", port, timeout=8)
    if not raw:
        return "?"
    try:
        return parse_score(json.loads(raw))[0]
    except json.JSONDecodeError:
        return "?"


def dump_events(container: str) -> str:
    """把容器内 events.jsonl 尾部导出到 shot_plots/。返回本地路径。"""
    code, size_out, _ = exec_sh(
        container, f"wc -l < {EVENTS_LOG} 2>/dev/null || echo 0", timeout=10)
    try:
        total = int((size_out or "0").strip() or 0)
    except ValueError:
        total = 0
    if total <= 0:
        return ""
    start = max(1, total - 2000)
    code, out, _ = exec_sh(
        container, f"tail -n +{start} {EVENTS_LOG} 2>/dev/null", timeout=20)
    if code != 0 or not out.strip():
        return ""
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, time.strftime("headless_events_%Y%m%d-%H%M%S.jsonl"))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(out)
    return path


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------

def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="无头运行 3v3 比赛（不开可视化窗口）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "示例:\n"
            "  python tools/headless_match.py\n"
            "  python tools/headless_match.py --teams com.example.test1 com.booster.default3v3ai\n"
            "  python tools/headless_match.py --check\n"
        ),
    )
    parser.add_argument("--teams", nargs=2, metavar=("TEAM1", "TEAM2"),
                        default=list(DEFAULT_TEAMS),
                        help=f"双方 agent id，默认 {DEFAULT_TEAMS[0]} {DEFAULT_TEAMS[1]}")
    parser.add_argument("--container", default="",
                        help="仿真容器名，留空则按镜像名自动探测")
    parser.add_argument("--port", type=int, default=38383,
                        help="game-control 端口（容器内），默认 38383")
    parser.add_argument("--max-seconds", type=int, default=0,
                        help="安全阀：超过该秒数就主动结束比赛。默认 0 = 不限制，"
                             "一直跑到仿真判定比赛结束")
    parser.add_argument("--health-timeout", type=int, default=90,
                        help="等待 runner 就绪的秒数，默认 90")
    parser.add_argument("--check", action="store_true", help="只检查环境，不开赛")
    parser.add_argument("--keep-runner", action="store_true",
                        help="比赛结束后不结束 runner、不清理进程")
    args = parser.parse_args(argv[1:])

    # Windows 控制台默认 GBK，中文会乱码；尽量切到 UTF-8。
    # 用 getattr 取方法而不是 hasattr 判断：类型检查器不会因 hasattr 收窄类型，
    # 会误报 "TextIO 没有 reconfigure"；取不到（如重定向到管道）就跳过。
    reconfigure = getattr(sys.stdout, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except (ValueError, OSError):
            pass

    if shutil.which("docker") is None:
        log("[错误] 找不到 docker 命令，请确认 Docker 已安装并在 PATH 中。")
        return 2

    container = resolve_container(args.container)
    if not container:
        log("[错误] 没找到仿真容器。请先在 Booster Studio 启动虚拟机器人，"
            "或用 --container 指定。")
        return 2

    teams = tuple(args.teams)
    ok, runner_dir = check_env(container, teams, args.port)
    if not ok:
        return 2
    if args.check:
        log("[检查] 环境就绪，可以加 --check 之外的参数正式开赛。")
        return 0

    stop_runner(container)
    if not start_runner(container, runner_dir, teams):
        return 3
    if not wait_health(container, args.port, args.health_timeout):
        return 3

    log("[开赛] POST /match/start")
    if not api_post(container, "/match/start", args.port):
        log("[错误] /match/start 调用失败。")
        return 4

    interrupted = False
    try:
        final_score, finished = monitor(container, args.port, args.max_seconds)
    except KeyboardInterrupt:
        # Ctrl+C：先取当前比分，再走正常收尾，避免留下半死的 runner。
        interrupted = True
        log("")
        log("[中断] 收到 Ctrl+C，正在安全收尾（不会影响仿真容器）...")
        final_score, finished = score_of(container, args.port), False

    if not args.keep_runner:
        log("[收尾] POST /match/end 并清理进程")
        api_post(container, "/match/end", args.port)
        time.sleep(2)
        try:
            stop_runner(container)
        except KeyboardInterrupt:
            log("[中断] 清理被再次打断，runner 可能残留；可重跑脚本自动清掉。")

    events_path = dump_events(container)
    log("")
    log("=" * 56)
    log(f"比赛结束  最终比分（我方:对方）= {final_score}  "
        f"（{'仿真判定结束' if finished else '主动结束'}）")
    if events_path:
        log(f"事件日志已导出: {events_path}")
    log("=" * 56)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))