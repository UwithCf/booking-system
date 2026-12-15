# 部署指南

本项目的部署目标是**不花钱、不绑卡**。已验证的可行方案是 PythonAnywhere
免费版；其他平台附在最后供参考。

> **本指南已在真实免费号上完整跑通**（2026-12-10），线上地址
> <https://UwithCf.pythonanywhere.com>。下面标注「实测」的段落是照着做
> 一遍之后回填的，与界面上的按钮名一一对应；`tools/pa_check.py` 可以对
> 任意已部署实例跑端到端自检（完整模式 27 项；`--read-only` 只读模式
> 会跳过写操作，项数相应减少）。
>
> 环境实测值（2026-12-10）：Python **3.13.1**、Flask **3.1.3**；Web App 记录到期
> **2027-01-10**、Let's Encrypt 证书到期 **2027-03-10**（自动续期，2026-12-15 复核）——
> 以上以 PythonAnywhere 控制台当前显示为准。**复核日期：2026-12-15**；线上
> `/health` 已返回 **1.1.1**（修复旧库 `login_attempt` 缺 `ip` 列时的启动崩溃），
> 仓库版本 1.1.1。后续更新需 pull 后在 Web 页 Reload 才会生效。

---

## 方案 A：PythonAnywhere 免费版（推荐，2026-12 已验证可达）

### 为什么选它

- 截至 2026-12 免费额度**不需要信用卡**，邮箱注册即可（以平台最新政策为准）
- 原生支持 **WSGI**，Flask 直接跑，不需要 ASGI 适配层
- 提供持久化磁盘，SQLite 文件可以直接放上去
- 附带一个 `用户名.pythonanywhere.com` 的公网域名

### 限制（必须知道）

| 限制 | 影响 | 应对 |
|---|---|---|
| **新注册的免费号没有定时任务** | 超时预约不会自动释放 | 后台点「立刻释放超时预约」按钮；或升级付费版 |
| 闲置一个月后 Web App 会被停用 | 网站下线 | 每月打开一次控制台即可恢复 |
| 单文件存储 512MB、每天 100 CPU 秒 | 长期使用可能不够 | 定期清理历史预约 |
| 出站网络白名单 | 只能访问白名单域名 | 已核实 `gitee.com`、`pypi.org` 在册，本项目用到的都在 |

> 这一节对应的是 2026 年的免费额度。**2026-01-15 之前**注册的老免费号另有
> MySQL 与「每天一次」的定时任务；之后注册的号这两项都划进了付费档，官方
> 原文见 <https://blog.pythonanywhere.com/221/>。如果你手上是老号，定时任务
> 仍然可用，命令见下方「定时释放超时预约」。

### 步骤

1. **注册**：打开 <https://www.pythonanywhere.com/registration/register/beginner/>，
   选免费 Beginner 账号，用邮箱注册（截至 2026-12 不需要信用卡，以平台页面为准）。

2. **上传代码**。最省事的方式是用 Git：

   ```bash
   # 在 PythonAnywhere 的 Bash 控制台里执行
   git clone https://gitee.com/shi-yuanxiang/booking-system.git
   cd booking-system
   ```

   如果仓库是私有的，需要先在 Gitee 生成访问令牌，或用「Files」页面上传 zip。

3. **创建虚拟环境并装依赖**：

   ```bash
   mkvirtualenv --python=/usr/bin/python3.13 booking-env
   pip install -r requirements.txt
   ```

   > **实测**：`python3` 默认就是 3.13.1，服务器上 3.7–3.13 全都有。
   > `requirements.txt` 只有 Flask 一个直接依赖，实测装出来是 3.1.3。
   > `mkvirtualenv` 在建环境时会顺带装 pip/setuptools/wheel，**大约要
   > 40 秒**，控制台在这期间看起来像「卡住没反应」，别急着 Ctrl-C。

4. **初始化数据库**：

   ```bash
   python scripts/seed.py
   ```

    这会建表、插入示例房间，并创建管理员 `admin`。初始密码不再写死：
    脚本随机生成 24 位强密码并**只打印一次**（也可用环境变量
    `BOOKING_ADMIN_PASSWORD` 显式指定），把打印出来的密码存到密码管理器。
    该管理员首次登录会被强制要求改密。

   > **实测**：脚本会打印「库结构已是最新」「房间: 新增 4 个」「管理员已创建」。
   > 在 PythonAnywhere 的网页控制台里中文会显示成 `æ°æ®åº` 这样的乱码，
   > 那是终端按 Latin-1 解读 UTF-8 的结果，**数据库里存的没问题** ——
   > 用浏览器访问 `/api/rooms` 看到的就是正常中文。下面第 8 步的自检脚本
   > 专门有一条断言用来区分这两种情况。

