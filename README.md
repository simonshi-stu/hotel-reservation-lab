# 酒店分房实验台

[![CI](https://github.com/simonshi-stu/hotel-reservation-lab/actions/workflows/ci.yml/badge.svg)](https://github.com/simonshi-stu/hotel-reservation-lab/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)

一个可在本机运行的酒店分房与 SQLite 事务演示。使用合成数据比较「严格房型」「允许升级」「保护库存升级」三种策略，并展示预订、取消、幂等重试、故障回滚和旧轮次结果核实。

在此之上补了酒店运营中常见的麻烦：改期失败要保住原房、阶梯取消费、夜审 no-show、OTA 配额与重复乱序的渠道消息，以及多个服务进程共用一个数据库时的 `Idempotency-Key` 幂等，并附多进程压测，详见[真实运营场景](docs/REAL-WORLD-OPERATIONS.md)。

**仅用于学习和实验，不连接真实酒店库存，不处理真实客人信息或支付。**

## 快速启动

需要 Python 3.10+，无需安装第三方 Python 包或数据库服务。在项目根目录运行：

```bash
python -m hotel_demo.server --port 8019
```

在同一台电脑的现代浏览器打开 http://127.0.0.1:8019/ ，按 Ctrl+C 停止服务。不要直接打开 HTML 文件。

页面包含 8 间模拟客房、10 晚库存、儿童与床型限制、婴儿床和加床资源。三种策略使用独立库存。可先点击「填入带婴儿示例」并预订，再尝试原请求键重放、取消或故障注入，观察事务回执与库存变化。

![完成一笔带婴儿示例预订后的页面](docs/screenshot.png)

上图是在新的空数据目录中点击「填入带婴儿示例」并预订后的页面：S101 被占用 3 晚，事务回执显示提交成功，独立对账通过。

默认数据写入 `.hotel-demo-state/`，重启后保留。「新开一轮」创建新库存并归档旧轮次，不删除旧数据库。可用 `--state-dir <专用新目录>` 指定存储位置，勿指向生产数据。结果未确认时，应保留原请求键核实，避免另建重复订单。

## 测试

Python 测试包括分房规则、SQLite 持久化、HTTP 接口和跨轮次恢复核实：

```bash
python -m unittest discover -s tests -v
python scripts/sqlite_demo.py
python scripts/audit_invariants.py
python scripts/audit_sqlite.py
python scripts/audit_sqlite_crashes.py
python scripts/audit_sqlite_state_machine.py
python scripts/load_hotel.py
```

`load_hotel.py` 启动 3 个 API 进程共用一个临时数据库，跑抢房、重试风暴、OTA 消息风暴和多实例夜审，最后核对数据。2026-12-14 本机结果：300 位客人抢 38 间房，38 间订满、没有重复占房；同一个请求发 300 次只生成 1 个订单；442 条重复乱序的渠道消息让 60 个订单都停在最后一个版本；3 个进程同时夜审，38 个 no-show 各收一次费。完整输出见 [docs/evidence/load-hotel.json](docs/evidence/load-hotel.json)。

可选的前端逻辑测试需要 Node.js 18+，启动演示不需要 Node：

```bash
node --check hotel_demo/static/app.js
node scripts/test_demo_client.js
```

前端测试使用模拟 DOM 和 HTTP 响应，不等同于真实浏览器验收。另附 `scripts/test_recovery_browser.py`，需要单独安装 Playwright 和 Chromium，并通过 `CHROMIUM_PATH` 指定 Chromium 可执行文件；它不属于默认测试，未完成跨浏览器验收。

批量比较三种分房策略：

```bash
python -m hotel_sim --input data/week.json --output results/week.json
```

用 `data/week.json`（75 笔合成请求、77 个可用房晚）实际运行上面的命令和 `python -B -m hotel_sim.replay --input data/week.json --output <新文件>`，两者给出的汇总相同：

| 指标 | 严格房型 | 允许升级 | 保护库存升级 |
| --- | ---: | ---: | ---: |
| 接受订单 | 26 | 27 | 27 |
| 拒绝订单 | 49 | 48 | 48 |
| 其中升级入住 | 0 | 6 | 4 |
| 售出房晚 | 43 | 47 | 44 |
| 入住率（售出 / 77） | 55.8% | 61.0% | 57.1% |
| 模拟升级成本（元） | 0 | 1,860 | 960 |
| 拒绝原因：同一间房无法覆盖整段入住 | 36 | 39 | 38 |
| 拒绝原因：床型不符 | 24 | 30 | 31 |
| 拒绝原因：人数或儿童条件不满足 | 13 | 12 | 13 |
| 拒绝原因：婴儿床或加床不足 | 0 | 3 | 0 |
| 拒绝原因：超出升级成本上限 | 0 | 2 | 9 |
| 拒绝原因：触及保护库存 | 0 | 0 | 9 |

阅读方式：前几行比较接受量和房晚，拒绝原因是对每笔被拒请求的候选房间检查结果，一笔请求可同时计入多个原因，所以各原因相加大于拒绝订单数。工具不输出房费收入，因此表中没有收入一列；升级成本只是模拟参数，不是实际支出。

部分审计脚本将报告写入 `results/`；生成结果和数据库不纳入源码仓库。

## 运营 API（多进程）

`hotel_api` 是另一个 HTTP 服务：没有进程内锁，所有写操作都是 SQLite `BEGIN IMMEDIATE` 事务，可以几个进程共用同一个数据库文件。写接口必须带 `Idempotency-Key`，同一个键处理中返回 409 和 `Retry-After`，处理完重放原响应。

```bash
HOTEL_API_KEY=local-only-key python -m hotel_api.server --db runs/hotel-api.db --port 8020
```

接口、费用规则和渠道消息规则见 [docs/REAL-WORLD-OPERATIONS.md](docs/REAL-WORLD-OPERATIONS.md)。

## 项目结构

- `hotel_demo/`：本机 HTTP 服务、恢复查询和原生 HTML/CSS/JavaScript 界面。
- `hotel_sim/`：分房引擎、SQLite 事务与命令行工具；`operations.py` 是改期、取消费、no-show、渠道配额和幂等键。
- `hotel_api/`：运营 HTTP API，可多进程共用一个数据库。
- `data/`：可复现的合成场景，字段口径见 [data/README.md](data/README.md)。
- `tests/`：Python 自动化测试。
- `scripts/`：数据生成、独立审计和前端检查。

## 使用边界

- 整段入住分配同一间实体房；入住日计入、离店日不计入。价格、儿童政策与需求量均为模拟参数。
- `hotel_demo` 的 Web 操作在单个服务进程内串行执行，同一数据目录不要同时运行多个演示服务或 CLI 写入。多进程场景请用 `hotel_api`。
- SQLite 并发与故障测试不能证明 PostgreSQL、真实酒店流量或生产性能。
- 默认只监听本机。没有登录、权限管理、TLS 或支付；渠道消息是本地模拟格式，不对接真实 OTA；Python 标准库 HTTP 服务不适合公网生产部署。不要开放到公共网络，也不要输入真实客人数据。
- 旧轮次查询只读取原记录，不自动补单或修库。未找到记录不能证明请求从未执行；缺失或损坏数据库仍须保留未确认状态。

## 逐日保护库存与确定性回放

新增 `python -B -m hotel_sim.replay --input data/week.json --output results/week-replay.json`。
支持按高档房型和日期设置保护数量，记录有效输入哈希、逐单决定及每日资源变化，不读写已有预订数据库。
详见 [回放使用说明与已运行证据](docs/POLICY-REPLAY.md)。
