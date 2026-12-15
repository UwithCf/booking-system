# 变更记录

本项目遵循「一个版本一份说明」：每次改动说清楚**为什么**，而不只是列文件名。
版本号采用 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [1.0.1] - 2026-12-15

### 安全加固（P0）

- **删除公开可用的默认管理员口令**：旧版 `scripts/seed.py` 与 README/DEPLOY 都写着
  `admin / admin12345`，线上若按文档初始化又没立刻改密，任何人都能拿到管理员权限。
  现在 seed 只用 `BOOKING_ADMIN_PASSWORD` 显式指定的密码，或随机生成 24 位并**只打印一次**；
  新管理员带 `must_change_password` 标记，登录后被拦在改密表单，改完自动放行并踢掉旧会话。
  老库不用重建：`init_db()` 按 hash 识别仍用旧口令的管理员并打标记，已改密的账号完全无感；
  同时禁止把新密码再改回这个已知泄露值。前端不再提示默认口令。
- **生产密钥 fail-fast**：`create_app` 以前用 `BOOKING_SECRET or secrets.token_hex(32)` 兜底，
  多 worker 部署时各进程密钥不同，用户会随机掉登录且启动毫无报错。现在生产缺配置直接抛
  `RuntimeError`，只有 TESTING/DEBUG/`FLASK_ENV=development` 才保留临时随机密钥；
  仓库自带的 `run.py` 显式标记开发环境，本地开发体验不变。
- **登录节流增加 IP 维度**：旧版只按学号计数，别人拿你的学号连续输错就能把你锁 15 分钟。
  现在学号（5 次）与 IP（20 次）双维度同时生效、先超阈值者拦住；IP 默认只取
  `request.remote_addr`，`X-Forwarded-For` 可信与否由运维显式开关控制，避免伪造头绕过计数。

### 验证

- 测试 153 → 180；app 覆盖率 902 stmts / 222 branch → **960 stmts / 244 branch**，
  行与分支仍为 100%。CI 并发测试三轮全绿，端到端 81 项全通过。

### 部署注意

- 线上若还没配 `BOOKING_SECRET`，新版本启动会明确报错；必须先配好再 reload。
- 线上若管理员仍是旧口令，reload 后首次登录会被引导改密，不需要改数据库。

### 部署上线（首次真实部署）

- **已在真实的 PythonAnywhere 免费号上从零跑通**，线上地址
  <https://UwithCf.pythonanywhere.com>。环境：Python 3.13.1、Flask 3.1.3、
  Web App 到期 2027-01-10、Let's Encrypt 证书到期 2027-06-10（自动续期）。
  `docs/DEPLOY.md` 里标注「实测」的段落是照着做一遍之后回填的，不是照着
  代码猜的。
- 新增 `tools/pa_check.py`：对任意已部署实例跑 **26 项端到端自检** —— 探活、
  首页、房间列表、**中文名 UTF-8 往返无损**、注册登录、预约、重复预约被拒、
  取消、未登录越权、安全响应头。默认目标就是上面那个线上地址。
- `docs/DEPLOY.md` 三处修正：
  - Python 版本 3.10 → **3.13**（PA 上 `python3` 默认就是 3.13.1）；
  - WSGI 文件路径写明是 `/var/www/用户名_pythonanywhere_com_wsgi.py`，
    且**用户名是全小写**（`UwithCf` → `uwithcf_...`）；
  - `BOOKING_SECRET` 单独强调为**必须**：WSGI 文件里给 `BOOKING_DB` 与
    `BOOKING_COOKIE_SECURE` 兜了底，但密钥没有兜底值，不填则每次重载都换
    随机密钥，已登录用户全部掉线。
- 新增「用 HTTP API 完成整套部署」一节，记录实测调用顺序与四个坑：
  `PATCH /webapps/{domain}/` 必须 JSON（表单编码 415），
  `POST /webapps/` 反而要表单编码（JSON 报 `missing_domain_name_error`），
  Flask 3.1 起 `__version__` 已废弃，以及**控制台回显中文是乱码不等于数据坏了**
  （终端按 Latin-1 解 UTF-8；验证数据必须走 HTTP，不能看控制台）。
- 已知限制补两条：免费号 Web App **一个月不用被停用**（到期日写在 Web 页面
  顶部）、**每天 100 CPU 秒**用尽后返回 503 直到 UTC 06:00 重置。

### 部署文档纠错

- **PythonAnywhere 免费版条款在 2025-12 改了**，`docs/DEPLOY.md` 里「每天一次
  定时任务」「3 个月无登录停用」两处已过期。官方博客
  <https://blog.pythonanywhere.com/221/> 原文：2026-01-15（EU 2026-01-08）之后
  注册的免费号**不再有定时任务和 MySQL**，这两项划入 $10/月的 Developer 档；
  闲置 Web App 的停用期也从 3 个月缩短到 **1 个月**。文档与
  `scripts/release_expired.py` 的说明已按新条款重写，并保留「老号仍可用每天
  一次」的路径。
- 免费号没有定时任务时，超时释放改成靠后台「立刻释放超时预约」按钮
  （`POST /api/admin/release-expired`），它调的是同一组函数。**判据是「时段
  开始时间 + 宽限期」这件事在这里变得更要紧**：正因为不是按创建时间判断，
  低频运行才不会误伤未来的预约；按创建时间的老实现是经不起低频调用的。
- 顺带核实了出站白名单：`gitee.com`、`pypi.org` 都在
  <https://www.pythonanywhere.com/whitelist/> 内，所以「git clone + pip
  install」在免费号上能走通，文档原来说的「本项目不调外部 API，无影响」是对的，
  但理由写得太含糊，现已写明。

### 修复

