# 接口参考

所有接口都在 `/api` 前缀下（页面路由 `/`、探活 `/health` 除外）。请求和
响应都是 JSON，字符集 UTF-8。

## 统一响应格式

成功：

```json
{"ok": true, "data": ...}
```

失败：

```json
{"ok": false, "code": "machine_readable", "error": "给你看的人话"}
```

`code` 是给代码做分支判断的，`error` 是给人看的。**两个都必须有**：只给
`error` 前端没法可靠地分支（文案一改就崩），只给 `code` 用户看不懂。

`data` 可能**完全不出现**（纯动作接口，如 `/api/logout`），也可能显式是
`null`（`/api/me` 未登录）。这不是随意的差别：`/api/me` 必须能区分
「请求成功但没登录」和「响应格式不对」，所以它永远有 `data` 字段。

### HTTP 状态码

| 状态 | 含义 | 典型 `code` |
| --- | --- | --- |
| 200 | 成功 | — |
| 201 | 创建成功 | — |
| 400 | 这次请求的输入不对 | `bad_request`、`bad_day`、`past_day`、`too_far`、`past_period`、`too_early`、`too_late`、`weak_password`、`old_password_wrong` |
| 401 | 没登录 / 凭据不对 | `login_required`、`bad_credentials` |
| 403 | 登录了但没权限 / 需要先改初始密码 | `forbidden`、`password_change_required` |
| 404 | 目标不存在 | `not_found`、`room_not_found`、`no_such_slot`、`http_404` |
| 405 | 请求方法不允许 | `http_405` |
| 409 | 当前状态不允许这个操作 | `slot_full`、`slot_closed`、`duplicate_period`、`not_cancellable`、`cancel_too_late`、`not_checkinable`、`already_checked_in`、`room_name_taken`、`student_no_taken`、`code_exhausted` |
| 413 | 请求体过大（上限 64 KB） | `http_413` |
| 429 | 操作太频繁 | `too_many_attempts` |
| 500 | 服务端异常（不泄露堆栈） | `server_error` |
| 503 | `/health` 探活时数据库不可用 | — |

**400 和 409 的界线**：400 是「你这次传的东西不合法」（参数不是整数、
日期格式错、密码太短）；409 是「参数没问题，但当前状态不允许」（位置已满、
时段被关闭、时段已开始不能取消、房间重名）。前端对 409 通常应该提示
「刷新一下试试」，对 400 应该提示「改一下输入」。

**`old_password_wrong` 是 400 不是 401**，这是刻意的。用户在改密码表单里
打错一个原密码，如果用 401，前端会当成「登录失效」跳转到登录页——人明明
还登录着，一转眼被踢出去，体验极差。

**`password_change_required` 是 403**：新建的管理员拿的是一次性随机密码，
登录成功但业务接口全部返回这个码，只有 `/api/password`（改密）、`/api/me`
（查当前用户）和 `/api/logout` 放行。前端收到后把界面切到改密表单；改密
成功后标记自动清除，无需重新登录。

---

## 认证

### `POST /api/register`

注册并自动登录。成功 `201`。

请求：

```json
{"student_no": "20250001", "name": "张三", "password": "至少8位"}
```

| 字段 | 规则 |
| --- | --- |
| `student_no` | 必填，4–12 位字母数字，全库唯一 |
| `name` | 必填，1–20 字 |
| `password` | 必填，长度 ≥ 8 |

成功返回 `user` 对象（见下）。失败：`bad_student_no`(400)、`bad_name`(400)、
`weak_password`(400)、`student_no_taken`(409)。

### `POST /api/login`

```json
{"student_no": "20250001", "password": "..."}
```

成功返回 `user` 对象。失败 `bad_credentials`(401)、`too_many_attempts`(429)。

**学号不存在和密码错误都返回同一个 `bad_credentials`**，不区分。区分开等于
提供一个「这个学号存在吗」的查询接口。

同 `student_no` 在 15 分钟内失败 5 次即锁定，返回 429。计数存在
`login_attempt` 表里而不是进程内存——多 worker 部署时进程内的计数会被
轮询绕开。登录成功会清空该学号的失败记录。

### `POST /api/logout`

清会话。无需登录（本来就可能是失效会话）。响应不含 `data`。

