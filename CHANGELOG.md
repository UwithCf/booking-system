# 变更记录

本项目遵循「一个版本一份说明」：每次改动说清楚**为什么**，而不只是列文件名。
版本号采用 [语义化版本](https://semver.org/lang/zh-CN/)。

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