5. **配置 Web App**：

   - 打开 **Web** 标签页 → **Add a new web app**
   - 选 **Manual configuration**（不要选 Flask 模板，它会生成一个我们不认识的骨架）
   - Python 版本选 **3.13**
   - 在 **Code** 区域，把 `Source code` 设成项目目录，例如 `/home/你的用户名/booking-system`
   - 在 **Virtualenv** 填 `/home/你的用户名/.virtualenvs/booking-env`

6. **修改 WSGI 配置文件**。点 Web 页面里的 `WSGI configuration file` 链接，
   把内容**整个替换**成：

   ```python
   import os
   import sys

   path = "/home/你的用户名/booking-system"
   if path not in sys.path:
       sys.path.insert(0, path)

   os.environ.setdefault("BOOKING_COOKIE_SECURE", "1")
   os.environ.setdefault("BOOKING_DB", path + "/instance/booking.sqlite3")

   from app.wsgi import application
   ```

   > **实测**：这个文件的实际路径是 `/var/www/用户名_pythonanywhere_com_wsgi.py`，
   > 而且**用户名是全小写**的（`UwithCf` → `uwithcf_...`）。用 API 或脚本
   > 写它时别按登录名的大小写去拼，先 `ls /var/www/` 看一眼。

   这里导入的是仓库里的 `app/wsgi.py`，不是在这里重新拼一遍
   `create_app()`。原因：那一行逻辑（补 `sys.path`、建应用、同时暴露
   `application` 和 `app` 两个名字）仓库里已经有实现，**而且有测试**
   （`tests/test_wsgi.py` 会用 `wsgiref` 真起服务器发请求）。部署文件里
   再抄一遍，就等于维护两份随时会走样的代码——而走样的后果是上线 502，
   本地还全绿。

   如果你确实想在这里直接建应用，等价的写法是
   `from app import create_app; application = create_app()`，但那样一来
   覆盖 `app/wsgi.py` 的那几个测试就管不到你实际跑的东西了。

7. **设置环境变量**（重要）。在 Web 页面的 **Environment variables** 区域加：

   | 变量 | 值 | 说明 |
   |---|---|---|
   | `BOOKING_SECRET` | 一串随机字符 | 会话签名密钥。**必须设置**，否则应用直接拒绝启动（多 worker 随机密钥会让会话随机掉线） |
   | `BOOKING_DB` | `/home/你的用户名/booking-system/instance/booking.sqlite3` | 数据库绝对路径 |
   | `BOOKING_COOKIE_SECURE` | `1` | HTTPS 下必须为 1，否则 cookie 有被劫持风险 |
   | `BOOKING_CORS` | 留空 | 只有需要从别的域名调接口时才填，多个用逗号分隔。正常部署前后端同源，**留空** |
   | `BOOKING_TZ_OFFSET` | 留空（默认 `+08:00`） | 业务时区固定偏移，格式 `+HH:MM`/`-HH:MM`。服务器系统时区是 UTC 也不影响“今天”、日期与时间戳 |

   生成密钥的方法（在 Bash 控制台）：

   ```bash
   python -c "import secrets; print(secrets.token_hex(32))"
   ```

   > **实测**：第 6 步的 WSGI 文件里已经用 `os.environ.setdefault()` 兜了
   > `BOOKING_DB` 与 `BOOKING_COOKIE_SECURE` 两项，所以这两项**不填也能跑**
   > （线上验证过）。`BOOKING_SECRET` 没有兜底值，**必须在这里填**：不填的话
    > 应用每次重新加载都会换一个随机密钥，已登录的人全部掉线，管理员改的
    > 密码也会因为 `token_version` 会话失效而看起来「没生效」。
    > 现在未设置 `BOOKING_SECRET` 时会直接抛出清晰错误、应用启动失败
    > （不再静默降级），所以上线时少了这一项立刻就能发现。