### `GET /api/me`

返回当前用户，未登录时 `{"ok": true, "data": null}`。这是一次探测：
前端启动时用它判断要不要渲染登录框。

### `POST /api/password`

需要登录。

```json
{"old_password": "...", "new_password": "至少8位"}
```

改密码会让**其它设备**上的会话立即失效（`user.token_version` +1，cookie
里的版本号对不上就作废）。当前这台设备会拿到新版本号，不会被自己踢下线。

失败：`old_password_wrong`(400)、`weak_password`(400)、`too_many_attempts`(429；
旧密码连续错误 5 次后进入节流)。

### `user` 对象

```json
{"id": 1, "student_no": "20250001", "name": "张三", "role": "student",
 "is_admin": false, "must_change_password": false}
```

---

## 房间与可用性

### `GET /api/rooms`

公开（不需要登录）。只返回**启用中**的房间，按类型和名称排序。

```json
{"id": 3, "name": "静园A-201", "building": "静园", "capacity": 30,
 "kind": "study", "open_period": 8, "close_period": 22, "note": ""}
```

`kind` 是 `study`（自习室，按座位数）或 `lab`（实验室，整间）。`capacity`
是同一时段能容纳的人数——自习室 30、实验室 1，两者的代码路径完全一样。

时段编号 `period` 表示「几点开始的这一小时」，取值 `0–23`。

### `GET /api/availability?day=YYYY-MM-DD`

公开，但登录后会带上 `mine` 标记。`day` 省略时取今天。

```json
{"day": "2026-03-05",
 "rooms": [
   {"room_id": 3, "name": "静园A-201", "building": "静园", "kind": "study",
    "capacity": 30,
    "slots": [
      {"period": 8, "label": "08:00-09:00", "booked": 4, "capacity": 30,
       "closed": false, "full": false, "mine": false, "started": false}
    ]}
 ]}
```

房间对象里的 `slots` 只包含该房间**自己的营业时段**
（`open_period` 到 `close_period - 1`），前端不需要自己裁剪。`label` 由
服务端生成，免得前端各处自己拼 `08:00-09:00` 然后格式不一致。

`mine` 由**服务端**计算，不让前端从预约列表反推：预约列表是分页的，前端
手里只有当前页，第 2 页的预约会被错标成「可约」，用户点下去就是重复预约
失败。

`started` 由服务端按业务时区判断该时段是否已经开始；前端据此禁用按钮，
避免用户点了之后才从接口拿到 `past_period`。今天的时段会随时间变化，
不要用浏览器本地时钟判断。

这个接口是热路径，`slot` 用**一条** SQL 全部取回再按房间分组，不是在房间
循环里逐个查——9 个房间就是 10 次往返。

### `GET /api/days`

可预约日期列表，长度由 `setting.max_advance_days` 决定（默认 7 天，含今天）。
`data` 直接是数组：

```json
[{"day": "2026-03-05", "label": "2026年3月5日"}, ...]
```

`label` 带年份，跨年时可预约日期不会和今年的日期混淆（真正的日期判断
仍以 `day` 的 ISO 字段为准）。

---

## 预约

### `POST /api/bookings`

需要登录。抢一个时段。

```json
{"room_id": 3, "day": "2026-03-05", "period": 14}
```

成功 `201`：

```json
{"id": 88, "code": "K7M2QX", "room_name": "静园A-201",
 "day": "2026-03-05", "period": 14, "period_label": "14:00-15:00"}
```

失败：

| `code` | 状态 | 原因 |
| --- | --- | --- |
| `bad_day` / `past_day` / `too_far` | 400 | 日期格式错 / 已过去 / 超出可提前天数 |
| `past_period` | 400 | 今天这个时段已经开始了 |
| `bad_request` | 400 | 参数不是整数或超范围 |
| `room_not_found` | 404 | 房间不存在或已停用 |
| `slot_closed` | 409 | 该时段被管理员关闭 |
| `slot_full` | 409 | 满了 |
| `duplicate_period` | 409 | 你在同一时段已有一个有效预约（跨房间也算同一时段） |

**并发安全**靠一条带条件的原子更新完成，没有应用层锁：

