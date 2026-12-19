Simplified Version of Booster Champion 3v3 Soccer Tournament agent

This strategy framework has been greatly simplified to make it easier for players to implement, but it still needs optimization to achieve the best results. Players should try it out thoroughly in a simulation environment and only use it in the competition after successful debugging.

# How to use
1. Download [Booster Studio](https://studio.booster.tech/)
2. Open this project from Booster Studio
3. Waiting for environment prepare
4. Select a Virtual Robot
4. Just click "Activate, build, deploy and run agent"

# 版本管理（Git）

本项目已初始化为 Git 仓库，分支 `main`。每完成一次有意义的改动就存档一个版本：

```
git status                          # 1. 看哪些文件被改过
git diff                            # 2. 看具体改了什么（可加文件名只看一个文件）
git add -A                          # 3. 把改动放进暂存区
git commit -m "说明这次改了什么"     # 4. 存档成一次提交
git tag 赛前-v1                     # 5.（可选）给当前版本打标签，方便赛后对比
```

回退：`git checkout -- 文件` 丢弃单文件改动；`git reset --hard HEAD~1` 回到上一个版本。
实验性战术建议开分支：`git switch -c 试三前锋`，不满意就 `git switch main` 回来。
`build/`、`__pycache__/` 已加入 `.gitignore`，不会入库。

# 射门数据记录（分析射门策略用）

策略内置了射门数据记录器：每次我方射门都会自动采一整套数据，用于赛后还原过程、
定位失败原因（打偏、力度不足、被挡、站位不对等）。

## 记录了什么

每次射门一条 JSON，字段分层如下：

| 字段 | 内容 |
|---|---|
| `meta` | 射门编号、射门机器人 id、触发类型（力度来源，如 `shot_midfield` / `set_play_corner`）、起止时刻、时长、帧数 |
| `pre` | 射门瞬间：球的位置；射门者的位置/朝向/离球距离；我方全部机器人位置朝向与动作角色；对方全部机器人位置朝向；比分；策略阶段；裁判状态（含 `set_play`、剩余时间） |
| `kick_cmds` | 逐条记录的踢球指令：时间、场地系方向、机体系方向、力度、球在机体系坐标、瞄准点、力度来源、是否瞄准球门（连续重复指令已去重） |
| `frames` | 逐帧快照：球 `x/y/vx/vy/spd/age`；我方每台 `x/y/朝向/速度/角速度/是否踢球/动作标签/离球距离/受罚/倒地/模式`；对方每台 `x/y/朝向/离球距离`；比分、阶段、角色分配。**含射门前 45 帧预录**，能还原助跑与站位 |
| `result` | 球的最高速度、总位移、朝对方球门的净位移、最近距离门线、是否越过门线、比分变化 |

## 怎么用

**1) 正常跑比赛**，数据会自动写盘（`play()` 里只做内存采样，序列化和写文件在后台线程，不影响比赛节奏）。

**2) 比赛结束后取数据**（数据写在 agent 日志目录，沙箱里的 `/tmp` 会随比赛销毁，不要用）：

```bash
docker cp flotk-k1:/run/football_team_runner/team_1/data/var/log/booster_agent/soccer_shots/shots.jsonl .
```

容器名可用 `docker ps -a` 查；team 2 的队伍换成 `team_2`。

**3) 从容器拉数据（比赛还在跑也能拉，推荐）**：

```bash
python tools/analyze_shots.py sync            # 拉一次，存到 shots_log/shots.jsonl
python tools/analyze_shots.py sync --watch    # 每 5 秒自动同步，边跑边看新增射门
```

不用手动 `docker cp`——`sync` 会自动探测仿真容器和容器内数据路径。
**最省事的是直接跑 `list`**：本地 `shots_log/` 没有文件时会自动从容器同步一份。

**4) 看数据**（`shots.jsonl` 在 `shots_log/` 里时不用写路径）：

```bash
python tools/analyze_shots.py list         # 每次射门摘要表
python tools/analyze_shots.py detail 17    # 指定编号的完整数据 + 首帧预览
python tools/analyze_shots.py csv    17    # 导出逐帧 CSV（38 列，可用 Excel 画）
python tools/analyze_shots.py plot   17    # 直接生成球场俯视轨迹图 SVG
```

> ⚠️ 注意 `list` 读的是**本地 `shots_log/shots.jsonl`**。如果比赛还在跑，
> 本地那份是旧快照——先 `sync` 一下（或删掉本地文件让 `list` 自动同步）。