8. **Reload**，然后访问 `https://你的用户名.pythonanywhere.com`。

   > **实测**：打开 Web 页面后先看 `/var/www/用户名_pythonanywhere_com_wsgi.py`
   > 是不是你第 6 步写的那份。第一次创建 Web App 时 PythonAnywhere 会生成一个
   > 默认模板（里面是 `# This file contains the WSGI configuration required to
   > serve your web app`），覆盖不彻底就会 502。

**本仓库提供了自检脚本**，可以一次跑完端到端检查（完整模式 27 项，其中版本项会与仓库版本比对，线上落后会 FAIL）：

   ```bash
   # 在你自己电脑上跑，不是服务器上
   python tools/pa_check.py --base https://你的用户名.pythonanywhere.com
   # 只想确认线上正常、不写数据时（不注册、不建/取消预约）
   python tools/pa_check.py --base https://你的用户名.pythonanywhere.com --read-only
   ```

   它覆盖探活、房间列表、中文名往返、注册登录、预约、重复预约被拒、取消、
   未登录越权、安全响应头，并会真的向 `http://` 地址发请求确认强制 HTTPS
   跳转（见下方安全清单）。中文那条专门抓编码事故——PowerShell 的
   `Invoke-RestMethod` 会按 Latin-1 解 JSON，把正常的 `部署自检` 显示成
   `é¨ç½²èªæ£`，看起来像服务端存坏了，其实没坏。

   自检账号说明：学号由 `--base` 经 sha256 推导（`2024` + 6 位数字，跨进程
   稳定），姓名固定为「部署自检」。脚本**先尝试登录该账号，不存在时才注册**，
   所以同一站点反复运行只会留下这一个可识别的账号，不再每次新增随机用户。
   `--read-only` 只登录已有账号、绝不注册，也不会创建/取消预约（相关项显示
   `[SKIP]`）；如果站点还从未完整运行过一次，只读模式会因自检账号不存在而
   报 FAIL。房间检查只要求 `/api/rooms` 返回至少 4 个有效房间且中文名正常，
   不再要求恰好 4 个或必须包含 `A101`；预约时段会自动挑第一个有空位的房间，
   管理员新增/停用/改名房间不会让自检误报。

9. **首次登录立即修改管理员密码**：用第 4 步打印出来的初始密码登录，
   页面会只显示「修改密码」卡片；改完后即可使用全部功能。

   ```bash
    # 把 <初始密码> 换成 seed.py 打印的那一串（或 BOOKING_ADMIN_PASSWORD 的值）
    # 先登录拿 cookie，再改密（改密会把 token_version 加一，旧会话全部失效）
    curl -c c.txt -X POST https://你的用户名.pythonanywhere.com/api/login \
         -H 'Content-Type: application/json' \
         -d '{"student_no":"admin","password":"<初始密码>"}'
    curl -b c.txt -X POST https://你的用户名.pythonanywhere.com/api/password \
         -H 'Content-Type: application/json' \
         -d '{"old_password":"<初始密码>","new_password":"换成你自己的强密码"}'
    ```

   > **实测**：改完之后用旧密码登录必须返回 **401**，用新密码返回 200 且
   > `is_admin` 为 true。只改库不验证这一步，很容易出现「以为改了、其实连的
   > 是另一个库」的情况。

### 释放超时预约

`scripts/release_expired.py` 干**三件事**，前两件都是「时间驱动的状态收尾」，
必须一起跑：

1. 释放「时段已开始、超过宽限期仍未签到」的预约（名额归还）；
2. 把「已签到且时段已结束」的预约标记为 `completed`（否则它们会永远停在
   `confirmed`，后台统计里看起来像一直没结束）；
3. 清理 15 分钟窗口之外的登录失败记录（`login_attempt`）。不清理也不影响
   登录节流的**正确性**（查询自带时间下界），但表只增不减会一直长下去。

脚本结束时会打印 `已释放 N 个超时预约，已结束 M 个到期预约，已清理 K 条
过期登录失败记录`。数据库路径优先级为 `--db` 参数 > `BOOKING_DB` 环境变量 >
默认 `instance/booking.sqlite3`；本地验证可显式指定：

```bash
python scripts/release_expired.py --db instance/booking.sqlite3
```

脚本不会自动创建空库：数据库文件不存在、不是 SQLite 文件或缺少 `user` /
`booking` / `login_attempt` 等必要表时，会打印明确错误并以非零状态退出，
避免把 `BOOKING_DB` 写错路径时悄悄在默认位置建一个空库、再去操作错库。