```sql
UPDATE slot SET booked_count = booked_count + 1
 WHERE id = ? AND closed = 0
   AND booked_count < (SELECT capacity FROM room WHERE id = slot.room_id)
```

`rowcount == 0` 就是抢失败。`duplicate_period` 由部分唯一索引
`uq_booking_user_slot_active ON booking(user_id, day, period) WHERE status = 'confirmed'`
兜底——它只管「有效」的预约，所以取消之后同一时段还能再约。

### `GET /api/bookings`

需要登录。我的预约，分页。

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `page` | 1 | 从 1 开始 |
| `per_page` | 20 | 1–100 |
| `all` | 关 | `1`/`true`/`yes` 时包含已结束的 |
| `status` | 无 | `confirmed`/`cancelled`/`released`/`completed`；给了它就优先于 `all` |

```json
{"items": [...], "total": 37, "page": 1, "per_page": 20, "pages": 2}
```

### `DELETE /api/bookings/<id>`

需要登录，只能取消自己的。立即归还名额。

**时段开始后不允许取消**（`cancel_too_late` 409）。名额是按时段占的，时段
已经开始还允许取消，等于让人先占住位置再反悔，而想约的人早被挡在门外。
时段开始后走签到流程；不签到则由定时任务按「未签到」释放成 `released`。

`not_cancellable`(409) 表示这条预约已经不是 `confirmed` 状态。

### `POST /api/bookings/<id>/checkin`

需要登录，只能给自己的预约签到。

签到窗口是「时段开始前 15 分钟」到「时段开始 + 宽限期」。窗口外返回
`too_early`(400) 或 `too_late`(400)；状态不对返回 `not_checkinable`(409)；
重复签到返回 `already_checked_in`(409)。

宽限期默认 30 分钟，可在管理端调整（`hold_minutes`，5–240）。同一个值既
是签到截止时间也是超时释放判据——两者不一致会造出「能约但不能签」的死区。

---

## 管理接口

以下全部需要**管理员**身份，普通用户得到 `forbidden`(403)，未登录得到
`login_required`(401)。

### `GET /api/admin/rooms`

和 `/api/rooms` 的区别：**包含已停用的房间**。对外的接口只给启用中的，
管理员看不到自己停用过的房间就没法把它恢复回来。额外返回 `active` 字段。

### `POST /api/admin/rooms`

```json
{"name": "静园A-201", "building": "静园", "capacity": 30,
 "kind": "study", "open_period": 8, "close_period": 22, "note": ""}
```

成功 `201`，返回 `{"id": 4}`。重名返回 `room_name_taken`(409) 而不是 500。

### `POST /api/admin/slots/close`

关闭某房间某天（维修、节假日），可以只关指定时段。

```json
{"room_id": 3, "day": "2026-03-05", "periods": [14, 15]}
```

`periods` 省略或传 `null` 表示关全天。返回：

```json
{"closed": 2, "affected": 2}
```

注意 `closed` 是**实际被改动的时段行数**，不是布尔值——它同时回答了「关掉
了没」和「关掉了几个」。两个数字含义不同：`closed` 是变动了多少个时段格，
`affected` 是这些格里还有多少条 `confirmed` 预约会受影响（要通知的人数）。

即使那个日期**还从没人预约过**，也会先把时段行补出来再改标志——直接
`UPDATE slot SET closed = 1` 对不存在的行影响 0 行却返回成功，管理员以为
关掉了、用户照样约得上。所以正常情况下 `closed` 应该正好等于你要关的
时段数（关全天时等于房间的营业时段数，比如 8–22 就是 14）。

### `POST /api/admin/slots/open`

撤销上面的关闭，请求格式相同。返回的 `closed` 同样是**被改动的行数**
（重开时就是「开放了几个时段」）：

### `GET /api/admin/settings`

```json
{
  "max_advance_days": 7,
  "hold_minutes": 30,
  "limits": {
    "max_advance_days": {"min": 1, "max": 30},
    "hold_minutes": {"min": 5, "max": 240}
  }
}
```

### `POST /api/admin/settings`

请求示例（只传要改的键即可）；返回改完的完整设置，结构同
`GET /api/admin/settings`（含 `limits`）。

```json
{"max_advance_days": 14, "hold_minutes": 60}
```