- `tests/test_api.py::test_release_and_complete_are_disjoint` 有**时间依赖**：
  第二条断言把观测时刻写死成 `12:00`，而第一条造的「已签到、未结束」预约落在
  `now.hour` 那一档。凌晨跑测试（比如 00:20）时，12:00 早就过了那一档的结束
  时间，`complete_finished` 就把这条已签到的预约也收尾了，断言 `0` 变成 `1`。
  改成 `now.replace(minute=0, second=0, microsecond=0)`，即「当前整点刚开始」，
  与第一条预约的时段对齐。白天跑一直绿，是这条缺陷一直没被发现的原因。

### 验证

- 补上 `app/wsgi.py` 的测试（`tests/test_wsgi.py`，6 个用例），应用层覆盖率
  从行 99% / 分支 98% 提到 **行 100% / 分支 100%**（`902 stmts / 0 miss /
  222 branch / 0 partial`），测试数 147 → 153
- 这 13 行此前是全仓唯一长期 0% 的文件，理由写的是「本地无法触达」——但
  它恰恰是 PythonAnywhere 上**唯一**被加载的模块，本地全绿而上线 502 的
  盲区就在这里。测试不是 `assert application is not None`，而是：
  - 用 `wsgiref.simple_server` 真起服务器、真发请求（`/health`、`/api/rooms`、
    404），证明换掉 Flask 开发服务器后应用照常工作；
  - 先把项目根从 `sys.path` 摘掉，再用 `spec_from_file_location` 绕开
    `sys.path` 加载，才走得到「根不在就插进去」那条分支；
  - `runpy.run_path(..., run_name="__main__")` 验证 `python -m app.wsgi` 的
    本地调试入口没写坏。
- 踩到的坑记一笔：第一版用 `exec` 重跑整份源码来模拟 `__main__`，结果顶层
  `application = create_app()` 造了个新对象，补丁打在旧对象上，真的拉起了
  debug 服务器（自动重载反复 fork）把测试挂死。拦 `flask.Flask.run` 才拦得住。

## [1.0.0] - 2026-12-09

首个可用版本。从零写成，覆盖预约的完整生命周期与并发安全。

### 核心

- 校园自习室 / 实验室预约，房间按 `capacity` 统一表达「座位数」与「整间」
- 并发安全靠**一条带条件的原子 UPDATE**：`booked_count + 1` 与
  `booked_count < capacity` 在同一条 SQL 里完成，`rowcount == 0` 即抢失败。
  不用应用层锁，因为线上是多进程部署，进程内的锁管不到另一个进程
- 预约完整生命周期：`confirmed → cancelled / released / completed`，
  已签到且时段结束自动收尾为 `completed` 并归还名额
- 未签到释放的判据是「时段开始时间 + 宽限期」，**不是**预约创建时间。
  早期版本按创建时间判断，会把「今天约明天」的预约在 30 分钟后释放掉

### 安全

- 密码 scrypt 哈希（`werkzeug.security`），哈希在数据库事务**外**计算，
  避免持有写锁做 100-300ms 的 CPU 密集工作
- 登录失败节流：同一学号 5 次 / 15 分钟，记录存数据库而非进程内存
  （多 worker 下内存计数会被轮流打穿）
- 改密使 `token_version` 加一，其它设备上的旧会话立刻失效；新列默认 0，
  升级不会把在线用户集体踢下线
- CSV 导出对以 `= + - @` 开头的单元格加单引号前缀，并带 `\ufeff` BOM
- 响应头：`X-Content-Type-Options: nosniff`、`X-Frame-Options: DENY`、
  `Referrer-Policy: same-origin`、`Content-Security-Policy`（只允许同源资源）
- 会话换发时先 `session.clear()` 再写 uid，防会话固定

### 管理端

- 房间新建 / 停用 / 恢复（停用只挡新预约，返回受影响的预约数 `affected`）
- 按天按时段关闭与重开，空房间也有效（先补齐时段行再改标志）
- 预约策略可视化读写：`max_advance_days`（1-30）、`hold_minutes`（5-240）
- 全量预约查询：按日期 / 房间 / 状态 / 关键字（学号、姓名、预约码）筛选并分页
- CSV 导出走与查询完全相同的筛选逻辑（共用 `_filter_clause()`）
- 统计口径自解释：有效 / 总数 / 已完成 / 已释放 / 用户数 / 房间数
- 「立刻释放超时预约」按钮与定时脚本做同样三件事：释放、收尾、清理失败记录

### 数据与部署

- schema 版本号 + 增量迁移（`app/migrations.py`），老库重启即补齐，
  启动日志只列出真正改了结构的迁移
- SQLite WAL + `busy_timeout=5000` + `BEGIN IMMEDIATE`，`/health` 真查数据库
- 部署目标为 PythonAnywhere 免费版（WSGI、无需信用卡、有持久磁盘），
  不引入任何第三方运行时依赖

### 前端

- 原生 JS 单页，一律 `textContent` 构造节点，不拼 `innerHTML`（XSS 入口）
- 「已约」标记由服务端在 `/api/availability` 里算好返回 `mine`，
  不让前端从分页后的预约列表反推
- 手机窄屏可用（640px 断点）

### 验证

- 147 个单元测试，应用层代码行覆盖率 99%、分支覆盖率 98%
  （未覆盖的 13 行只在 PythonAnywhere 加载 `app/wsgi.py` 时执行）
- 并发测试配变异测试：把原子 UPDATE 改回「先查再写」，测试必须变红
- 78 项端到端检查，脚本自带临时库和随机端口，可反复运行不污染环境
- CI 在 Python 3.10 与 3.12 上各跑一遍

[1.0.0]: https://github.com/UwithCf/booking-system/releases/tag/v1.0.0