后台管理页的「立刻释放超时预约」按钮跑的是**同样三件事**（`POST
/api/admin/release-expired`）。两边必须一致：只做前两件的话，管理员点按钮
验证「清理有没有生效」时会看到表还在长，误以为功能坏了。

**免费号怎么让它定期跑**：PythonAnywhere 免费版的定时任务是付费功能，所以
只能走管理页的按钮。脚本本身的判据是**时段开始时间 + 宽限期**，不是预约
创建时间，因此低频运行是安全的——一次运行只会释放「已经开始且超过宽限期还
没签到」的预约，绝不会误伤明天的预约；代价只是被占用的名额可能多等一阵才
归还。早先的实现按创建时间判断，那样凌晨一跑就会把当天晚上所有预约清空，
等于预约功能失效。这条判据正是「低频也能用」的前提，改它之前想清楚。

如果你用的是 2026-01-15 之前注册的老免费号，或者升到了付费版：
**Tasks** 标签页 → 新建任务，命令填（**必须显式带 `--db`**：Tasks 不会继承
Web 标签页里设置的 `BOOKING_DB` 环境变量，不传就会操作默认路径下的库）：

```
/home/你的用户名/.virtualenvs/booking-env/bin/python /home/你的用户名/booking-system/scripts/release_expired.py --db /home/你的用户名/booking-system/instance/booking.sqlite3
```

如果不想改命令行，也可以在命令前加环境变量
`BOOKING_DB=/home/你的用户名/booking-system/instance/booking.sqlite3`（优先级
低于 `--db`）。注意任务命令里的路径要和 Web App 实际使用的库完全一致；写错
路径时脚本会报错退出，而不是新建空库继续跑。

付费版可以设成每小时一次，老免费号只能每天一次。

### 用 HTTP API 完成整套部署（可选）

如果不想在网页上一步步点，PythonAnywhere 提供了完整的 REST API，可以脚本化。
先到 **Account → API Token** 建一个 token，之后所有请求带
`Authorization: Token <token>`。

> 一个绕不开的限制：**`POST /consoles/` 只创建控制台对象，不会启动进程**，
> 官方原文是「NB does not actually start the process. Only connecting to the
> console in a browser will do that.」所以第一次必须由本人在浏览器里点开
> 那个 Bash 控制台，之后 `send_input` 才真正执行命令。

实测可用的调用顺序（`{u}` 换成你的用户名）：

| 步骤 | 请求 |
|---|---|
| 查额度 | `GET /api/v0/user/{u}/cpu/` |
| 建控制台 | `POST /api/v0/user/{u}/consoles/`（需先在浏览器打开它） |
| 跑命令 | `POST /api/v0/user/{u}/consoles/{id}/send_input/`，body `input=命令\n` |
| 读输出 | `GET /api/v0/user/{u}/consoles/{id}/get_latest_output/`（只回约 500 字符） |
| 建 Web App | `POST /api/v0/user/{u}/webapps/`，body `domain_name=xxx.pythonanywhere.com&python_version=python313` |
| 改配置 | `PATCH /api/v0/user/{u}/webapps/{domain}/`，**必须是 JSON**（否则 415） |
| 上线 | `POST /api/v0/user/{u}/webapps/{domain}/reload/` |
| 证书 | `POST /api/v0/user/{u}/webapps/{domain}/ssl/`，body `cert_type=letsencrypt-auto-renew` |

踩过的坑，记下来省得重踩：

- `PATCH /webapps/{domain}/` 用表单编码会返回 **415 Unsupported Media Type**，
  必须带 `Content-Type: application/json` 和真正的 JSON body。
- `POST /webapps/` 用 JSON body 会报 **400 missing_domain_name_error**，
  这个端点反而要表单编码。两个端点要的格式不一样，别想当然。
- 虚拟环境里的 Flask 版本是 **3.1.3**，此时 `flask.__version__` 已废弃
  （会打 `DeprecationWarning`），要查版本请用
  `importlib.metadata.version("flask")`。
- 控制台回显中文是乱码（`æ°æ®åº`），这是终端按 Latin-1 解读 UTF-8，
  不代表数据坏了。验证数据必须走 HTTP 接口，别看着控制台输出下判断。

---

## 方案 B：本地运行（开发用）

