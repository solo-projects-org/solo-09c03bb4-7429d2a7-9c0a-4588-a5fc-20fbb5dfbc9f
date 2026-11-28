# 河段防汛日报 API（FastAPI + SQLite）

防汛日报里，**巡查队没交单的小时绝不能记成零险情**。本服务按「河段 + UTC 日」管理：

- **应报表**：整日一份、递增版号；为每个小时（0–23 UTC）指定至少一支负责队伍，可整日更正。
- **各队报单**：每队每日整份报送、递增版号；逐小时给险情号与等级。
  - 小时键存在且为 `[]` → **零报**（该队确认无险情）；
  - 小时键缺失（漏填）或该队无任何报单 → **缺报**。
- **逐小时采信规则**：只取该小时每支负责队伍的**最新版**报单；
  - 同号同级跨队重复 → 只算一次；
  - 同号等级不一致 → 列为冲突号；
  - 有缺报或冲突的小时：`danger_count = null`，只给 `missing_teams` 与 `conflict_numbers`，**不沿用任何旧险情数**。

应报表/报单写入后，在**同一个 SQLite 事务**内增量重算受影响小时并更新物化结果表；
**查日报只读物化表，不重扫报单**（有 SQL 追踪测试佐证）。

写入路径另维护一张**汇算加速表** `hourly_team_state`（当前负责「小时 × 队伍」对
其最新版报单在该小时的消化结果：去重排序的 `(险情号, 等级)` 对 + 缺报标记）：

- **改报**：只读提交队伍自己的原始报单（版号校验 + 差异比对所需），
  只更新本队状态行；重算只读加速表，**不重读其他负责队的整日报单**。
- **换队**：只读该小时**新增队伍**的原始报单（立即采信其此前交的最新版），
  撤下队伍直接删状态行，未变动的队伍零读取。
- 加速表与单据新版、日报结果在**同一事务**生效；写失败整体回滚，查询与下次
  汇算仍以旧状态为准。已有 SQLite 库升级后自动建表，首个写入事务内一次性
  补建加速数据，**无需重报**。

---

## 1. Docker Compose 启动（推荐）

```bash
docker compose up --build
# 服务监听 http://localhost:8000 ，交互文档 http://localhost:8000/docs
```

SQLite 文件位于容器卷 `flood-data` 的 `/data/flood.db`（可用环境变量
`FLOOD_DB_PATH` 覆盖），重启不丢数据。

健康检查：

```bash
curl http://localhost:8000/healthz      # {"status":"ok"}
```

## 2. 不用 Docker 的本地运行

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
FLOOD_DB_PATH=data/flood.db uvicorn app.main:app --reload --port 8000
# 或：python main.py ；或：uvicorn main:app
```

跑自动化自测（56 个用例，覆盖全部业务规则）：

```bash
pip install -r requirements-dev.txt
pytest
```

## 3. 直接试跑的 API 请求

三种方式，均为开箱即用：

1. **`requests.http`**（仓库根目录）：VS Code REST Client / JetBrains HTTP Client
   可逐条 “Send Request”，含完整场景与中文示例。
2. **curl 演示脚本**：
   ```bash
   bash scripts/demo.sh                 # 默认 http://127.0.0.1:8000
   ```
3. **零依赖端到端断言脚本**（仅用 Python 标准库，可反复运行，河段号带时间戳）：
   ```bash
   python3 scripts/smoke_test.py --base-url http://127.0.0.1:8000
   ```

最短 curl 流程：

```bash
B=http://localhost:8000/api/sections/demo/days/2026-07-15

# 应报表：兜底一队；8 时一队+二队
curl -X PUT $B/obligation -H 'Content-Type: application/json' -d '{
  "version": 1, "default_teams": ["team-1"],
  "hours": {"8": ["team-1", "team-2"]}
}'

# team-1：全天显式零报，8 时报 X-8/2
curl -X PUT $B/reports/team-1 -H 'Content-Type: application/json' -d '{
  "version": 1, "empty_hours": "all",
  "hours": {"8": [{"number": "X-8", "level": 2}]}
}'

# 日报：此时 8 时二队未交单 -> status=missing, danger_count=null（不是 0）
curl $B/daily-report | python3 -m json.tool
```

### 改报与换队示例

```bash
B=http://localhost:8000/api/sections/demo/days/2026-07-15

# 改报：team-1 只改 8 时（v2）。汇算只读 team-1 自己的原始报单，
# 只重算 8 时；其他负责队的整日报单不重读。
curl -X PUT $B/reports/team-1 -H 'Content-Type: application/json' -d '{
  "version": 2, "empty_hours": "all",
  "hours": {"8": [{"number": "X-8", "level": 3}]}
}'
# 响应里 recomputed_hours == [8]

