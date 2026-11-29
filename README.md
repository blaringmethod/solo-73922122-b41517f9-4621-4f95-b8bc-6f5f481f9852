# 暗房分格试条计时器

晒一张分格试条时，摄影师要知道哪几格该一起盖住。本应用是一个 Flask + SQLite
的计时网页：开晒前给 2～8 格分别填目标秒数，开晒后记录开灯 / 关灯和每格的
露出 / 盖住，服务器按**受理时刻**把时间线切段，只有「灯亮且该格露出」的
时间段才计入曝光，并提示下一次该一起盖上哪几格。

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

## 目录结构

```
app/
  exposure.py      # 分段曝光纯逻辑（无框架依赖，可单测）
  db.py            # SQLite 连接、建表、写锁
  server.py        # Flask 路由：设置 / 幂等上报 / 状态现算
  templates/index.html
  static/app.js    # 原生 JS：令牌生成、轮询、平滑倒计时
  static/style.css
tests/             # unittest：21 个用例（纯逻辑 + 接口 + 并发 + 重启）
scripts/walkthrough.py  # 端到端试走（真实 gunicorn + 真实时钟）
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
- `POST /api/events` — `{"op": "light_on", "client_token": "..."}`
  或 `{"op": "uncover", "cell_index": 0, "client_token": "..."}`；
  同 token 重发返回 `duplicate: true` 和原事件
- `GET /api/state` — 灯态、逐格已曝/剩余/多曝、下一组盖板建议、完整流水
- `GET /` — 计时网页

## 实测结果（本环境）

- 单元 / 接口测试：`unittest` 共 **21 个用例，连续 3 轮全部通过**。
  覆盖分段规则、黑暗段不计、开口段继续累计、多曝标记、同到点成组、
  幂等重发（中间插入新操作后仍只记一次）、40 条并发事件无重复入账、
  应用对象重建后的恢复与续算、重置清空。
- 端到端试走 `scripts/walkthrough.py`：真实 gunicorn 服务 + 真实时钟，
  8 个场景全部 PASS（页面与 2～8 格校验、两标签页交错分段、黑暗段不累计、
  幂等重发、盖板建议、到点未盖多曝、刷新一致、SQLite 落盘与重启续算）。

### 环境限制（如实说明）

本沙箱没有安装 Docker，且禁止向子进程发送信号，因此 **`docker compose`
未能在此环境实际构建运行**；已做的替代验证：

- Compose YAML 与 Dockerfile 做了静态校验，固定版本
  （Flask 3.1.3 / gunicorn 23.0.0）已确认可从 PyPI 下载；
- 容器启动命令 `gunicorn ... 'app:create_app()'` 在宿主机 venv 中
  原样跑通（试走脚本即以此方式起服务）；
- 重启环节因信号限制改为「同一 SQLite 文件新建无内存状态的应用对象」，
  与进程重启走相同的建连 + 事件重放路径，并有单测
  `test_state_survives_app_restart_and_refresh` 覆盖。

## 未完成 / 取舍

- 未做用户登录与多试条管理：一个数据库只保存一张试条（需求如此），
  重置即清空重来。
- 前端倒计时为本地时钟平滑显示，记账一律以服务器受理时刻为准；
  浏览器时钟偏差只影响显示，不影响累计结果。
- 没有 WebSocket / SSE 推送，前端每秒轮询一次；暗房单用户场景足够。
- 时间戳用服务器单调墙上时钟（`time.time()`），未处理运行中人工改系统时钟
  的极端情况。