```bash
python -m venv .venv
.venv\Scripts\activate          # Windows
pip install -r requirements-dev.txt
python scripts/seed.py
python run.py
```

打开 <http://127.0.0.1:5000>。

跑测试：

```bash
python -m pytest tests/ -v
python tools/mutation_check.py     # 验证并发测试是否真的有效
```

`mutation_check.py` 会在临时目录复制一份项目，只在临时副本里注入「延迟事务 +
check-then-act」缺陷并跑并发测试，运行结束即删除副本，**不会修改工作区里的
`app/services/booking.py` 或 `app/db.py`**；即使中途被强杀，受控源码也不会
停留在变异状态。

---

## 方案 C：其他平台（未逐一验证）

| 平台 | 免费是否要卡 | 能否跑本项目（SQLite） |
|---|---|---|
| Render | 不要（官方免费 Web Service 说明无需信用卡，2026-12 检索；控制台以实际页面为准） | ❌ 免费实例的磁盘是临时的，每次重新部署/重启/休眠都会清空，`instance/booking.sqlite3` 活不过一晚；持久磁盘（Persistent Disk）只对付费实例开放 |
| Railway | 不要（官方 Free 计划 2026-12 确认无需信用卡） | 未验证（配置文件已备，但未跑过真实构建） |
| Fly.io | 未验证 | 未验证 |
| Koyeb | 新用户不再提供免费档（2026-02 并入 Mistral；仅旧免费/Starter 组织保留），新注册只能付费 | — |
| Vercel | — | ❌ Serverless 无持久磁盘，SQLite 无法使用 |

**本项目用 SQLite，必须要有持久磁盘**，这一条直接排除了所有 Serverless 平台，
也把 Render 的免费实例排除了——不是因为要绑卡，恰恰是因为它不绑卡也能用，
所以它的免费额度里根本没有磁盘。

> 反面提醒：其他项目（比如不需要持久化的、或者每次启动重建索引的）在 Render
> 免费实例上是能跑的。判断标准只有一条——**下次重启后数据还要不要**。

---

## 安全清单（上线前逐项确认）

- [ ] `BOOKING_SECRET` 已设为随机值，且没有提交到代码仓库
- [ ] `BOOKING_COOKIE_SECURE=1`（HTTPS 环境下）
- [ ] 管理员初始密码已改掉（新建库用 seed 打印的随机密码；老库仍在用 `admin12345` 的账号会被自动标记，登录后必须改密）
- [ ] `instance/` 目录不在 Web 可访问路径下（Flask 默认已隔离）
- [ ] 数据库文件权限为 600（`chmod 600 instance/booking.sqlite3`）
- [ ] 已确认 `.gitignore` 排除了 `instance/`，数据库不会进仓库
- [ ] `BOOKING_CORS` 保持留空（除非确实要从别的域名调接口）
- [ ] 访问 `/health` 返回 `{"ok": true, "database": "ok"}`；返回 503 说明
      数据库有问题，别当成平台抽风
- [ ] 定时任务里**同时**调了 `release_expired` 与 `purge_old_attempts`
      （或直接用 `scripts/release_expired.py`，两者都在里面）。免费号没有
      定时任务时，这条退化成「记得偶尔点一下后台的释放按钮」
- [ ] 响应头里有 `Content-Security-Policy`（用浏览器 F12 的 Network 面板看一眼
      任意响应即可）。这条头只允许同源资源，所以**如果你在模板里加过内联脚本
      或 CDN 链接，页面会直接白屏**——那是 CSP 在起作用，不是服务器坏了
- [ ] 跑一遍 `python tools/pa_check.py --base https://你的域名`，完整模式 27 项全过
      （若只想只读检查，用 `--read-only`，此时跳过写操作项）

> 上面这些在真实免费号上逐条验过（2026-12-10）。其中响应头三项
> （`X-Frame-Options: DENY`、`X-Content-Type-Options: nosniff`、
> `Content-Security-Policy`）是站点起来之后直接 `curl -I` 确认的。
>
> 强制 HTTPS 跳转需要单独说明：**应用代码本身不实现 HTTP→HTTPS 重定向**
> （`app/factory.py` 没有相关逻辑），线上依赖部署平台配置——PythonAnywhere
> 在 Web 标签页打开 **Force HTTPS**，平台层对 `http://` 请求返回 301/302 并
> 指向 `https://`。`tools/pa_check.py` 的「强制 HTTPS 跳转可用」一项会真实
> 向 `http://` 版本发请求，断言返回 301/302 且 `Location` 以 `https://` 开头；
> 平台没开 Force HTTPS 或网络不可达时会明确 FAIL。该探测不依赖本机已联网
> 运行，上线后应在能访问站点的环境执行一次 `pa_check.py` 确认。