# 换队：8 时负责队改为 team-1 + team-2（应报表 v2）。
# 汇算只读新上的 team-2 此前交的最新版报单；撤下/未动的队伍零读取。
curl -X PUT $B/obligation -H 'Content-Type: application/json' -d '{
  "version": 2, "default_teams": ["team-1"],
  "hours": {"8": ["team-1", "team-2"]}
}'
# 响应里 recomputed_hours == [8]；若 team-2 此前最新版与 team-1 等级不一致，
# 该小时立即变为 conflict 并列出 conflict_numbers。

curl $B/hours/8 | python3 -m json.tool
```

更完整的「换队后立即采信新负责队最新版 → 改报解除冲突 → 撤人后同号同级仍继续算」
链路见 `requests.http` 第 12–15 节（可逐条发送）。

---

## 4. API 一览

主路径（REST 嵌套风格）：

| 方法 | 路径 | 说明 |
|---|---|---|
| `PUT/POST` | `/api/sections/{section}/days/{day}/obligation` | 提交应报表新版（整日） |
| `GET` | `/api/sections/{section}/days/{day}/obligation` | 取最新应报表 |
| `PUT/POST` | `/api/sections/{section}/days/{day}/reports/{team}` | 提交某队整日新版报单 |
| `GET` | `/api/sections/{section}/days/{day}/reports/{team}?all=true` | 取最新报单 / 全部版本 |
| `GET` | `/api/sections/{section}/days/{day}/daily-report[?hour=H]` | **查日报（不重扫报单）** |
| `GET` | `/api/sections/{section}/days/{day}/hours/{hour}` | 查单个小时结果 |
| `GET` | `/healthz` `/docs` | 健康检查 / Swagger |

等价的扁平/别名风格（query 或 body 给 `section`、`day`/`date`、`team`）：

```text
PUT/POST /api/obligations | /api/obligation
PUT/POST /api/reports     | /api/report
GET      /api/daily-report?section=...&day=...
GET      /api/hour?section=...&day=...&hour=8
GET      /api/reports?section=...&day=...&team=...
```

`day` 为 UTC 日 `YYYY-MM-DD`（也容忍 `2026-7-1`、ISO 时间串、`today`）；
`hour` 为 UTC 0–23，也接受 `"8时"`、`"08:00"`。中文河段/队伍/字段名同样可用。

### 请求体要点

应报表（`default_teams` 可作为未单列小时的兜底；不用兜底则 24 小时都要列，每小时 ≥1 队）：

```json
{
  "version": 1,
  "default_teams": ["team-1"],
  "hours": { "8": ["team-1", "team-2"], "9": ["team-2"] }
}
```

报单（`empty_hours: "all"` 是「其余小时全部显式为 `[]`」的简写，不是缺填）：

```json
{
  "version": 1,
  "empty_hours": "all",
  "hours": {
    "8": [{"number": "X-8", "level": 2}],
    "9": []
  }
}
```

- `version` 必须比该聚合（应报表按 河段+日；报单按 河段+日+队）当前最新版**严格递增**，
  否则 `409 version_conflict`；不传则服务端自增。
- 字段名兼容常见别名：险情号支持 `number/danger_number/id/danger_id/code/险情号/编号`，
  等级支持 `level/grade/severity/等级/级别`，标识支持 `day/date` 等；
  也接受 `[{"hour": 8, "dangers": [...]}]` 列表式、`{"8": {"X1": 2}}` 号级映射等写法。

### 小时结果结构

```json
{
  "hour": 10,
  "status": "conflict",          // ok | missing | conflict | missing_and_conflict
  "ok": false,
  "has_missing": false,
  "has_conflict": true,
  "danger_count": null,          // 异常小时恒为 null；正常小时为去重后的险情数
  "count": null,
  "dangers": [],                 // 仅 ok 小时给出
  "missing_teams": [],
  "conflict_numbers": ["X-10"],
  "conflicts": ["X-10"],
  "conflict_details": [{"number": "X-10", "levels": ["2", "3"]}]
}
```

日报顶层另含 `summary`（ok/零报/缺报/冲突小时数、险情总数）与
`hours`（24 项有序数组）、`hours_by_hour`（按小时键的对象）。

---

## 5. 设计与需求对照

| 需求 | 实现 |
|---|---|
| 没交单 ≠ 零险情 | 无最新报单 / 缺小时键 ⇒ `status=missing`、`danger_count=null`、列 `missing_teams`；只有显式 `[]` 才得 0 |
| 只采负责队最新报单 | `report_versions` 按 `(section,day,team,version)` 存全版本，计算只取 `MAX(version)`；应报表决定负责队 |
| 同号同级一次 / 等级冲突列号 | `app/core.py` 按号归组等级集合：单一等级（含跨队 `2`/`"2"` 归一）计一次；>1 等级进 `conflict_numbers` |
| 缺报/冲突不沿用旧数 | 重算用 `INSERT ... ON CONFLICT DO UPDATE` **整体覆盖** `result_json/count/status`，异常小时 count 写 NULL |
| 递增版号受理 | 事务内读最新版号 → 校验 `provided > latest`，冲突返回 409；主键兜底并发 |
| 只重算有变小时 | 应报表比对各小时负责队集合；报单比对该队每小时内容指纹（顺序无关，且区分「漏填哨兵」与 `[]`）；响应回显 `recomputed_hours` |
| 改报只读该队原始报单 | 报单写入只 SELECT 本队最新版（1 次）；重算只读加速表 `hourly_team_state`，不碰其他队报单（SQL 追踪测试：5 支负责队时改报仍只有 1 次报单 SELECT） |
| 换队只读增/撤队报单 | 应报表换队时按小时比对新旧负责队集合：新增队伍各 SELECT 1 次最新版补建状态行，撤下队伍只删状态行（0 次报单读取），未变动队伍零读取 |
| 换队即采新队最新版 | 新负责队补建状态行时取其 `MAX(version)` 报单在该小时的消化结果，同事务参与重算 |
| 同号同级持续参与 | 重算合并当前全部负责队状态行：只要仍有负责队报同号同级即计一次；冲突解除后按原口径恢复计数；仍缺报的小时 `danger_count=null` |
| 更正与日报同时生效、失败保留原状 | 写新版 + 加速表维护 + 重算 + 读新日报在 `BEGIN IMMEDIATE` 同一事务，异常 `ROLLBACK`（有 monkeypatch 故障注入测试，含加速表回滚断言） |
| 老库升级免重报 | `hourly_team_state` 随 schema 自动创建；首个写入事务发现加速表为空时按现行应报表一次性补建（同事务），之后回到稳态增量路径 |
| 查日报不重扫报单 | 读路径仅 `SELECT hourly_result / obligation_versions`；测试用 SQLite trace 断言 SQL 不出现 `report_versions` |
| 查日报快 | 每 河段+日 固定 24 行物化结果，与报单版本数量无关 |

### 目录

```text
app/
  main.py           # FastAPI 工厂、CORS、/ 与 /healthz
  api.py            # 路由 + 多种路径别名
  normalization.py  # 宽容输入解析/校验 -> 规范结构
  core.py           # 纯领域逻辑：指纹、增量差异、去重/冲突/缺报判定
  service.py        # 用例 + SQLite 事务 + 加速表/物化读写
  db.py             # 连接、schema（含 hourly_team_state 加速表）、事务
  errors.py         # 404/409/422 统一错误体
