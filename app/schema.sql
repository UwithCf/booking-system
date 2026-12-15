-- 自习室 / 实验室预约系统 schema
--
-- 并发控制的核心设计（改表前请先读这段）：
--
-- `slot` 表把每个 (房间, 日期, 时段) 预先物化成一行，并保存
-- `booked_count`。抢号靠一条带条件的 UPDATE 完成判断+自增，
-- 见 services/booking.py。不要在应用层改成「先 SELECT 再 UPDATE」，
-- 那会产生 check-then-act 竞态，在并发下必然超卖。
--
-- `booking` 表保存预约流水，取消时不删行而是改 status，保留审计。
--
-- 时间字段一律是**本地时间**。默认值写成 `datetime('now','localtime')`
-- 而不是 `datetime('now')`：后者是 UTC，和 `day`/`period` 表达的本地
-- 时间混在一起，在中国时区会差 8 小时。应用层写入时也统一用 Python
-- 的本地时间（见 booking._now_text），这里的默认值只是兜底。

CREATE TABLE IF NOT EXISTS "user" (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    student_no    TEXT    NOT NULL UNIQUE,
    name          TEXT    NOT NULL,
    password_hash TEXT    NOT NULL,
    role          TEXT    NOT NULL DEFAULT 'student'
                          CHECK (role IN ('student', 'admin')),
    created_at    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    -- 会话版本号。改密码时 +1，于是所有带旧版本号的 cookie 立即失效。
    -- 会话是无状态签名 cookie，没有这一列就没法「改密后踢掉其它设备」。
    -- 默认 0 让升级前签发的旧 cookie（里面没有这个字段）继续可用，
    -- 部署时不会把所有人集体踢下线。详见 app/migrations.py。
    token_version INTEGER NOT NULL DEFAULT 0,
    -- 首次登录强制改密标记。seed 创建的新管理员会带上它；老库/学生账号
    -- 默认 0，避免升级后把所有人集体拦在改密页。改密成功后由服务端清掉。
    must_change_password INTEGER NOT NULL DEFAULT 0 CHECK (must_change_password IN (0, 1))
);

CREATE TABLE IF NOT EXISTS room (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    name         TEXT    NOT NULL UNIQUE,
    building     TEXT    NOT NULL DEFAULT '',
    -- capacity 同时表达两种业务语义：
    --   1  = 整间预约（实验室）
    --   >1 = 座位式预约（自习室，同房间同时段可多人）
    capacity     INTEGER NOT NULL DEFAULT 1 CHECK (capacity >= 1),
    kind         TEXT    NOT NULL DEFAULT 'study'
                         CHECK (kind IN ('study', 'lab')),
    open_period  INTEGER NOT NULL DEFAULT 8  CHECK (open_period BETWEEN 0 AND 23),
    close_period INTEGER NOT NULL DEFAULT 22 CHECK (close_period BETWEEN 1 AND 24),
    active       INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0, 1)),
    note         TEXT    NOT NULL DEFAULT '',
    CHECK (close_period > open_period)
);

-- 每个房间每天每个时段的可用状态。
-- booked_count 与 room.capacity 比较得出「是否已满」，不单独存满/未满，
-- 避免两处状态不一致。
CREATE TABLE IF NOT EXISTS slot (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    room_id      INTEGER NOT NULL REFERENCES room(id) ON DELETE CASCADE,
    day          TEXT    NOT NULL,              -- 'YYYY-MM-DD'
    period       INTEGER NOT NULL,              -- 时段起点小时，8 表示 08:00-09:00
    booked_count INTEGER NOT NULL DEFAULT 0 CHECK (booked_count >= 0),
    -- closed 用于停用（节假日、维修），与「满」区分开
    closed       INTEGER NOT NULL DEFAULT 0 CHECK (closed IN (0, 1)),
    UNIQUE (room_id, day, period),
    CHECK (period BETWEEN 0 AND 23),
    -- day 必须是 'YYYY-MM-DD'。SQLite 没有日期类型，用长度+分隔符兜底，
    -- 防止 '2025-1-1' 与 '2025-01-01' 被当成两个不同的日期。
    CHECK (length(day) = 10 AND substr(day, 5, 1) = '-' AND substr(day, 8, 1) = '-')
);

