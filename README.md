# Booster Champion 3V3 足球策略

Booster Studio 里跑的 3v3 机器人足球策略（Python），附带一整套**射门数据记录与分析工具**。

> 策略框架来自官方简化版；本仓库在它之上加了：射门数据记录器、无头跑比赛、实时比赛监测、射门数据可视化浏览器。

---

## 目录

- [1. 快速开始](#1-快速开始)
- [2. 目录结构](#2-目录结构)
- [3. 日常工作流](#3-日常工作流)
- [4. 工具详解](#4-工具详解)
  - [4.1 跑比赛](#41-跑比赛)
  - [4.2 看比赛](#42-看比赛)
  - [4.3 看射门数据](#43-看射门数据)
- [5. 数据到底写在哪](#5-数据到底写在哪)
- [6. 常见问题](#6-常见问题)
- [7. 附录：数据字段](#7-附录数据字段)

---

## 1. 快速开始

### 环境准备（只需一次）

1. 下载 [Booster Studio](https://studio.booster.tech/) 并打开本项目
2. 等环境准备完成
3. 左侧 **ROBOTS** 面板 → 选 **Virtual robot** → 启动容器
4. 点右上角 **运行** 按钮一次，让 Studio 把 3v3 运行栈注入容器

> ⚠️ 第 3、4 步是后续所有命令行工具的前提。容器带租约检查，**手动 `docker start` 会被 Studio 立刻停掉**。

### 验证环境

在项目根目录打开终端，执行：

```bash
python tools/headless_match.py --check
```

正常输出：

```
[环境] 容器     : flotk-k1
[环境] runner   : /tmp/booster_agent_deploy/football3v3_runner/run.py
[环境] 双方 agent: com.example.test1 (team1) vs com.booster.default3v3ai (team2)
[检查] 环境就绪，可以加 --check 之外的参数正式开赛。
```

### 跑第一场无头比赛

```bash
python tools/headless_match.py
```

不打开任何仿真窗口，一直跑到比赛结束，最后打印比分。

### 看这场的射门数据

```bash
python tools/shot_viewer.py --sync
```

浏览器自动打开，能看到每次射门的摘要、详情和轨迹图。

---

## 2. 目录结构

```
├── src/                      策略代码（改战术改这里）
│   ├── main.py               比赛阶段状态机 + 各 _act_* 行为
│   ├── player.py             单机器人动作（attack / guard / support ...）
│   ├── param.py              ★ 所有可调参数（力度、速度、阈值、距离）
│   ├── utils/shot_recorder.py  射门数据记录器
│   └── framework/            平台层（不要改）
│
├── tools/                     分析与运行工具
│   ├── headless_match.py     无头跑比赛
│   ├── watch_match.py        实时监测比分与事件
│   ├── analyze_shots.py      命令行分析射门数据
│   ├── shot_viewer.py        网页版射门数据浏览器
│   └── test_shot_recorder.py 记录器离线自测
│
├── shots_log/                 射门原始数据（自动生成，不入库）
├── shot_plots/                轨迹图 / CSV / 事件流（自动生成，不入库）
└── booster match runner/     社区插件参考文档
```

**改战术只看前三个文件**：`main.py`（怎么分工）、`player.py`（单个动作怎么做）、`param.py`（数值多少）。

---

## 3. 日常工作流

```
① 改策略          → src/main.py / player.py / param.py
       ↓
② 无头跑一场      → python tools/headless_match.py
       ↓
③ 看比分和事件    → python tools/watch_match.py --run（跑的同时看）
       ↓
④ 拉射门数据      → python tools/analyze_shots.py sync
       ↓
⑤ 在浏览器分析    → python tools/shot_viewer.py
       ↓
⑥ 根据数据调参    → 回头改 ④ 里看到的问题
```

每一步都可以单独用，也可以串起来（见第 4 节）。

---

## 4. 工具详解

> 所有命令都在**项目根目录**执行。终端里必须带 `python` 前缀——只输入 `tools/xxx.py` 是用编辑器打开文件，不会执行。

### 4.1 跑比赛

#### 无头跑（推荐，不开窗口）

```bash
python tools/headless_match.py
```

| 参数 | 说明 |
|---|---|
| `--check` | 只检查环境，不开赛 |
| `--max-seconds 600` | 安全阀，最多跑 600 秒；默认 `0` = 跑到比赛结束 |
| `--teams A B` | 指定双方 agent id |
| `--container flotk-k1` | 指定容器，默认自动探测 |
| `--keep-runner` | 结束后保留 runner 不清理 |

常用组合：

```bash
# 先体检
python tools/headless_match.py --check

# 跑一场完整的
python tools/headless_match.py

# 只跑 5 分钟就收
python tools/headless_match.py --max-seconds 300

# 自己和自己的旧版本对打
python tools/headless_match.py --teams com.example.test1 com.example.test1.old
```

流程：检查环境 → 清理旧 runner → 启动 `run.py` → 等 `/health` 就绪 → 开赛 → 打印比分 → 收尾并导出事件流。

`Ctrl+C` 会安全中断（先 `POST /match/end` 再清理，不会弄坏仿真容器）。

#### 带可视化跑

在 Studio 里直接点 **激活、构建、部署和运行** 即可，和官方流程一致。

#### 跑的同时看实时信息

```bash
python tools/watch_match.py --run
```

输出（底部状态栏每秒刷新，事件往上追加）：

```
[10:00] > 比赛开始  0:0
[09:00] - 界外球：由 对方 开出
[08:32] [GOAL] 进球！对方  比分 0:1  (球越过球门线)
[07:00] [PEN] 判罚：对方 robot6  站位违规 30s  防守方干扰定位球
比分 1:1  |  剩余 06:12  |  进行中  |  角球  |  (我方开)  |  倒计时 41s
```

### 4.2 看比赛

#### 终端实时监测（比赛已在跑时）

```bash
python tools/watch_match.py
```

不需要自己开赛，比赛由 Studio 或其他脚本跑起来后，这个命令附加监视。

#### 回放历史事件流

```bash
python tools/watch_match.py --from-start --interval 0.05
```

事件流文件在 `shot_plots/headless_events_*.jsonl`，会自动读取容器内的最新记录。

### 4.3 看射门数据

#### 网页浏览器（推荐）

```bash
python tools/shot_viewer.py --sync
```

功能：

- **分页列表**：每页 10 条，只读当前页需要的行（2000 条也不卡）
- **只看进球**：一键筛选得分射门
- **点行看详情**：跳到独立页面 `/shot/17`，可收藏/分享
- **生成轨迹图**：即时预览，需要时再点「保存」或「下载」

详情页内容：摘要指标卡片（异常值标红）→ 射门瞬间球与球员位置 → 双方站位表 → 轨迹图。

轨迹图的读法：

| 元素 | 含义 |
|---|---|
| 灰色虚线 | 出脚**前**的球路（预录的来球/助跑段） |
| 白底青圈 + 「出脚」 | **出脚那一帧**，此处机器人与球严格同帧 |
| 青→红彩色弧线 | 出脚后的球轨迹，颜色=球速（青慢红快） |
| 红实心圆 + 白线 | 我方机器人（白线是朝向） |
| 蓝空心圆 | 对方机器人 |
| 黄线 | 对方球门 |

#### 命令行分析

```bash
# 从容器拉最新数据（比赛进行中也能拉）
python tools/analyze_shots.py sync

# 列出所有射门摘要
python tools/analyze_shots.py list

# 看某一次的完整数据
python tools/analyze_shots.py detail 17

# 导出逐帧 CSV（可用 Excel 画图）
python tools/analyze_shots.py csv 17

# 生成单张轨迹图 SVG
python tools/analyze_shots.py plot 17

# 只给 1~20 号里进球的射门批量出图
python tools/analyze_shots.py plot-goals 1 20
```

`list` 输出示例：

```
   # kicker   kind           dur  frames maxSpd travel toGoal closest goal?  score
   1    1   shot_midfield  13.19   202  10.82  13.67   6.79   -0.52  False  [0,0]
   2    1   shot_midfield   2.56   108  15.19  13.84   1.24   -0.41  True   [1,0]  ← 进球
```

怎么读：

| 指标 | 含义 | 异常信号 |
|---|---|---|
| `maxSpd` | 球的最高速度 | 过高（>35）可能力度过大，过低（<8）力度不足 |
| `travel` | 球走的总路程 | 配合 `toGoal` 看是否绕路 |
| `toGoal` | 朝对方球门的净位移 | **接近 0 或负数 = 球根本没往球门走** |
| `closest` | 到门线的最近距离 | **>2 m = 球没滚到门前** |
| `goal?` | 是否越过门线 | |

#### 自测记录链路（不开仿真）

```bash
python tools/test_shot_recorder.py
```

模拟 3 台机器人、两次射门，检查文件生成与字段完整性。全部通过打印 `全部检查通过 [OK]`。

---

## 5. 数据到底写在哪

**这是最容易踩的坑。**

| 数据 | 写入位置 | 怎么取 |
|---|---|---|
| 射门数据 | 容器内 `.../booster_agent/soccer_shots/shots.jsonl` | `python tools/analyze_shots.py sync` |
| 比赛事件流 | 容器内 `.../game-control/events.jsonl` | `headless_match.py` 结束时自动导出 |
| 轨迹图 / CSV | 项目 `shot_plots/` | 直接看 |

> ⚠️ 比赛沙箱里的 `/tmp` 是临时文件系统，比赛一结束就销毁。所以射门数据**默认写 agent 自己的日志目录**，由 3v3 运行器挂载出来，比赛后仍在。

手动取数据（一般不需要，`sync` 已封装）：

```bash
docker cp flotk-k1:/run/3v3_runner/team_1/data/var/log/booster_agent/soccer_shots/shots.jsonl .
```

---

## 6. 常见问题

<details>
<summary><b>跑完比赛 VmmemWSL 占用 CPU/内存很高</b></summary>

**不是脚本残留**，是 Docker 的 WSL2 虚拟机在跑仿真。

- 占用来自容器里的 `booster-physics`（MuJoCo 物理仿真，约 1 核 + 1.5 GB）
- 仿真容器一启动就以实时速率跑物理步进，与有没有比赛无关

确认无头脚本已清理干净：

```bash
docker exec flotk-k1 ps -eo args | grep -E "run.py|supervisor|pyagent" | grep -v grep
```

想降下来就在 **Studio 里停掉虚拟机器人**（下次用前要回 Studio 重新启动）。

</details>

<details>
<summary><b>容器跑不起来 / 提示 lease expired / Studio 报 SIGKILL 137</b></summary>

- **lease expired**：容器必须由 Studio 启动并持有，手动 `docker start` 会被自己停掉
- **SIGKILL 137**：早期版本的清理逻辑用了 `pkill -f football3v3`，会误杀同名仿真主进程。**已修复**，现在只按 cgroup + `run.pid` + 精确命令行清理

</details>

<details>
<summary><b>找不到 run.py / 一直卡在 Health</b></summary>

容器重建后，3v3 运行栈会丢失。回 Studio **点一次「运行」按钮**重新注入。

```bash
python tools/headless_match.py --check   # 会明确告诉你缺什么
```

</details>

<details>
<summary><b>analyze_shots list 只有几条旧数据</b></summary>

`list` 读的是**本地** `shots_log/shots.jsonl`。比赛在跑时数据写在容器里，先同步：

```bash
python tools/analyze_shots.py sync
```

或者直接删掉本地文件，让 `list` 自动从容器同步。

</details>

<details>
<summary><b>shot_viewer 打不开 / 端口报错</b></summary>

Windows 上 8765 可能落在 Hyper-V 保留端口区（`WinError 10013`）。脚本会自动顺延端口；也可以手动指定：

```bash
python tools/shot_viewer.py --port 18080
```

</details>

<details>
<summary><b>终端里中文乱码</b></summary>

Windows 控制台默认 GBK。脚本会尝试切 UTF-8，失败时自动把 ⚽▶ 等符号降级成 `[GOAL]` `>` `[PEN]`。实在乱码可以先执行：

```bash
chcp 65001
```

</details>

---

## 7. 附录：数据字段

### 7.1 一次射门记录的结构

| 字段 | 内容 |
|---|---|
| `meta` | 编号、射门机器人 id、力度来源、起止时刻、时长、帧数 |
| `pre` | **踢球指令下发瞬间**：球位置、射门者位姿与离球距离、双方站位、比分、策略阶段、裁判状态 |
| `kick_cmds` | 逐条踢球指令：场地系方向、机体系方向、力度、球在机体系坐标、瞄准点、力度来源（连续重复已去重） |
| `frames` | **逐帧快照**（含射门前 45 帧预录）：球 `x/y/vx/vy/spd`；我方每台 `x/y/朝向/速度/角速度/是否踢球/动作标签/离球距离/受罚/倒地/模式`；对方每台位置；比分、阶段、角色 |
| `result` | 最高球速、总位移、朝球门净位移、最接近门线距离、是否越线、比分变化 |

> `pre` 与 `frames` 是**不同时刻**：`pre` 是指令下发瞬间，`frames[0]` 是预录起点（早约 1.5 s）。看站位请用 `frames` 里 `k=1` 上升沿那一帧，轨迹图已按此规则绘制。

### 7.2 记录开关（`src/param.py`）

| 参数 | 默认 | 作用 |
|---|---|---|
| `SHOT_RECORD_ENABLED` | `True` | 总开关，关掉后零开销 |
| `SHOT_RECORD_DIR` | `""` | 输出目录，留空自动挑选 |
| `SHOT_RECORD_PREROLL_FRAMES` | `45` | 射门前预录帧数（约 1.5 s） |
| `SHOT_RECORD_POSTROLL_FRAMES` | `60` | 结束后跟录帧数（约 2 s） |
| `SHOT_RECORD_MAX_FRAMES` | `900` | 单次最多帧数，防异常增长 |
| `SHOT_RECORD_MAX_MB` | `64` | 单文件上限，超限自动滚动 |
| `SHOT_RECORD_SUMMARY_LOG` | `True` | 每次射门在 Studio 日志打一行摘要 |

---

## 8. 版本管理

```bash
git status                    # 看哪些文件被改过
git diff                      # 看具体改动
git add -A && git commit -m "说明这次改了什么"
git tag 赛前-v1               # 可选：给当前版本打标签
```

回退单文件：`git checkout -- 文件`
回退一个版本：`git reset --hard HEAD~1`
试新战术：`git switch -c 试三前锋`，不满意 `git switch main` 回来。

`build/`、`__pycache__/`、`shots_log/`、`shot_plots/` 已加入 `.gitignore`。

---

## 参考文档

- [BoosterOS 开发者 API 文档](https://booster.feishu.cn/wiki/Fjj9wJS4OivUSaksW2HctpVonTh)
- [Booster Agent 开发指南](https://itq6ucn0mk.feishu.cn/wiki/J0FywI2CdinfU0kKLKycNiqfnwc?from=from_copylink)
- `booster match runner/booster-internals.md` — 仿真环境内部路径、API、坑位（本地）