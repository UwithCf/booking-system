# 自习室 / 实验室预约系统

[![GitHub](https://img.shields.io/badge/GitHub-UwithCf%2Fbooking--system-181717?logo=github)](https://github.com/UwithCf/booking-system)
[![Gitee](https://img.shields.io/badge/Gitee-shi--yuanxiang%2Fbooking--system-C71D23?logo=gitee)](https://gitee.com/shi-yuanxiang/booking-system)
[![CI](https://github.com/UwithCf/booking-system/actions/workflows/ci.yml/badge.svg)](https://github.com/UwithCf/booking-system/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%20%7C%203.12-blue)](.github/workflows/ci.yml)

> CI 徽章是**真实**的：它直接读 GitHub Actions 的运行结果，不是手写图片。
> 测试或 lint 挂了徽章自己变红。所以这里不放「tests 40 passed」这类
> 写死数字的徽章 —— 测试数每加一个就得手动改，很快就变成谎报。
> 当前真实数量看 CI 页面，或本地跑 `python -m pytest`。

一个**真的能用**的校园预约系统。Flask + SQLite，零外部依赖，可在
PythonAnywhere 免费额度内运行。

- GitHub 仓库：<https://github.com/UwithCf/booking-system>
- Gitee 仓库：<https://gitee.com/shi-yuanxiang/booking-system>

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
- 按日期查看所有房间的时段占用，一格一时段
- 抢号：并发安全，先到先得，满了立刻显示「已满」
- 取消：立即归还名额
- 签到：时段开始前 15 分钟到「开始 + 宽限期」之间
- 超时释放：未签到的预约自动释放；已签到的预约在时段结束后自动标记为
  `completed`（两件事都在同一个定时任务里，见部署文档）
- 我的预约：分页浏览，含历史记录与四种状态
- 管理：新建房间、停用/恢复房间、按天按时段关闭/重新开放、查看统计
- 预约策略可视化调整：最多提前几天可约、未签到宽限期（存 `setting` 表，
  改完立刻生效，不用重启进程）

## 快速开始

```bash
python -m venv .venv
.venv\Scripts\activate           # Windows
pip install -r requirements-dev.txt
python scripts/seed.py           # 建表 + 示例房间 + 管理员 admin/admin12345
python run.py                    # http://127.0.0.1:5000
```

## 跑测试

```bash
python -m pytest                  # 单元 + 并发测试（不要写死数量，用真实输出为准）
python -m ruff check app tests scripts tools run.py   # 静态检查，CI 也跑这个
python tools/e2e_check.py         # 端到端：自带服务器和临时库，可反复运行
python tools/mutation_check.py    # 变异测试：验证并发测试真的能抓到缺陷
python tools/load_test.py         # 真实 HTTP 压测（需先启动服务器）
```

CI（`.github/workflows/ci.yml`）在 Python 3.10 与 3.12 上各跑一遍完整测试，
并把并发测试连续跑 3 轮 —— 竞态 bug 是概率性的，只跑一次很可能碰巧通过，
CI 看起来是绿的其实什么都没测到。

## 部署

见 [`docs/DEPLOY.md`](docs/DEPLOY.md)。已排除需要绑卡的平台（Render/Railway/Fly），
推荐 PythonAnywhere 免费版。

## 架构

```
app/
  __init__.py        包入口
  factory.py         应用工厂（便于测试创建独立实例）
  db.py              连接管理、事务、schema 初始化
  schema.sql         建表语句（含并发设计的注释）
  wsgi.py            WSGI 入口（PythonAnywhere 用）
  services/
    auth.py          注册/登录/改密
    booking.py       抢号/取消/签到/超时释放  ← 核心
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
tools/
  mutation_check.py  变异测试
  load_test.py       HTTP 压测
  e2e_check.py       端到端检查（自带服务器和临时库）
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

## 已知限制

1. **超时释放依赖定时任务**，PythonAnywhere 免费版只能每天跑一次，名额
   最长可能被占 24 小时。想精确控制得用付费版或 VPS。
2. **单机 SQLite**，不能水平扩展。换 PostgreSQL 需要改 `app/db.py` 的连接层。
3. **无验证码**，注册接口理论上可被脚本刷。有滥用再加 IP 限流。
4. **无通知**，没有邮件/短信，用户得自己回来看。
5. **会话无法强制踢下线**，因为用无状态签名 cookie。

## 许可

[MIT](LICENSE) © 2026 UwithCf

随便用、随便改，包括商用。唯一要求是保留上面的版权声明。
