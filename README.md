# 暗房分格试条计时器

晒一张分格试条时，摄影师要知道哪几格该一起盖住。本应用是一个 Flask + SQLite
的计时网页：开晒前给 2～8 格分别填目标秒数，开晒后记录开灯 / 关灯和每格的
露出 / 盖住，服务器按**受理时刻**把时间线切段，只有「灯亮且该格露出」的
时间段才计入曝光，并提示下一次该一起盖上哪几格。

计时页同时带**冲洗排单**：两盘（显影盘、停显盘）一次各只泡一条，显影结束
立刻移入停显盘；逐条录入条号、两盘浸泡时长、最早可入显影与最晚须离停显的
时刻（最多 6 条，时刻为自本批开始的整秒），按当前秒排出使整批最早结束的
方案；入显影后登记实际入盘秒数，固定该条两盘占用并给其余试条重排，排不开
则撤下旧排单并提示无解，已登记时刻保留，刷新 / 重启后可接着排这一批。

## 功能清单（对应需求）

| 需求 | 实现 |
| --- | --- |
| 开晒前给 2～8 格填目标秒数 | `POST /api/strip`，校验格数 2～8、秒数为正 |
| 记开灯、关灯；勾选遮板后露出的格（也可盖回） | `POST /api/events`，op = `light_on/light_off/uncover/cover` |
| 不同标签页交错提交，按服务器受理时刻分段 | 写事务内取 `time.time()`，进程内写锁 + SQLite 事务串行化；事件按 `(server_ts, id)` 排序后重放 |
| 只有灯亮且露出的格才累计曝光 | `app/exposure.py` 分段扫描，黑暗段与盖住段均不计 |
| 同一次操作重发只记一次，即使后来已有新操作 | 每次操作带 `client_token`，库内 UNIQUE；重发直接回原记录（`duplicate: true`），不插入、不改时间 |
| 逐格显示已曝时长 | `GET /api/state` 现算每格已曝 / 剩余 / 多曝，页面每秒刷新并本地平滑倒计时 |
| 找出仍在曝光且未达标格中最先到点的整组，显示多久后一起盖 | `next_cover()`：剩余时间最短者成组，同剩余时间的格一起提示 |
| 到点未盖照常累计，标出多曝时长 | 末段开口区间继续累计，`over_seconds = max(0, 已曝-目标)`，页面红色标出 |
| 关页、刷新、服务重启后接着算 | 全部状态由 SQLite 事件流重放得到，无内存快照；刷新即重新拉取，重启打开同一库文件即可恢复灯/遮板状态 |
| Docker Compose 启动 | `docker compose up --build`，数据放命名卷 `strip-data`（容器内 `/data/strip.db`） |

### 冲洗排单（计时页同页卡片）

| 需求 | 实现 |
| --- | --- |
| 每盘一次只放一条，显影结束立即移入停显盘 | 一条试条固定为显影 `[t, t+dev)`、停显 `[t+dev, t+dev+stop)` 两个半开区间，两盘分别做互斥校验，首尾相接不算冲突 |
| 逐条填条号、两盘泡多久、最早入显影 / 最晚离停显，最多 6 条 | `POST /api/develop/strips`，时长正整数、时刻非负整数、条号唯一，超 6 条 / 自身时限排不开直接 400 |
| 填当前秒数，未入盘试条排在当前或之后，满足时限，整批最早结束 | `POST /api/develop/plan`；`app/developing.py` 枚举全部入盘顺序（≤6! = 720），每顺序贪心取最早可行时刻，选 makespan 最小者（平局按入参顺序时刻元组字典序，结果确定可复现） |
| 排单列出入盘、换盘、离盘时刻 | 每条返回 `enter_dev / enter_stop / leave_stop` 三个整秒时刻，网页表格三列展示 |
| 入显影后登记实际入盘秒数，固定两盘占用，再给未入盘试条重排 | `POST /api/develop/strips/<id>/register`：校验时限与两盘冲突后写入 `actual_enter`，以该秒为新当前秒自动重排其余试条 |
| 整批排不开提示无解，撤下旧排单，保留已登记入盘时刻 | 重排无解时清空 `dev_schedule`、`feasible=0`，网页红色横幅提示；已登记行的时刻原样保留 |
| 刷新后接着排这一批 | 试条、登记时刻、排单结果、当前秒全部落 SQLite，`GET /api/state` 一并返回；同库重建应用对象（重启）后数据不丢、可继续录入 / 重排 |

## 目录结构

```
app/
  exposure.py      # 分段曝光纯逻辑（无框架依赖，可单测）
  developing.py    # 冲洗排单纯逻辑：排列枚举 + 最早可行放置（可单测）
  db.py            # SQLite 连接、建表、写锁
  server.py        # Flask 路由：设置 / 幂等上报 / 排单 / 状态现算
  templates/index.html
  static/app.js    # 原生 JS：令牌生成、轮询、平滑倒计时、排单交互
  static/style.css
tests/             # unittest：51 个用例（曝光 + 排单算法 + 接口 + 并发 + 重启）
scripts/walkthrough.py        # 曝光功能端到端试走（真实 gunicorn + 真实时钟）
scripts/dev_walkthrough.py    # 排单功能端到端试走（HTTP 全流程，含入盘推迟重排、无解、重启）
scripts/web_e2e_playwright.js # 真实 Chromium 网页操作脚本（入盘推迟后的重排）
Dockerfile
docker-compose.yml
requirements.txt
```

## 运行

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据保存在命名卷 `strip-data` 里；`docker compose down` 不删卷，
`docker compose down -v` 才会清空试条数据。