### 登录节流：学号 + IP 双维度

现在两个维度**同时**计数，任一超过阈值就拦住：

| 维度 | 阈值 | 防的是什么 |
|---|---|---|
| 学号 | 5 次 / 15 分钟 | 拿一个学号猛试密码 |
| IP | 20 次 / 15 分钟 | 同一个 IP 换很多学号爆破 |

IP 阈值刻意比学号宽松（20 vs 5）：校园网/NAT 下很多人共用一个出口 IP，
太严会把无辜同学一起锁住。两个维度一起用，才能同时挡住「一个 IP 打多个
学号」和「多个 IP 打一个学号」这两种方向相反的攻击。

来源 IP 默认只取 `request.remote_addr`，**不读** `X-Forwarded-For`：那个头
客户端可以随便写，照着它计数等于让攻击者每次换个假 IP 就绕过限制。只有
站点确实部署在**可信反向代理**后、代理会覆盖这个头时，才由运维显式设置
`BOOKING_TRUST_X_FORWARDED_FOR=1`，此时**只取最右侧一段**（最靠近本代理的一跳）；
空值或非法值回退到连接地址。不要取最左侧——最左侧是客户端可以任意伪造的值。

### 升级已有部署时

改过 `schema.sql` 的版本**不要**手工执行 SQL，直接重启进程即可：
`init_db()` 会先跑建表脚本（全新库一步到位），再按 `PRAGMA user_version`
补增量迁移。启动日志里只会列出**真正改了结构**的迁移条目，全新部署看到
的是空的——这不是没生效，是本来就没什么可改。

升级前的旧会话不会失效（`token_version` 新列默认 0，老 cookie 里没有这个
字段也按 0 处理），所以不会把在线用户集体踢下线。

本次升级还多两件事，都不需要人工干预：

1. 新列 `user.must_change_password`、`login_attempt.ip` 由 v4/v5 迁移自动补齐，
   老记录的 `ip` 为 NULL，不参与 IP 计数，不会在升级瞬间误伤任何人。
2. `init_db()` 会按 hash 识别**仍然使用旧默认口令 `admin12345` 的管理员**，
   给他们打上「必须改密」标记。这些账号登录照常成功，只是会被引导去改密；
   已经改过密码的管理员完全无感。若线上管理员仍依赖自动化脚本用旧口令调用
   业务接口，请先改脚本里的密码再重启。

从旧默认口令迁移的完整步骤：正常 reload 应用 → 用 `admin / admin12345` 登录
（会被强制带到改密页）→ 设置新强密码 → 更新任何保存了旧口令的脚本。

---

## 已知限制

1. **单机 SQLite**：数据库和 Web 进程必须在同一台机器。想水平扩展必须换
   PostgreSQL，把 `app/db.py` 的连接层抽象掉即可（schema 基本兼容）。
2. **无邮件/短信通知**：没有邮件服务器，预约提醒只能靠用户自己看页面。
3. **注册无验证码**：注册接口理论上可被脚本批量调用。登录已有节流
   （5 次/15 分钟），注册没有；若真有滥用，需要加 IP 频率限制
   （`flask-limiter`）或邀请码。
4. **超时释放依赖定时任务**：PythonAnywhere 免费版没有定时任务，见上文。
5. **停用房间不会自动取消已有预约**：这是有意的设计，避免用户到门口发现
   位置没了。管理员在停用时会看到 `affected` 数量，需要自己通知这些人。
6. **免费 Web App 闲置 1 个月会到期**：到期日写在 Web 页面顶部（实测创建当天是
   2027-01-10；2026-01-15 后新号规则）。到期前登录控制台并点击续期/重新启用按钮
   （平台会发邮件提醒）；**过期后网站直接下线**，放在简历上的链接会变成 404。
7. **每天 100 CPU 秒**：实测自检脚本跑一轮会消耗几秒。正常演示够用，
   但如果有人写脚本刷接口，一天的额度会被很快吃完，之后站点返回 503
   直到第二天 UTC 06:00 重置。