CREATE INDEX IF NOT EXISTS idx_slot_room_day ON slot (room_id, day);

CREATE TABLE IF NOT EXISTS booking (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    code          TEXT    NOT NULL UNIQUE,      -- 取书用的短码，非自增 id
    user_id       INTEGER NOT NULL REFERENCES "user"(id) ON DELETE CASCADE,
    slot_id       INTEGER NOT NULL REFERENCES slot(id) ON DELETE CASCADE,
    room_id       INTEGER NOT NULL,
    day           TEXT    NOT NULL,
    period        INTEGER NOT NULL,
    status        TEXT    NOT NULL DEFAULT 'confirmed'
                          CHECK (status IN ('confirmed', 'cancelled', 'released', 'completed')),
    checked_in_at TEXT,
    created_at    TEXT    NOT NULL DEFAULT (datetime('now', 'localtime')),
    closed_at     TEXT,
    close_reason  TEXT    NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_booking_user ON booking (user_id, day);
CREATE INDEX IF NOT EXISTS idx_booking_slot ON booking (slot_id);
-- 管理员停用房间时按 (房间, 状态, 日期) 统计受影响的预约，
-- 没有这个索引会全表扫描。
CREATE INDEX IF NOT EXISTS idx_booking_room_status_day
    ON booking (room_id, status, day);
-- 管理端「按日期查全部预约」走这个索引。预约流水只增不减，
-- 没有索引的话几个月后翻页就开始明显变慢。
CREATE INDEX IF NOT EXISTS idx_booking_day_status ON booking (day, status);
-- 同一个人在同一时段只能有一个生效预约，防止同时占两个房间。
-- 用部分索引而不是普通唯一索引，因为取消掉的历史记录必须保留。
CREATE UNIQUE INDEX IF NOT EXISTS uq_booking_user_slot_active
    ON booking (user_id, day, period) WHERE status = 'confirmed';

-- 登录失败记录，用于节流。
--
-- 为什么不放进程内存：PythonAnywhere 是多 worker 部署，每个进程各记各的，
-- 攻击者轮流打不同进程就绕开了限制。失败记录必须共享，而本项目唯一的
-- 共享存储就是数据库。
-- 只记失败；登录成功后该学号的记录会被清掉，正常用户不会撞上限制。
CREATE TABLE IF NOT EXISTS login_attempt (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    student_no TEXT    NOT NULL,
    at         TEXT    NOT NULL,
    -- 来源 IP。可为空：升级前的老记录没有这一列，老库补齐后值为 NULL。
    -- 记录 IP 才能识别「同一个 IP 换不同学号爆破」这种模式。
    ip         TEXT
);

CREATE INDEX IF NOT EXISTS idx_login_attempt ON login_attempt (student_no, at);
CREATE INDEX IF NOT EXISTS idx_login_attempt_ip ON login_attempt (ip, at);

-- 运行期配置（不写死在代码里、改了不用重启进程那一类）。
-- 目前使用两个键：
--   max_advance_days  最高可提前几天预约
--   hold_minutes      未签到自动释放的宽限期，同时等于签到截止时间
-- 读写都走 booking.get_int_setting / set_int_setting，带范围校验。
-- 这张表以前被建出来却没人读写，属于「说了要做却没做」的假功能。
CREATE TABLE IF NOT EXISTS setting (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- 初始值。用 INSERT OR IGNORE 保证重复初始化不会覆盖管理员改过的值。
INSERT OR IGNORE INTO setting (key, value) VALUES ('max_advance_days', '7');
INSERT OR IGNORE INTO setting (key, value) VALUES ('hold_minutes', '30');

-- 关于「本文件只描述最新结构」
-- --------------------------
-- 上面全是 CREATE ... IF NOT EXISTS，而这对**已经存在**的表完全不起作用：
-- 给 user 加一列之后再执行一遍，那一列根本不会出现，接口随后在
-- `no such column` 上 500。所以老库的增量改动写在 app/migrations.py 里，
-- 版本号存在 PRAGMA user_version。改结构请同时改两处：
--   1. 这里（全新库一步到位）
--   2. migrations.py 里追加一条迁移（老库增量补齐）