### 本地直接跑（开发 / 测试）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
DB_PATH=./strip.db .venv/bin/gunicorn --workers 1 --threads 8 \
  'app:create_app()'

# 测试
.venv/bin/python -m unittest discover -s tests -v

# 端到端试走（默认端口 8011，可用 WALK_PORT 改）
.venv/bin/python scripts/walkthrough.py
```

> gunicorn 固定单 worker 多线程：写锁与 SQLite 都在同一进程内，
> 保证多标签页并发提交的受理顺序与入库顺序一致。

## HTTP 接口摘要

- `POST /api/strip` — `{"target_seconds": [60, 60, 120]}`，保存并重置试条
  （同时清空冲洗排单批次）
- `POST /api/events` — `{"op": "light_on", "client_token": "..."}`
  或 `{"op": "uncover", "cell_index": 0, "client_token": "..."}`；
  同 token 重发返回 `duplicate: true` 和原事件
- `POST /api/develop/strips` — 录入试条：
  `{"label": "A", "dev_seconds": 5, "stop_seconds": 3, "earliest": 0, "latest_leave": 50}`
- `DELETE /api/develop/strips/<id>` — 撤下**未入盘**试条（已登记返回 409）
- `POST /api/develop/plan` — `{"current_second": 12}`，按当前秒给未入盘试条重排；
  排不开仍返回 200，`developing.feasible=false` 且排单表清空
- `POST /api/develop/strips/<id>/register` — `{"actual_enter": 6}`，
  登记实际入盘秒数，固定两盘占用并自动重排其余试条
- `GET /api/state` — 灯态、逐格已曝/剩余/多曝、下一组盖板建议、完整流水，
  以及 `developing` 排单块（试条、入/换/离时刻、当前秒、feasible、makespan）
- `GET /` — 计时网页（含冲洗排单卡片）

## 实测结果（本环境）

- 单元 / 接口测试：`unittest` 共 **51 个用例，连续 3 轮全部通过**。
  - 原有 21 个曝光用例（分段规则、黑暗段不计、开口段累计、多曝标记、
    同到点成组、幂等重发、40 条并发无重复、应用对象重建恢复、重置清空）；
  - 新增 15 个排单纯逻辑用例（两盘互斥、停显争用推迟、时限窗口、
    当前秒下界、与独立逐秒参照实现比对的最早结束最优性、确定性平局、
    已登记固定占用绕行、无解判定、超 6 条拒绝）；
  - 新增 15 个排单接口用例（字段校验、条号唯一 / 上限 6、排单三时刻、
    当前秒推迟、**入盘推迟后登记并自动重排**、登记冲突 / 超时拒绝、
    无解撤单保留登记、撤下后恢复可行、刷新与重启续排、重置清空）。
- 排单端到端试走 `scripts/dev_walkthrough.py`：真实 gunicorn + HTTP，
  7 个场景全部 PASS（录入校验、当前秒 0 最早结束方案与两盘互斥、
  入盘推迟第 3 秒登记后的重排、二次登记再重排、无解撤单保留登记、
  刷新一致、同库重建应用对象后接着排）。
- 网页端到端 `scripts/web_e2e_playwright.js`：真实 Chromium（headless）
  操作页面，**17 项检查全部通过**，覆盖网页录入与前端校验、当前秒重排、
  prompt 登记一个晚于原排单的实际入盘秒数后该行固定为已登记、
  其余试条自动重排且两盘互不重叠、刷新后接着排、无解红色横幅与撤单保留、
  全程无页面 JS 错误。

### 环境限制（如实说明）

本沙箱没有安装 Docker，且禁止向子进程发送信号（无法 kill 已起的服务），
因此 **`docker compose` 未能在此环境实际构建运行**；已做的替代验证：

- Compose YAML 与 Dockerfile 保持不变，排单新代码只用 Python 标准库
  （`dataclasses` / `itertools`），`requirements.txt` 无需改动；
- 容器启动命令 `gunicorn ... 'app:create_app()'` 在宿主机用同一命令、
  同一镜像入口原样跑通（端口 8011/8012/8013 上的真实 gunicorn 实例）；
- 沙箱无系统包权限且无浏览器，Chromium 由 Playwright 下载后，
  再把 bookworm 依赖包（libnss3、libgbm1 等 16 个 .deb）解包到本地目录、
  以 `LD_LIBRARY_PATH` 加载运行，未改动任何系统目录；
- 重启环节因信号限制改为「同一 SQLite 文件新建无内存状态的应用对象」，
  与进程重启走相同的建连 + 重放路径，并有单测
  `test_state_survives_app_rebuild` 与试走脚本第 7 步覆盖。

## 未完成 / 取舍

- 未做用户登录与多试条管理：一个数据库只保存一张试条（需求如此），
  重置即清空重来；冲洗排单同样是单批次（最多 6 条），随重置一起清空。
- 前端倒计时为本地时钟平滑显示，记账一律以服务器受理时刻为准；
  浏览器时钟偏差只影响显示，不影响累计结果。
- 冲洗排单的「当前秒」是由人工填写的本批相对整秒，不与墙上时钟绑定；
  登记实际入盘后以该秒作为后续重排的当前秒，符合暗房按批次计时的用法。
- 排单算法用排列枚举（最多 720 个顺序）+ 逐秒最早可行放置，
  规模上限 6 条下耗时毫秒级；未针对更大规模做剪枝或 CP-SAT 之类的求解器。
- 没有 WebSocket / SSE 推送，前端每秒轮询一次；暗房单用户场景足够。
- 时间戳用服务器单调墙上时钟（`time.time()`），未处理运行中人工改系统时钟
  的极端情况。