文件在别处时，把路径作为最后一个参数传进去（传目录或完整文件路径都可以）：

```bash
python tools/analyze_shots.py list D:\备份\shots.jsonl
python tools/analyze_shots.py plot 17 D:\备份
```

`plot` 和 `csv` 的输出统一放在项目下的 **`shot_plots/`** 目录（已加入 `.gitignore`，不会入库）：
- `shot_plots/shot_2_trajectory.svg` — 球场俯视轨迹图，浏览器双击就能看：绿底球场、
  球轨迹用颜色表示速度（青=慢、红=快）、我方机器人红色实心（带朝向白线）、
  对方蓝色空心、对方球门黄线，顶部标注时长/帧数/最高球速/是否越线。
  **这是看射门最直观的方式。**
- `shot_plots/shot_2.csv` — 逐帧数据表，用 Excel 或脚本做进一步分析。

### 用 Excel 画轨迹（`csv` 的用法）

`csv` 导出的是「一行 = 一帧」的表格，每行是那个瞬间的完整快照：

| 列 | 含义 |
|---|---|
| `t`, `dt` | 时刻、距上一帧的间隔（约 0.033 s） |
| `ball_x`, `ball_y` | 球在球场上的坐标（米，中心为原点） |
| `ball_vx`, `ball_vy`, `ball_spd` | 球的速度分量与速率（m/s） |
| `r1_x`, `r1_y` | 1 号机器人的坐标 |
| `r1_th` | 朝向（弧度，0 = 指向对方球门） |
| `r1_vx`, `r1_vy`, `r1_spd`, `r1_w` | 速度分量、速率、角速度 |
| `r1_db` | 离球距离 |
| `r1_k`, `r1_a` | 是否在踢球、当前动作标签 |
| `r2_*`, `r3_*` | 同上，2、3 号机器人 |

画球轨迹：选中 `ball_x` 和 `ball_y` 两列 → 插入 → 散点图（带平滑线）→ 横轴 `ball_x`、纵轴 `ball_y`。
要加机器人：图表右键「选择数据」→ 添加 → X 选 `r1_x`、Y 选 `r1_y`，名字填「1号」，重复加 r2/r3。

两个要注意的地方：Excel 纵轴方向与球场相反，双击纵轴勾选「逆序刻度值」；散点图不会自动
保持 1:1 比例，把图表区拉成 14:9 才不会把轨迹压扁。嫌麻烦就直接用 `plot`。

`list` 输出示例：

```
   # kicker   kind           dur  frames maxSpd travel toGoal closest goal?  score
   1    1   shot_midfield  13.19   202  10.82  13.67   6.79   -0.52  False  [0,0]
   2    1   shot_midfield   2.56   108  15.19  13.84   1.24   -0.41  True   [1,0]  ← 进球
```

`closest` 是球最接近对方门线的距离：明显大于 0 说明球没滚到门前（力度不够或方向偏）；
`toGoal` 很小甚至为负说明球没往球门方向走。

## 记录开关（`src/param.py`）

| 参数 | 作用 |
|---|---|
| `SHOT_RECORD_ENABLED` | 总开关，关掉后完全不采样、不写文件 |
| `SHOT_RECORD_DIR` | 输出目录；留空自动挑选（环境变量 `SOCCER_SHOT_LOG_DIR` > agent 日志目录 > /tmp > 系统临时目录） |
| `SHOT_RECORD_PREROLL_FRAMES` | 射门前预录帧数，默认 45（约 1.5 s） |
| `SHOT_RECORD_POSTROLL_FRAMES` | 射门结束后跟录帧数，默认 60（约 2 s，用于观察球飞出后的轨迹） |
| `SHOT_RECORD_MAX_FRAMES` | 单次射门最多帧数，默认 900，防止异常无限增长 |
| `SHOT_RECORD_MAX_MB` | 单文件上限，超过后自动滚动到 `shots_0002.jsonl` |
| `SHOT_RECORD_SUMMARY_LOG` | 每次射门结束在 Studio 日志打一行 `[shot] #N ...` 摘要 |

启动时日志会打印 `[shot_recorder] writing to <路径>`，可据此确认是否开启。

## 自测

不需要仿真，可直接验证记录链路：

```bash
python tools/test_shot_recorder.py
```

模拟 3 台机器人跑 120 帧、包含两次射门，检查文件生成、字段完整性、速度差分、
预录帧、射门编号连续性等。全部通过会打印 `全部检查通过 [OK]`。

# 射门记录网页浏览器（推荐用它看数据）

