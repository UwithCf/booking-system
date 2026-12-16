# 自习室 / 实验室预约系统

[![GitHub](https://img.shields.io/badge/GitHub-UwithCf%2Fbooking--system-181717?logo=github)](https://github.com/UwithCf/booking-system)
[![Gitee](https://img.shields.io/badge/Gitee-shi--yuanxiang%2Fbooking--system-C71D23?logo=gitee)](https://gitee.com/shi-yuanxiang/booking-system)
[![CI](https://github.com/UwithCf/booking-system/actions/workflows/ci.yml/badge.svg)](https://github.com/UwithCf/booking-system/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.12%20%7C%203.13%20%7C%203.14-blue)](.github/workflows/ci.yml)

> CI 徽章是**真实**的：它直接读 GitHub Actions 的运行结果，不是手写图片。
> 测试或 lint 挂了徽章自己变红。所以这里不放「tests 40 passed」这类
> 写死数字的徽章 —— 测试数每加一个就得手动改，很快就变成谎报。
> 当前真实数量看 CI 页面，或本地跑 `python -m pytest`。

一个**真的能用**的校园预约系统。Flask + SQLite，除 Flask 外无其他运行时依赖，可在
PythonAnywhere 免费额度内运行。

- GitHub 仓库：<https://github.com/UwithCf/booking-system>
- Gitee 仓库：<https://gitee.com/shi-yuanxiang/booking-system>
- **在线演示：<https://UwithCf.pythonanywhere.com>**（免费额度部署，
  学生端可直接注册体验；管理员账号不公开，需要看后台请自建）
- 姊妹项目：[campus-rag](https://github.com/UwithCf/campus-rag) —— 校园知识库 RAG 问答助手（零依赖检索）

## 界面

学生视角：按日期切换，一格一时段，剩余名额和「已约」状态都是服务端算好的。

![时段网格](docs/images/grid.png)

我的预约：四种状态可筛选，签到 / 取消按钮只在状态允许时出现。

![我的预约](docs/images/bookings.png)

管理端：房间增删停用、按时段关闭、预约策略调整、统计。

![管理端](docs/images/admin.png)

管理端全量查询：按日期 / 房间 / 状态 / 关键字筛选，导出 CSV 跟随当前筛选条件。

![预约查询](docs/images/admin-query.png)

登录页：

<img src="docs/images/login.png" width="380" alt="登录">

> 这些截图由 `tools/screenshot.py` 自动生成：脚本用 Edge 的 DevTools 协议
> 起无头浏览器，登录 → 造好的演示数据 → 按元素裁剪截图。演示数据来自
> `tools/demo_data.py`。之所以做成脚本而不是手工截图，是因为界面一改
> 截图就过期，而「README 里的图和实际跑起来不一样」比没有图更糟。

## 为什么值得看

大部分「预约系统」作业死在并发上：两个人同时点同一个座位，系统都显示
成功，座位被约了两次。这个项目从设计上杜绝了这个问题，并且**用变异测试
证明了防护是真的有效**。

核心是一条带条件的原子更新：

```sql
UPDATE slot SET booked_count = booked_count + 1
 WHERE id = ? AND closed = 0
   AND booked_count < (SELECT capacity FROM room WHERE id = slot.room_id)
```

判断「有没有位置」和「占住位置」在同一条语句里完成，SQLite 保证其原子性。
`rowcount == 0` 就是抢失败。没有应用层锁，因为 PythonAnywhere 是多进程
部署，进程内的锁管不到另一个进程。

详见 [`app/services/booking.py`](app/services/booking.py) 的模块 docstring。

## 功能

- 注册 / 登录 / 改密（scrypt 哈希，会话用签名 cookie）
- 登录失败节流：同学号 15 分钟内最多错 5 次、同 IP 最多错 20 次，任一超限
  返回 429（记录在库里，多 worker 之间共享，不是进程内存）
- 新管理员首次登录强制改密：随机初始密码只打印一次，旧默认口令管理员自动
  被标记，改完密码标记自动清除
- 改密后其它设备的旧会话立刻失效（`token_version`，见设计决策记录）
- 按日期查看所有房间的时段占用，一格一时段
- 抢号：并发安全，先到先得，满了立刻显示「已满」
- 取消：立即归还名额（时段已开始后不允许取消，必须走签到）
- 签到：时段开始前 15 分钟到「开始 + 宽限期」之间
- 超时释放：未签到的预约自动释放；已签到的预约在时段结束后自动标记为
  `completed`；顺带清理过期的登录失败记录（三件事在同一个脚本里，
  `scripts/release_expired.py` 与后台按钮各触发一次，见部署文档）
- 我的预约：分页浏览，含历史记录与四种状态，可按状态筛选
- 管理：
  - 新建房间、停用/恢复房间（返回 `affected` 告知影响了多少条预约）
  - 按天按时段关闭 / 重新开放
  - 全量预约查询：按日期、房间、状态、关键字（学号/姓名/预约码）筛选并分页
  - CSV 导出：跟随当前筛选条件，带 UTF-8 BOM（Excel 双击不乱码），
    并对 `=` `+` `-` `@` 开头的单元格做公式注入防护
  - 统计：活跃/总/已完成/已释放预约数、用户数、房间数
- 预约策略可视化调整：最多提前几天可约、未签到宽限期（存 `setting` 表，
  改完立刻生效，不用重启进程）
- schema 自动迁移：`PRAGMA user_version` + 增量迁移，老库启动时自动补齐
  新列新表，不需要手工执行 SQL

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate           # Windows
pip install -r requirements-dev.txt
python scripts/seed.py           # 建表 + 示例房间 + 管理员（随机初始密码，只打印一次）
python run.py                    # http://127.0.0.1:5000
```

> **初始密码**：`seed.py` 不再写死默认口令。新安装时它会随机生成 24 位密码
> 并**只打印一次**（也可用 `BOOKING_ADMIN_PASSWORD` 环境变量显式指定）；
> 该管理员首次登录会被强制要求改密。
> 老部署升级时不用重建管理员：`init_db()` 会自动识别仍然使用旧口令
> `admin12345` 的管理员并打上「必须改密」标记；已经改过密码的账号完全无感。
>
> **生产密钥**：部署必须设置环境变量 `BOOKING_SECRET`，否则应用会在启动时
> 直接报错（多 worker 下随机密钥会导致会话随机掉线），详见 `docs/DEPLOY.md`。

## 跑测试

```bash
python -m pytest                  # 单元 + 并发测试（不要写死数量，用真实输出为准）
python -m ruff check app tests scripts tools run.py   # 静态检查，CI 也跑这个
python -m ruff format --check .   # 格式检查（CI 也跑）
python -m pytest --cov=app --cov-branch --cov-report=term-missing --cov-fail-under=100   # 覆盖率（带分支）
python tools/e2e_check.py         # 端到端：自带服务器和临时库，可反复运行
python tools/mutation_check.py    # 变异测试：验证并发测试真的能抓到缺陷
python tools/load_test.py         # 真实 HTTP 压测（需先启动服务器）
```

应用代码（`app/`）的语句覆盖率和分支覆盖率必须保持 **100%**；CI 的覆盖率
步骤带 `--cov-fail-under=100`，低于 100% 会直接失败。

其中 `app/wsgi.py` 曾经是唯一长期 0% 的文件——它只在 PythonAnywhere 加载
WSGI 应用时才会执行，本地跑测试从不经过它。这恰恰是最该测的地方：本地
全套测试全绿、上线后 WSGI 那一行 import 炸了，整个站就是 502。所以要
怎么测它，本身就是个问题：

- 不能只用 `assert application is not None`，那连「应用根本起不来」都测不出；
- 也不能简单地 `import app.wsgi` ——`conftest.py` 早把项目根塞进了 `sys.path`，
  模块里那句「根不在就插进去」的分支永远走不到。

`tests/test_wsgi.py` 的做法是：先用 `spec_from_file_location` 按文件路径加载
（不经过 `sys.path`），同时把项目根从 `sys.path` 里摘掉，模拟「工作目录不是
项目根」的真实部署环境；再用 `wsgiref.simple_server` 把 `application` 真跑起来
发几个 HTTP 请求，验证换掉 Flask 开发服务器后应用照常工作。

追求数字很容易写出「调一遍函数、断言它没抛异常」这种测试——覆盖率上去了，
真出问题时依然抓不到。这里的测试都是先制造真实的失败条件（真并发、老库升级、
模块按部署路径加载），再看系统是否真的按预期拦住或恢复。

## 压测数据

`tools/load_test.py` 打的是**真实跑起来的服务器**（真 TCP、真 cookie、真 WSGI），
不是 `test_client`。它验证的核心命题只有一句：**N 个人抢 1 个位置，只能成功 1 个。**

测试环境：i7-13700HX（16 核 24 线程）/ 32 GB / Windows 11 / Python 3.12.10 /
SQLite 3.49.1 / Flask 3.1.3，Flask 开发服务器（`threaded=True`）。每轮用全新数据库，
并发数 20/50/100 各跑 3 轮。

### 超卖验证（房间容量 1）

| 并发用户 | 成功数 | HTTP 409 | p50 | 最大 | 轮数 |
|---:|---:|---:|---:|---:|---:|
| 20 | 1 | 19 | 188ms | 1108ms | 3 |
| 50 | 1 | 49 | 349ms | 1554ms | 3 |
| 100 | 1 | 99 | 749ms | 3112ms | 3 |

**100 并发抢同一个位置，9 轮全部只有 1 个成功，0 个 500。**这就是那条原子
`UPDATE` 在真实 HTTP 层的作用——它在逻辑上只可能成功一个，压测只是把这件事
在真实服务器上再证一遍。

### 单请求基线（串行，无排队）

| 路径 | p50 | p95 | 说明 |
|---|---:|---:|---|
| `GET /api/availability` | 4.0ms | — | 读路径，未登录 |
| `GET /api/rooms` | 3.5ms | — | 读路径 |
| `POST /api/bookings` | 20.3ms | 31.7ms | 写路径，含一次 `BEGIN IMMEDIATE` |
| `POST /api/login` | 94.1ms | 110.9ms | **见下** |
| `POST /api/register` | 101.7ms | 125.3ms | **见下** |

### 并发读吞吐

| 并发 | 请求数 | p50 | p95 | 吞吐 |
|---:|---:|---:|---:|---:|
| 1 | 20 | 5.3ms | 26.7ms | 93.6/s |
| 10 | 200 | 17.7ms | 36.4ms | 455.1/s |
| 50 | 1000 | 116.5ms | 140.2ms | 420.6/s |

吞吐在 10 并发左右触顶（约 450 req/s），50 并发不再上升而延迟继续涨——
这是 Python GIL + 单进程的典型形状，不是数据库的瓶颈。

### 怎么读这些数字（重要）

**1. 抢号延迟随并发线性增长，这是设计使然，不是缺陷。**
`book()` 走的是 `BEGIN IMMEDIATE`，它一上来就取 SQLite 唯一的写锁。100 个人
同时抢，就是 100 个人排队过同一道闸门，所以 p50 从 188ms 涨到 749ms 是**排队时间**，
不是单请求变慢（单请求基线只有 20ms）。要消掉这条曲线只有两条路：换 PostgreSQL，
或者把抢号做成异步队列——对一个校园预约系统来说都是过度设计。

**2. 登录/注册的 ~100ms 是 scrypt 的固有成本，且是安全属性不是性能问题。**
`app/services/auth.py` 的 `generate_password_hash()` 用 scrypt，被设计成故意慢。关键在
它**算在事务外**（`register()` / `change_password()` 里都有注释）：如果放在 `BEGIN IMMEDIATE` 之后算，
就会在持有写锁的情况下做 100ms 的 CPU 密集工作，把唯一的写锁串行占满——这是
压测时抓到的真实缺陷，30 个并发注册会累积成十几秒等待然后全部
`database is locked`。挪到事务外之后，这 100ms 变成纯并行成本，不再阻塞别人。

**3. 这些数字不能直接外推成线上容量。**
上面全部跑在本地 SSD、单进程、无网络延迟、无反向代理。PythonAnywhere 免费版是
网络存储 + 定期重启进程 + 有 CPU 配额，写延迟会明显更差。这里测的是**正确性**
和**相对关系**，不是绝对容量。

数据由 `tools/load_test.py` 与临时压测脚本生成，未纳入仓库（脚本按每次唯一批次号
生成学号，同一库可反复跑）。

## 部署

见 [`docs/DEPLOY.md`](docs/DEPLOY.md)。推荐 PythonAnywhere 免费版（WSGI + 持久磁盘）。
截至 2026-12 官方说明 Render 免费 Web Service 不需要绑卡（以控制台实际页面为准），
但它的磁盘是临时的，SQLite 文件活不过一次重启，所以本项目用不了；Serverless 平台同理。一句话判据：**下次重启后数据还要不要**。

**已验证上线**：<https://UwithCf.pythonanywhere.com>，2026-12-10 在真实免费号
上从零跑通（当时实测 Python 3.13.1 + Flask 3.1.3，Let's Encrypt 自动续期）。
复核日期 2026-12-15：线上 `/health` 已返回 **1.1.1**（修复旧库 `login_attempt`
缺 `ip` 列时的启动崩溃），仓库版本同步为 1.1.1；部署版本仍以 `/health` 实际返回为准。
部署完跑 `python tools/pa_check.py --base https://你的域名` 做 27 项端到端自检
（探活、房间、中文编码往返、注册登录、预约、重复预约被拒、取消、越权、安全头）。

接口参考（每个端点的请求字段、返回结构、错误码和**为什么这么设计**）见
[`docs/API.md`](docs/API.md)。

## 架构

```
app/
  __init__.py        包入口
  factory.py         应用工厂（便于测试创建独立实例）
  db.py              连接管理、事务、schema 初始化
  schema.sql         建表语句（永远是**最新**结构）
  migrations.py      增量迁移（老库补新列新表，见设计决策记录）
  wsgi.py            WSGI 入口（PythonAnywhere 用）
  services/
    auth.py          注册/登录/改密/登录节流/会话版本
    booking.py       抢号/取消/签到/超时释放/管理端查询导出  ← 核心
  api/
    deps.py          登录校验装饰器
    routes.py        REST 接口
    pages.py         页面路由 + /health
  templates/
    index.html       单页外壳
  static/
    app.js           前端逻辑（原生 JS，无构建）
    style.css        样式
tests/
  conftest.py        测试夹具
  test_api.py        认证与业务规则
  test_concurrency.py 并发正确性  ← 最重要
  test_edges.py      兜底分支：脏数据、并发抢跑、错误处理器、工厂配置
  test_migrations.py schema 升级路径（老库 → 新库）
tools/
  mutation_check.py  变异测试
  load_test.py       HTTP 压测
  e2e_check.py       端到端检查（自带服务器和临时库）
demo_data.py       演示数据库（造预约记录，供截图与人工验收；含公开演示口令，严禁当线上库）
  screenshot.py      自动抓 README 截图（Edge DevTools 协议）
  repo_meta.py       同步 GitHub 仓库的 description / topics
docs/
  API.md             接口参考（端点 / 字段 / 错误码 / 设计理由）
  DEPLOY.md          部署步骤与安全清单
scripts/
  seed.py            初始化数据
  release_expired.py 定时释放任务
```

## 设计决策记录

几个值得写下来的选择，以及**为什么**：

**用 Flask 不用 FastAPI。** PythonAnywhere 免费版只支持 WSGI，FastAPI 是
ASGI 需要额外的 `a2wsgi` 适配层。选 Flask 是为了第一次部署就能成功，不是
技术偏好——依赖层数越少，失败点越少。

**用容量计数，不用「一房一时段一条记录」。** 自习室是按座位算的（同房间
可多人），实验室是整间算的（同时只能一个人）。如果建成两种模型，后面加
房间类型要改两套代码。用 `capacity` 一个字段统一表达，容量 1 和容量 30
走完全相同的代码路径。

**密码哈希在事务外计算。** 这是压测时发现的真实缺陷：scrypt 被设计成
故意慢（约 100-300ms），如果放在 `BEGIN IMMEDIATE` 之后算，就会在持有
写锁的情况下做 CPU 密集工作。30 个并发注册会累积成十几秒等待，最终全部
`database is locked`。修法是把哈希算完再进事务。

**`/api/me` 未登录返回 `{"ok": true, "data": null}` 而不是省略 `data`。**
前端要能区分「请求成功但没有用户」和「响应格式不对」。省略键会让 JS 拿到
`undefined`，判断逻辑变脆。

**前端一律用 `textContent`，不用 `innerHTML`。** 房名、姓名是用户可控的，
拼进 `innerHTML` 就是 XSS 入口。这条写进了 `app.js` 的文件头注释。

**「已约」标记由服务端算，不让前端从预约列表反推。** 预约列表分了页，
前端手里只有当前这一页；第 2 页上的预约在网格里会被错标成「可约」，
用户点下去就是重复预约失败。所以 `/api/availability` 带 `user_id` 查询，
每个格子直接返回 `mine` 布尔值。

**停用房间不取消已有预约。** 已发出的预约是承诺，偷偷取消会让人到了门口
发现位置没了。停用只挡新预约（`ensure_slots` 里的 `WHERE active = 1`），
接口返回 `affected` 告诉管理员还有多少人的预约受影响，让他们自己去通知。

**`/health` 真查数据库，不是无脑返回 200。** 探活的意义是发现「进程活着
但用不了」。数据库文件权限错了、schema 没初始化，这些最常见的上线事故里
进程本身完全正常——只回 200 的探活会让你以为一切正常，直到用户报错。
数据库不可用时返回 503。

**中文 JSON 用 `app.json.ensure_ascii`，不用 `JSON_AS_ASCII`。** Flask 2.3
之后那个配置项已经失效（不报错、也不起作用），中文会被转义成 `\u5b9e\u9a8c`。
配置改了没效果最坑——测试盯的是响应字节，不是配置名。

**超时释放看时段开始时间，不看预约创建时间。** 这里踩过一个致命坑：最初
`release_expired` 只判断 `created_at < now - 30min`，完全不看时段本身是否
已经开始。后果是用户今天约明天的位置，30 分钟后定时任务就把它释放了，用户
第二天到门口才发现位置没了，中间没有任何提示——这个功能等于完全无效。判据
必须是「时段开始时间 + 宽限期」，未来的预约再怎么老也不该被释放。
对应的回归测试 `test_future_booking_is_never_released` 就是这么写的。

**时间戳一律由 Python 写本地时间，不用 SQL 的 `datetime('now')`。** SQLite
的 `datetime('now')` 返回 **UTC**，而 `day` / `period` 表达的是**本地时间**。
两者混在一个系统里，在中国时区差 8 小时。目前 `created_at` 只用于展示所以
没暴露，但任何「拿时间戳和时段算差值」的代码都会得到离谱结果。统一走
`booking.py::_now_text()`，语义只有一种。

**端到端检查脚本自带服务器和临时库。** 最初它直接打 `127.0.0.1:5000` 的
开发服务器，会往开发库写数据、还会把管理员密码改掉——脚本因此只能跑一次，
第二次就是「管理员登录 401」，看起来像系统坏了，实际是脚本把环境弄脏了。
现在它是 `tempfile` + 随机端口 + 子进程起 `run.py`，跑完连库带进程一起清掉，
可以反复运行，也不会污染任何真实数据。

**schema 变更走版本号 + 增量迁移，不靠 `CREATE TABLE IF NOT EXISTS`。**
`schema.sql` 里全是 `IF NOT EXISTS`，而这对**已经存在**的表完全不起作用：
给 `user` 加一列之后再执行一遍建表脚本，那一列根本不会出现，接口随后在
`no such column` 上直接 500——而用全新库自测的人什么都发现不了。所以版本号
存在 SQLite 自己的 `PRAGMA user_version` 里，老库按版本号增量补差异；
`schema.sql` 永远描述最新结构，全新库一步到位。迁移函数必须幂等，因为
全新库执行完建表语句时版本号还是 0，迁移同样会从头走一遍。

**迁移函数的返回值表示「真的改了结构吗」，不是「跑过了吗」。** 全新库执行完
`schema.sql` 时结构已经是最新的，所有迁移都会因为「已存在」而什么都不做。
如果 `apply()` 无条件把每条迁移都记进返回值，启动日志就会打出一串「已升级
v1 v2 v3」，管理员看到一堆升级记录，实际什么也没发生——真出问题时反而
无从判断。所以每个迁移返回 bool，只有 True 才出现在日志里。

**登录失败节流记录存数据库，不存进程内存。** PythonAnywhere 是多 worker
部署，每个进程各记各的话，攻击者轮流打不同进程就绕开了「5 次/15 分钟」
的限制。失败记录必须跨进程共享。学号（5 次）与 IP（20 次，避免 NAT 误伤）
两个维度同时计数；IP 默认只取 `remote_addr`，`X-Forwarded-For` 只有在可信
代理后才按开关启用。

**失败记录的清理挂在已有的定时任务里，不另开一个。** `purge_old_attempts()`
不调用也不影响正确性（查询自带时间下界），但表只增不减会一直长。给它单独
建一个定时任务没有意义——反正都是连同一个库。后台的「立刻跑一次」按钮也
必须做同样的事，否则「点按钮验证清理是否生效」和「等定时任务」会得出不同
结果，看起来像功能坏了。

**改密后踢掉其它设备，靠会话里带版本号，不靠存 session。** 会话是无状态
签名 cookie，服务端本来无从知道某个 cookie 是否该失效。在 cookie 里带一个
版本号，和 `user.token_version` 比对，就能做到改一次密码让所有旧 cookie 失效。
新列的默认值必须是 **0**：老 cookie 里没有这个字段，按 0 处理，与默认值相等，
因此升级瞬间不会把全校人集体踢下线——一个「安全增强」变成全校故障是最糟的
结果。对应的测试是 `test_old_cookie_still_works_after_upgrade`。

**CSV 导出的单元格要以 `= + - @` 开头时加前缀单引号。** 这不是洁癖。CSV 里
以这几个字符开头的单元格，用 Excel 打开会被当成公式执行，`=HYPERLINK(...)`
能让导出的文件在别人机器上发请求。姓名是用户自己填的，注册一个叫 `=1+1`
的账号就能走通这条路径。导出还必须带 `\ufeff` BOM，否则 Excel 在中文
Windows 上按 GBK 解释，打开就是满屏乱码。

**取消预约在时段开始后会被拒绝，不是静默放过。** 名额是按「时段」占的，
时段已经开始还允许取消，等于让人先占着位置再反悔，而想约的人早就被挡在
门外了。开始后要走签到流程；不签到则由定时任务按「未签到」释放，两者在
统计里是不同的状态（`cancelled` vs `released`），不该混为一谈。

**管理端查询的 `room_id` 和 `room_name` 两个都返回。** 只有名字的话，
前端筛选下拉框无法按 id 精确定位（同名房间在改名历史里会撞），只有 id 的
话管理员得自己对照。查询和导出共用同一份 `_filter_clause()`，避免两处各写
一遍然后慢慢长歪——查询里做了 LIKE 转义、导出里忘了做，导出结果就会比
界面上多出几行。

**「不可能发生」的分支要保留，而且要有测试。** 脏日期、并发抢跑命中 0 行、
短码连续碰撞 10 次、环境变量写成 `yes` 而不是 `1`——这些分支在正常流量下
永远跑不到，最容易被人当成无用代码删掉。但删掉的后果不是少一个分支：

- 取消 / 签到遇到坏日期，如果直接崩，用户的名额被一条他自己看不见的记录
  永久占住，既不能取消也不能签到，只能找管理员改库；
- 并发下 `UPDATE` 命中 0 行却不检查 `rowcount` 就继续扣 `booked_count`，
  名额会被扣两次，房间明明空着却显示已满；
- `while True` 取短码，随机源一旦退化（被替换成固定值、熵池枯竭），请求
  线程永久卡住——进程不报错、只是不再响应，这种故障极难定位。

两处**刻意不一致**的处理值得单独说明：坏日期时**取消放行、签到拒绝**。
放行取消只会归还名额，最坏是少收一次违约；而签到要写 `checked_in_at`，
等于承认「用户确实到场了」，这是无法事后核实的。同样是「数据有问题」，
一个可以往宽松了做，一个不能。

**覆盖率 100% 是副产品，不是目标。** 追求数字很容易写出「调一遍函数、
断言它没抛异常」这种测试——覆盖率上去了，真出问题时依然抓不到。这里的
做法相反：先找出「出事时才会跑到」的那些分支，想清楚各自对应哪种真实
故障，再写一条能复现该故障的测试。`tests/test_edges.py` 里每条测试的
docstring 都是这么写的（比如用 `BEFORE UPDATE ... RAISE(IGNORE)` 触发器
模拟「SELECT 之后、UPDATE 之前被另一个进程改掉」，而不是硬说「这里跑一下」）。

同一个标准也套在 `app/wsgi.py` 上：那 13 行好写，难的是别写成
`assert application is not None`。真正要证明的是「部署时换个 WSGI 服务器
还能活」，所以测试里用 `wsgiref` 真起了服务器、真发了请求；为了覆盖
「工作目录不是项目根」那条分支，还得先把 `sys.path` 里的项目根摘掉，
再用 `spec_from_file_location` 绕开 `sys.path` 加载——这几个前提少一个，
测试就退化成走过场。

**安全头最后才加 CSP，是因为它要求前端先干净。** `Content-Security-Policy`
只允许同源脚本、样式和图片（`default-src 'self'`，另加 `frame-ancestors 'none'`）。
这条头能加得起的前提，是前端从一开始就没有一行内联 `<script>`、没有 `style=`
属性、CSS 也不引用外部 `url()`——否则加上的瞬间就是整站白屏。它同时也是
一条红线：以后谁想往模板里塞内联脚本，页面会立刻坏掉，而不是悄悄多出一个
XSS 面。配套测试盯两件事，一是有没有这条头，二是有没有退化写成 `'unsafe-inline'`
（那等于写了条头却什么都没禁），另有 `test_index_page_works_under_csp` 防止
哪天模板里混进一个 CDN 链接把整站打死。

## 已知限制

1. **超时释放依赖定时任务**，而 PythonAnywhere **2026-01-15 之后注册的免费号
   没有定时任务**（这项已划入付费档）。免费号只能靠后台的「立刻释放超时预约」
   按钮手动触发，名额会一直占到有人点它为止；想自动化得用老免费号、付费版或
   自己的 VPS。（平台政策截至 2026-12 核实，以 PythonAnywhere 最新说明为准。）
2. **单机 SQLite**，不能水平扩展。换 PostgreSQL 需要改 `app/db.py` 的连接层。
3. **注册无验证码**，注册接口理论上可被脚本刷。登录已经有 5 次/15 分钟的
   节流，但注册本身没有频率限制；真有滥用再加 IP 限流或邀请码。
4. **无通知**，没有邮件/短信，用户得自己回来看。
5. **会话能踢但只能靠改密**：改一次密码会让所有旧会话失效（`token_version`），
   但没有「把某个特定用户踢下线」的管理入口——要做得给每个人的每个会话
   发一个独立 id 存表，成本远大于收益。

## 许可

[MIT](LICENSE) © 2026 UwithCf

随便用、随便改，包括商用。唯一要求是保留上面的版权声明。