scripts/smoke_test.py, scripts/demo.sh
requests.http
tests/              # 66 个 pytest 用例
Dockerfile, docker-compose.yml, requirements*.txt
```

---

## 6. 实测结果

在本仓库开发环境（Python 3.11，按 `requirements-dev.txt` 锁定依赖）实测：

- `pytest`：**66 passed**，覆盖缺报≠零、零报/漏填、只采最新、跨队去重、
  等级冲突、缺报+冲突并存、版号 409、增量重算集合、更正不沿用旧数、
  故障注入回滚（含加速表回滚）、查日报 SQL 不碰报单表、UTC 日/河段隔离、
  中文与别名路径，以及本次新增的：
  - 改报时 `report_versions` 仅 1 次 SELECT（本队），与负责队数量无关；
  - 换队时仅新增队伍各 1 次 SELECT，纯撤人 0 次；
  - 换队即采新负责队此前交的最新版、同号同级持续参与、冲突解除恢复计数；
  - 老库（无加速表）升级后查询照旧、首个写入事务补建加速表且结果正确。
- 真实 `uvicorn` 进程 + 文件 SQLite：`scripts/smoke_test.py`
  **23 项端到端断言全部通过**；`scripts/demo.sh` 的 3/8/9/10/11 时结果、
  `recomputed=[5]`/`[10]`/`[8]`、换队后 10 时 `ok/1`、409 均符合预期。
- 杀掉进程用同一 SQLite 文件重启后，日报数据仍在（持久化验证通过）；
  手工删除加速表模拟老库后重启：查询无需重报、首次写入即补建加速表
  （补建行数与应报表负责队格子数一致）。
- `docker-compose.yml` YAML 解析通过，healthcheck 命令在等价环境退出码 0。

## 7. 未完成项 / 限制（如实说明）

- 当前沙箱内**没有 docker / compose / podman 守护进程**，因此
  `docker compose up --build` 未能在本机真实构建运行；已用同版本
  Python 3.11 + 锁定依赖 + 真实 uvicorn/SQLite 完成等价运行验证，
  Compose 文件仅通过 YAML 与命令检查。首次在有 Docker 的机器上构建时，
  需联网拉取 `python:3.11-slim` 与 pip 包。
- 老库升级后的**首个写入事务**会为该 河段+日 一次性补建加速表
  （读取当日全部负责队的最新报单各一次）；这是一次性迁移成本，
  之后所有写入都走增量路径。补建与触发它的写入在同一事务，失败一起回滚。
- 未做鉴权/多租户/限流；按题设是内部日报 API。SQLite 写事务已串行化，
  Compose 默认单 uvicorn 进程；若要多 worker/多实例，建议换 Postgres。
- 未保留日报的历史快照版本（只保留应报表与报单的全版本，以及当前物化结果）；
  题目未要求日报本身的历史版本查询。