范围：`max_advance_days` 1–30，`hold_minutes` 5–240。存在 `setting` 表里，
改完立刻生效，不需要重启进程。

### `POST /api/admin/rooms/<id>/active`

```json
{"active": false}
```

`active` 必须是 JSON 布尔（`true`/`false`），传 `0`/`1` 字符串会被拒绝。

返回 `{"active": false, "affected": 12}`，`affected` 是**今天及以后**还会
受影响的 `confirmed` 预约数，让管理员知道该通知多少人。

**停用不会取消已有预约。** 已发出的预约是承诺，偷偷取消会让人到门口才
发现位置没了。停用只挡新预约（`ensure_slots()` 里带 `WHERE active = 1`）。

### `POST /api/admin/release-expired`

手动跑一次定时任务。这个接口必须和 `scripts/release_expired.py` 做**完全
同样的三件事**：

```json
{"released": 3, "completed": 5, "purged": 7}
```

- `released`：未签到且已过宽限期的预约
- `completed`：已签到且时段已结束的预约
- `purged`：清理掉的过期登录失败记录

### `GET /api/admin/stats`

```json
{"active_bookings": 12, "total_bookings": 340, "completed_bookings": 180,
 "released_bookings": 49, "users": 210, "rooms": 8,
 "settings": {"max_advance_days": 7, "hold_minutes": 30,
              "limits": {"max_advance_days": {"min": 1, "max": 30},
                         "hold_minutes": {"min": 5, "max": 240}}}}
```

口径写清楚了才好解释：`active_bookings` 只算**今天及以后**仍为 `confirmed`
的预约（昨天已确认但尚未被定时任务释放的记录不算有效）；已完成、已释放、
已取消是各自独立的状态，管理员才不会觉得「总数怎么和有效数对不上」。
`total_bookings = confirmed + cancelled + released + completed`。

### `GET /api/admin/bookings`

全量预约查询。

| 参数 | 说明 |
| --- | --- |
| `day` | `YYYY-MM-DD` |
| `room_id` | 房间编号 |
| `status` | 四种状态之一 |
| `q` | 关键字，同时匹配学号、姓名、预约码 |
| `page` / `per_page` | 同 `/api/bookings` |

返回结构同 `/api/bookings`。每条记录**同时**有 `room_id` 和 `room_name`：
只有名字的话前端下拉框无法按 id 精确定位（房间改名过就会撞），只有 id
的话管理员得自己对照。

`q` 里的 `%` 和 `_` 会被转义，不会退化成通配符。

### `GET /api/admin/bookings.csv`

导出，跟随与上面**完全相同**的筛选参数。查询和导出共用同一份
`_filter_clause()`——两处各写一遍的结果就是「界面上 12 行、导出 15 行」。

响应是 CSV 文件：

- 开头带 `\ufeff` BOM，否则 Excel 在中文 Windows 上按 GBK 解释、双击就乱码
- `Content-Disposition` 同时给 ASCII 的 `filename` 和 RFC 5987 的
  `filename*=UTF-8''...`，老浏览器也能拿到可用的文件名
- `Cache-Control: no-store`——导出内容含全部人的学号姓名，不能被中间层缓存
- 单元格以 `=` `+` `-` `@` 开头时前缀一个单引号，防 Excel 公式注入。
  姓名是用户填的，注册一个叫 `=HYPERLINK(...)` 的账号，管理员导出后打开
  就能触发

---

## 其他

### `GET /health`

不是 `/api` 下。真查一次数据库而不是无脑回 200——探活就是为了发现「进程
活着但用不了」。

```json
{"ok": true, "service": "booking", "version": "1.1.0", "database": "ok",
 "server_time": "2026-12-15 22:00:00", "timezone": "UTC+08:00"}
```

`version` 取自仓库 `app/__init__.py`（示例值仅示意，以实际发布为准）；`server_time` 是
业务时区墙上时间（默认 `+08:00`，可用 `BOOKING_TZ_OFFSET` 覆盖），`timezone` 为对应偏移。
部署自检 `tools/pa_check.py` 会把线上 `version` 与本地仓库版本比对。

数据库不可用时 `503` + `{"database": "unavailable"}`。

### `GET /`

返回单页应用外壳 `app/templates/index.html`。