`tools/shot_viewer.py` 起一个本地网页，用浏览器查看所有射门记录——比终端表格直观得多：

```bash
python tools/shot_viewer.py              # 自动打开浏览器（默认 8765，被占用会自动换端口）
python tools/shot_viewer.py --sync       # 先从仿真容器拉最新数据再打开
python tools/shot_viewer.py --port 9000 --no-browser
```

界面支持：

| 功能 | 说明 |
|---|---|
| **分页列表** | 每页 10 条（可切 20/50），**只读当前页需要的行**，不管有 20 条还是 2000 条都一样快 |
| **只看进球** | 一键切到进球射门（按 `crossed_goal_line` 过滤），用于快速复盘得分 |
| **摘要列** | 编号、球员、力度来源、时长、帧数、最高球速、总位移、朝球门净位移、距门线、是否进球、比分变化 |
| **点开详情（独立页面）** | 点击任意一行会**跳转到独立详情页 `/shot/<编号>`**（不是弹窗、不是侧栏），整页都是这条射门：顶部 `← 返回列表` + 标题，然后单栏流式布局——**摘要指标卡片**（11 项，朝球门净位移为负、距门线 >2 m 会标红）→ 射门瞬间一行说明 → 我方/对方站位表（宽屏并排）→ 轨迹图区。URL 可直接收藏/分享，浏览器后退即回列表 |
| **生成轨迹图（只预览）** | 点「生成轨迹图」即时渲染并在宽栏内显示（浅色主题、球轨迹按速度渐变着色），**不会自动下载、不会自动落盘**。需要保存时才点旁边的「保存到 shot_plots/」（按钮旁显示最终路径）或「下载 SVG」（浏览器另存为） |
| **直接访问详情** | 地址栏输 `http://127.0.0.1:18080/shot/17` 即可直达。编号不存在会显示友好的 404 页 |
| **重新加载** | 比赛进行中先 `sync`，再点右上角 ↻，新射门立刻出现 |

配色是浅色系、主题绿（`#2d6a4f` → `#52b788`），左中右三栏信息层级清楚：
表格看全貌 → 点行看单条 → 生成图看轨迹。

## 实现要点

- **启动只建索引**：扫一遍 `shots.jsonl`，只留每行的 `meta`/`result`/`pre` 摘要与
  **字节偏移**，3 MB 的逐帧数据不进内存。
- **按需读取**：翻页/详情/生成图时才用 offset `seek` 到那一行解析。
- **SVG 复用**：轨迹图直接调 `analyze_shots.build_trajectory_svg()`，与
  `plot` / `plot-goals` 命令输出完全一致，不会出现两套渲染逻辑。
- **接口**：页面 `/` 与 `/shot/<id>`；数据接口 `/api/info`、`/api/shots`、
  `/api/shot/<id>`、`/api/plot/<id>`（`?download=1` 下载）、`/api/save/<id>`（POST 保存）、
  `/api/plots`、`/api/reload`。
- **详情是独立页面**：后端把 `/shot/<id>` 渲染成同一个 HTML 模板（注入编号），
  前端读到编号就只渲染详情视图、隐藏列表视图，所以是真正的页面跳转而非弹层。

## 命令行方式（批量出图/无界面时用）

需要把进球射门批量导出成 SVG 文件时：

```bash
python tools/analyze_shots.py plot-goals 1 20    # 1~20 号里所有进球各出一张 SVG
python tools/analyze_shots.py plot 17            # 单张
```

# 无头运行（不开仿真窗口）

`tools/headless_match.py` 可以在**不打开任何可视化窗口**的情况下跑完整一场 3v3 比赛，
适合批量跑数据、长时间调参、服务器上跑。

> ⚠️ 在终端里必须敲 `python tools/headless_match.py`。只输入 `tools/headless_match.py`
> 会用编辑器把这个文件**打开**，不会执行它。

## 它为什么是"无头"

Booster 的 `football3v3_runner/run.py` 本身只跑**物理仿真 + 两个 agent 沙箱**，
不含任何 viewer。你平时看到的画面是 Booster Studio 额外打开的 Webots 前端。
所以无头 = 只启动 `run.py`，用容器内的 game-control HTTP 接口（默认 38383）
开赛、读比分，完全不碰可视化层。

## 前置条件（必须先做）

1. **在 Booster Studio 里启动仿真容器**。容器内置租约检查（日志会打印
   `Studio owner lease expired; stopping simulator container`），
   手动 `docker start` 起来的容器会被它自己停掉，所以这一步无法绕过。
2. 在 Studio 里点过一次**「运行」**按钮，让容器里存在 3v3 运行栈
   （`run.py`、38383 接口、`agents/extract` 目录）。容器重建后要重新点。
3. 我方 agent 已部署到容器（Studio 运行一次即可，或用 Match Runner 上传）。

## 用法

```bash
# 只检查环境（容器在不在、run.py 有没有、agent 齐不齐）
python tools/headless_match.py --check

# 直接开跑：我方 vs 默认 AI，一直跑到仿真判定比赛结束（默认不设时限）
python tools/headless_match.py

# 加安全阀：最多 10 分钟，超时主动结束
python tools/headless_match.py --max-seconds 600

# 指定双方 agent 与容器
python tools/headless_match.py --teams com.example.test1 com.booster.default3v3ai \
    --container flotk-k1

# 跑完保留 runner（默认会 POST /match/end 并清理进程）
python tools/headless_match.py --keep-runner
```

> 一键跑完的完整流程（默认参数）：检查环境 → 清理旧 runner → 启动 run.py →
> 等 `/health` 就绪 → `POST /match/start` → 每 3 秒打印比分 → 比赛结束自动
> `POST /match/end` 收尾 → 导出事件流。全程不需要打开仿真窗口。
> 用 `Ctrl+C` 也能安全中断（不会误杀仿真容器）。

运行时的输出示例：

```
[环境] 容器     : flotk-k1
[环境] runner   : /tmp/booster_agent_deploy/football3v3_runner/run.py
[环境] 双方 agent: com.example.test1 (team1) vs com.booster.default3v3ai (team2)
[停止] 清理旧 runner 与残留 agent 进程...
[启动] python3 run.py --publish-logs --teams com.example.test1 com.booster.default3v3ai
[等待] runner 就绪（最多 90s）...
[就绪] ready=True checks={'team1': True, 'team2': True}
[开赛] POST /match/start
[   0s] 比分 0:0  状态 playing  比赛时长 0s
[  31s] 比分 1:0  状态 playing  比赛时长 31s
...
比赛结束  最终比分（我方:对方）= 1:0  （仿真判定结束）
事件日志已导出: shot_plots/headless_events_20261219-174500.jsonl
```

比赛结束后会自动把容器内最近的事件流导出到 `shot_plots/`，
射门数据仍由策略自己写入 agent 日志目录（见上一节），两者可对照分析。

## 实现要点（踩过的坑）

| 问题 | 处理 |
|---|---|
| 38383 只在容器内监听 | 所有 HTTP 调用都走 `docker exec <容器> curl` |
| runner 路径随版本变化 | 同时探测 `/usr/local/booster_agent/...` 和 `/tmp/booster_agent_deploy/...` |
| 旧 `ros2 launch` 父进程残留导致新 agent 起不来 | 只按 `cgroup.kill` + `run.pid` + 精确的 `python3 run.py ... --teams` 命令行清理，最后清 `ros2 launch`/`pyagent`（保留系统守护进程与默认 demo agent） |
| **绝不能 `pkill -f football3v3`** | 容器里跑着**同名**的仿真主进程，`-f` 会匹配到它并 SIGKILL，Studio 立刻报 `Simulator process terminated by SIGKILL (exit code 137)`、虚拟机器人直接死掉。这个坑已经踩过并修掉 |
| 手动 `docker start` 会被停 | 脚本检测到容器未运行就提示去 Studio 启动，不硬试 |
| 容器重建后栈丢失 | `--check` 会明确报「找不到 run.py，请点一次运行按钮」 |

## 关于 VmmemWSL 占用高

无头跑完后如果发现 Windows 里 `VmmemWSL` 进程 CPU/内存很高，**不是无头脚本残留**：

- `VmmemWSL` 是 **Docker Desktop 的 WSL2 虚拟机**，所有容器都跑在里面。
- 占用主要来自 `flotk-k1` 容器里的 `booster-physics`（MuJoCo 物理仿真主进程，
  约 1 核 + 1.5 GB）和配套的 `bs-ext-*` 感知/发布进程——这些**属于仿真容器本身**，
  它一启动就以实时速率跑物理步进，与是否有比赛无关。

确认无头脚本已清理干净（应该查不到 `run.py` / `supervisor.py` / `pyagent`）：

```bash
docker exec flotk-k1 ps -eo args | grep -E "run.py|supervisor|pyagent" | grep -v grep
```

想彻底降下来就**在 Studio 里停掉虚拟机器人容器**（或 `docker stop flotk-k1`，
但下次用之前要回 Studio 重新启动）。脚本收尾时只会清掉 runner 和历史沙箱目录，
不会去碰仿真容器本身。

# 实时监测比赛（看比分 / 进球 / 出界 / 犯规）

`tools/watch_match.py` 在终端里实时显示比赛：底部是滚动的状态栏（比分、剩余时间、
比赛状态、当前定位球），上方按时间顺序追加关键事件：

```
监测中：容器 flotk-k1  事件日志 .../events.jsonl
从第 552 行开始监听事件；按 Ctrl+C 退出
------------------------------------------------------------------------------
[10:00] > 比赛开始  0:0
[09:00] - 界外球：由 对方 开出
[08:32] [GOAL] 进球！对方  比分 0:1  (球越过球门线)
[07:00] [PEN] 判罚：对方 robot6  站位违规 30s  防守方干扰定位球
       \ Defender away:3 touched the ball before the kicking side...
[06:10] [GOAL] 进球！我方  比分 1:1  (球越过球门线)
[03:47] < 界外球重罚：对方  -  定位球出界，重罚  比分 1:1
[02:47] X 进球无效：对方  -  间接任意球未经过第二人触球  比分 1:1
[01:37] - 角球：由 我方 开出
[00:02] # 比赛结束  最终比分 1:1  (operator_finish)
```

底部状态栏每秒刷新（覆盖重写，不会刷屏）：

```
比分 2:1  |  剩余 06:12  |  进行中  |  角球  |  (我方开)  |  倒计时 41s
```

## 用法

```bash
# 只看不跑：比赛已经由 Studio 或 headless_match.py 跑起来时，附加一个监视器
python tools/watch_match.py

# 一边开赛一边监测（推荐，等价于 headless_match.py + 监视器）
python tools/watch_match.py --run

# 指定双方 / 容器 / 刷新间隔 / 安全阀
python tools/watch_match.py --run --max-seconds 600 --interval 2
python tools/watch_match.py --run --teams com.example.test1 com.booster.default3v3ai
python tools/watch_match.py --container flotk-k1

# 回放历史比赛（从 events.jsonl 第 1 行开始）
python tools/watch_match.py --from-start --interval 0.05
```

`--run` 模式下 Ctrl+C 会先 `POST /match/end` 再清理 runner，不会弄坏仿真容器。

## 显示哪些事件

| 事件 | 显示 |
|---|---|
| 进球 | `[GOAL] 进球！我方/对方  比分 x:y` |
| 进球无效 | `X 进球无效：…`（含原因，如间接任意球未过第二人） |
| 出界 | 界外球 / 角球 / 球门球，标注边线或底线出界、由哪方开出 |
| 定位球重罚 | `↻ xx球重罚：…` |
| 罚下 / 判罚 | `[PEN] 判罚：我方 robot2 站位违规 30s` + 裁判英文原句 |
| 判罚结束 | `+ 判罚结束：robot2 回到场上` |
| 比赛停滞 | `⚠ 比赛停滞：长时间无机器人触球（裁判坠球重新开始）` |
| 开始 / 结束 | `> 比赛开始` / `# 比赛结束  最终比分` |

`ball_touch`、`state_changed` 这类高频噪声事件会被自动过滤（一场比赛约过滤 450+ 条）。

## 实现要点

- **比分/状态**：轮询容器内 `GET /status`（38383 只在容器内监听，走 `docker exec curl`）。
- **事件流**：记录 `events.jsonl` 的起始行号，之后只 `tail -n +<行号+1>` 读新增行。
- **时间戳**：用事件自带的 `timing.timeRemaining`；**不能用 `simTime`**——那是仿真累计
  时钟，多场比赛后已经是几千秒，直接相减会全部显示 `[00:00]`。
- **中文符号兼容**：Windows 控制台是 GBK，无法编码 ⚽▶🟨 这类字符，会直接
  `UnicodeEncodeError` 把监测循环打崩。脚本会先尝试切 UTF-8，失败则自动降级为
  `[GOAL]`、`>`、`[PEN]` 等 ASCII 替代。
- **去重**：`global_game_stuck` 与紧随其后的 `dropped_ball` 是同一事件的两半，
  只报一次；因犯规导致的重罚由 `penalty` 事件说明，不再重复打印。

# References
[BoosterOS Developer API Document](https://booster.feishu.cn/wiki/Fjj9wJS4OivUSaksW2HctpVonTh)
[Booster Agent Developer Guide](https://itq6ucn0mk.feishu.cn/wiki/J0FywI2CdinfU0kKLKycNiqfnwc?from=from_copylink)