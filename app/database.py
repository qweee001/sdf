from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from collections.abc import Callable
from datetime import datetime, timedelta, timezone

import aiosqlite

# 同群並行場景上限（多目標演繹）。索引改 per-target 後，群內可同時有多場。
# 這個值只當「上限」用：夾進 [1, 32]，永遠生效——設 0 不再等於無限並行
# （舊索引時代 0 才是單場；現在單場該用 SCENE_ENABLED=0，靠這個 knob 反推會炸場）。
def _scene_max_parallel() -> int:
    try:
        n = int(os.getenv("SCENE_MAX_PARALLEL", "3") or 3)
    except (TypeError, ValueError):
        n = 3
    return max(1, min(32, n))


_MAX_PARALLEL_SCENES = _scene_max_parallel()


_FIXED_LIVE_TEST_ACCOUNT_IDS = {
    "2ce525dfb0d4",
    "faa9a202f96e",
    "038632e4395b",
    "e63e27a4340d",
}
_FIXED_LIVE_TEST_ACCOUNT_PROFILES = {
    "2ce525dfb0d4": "21",
    "faa9a202f96e": "25",
    "038632e4395b": "29",
    "e63e27a4340d": "34",
}
_FIXED_LIVE_TEST_GROUP_ID = -5428680940
_FIXED_LIVE_TEST_DURATION_SECONDS = 3_600
_FIXED_LIVE_TEST_EVENT_CAP = 40
_FIXED_LIVE_TEST_SCHEDULE_SIZE = 30


def hot_budget(human_5m: int) -> int:
    """熱場 5 分鐘發言額度：真人越兇放越寬（2→8），避免越熱越隱形。

    3 則／分的群 5 分鐘就有 15 則真人，舊式 2 則額度等於水軍只佔 13%、
    四號輪流排還常常整段隱形；改成每 10 則真人多給 1 則。
    """
    return 3 + min(7, max(0, int(human_5m)) // 8)


def hot_claim_window(human_5m: int) -> int:
    """熱場群級鎖秒數：極熱（≥30 則/5 分）縮到 12 秒，讓不同帳號輪流露臉。"""
    return 12 if int(human_5m) >= 30 else 20


# 「還活著的佔位」。熱場群裡七成佔位死於插話取消或超長丟棄，
# 舊式按 raw 佔位計額度＝自己把自己鎖死 10 分鐘（實測 25 分鐘零發言）。
# 佔位一旦被取消／被政策丟掉／已送出，立刻把額度讓回來。
_LIVE_CLAIM_SQL = (
    "SELECT c.group_id AS group_id, c.message_id AS message_id, c.stage AS stage, "
    "c.reason AS reason, c.at AS at, "
    "CASE WHEN EXISTS ("
    "SELECT 1 FROM reply_events t WHERE t.group_id = c.group_id "
    "AND t.message_id = c.message_id AND t.stage IN ('cancel', 'policy', 'send')"
    ") THEN 0 ELSE 1 END AS live "
    "FROM reply_events c WHERE c.at >= strftime('%s', 'now') - 86400"
)


class Database:
    """資料層 - 簡化 schema，按帳號/群組存記憶，按群組限流防膨脹"""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._db: aiosqlite.Connection | None = None
        self._write_lock = asyncio.Lock()
        self._media_budget_lock = asyncio.Lock()
        # 跨協程所有寫入主連線 self._c 必須共用同一把鎖，避免交易交錯與 SQLITE_BUSY 衝突
        self._claim_lock = self._write_lock
        self._settings_lock = asyncio.Lock()
        self._event_lock = self._write_lock
        self._immediate_tx_lock = asyncio.Lock()
        # WAL 是否真的生效（connect 時讀回 journal_mode 驗證）
        self.journal_mode: str = ""
        self.last_pragma_warning: str = ""
        # 寫入鎖重試計數（/api/status 看得到，用來判斷 locked 有多頻繁）
        self.lock_retries: int = 0
        self.lock_failures: int = 0

    @property
    def _c(self) -> aiosqlite.Connection:
        if self._db is None:
            raise RuntimeError("資料庫未連線")
        return self._db

    # ---------- 安全的短查詢（必關游標） ----------
    #
    # 主連線是所有 worker／dashboard／bot 共用的。用 `cur = await _c.execute(...)`
    # 然後只 fetch 不 close，會讓那個 statement 一直活著、在 WAL 下維持一個讀快照；
    # 之後同一條連線要寫入就得「升級交易」，SQLite 直接回 database is locked
    # （SQLITE_BUSY_SNAPSHOT 不吃 busy_timeout，等再久也沒用）。
    # 實測：/health 每次被 Railway 打一次就留一個游標，bot 的寫入就開始間歇性失敗。
    # 這兩個方法用 async with 保證 finalize，外部一律走它們。

    async def scalar(self, sql: str, params: tuple = ()):
        """單值查詢（游標自動關閉）。查不到回 None。"""
        async with self._c.execute(sql, params) as cursor:
            row = await cursor.fetchone()
        return None if row is None else row[0]

    async def rows(self, sql: str, params: tuple = ()) -> list:
        """多列查詢（游標自動關閉）。"""
        async with self._c.execute(sql, params) as cursor:
            return list(await cursor.fetchall())

    async def _commit(self) -> None:
        """提交主連線交易。撞到 locked 就 rollback 再拋，避免殘留交易鎖死連線。

        沒有這一步的話，一次失敗的 commit 會讓連線停在「未結束交易」，
        之後所有寫入（含控制台按「停止」）都會一直 database is locked。
        """
        try:
            await self._c.commit()
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
                raise
            try:
                await self._c.rollback()
            except sqlite3.Error:
                pass
            self.lock_failures += 1
            raise

    async def _write(self, sql: str, params: tuple = (), attempts: int = 6) -> None:
        """主連線寫入：遇到 database is locked 就 rollback＋退避重試。

        busy_timeout 只吸收「等得到」的衝突；升級失敗或連線已卡在未結束交易
        時，必須先 rollback 才能再寫，否則重試幾次都會是同一個 locked。
        """
        delay = 0.05
        async with self._write_lock:
            for attempt in range(attempts):
                try:
                    await self._c.execute(sql, params)
                    await self._commit()
                    return
                except sqlite3.OperationalError as exc:
                    message = str(exc).lower()
                    if "locked" not in message and "busy" not in message:
                        raise
                    try:
                        await self._c.rollback()
                    except sqlite3.Error:
                        pass
                    if attempt == attempts - 1:
                        self.lock_failures += 1
                        raise
                    self.lock_retries += 1
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 2.0)

    def diagnostics(self) -> dict:
        """資料庫鎖的健康資訊（/api/status 用）。"""
        return {
            "journal_mode": self.journal_mode,
            "wal_ok": self.journal_mode == "wal",
            "pragma_warning": self.last_pragma_warning,
            "lock_retries": int(self.lock_retries),
            "lock_failures": int(self.lock_failures),
        }

    async def connect(self):
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._db = await aiosqlite.connect(self.db_path, timeout=60)
        self._db.row_factory = aiosqlite.Row
        await self._init_schema()
        # 三個水軍 worker 共用同一主連線，而 live_test/settings/claim 等路徑用
        # 獨立連線跑 BEGIN IMMEDIATE 寫鎖。預設 busy_timeout 只有 5s，群組爆量時
        # 主連線的寫會被獨立連線的寫鎖卡到「database is locked」（實測 19:11 三號
        # on_message 全炸、proactive 槽位釋放失敗）。WAL 讓讀不擋寫、寫不擋讀，
        # 加上 30s busy timeout 把短衝突吸收掉。
        await self._db.execute("PRAGMA journal_mode=WAL")
        await self._db.execute("PRAGMA busy_timeout=60000")
        await self._db.execute("PRAGMA synchronous=NORMAL")
        # 驗證 WAL 真的生效：Railway 的 volume 若不支援 WAL 需要的 shared memory，
        # 這個 PRAGMA 會靜默失敗（回傳 delete/journal），而 WAL 與 rollback journal
        # 的鎖行為差很多——不檢查就會一直用錯的假設在 debug。
        self.journal_mode = str(
            (await (await self._db.execute("PRAGMA journal_mode")).fetchone())[0]
        ).lower()
        if self.journal_mode != "wal":
            msg = (
                f"WAL 未生效（journal_mode={self.journal_mode}）："
                "寫入鎖行為會退化，database is locked 風險大幅上升"
            )
            print(f"⚠️ [db] {msg}", flush=True)
            self.last_pragma_warning = msg
        await self._init_schema()

    async def _init_schema(self):
        db = self._c
        await db.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                session_key TEXT NOT NULL,
                tg_user_id INTEGER UNIQUE,
                tg_username TEXT,
                persona TEXT,
                groups TEXT,
                setup_complete INTEGER DEFAULT 0,
                enabled INTEGER DEFAULT 0,
                created_at REAL DEFAULT 0,
                updated_at REAL DEFAULT 0,
                avatar TEXT,
                reply_enabled INTEGER DEFAULT 1,
                proactive_enabled INTEGER DEFAULT 1
            )
        """)
        # 舊庫升級：補 groups / setup_complete / avatar 欄位
        cols = await db.execute("PRAGMA table_info(accounts)")
        col_names = {r[1] for r in await cols.fetchall()}
        if "groups" not in col_names:
            await db.execute("ALTER TABLE accounts ADD COLUMN groups TEXT")
        if "setup_complete" not in col_names:
            # 舊帳號沿用既有行為，不因升級被突然禁止啟動。
            await db.execute(
                "ALTER TABLE accounts ADD COLUMN setup_complete INTEGER DEFAULT 1"
            )
        if "avatar" not in col_names:
            # 帳號頭像（以登錄帳號在 Telegram 設定的頭像為準），data URI
            await db.execute("ALTER TABLE accounts ADD COLUMN avatar TEXT")
        if "reply_enabled" not in col_names:
            # 帳號級別功能開關：舊帳號預設開啟回覆
            await db.execute("ALTER TABLE accounts ADD COLUMN reply_enabled INTEGER DEFAULT 1")
        if "proactive_enabled" not in col_names:
            # 帳號級別功能開關：舊帳號預設開啟主動發言
            await db.execute("ALTER TABLE accounts ADD COLUMN proactive_enabled INTEGER DEFAULT 1")
        await db.execute("""
            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_name TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                timestamp REAL NOT NULL,
                message_id INTEGER NOT NULL DEFAULT 0
            )
        """)
        # 舊庫升級：message_id = Telegram 訊息 ID（事件身分）。
        # 以前跨帳號去重用 (sender_id, content, 秒級 timestamp)，同一事件
        # 跨秒收到就變兩則；有 TG ID 後同一事件無論哪個帳號、哪一秒收到都唯一。
        _msg_cols = await db.execute("PRAGMA table_info(messages)")
        _msg_col_names = {r[1] for r in await _msg_cols.fetchall()}
        if "message_id" not in _msg_col_names:
            await db.execute("ALTER TABLE messages ADD COLUMN message_id INTEGER NOT NULL DEFAULT 0")
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_account_group
            ON messages (account_id, group_id, timestamp DESC)
        """)
        # 群維度去重查詢（WHERE group_id = ? AND role = 'assistant' ORDER BY timestamp DESC）
        # 用不到上面的 account_id 前綴，補一條專用索引，否則每次主動去重都全表掃。
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_group_role_ts
            ON messages (group_id, role, timestamp DESC)
        """)
        # cleanup_expired 按 timestamp 全域刪除，上面兩條索引都幫不上。
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_messages_ts
            ON messages (timestamp)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS private_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                sender_id INTEGER NOT NULL,
                sender_name TEXT NOT NULL,
                preview TEXT NOT NULL,
                timestamp REAL NOT NULL,
                read INTEGER DEFAULT 0
            )
        """)
        # cleanup_expired 按 timestamp 刪除；這個表原本一條索引都沒有。
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_private_messages_ts
            ON private_messages (timestamp)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS activity (
                account_id TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                at REAL NOT NULL,
                PRIMARY KEY (account_id, group_id, kind)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS media_spend (
                reservation_id TEXT PRIMARY KEY,
                day TEXT NOT NULL,
                account_id TEXT NOT NULL,
                kind TEXT NOT NULL,
                reserved_usd REAL NOT NULL,
                created_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_media_spend_day
            ON media_spend (day)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS outbound_claims (
                claim_key TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                claimed_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS runtime_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS group_events (
                group_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                sender_kind TEXT NOT NULL,
                observed_at REAL NOT NULL,
                PRIMARY KEY (group_id, message_id)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_group_events_pressure
            ON group_events (group_id, sender_kind, observed_at DESC)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reply_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                account_id TEXT NOT NULL,
                stage TEXT NOT NULL,
                reason TEXT NOT NULL,
                at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_reply_events_unique_stage
            ON reply_events (group_id, message_id, account_id, stage, reason)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reply_events_pressure
            ON reply_events (group_id, stage, reason, at DESC)
        """)
        # cleanup_expired 的 WHERE at < ? 用不到上面那條（前綴是 group_id）。
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reply_events_at
            ON reply_events (at)
        """)
        # cleanup_expired 的 WHERE observed_at < ? 同理：idx_group_events_pressure 前綴是 group_id。
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_group_events_observed_at
            ON group_events (observed_at)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS live_test_runs (
                id TEXT PRIMARY KEY,
                account_ids TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                duration_seconds INTEGER NOT NULL,
                event_cap INTEGER NOT NULL,
                schedule TEXT NOT NULL,
                status TEXT NOT NULL,
                started_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                stopped_at REAL,
                stop_reason TEXT NOT NULL DEFAULT ''
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_live_test_runs_status
            ON live_test_runs (status, started_at DESC)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS group_memory (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                member_id INTEGER NOT NULL,
                account_id TEXT NOT NULL,
                note TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_group_memory_lookup
            ON group_memory (group_id, member_id, account_id, updated_at DESC)
        """)
        # F10: 舊庫主鍵是 (group_id, member_id, account_id) 單筆，新備註會直接蓋掉
        # 舊事實（「昨晚說要去墾丁」被「哈哈」蓋掉）。改成 id 自增後同一
        # 群友＋帳號可留多筆事實，讀端取最近 N 筆。偵測到沒有 id 欄就重建。
        _gm_cols = {r[1] for r in await (
            await db.execute("PRAGMA table_info(group_memory)")).fetchall()}
        if "id" not in _gm_cols:
            await db.execute("ALTER TABLE group_memory RENAME TO _group_memory_old")
            await db.execute("""
                CREATE TABLE group_memory (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    group_id INTEGER NOT NULL,
                    member_id INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    note TEXT NOT NULL,
                    updated_at REAL NOT NULL
                )
            """)
            await db.execute("""
                INSERT INTO group_memory (group_id, member_id, account_id, note, updated_at)
                SELECT group_id, member_id, account_id, note, updated_at FROM _group_memory_old
            """)
            await db.execute("DROP TABLE _group_memory_old")
            await db.execute("""
                CREATE INDEX idx_group_memory_lookup
                ON group_memory (group_id, member_id, account_id, updated_at DESC)
            """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS group_labels (
                group_id INTEGER PRIMARY KEY,
                label TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS group_scenes (
                id TEXT PRIMARY KEY,
                group_id INTEGER NOT NULL,
                target_member_id INTEGER NOT NULL,
                goal TEXT NOT NULL,
                stage TEXT NOT NULL,
                peak_hits INTEGER NOT NULL DEFAULT 0,
                aftercare_sent INTEGER NOT NULL DEFAULT 0,
                opened_at REAL NOT NULL,
                stage_entered_at REAL NOT NULL,
                closed_at REAL,
                close_reason TEXT
            )
        """)
        # 同群同目標只允許一場未閉合的場景（多目標並行，2026-11-24）；
        # closed_at 一旦寫入就讓出位置。舊版索引是 (group_id)，一個群只能有一場，
        # 群裡多人同時開話題時只有第一個享受到場景推演——改成 (group_id,
        # target_member_id) 後各開各的，並行上限由 open_scene 的 COUNT 守。
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_group_scenes_open_target
            ON group_scenes (group_id, target_member_id) WHERE closed_at IS NULL
        """)
        # 遷移：舊版是 (group_id) 單鍵唯一索引，一個群只能有一場。留着它，
        # 新目標的 INSERT 會被舊約束擋死（表面看是 open_scene 回 None）。
        # DROP 舊名，冪等、無資料損失（同群殘留的多筆舊場次不受影響）。
        await db.execute("DROP INDEX IF EXISTS idx_group_scenes_open")
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_group_scenes_recent
            ON group_scenes (group_id, closed_at DESC)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS record_reviews (
                record_key TEXT PRIMARY KEY,
                group_id INTEGER NOT NULL,
                reviewed_at REAL NOT NULL,
                reviewed_by TEXT NOT NULL DEFAULT 'admin'
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS live_test_events (
                run_id TEXT NOT NULL,
                event_id TEXT NOT NULL,
                account_id TEXT NOT NULL,
                group_id INTEGER NOT NULL,
                kind TEXT NOT NULL,
                state TEXT NOT NULL,
                reserved_at REAL NOT NULL,
                completed_at REAL,
                detail TEXT NOT NULL DEFAULT '',
                request_id TEXT NOT NULL DEFAULT '',
                snapshot_sha256 TEXT NOT NULL DEFAULT '',
                output_sha256 TEXT NOT NULL DEFAULT '',
                trigger_received_at REAL NOT NULL DEFAULT 0,
                snapshot_at REAL NOT NULL DEFAULT 0,
                profile_id TEXT NOT NULL DEFAULT '',
                content_sha256 TEXT NOT NULL DEFAULT '',
                decode_metadata_sha256 TEXT NOT NULL DEFAULT '',
                PRIMARY KEY (run_id, event_id)
            )
        """)
        event_cols = await db.execute("PRAGMA table_info(live_test_events)")
        event_col_names = {r[1] for r in await event_cols.fetchall()}
        if "group_id" not in event_col_names:
            await db.execute(
                "ALTER TABLE live_test_events ADD COLUMN group_id INTEGER NOT NULL DEFAULT 0"
            )
        for column in ("request_id", "snapshot_sha256", "output_sha256"):
            if column not in event_col_names:
                await db.execute(
                    f"ALTER TABLE live_test_events ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        for column in ("trigger_received_at", "snapshot_at"):
            if column not in event_col_names:
                await db.execute(
                    f"ALTER TABLE live_test_events ADD COLUMN {column} REAL NOT NULL DEFAULT 0"
                )
        for column in ("profile_id", "content_sha256", "decode_metadata_sha256"):
            if column not in event_col_names:
                await db.execute(
                    f"ALTER TABLE live_test_events ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_live_test_events_run_state
            ON live_test_events (run_id, state, reserved_at)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS ai_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id TEXT NOT NULL,
                purpose TEXT NOT NULL,
                model TEXT NOT NULL,
                latency_ms REAL NOT NULL,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                completion_tokens INTEGER NOT NULL DEFAULT 0,
                retries INTEGER NOT NULL DEFAULT 0,
                cost_status TEXT NOT NULL,
                at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ai_calls_at
            ON ai_calls (at)
        """)
        await db.commit()

    async def close(self):
        if self._db:
            await self._db.close()
            self._db = None

    # ---------- 運行時設定 ----------

    async def get_runtime_settings(self) -> dict[str, str]:
        cursor = await self._c.execute(
            "SELECT key, value FROM runtime_settings ORDER BY key"
        )
        return {str(row["key"]): str(row["value"]) for row in await cursor.fetchall()}

    async def get_runtime_setting(self, key: str) -> str | None:
        async with self._c.execute(
            "SELECT value FROM runtime_settings WHERE key = ?", (str(key),)
        ) as cursor:
            row = await cursor.fetchone()
            return str(row[0]) if row else None

    async def set_runtime_settings(self, values: dict[str, str]) -> None:
        if not values:
            return
        now = time.time()
        async with self._immediate_tx_lock:
            async with self._settings_lock:
                async with aiosqlite.connect(self.db_path, timeout=60) as settings_db:
                    try:
                        await settings_db.execute("BEGIN IMMEDIATE")
                        for key, value in values.items():
                            await settings_db.execute(
                                "INSERT INTO runtime_settings (key, value, updated_at) "
                                "VALUES (?, ?, ?) "
                                "ON CONFLICT(key) DO UPDATE SET "
                                "value = excluded.value, updated_at = excluded.updated_at",
                                (str(key), str(value), now),
                            )
                        await settings_db.commit()
                    except BaseException:
                        await settings_db.rollback()
                        raise

    # ---------- 有界真人測試 ----------

    async def create_live_test_run(
        self,
        *,
        run_id: str,
        account_ids: list[str],
        group_id: int,
        duration_seconds: int,
        event_cap: int,
        schedule: list[dict],
        started_at: float | None = None,
    ) -> bool:
        """Persist one active bounded run without relying on process memory."""
        if (
            not isinstance(account_ids, list)
            or len(account_ids) != 4
            or len(set(account_ids)) != 4
            or not all(isinstance(account_id, str) for account_id in account_ids)
            or set(account_ids) != _FIXED_LIVE_TEST_ACCOUNT_IDS
            or isinstance(group_id, bool)
            or not isinstance(group_id, int)
            or group_id != _FIXED_LIVE_TEST_GROUP_ID
            or isinstance(duration_seconds, bool)
            or not isinstance(duration_seconds, int)
            or duration_seconds != _FIXED_LIVE_TEST_DURATION_SECONDS
            or isinstance(event_cap, bool)
            or not isinstance(event_cap, int)
            or event_cap != _FIXED_LIVE_TEST_EVENT_CAP
            or not isinstance(schedule, list)
            or len(schedule) != _FIXED_LIVE_TEST_SCHEDULE_SIZE
        ):
            raise ValueError("fixed live-test envelope is required")
        identifier = str(run_id).strip()
        duration = int(duration_seconds)
        cap = int(event_cap)
        started = float(time.time() if started_at is None else started_at)
        if not identifier or duration <= 0 or cap <= 0:
            return False
        accounts_json = json.dumps(
            [str(account_id) for account_id in account_ids],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        schedule_json = json.dumps(
            schedule, ensure_ascii=False, separators=(",", ":")
        )
        async with aiosqlite.connect(self.db_path, timeout=30) as run_db:
            run_db.row_factory = aiosqlite.Row
            try:
                await run_db.execute("BEGIN IMMEDIATE")
                await run_db.execute(
                    "UPDATE live_test_runs SET status = 'needs_reconciliation', "
                    "stopped_at = NULL, stop_reason = 'expired' "
                    "WHERE status = 'running' AND expires_at <= ?",
                    (started,),
                )
                cursor = await run_db.execute(
                    "SELECT id FROM live_test_runs WHERE "
                    "status IN ('running', 'needs_reconciliation', 'lockdown') "
                    "OR (status = 'failed' AND stop_reason LIKE '%stop_failed%') LIMIT 1"
                )
                if await cursor.fetchone() is not None:
                    # Keep any expiry transition above durable while refusing
                    # to create a replacement run in the same write transaction.
                    await run_db.commit()
                    return False
                cursor = await run_db.execute(
                    "INSERT OR IGNORE INTO live_test_runs "
                    "(id, account_ids, group_id, duration_seconds, event_cap, "
                    "schedule, status, started_at, expires_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'running', ?, ?)",
                    (
                        identifier,
                        accounts_json,
                        int(group_id),
                        duration,
                        cap,
                        schedule_json,
                        started,
                        started + duration,
                    ),
                )
                await run_db.commit()
                return cursor.rowcount == 1
            except BaseException:
                await run_db.rollback()
                raise

    async def reserve_live_test_event(
        self,
        run_id: str,
        event_id: str,
        account_id: str,
        kind: str,
        *,
        group_id: int,
        scripted: bool,
        request_id: str = "",
        snapshot_sha256: str = "",
        output_sha256: str = "",
        trigger_received_at: float = 0.0,
        snapshot_at: float = 0.0,
        profile_id: str = "",
        content_sha256: str = "",
        decode_metadata_sha256: str = "",
        now: float | None = None,
        clock: Callable[[], float] | None = None,
    ) -> bool:
        """Atomically consume one persistent dispatch slot before Telegram may run."""
        if not all(str(value).strip() for value in (run_id, event_id, account_id, kind)):
            return False
        if isinstance(group_id, bool) or not isinstance(group_id, int) or group_id >= 0:
            return False
        if not isinstance(scripted, bool):
            return False
        kind_identifier = str(kind).strip()
        raw_request_identifier = str(request_id or "")
        raw_snapshot_hash = str(snapshot_sha256 or "")
        raw_output_hash = str(output_sha256 or "")
        raw_profile_id = str(profile_id or "")
        raw_content_hash = str(content_sha256 or "")
        raw_decode_hash = str(decode_metadata_sha256 or "")
        request_identifier = raw_request_identifier.strip()
        snapshot_hash = raw_snapshot_hash.strip().lower()
        output_hash = raw_output_hash.strip().lower()
        profile_identifier = raw_profile_id.strip()
        content_hash = raw_content_hash.strip().lower()
        decode_hash = raw_decode_hash.strip().lower()
        if len(request_identifier) > 200 or not self._valid_optional_sha256(
            snapshot_hash
        ) or any(
            not self._valid_optional_sha256(value)
            for value in (output_hash, content_hash, decode_hash)
        ):
            return False
        media_kind = kind_identifier in {"voice", "video"}
        valid_media_timestamps = (
            not isinstance(trigger_received_at, bool)
            and not isinstance(snapshot_at, bool)
            and isinstance(trigger_received_at, (int, float))
            and isinstance(snapshot_at, (int, float))
            and math.isfinite(float(trigger_received_at))
            and math.isfinite(float(snapshot_at))
            and float(trigger_received_at) >= 0
            and float(snapshot_at) >= float(trigger_received_at)
        )
        if kind_identifier in {"voice", "video"} and (
            re.fullmatch(r"[0-9a-f]{32}", request_identifier) is None
            or not snapshot_hash
            or not output_hash
            or not content_hash
            or not valid_media_timestamps
            or profile_identifier
            != _FIXED_LIVE_TEST_ACCOUNT_PROFILES.get(str(account_id), "")
            or (kind_identifier == "voice" and bool(decode_hash))
            or (kind_identifier == "video" and not decode_hash)
            or raw_request_identifier != request_identifier
            or raw_snapshot_hash != snapshot_hash
            or raw_output_hash != output_hash
            or raw_profile_id != profile_identifier
            or raw_content_hash != content_hash
            or raw_decode_hash != decode_hash
        ):
            return False
        if not media_kind and (
            request_identifier
            or snapshot_hash
            or output_hash
            or isinstance(trigger_received_at, bool)
            or not isinstance(trigger_received_at, (int, float))
            or float(trigger_received_at) != 0.0
            or isinstance(snapshot_at, bool)
            or not isinstance(snapshot_at, (int, float))
            or float(snapshot_at) != 0.0
            or profile_identifier
            or content_hash
            or decode_hash
        ):
            return False
        async with aiosqlite.connect(self.db_path, timeout=30) as event_db:
            event_db.row_factory = aiosqlite.Row
            try:
                # The write lock serializes cap checks across processes/connections.
                await event_db.execute("BEGIN IMMEDIATE")
                # Read time only after acquiring the write lock. A reservation
                # may wait here behind another SQLite writer long enough for
                # the bounded run to expire.
                current = float(
                    clock() if clock is not None else time.time() if now is None else now
                )
                cursor = await event_db.execute(
                    "SELECT status, expires_at, event_cap, account_ids, group_id, schedule "
                    "FROM live_test_runs "
                    "WHERE id = ?",
                    (str(run_id),),
                )
                run = await cursor.fetchone()
                if run is None or str(run["status"]) != "running":
                    await event_db.rollback()
                    return False
                if current >= float(run["expires_at"]):
                    await event_db.execute(
                        "UPDATE live_test_runs SET status = 'needs_reconciliation', "
                        "stopped_at = NULL, stop_reason = 'expired' WHERE id = ?",
                        (str(run_id),),
                    )
                    await event_db.commit()
                    return False
                try:
                    authorized_accounts = {
                        str(value) for value in json.loads(str(run["account_ids"]))
                    }
                    schedule = json.loads(str(run["schedule"]))
                except (TypeError, json.JSONDecodeError):
                    await event_db.rollback()
                    return False
                if (
                    str(account_id) not in authorized_accounts
                    or int(group_id) != int(run["group_id"])
                ):
                    await event_db.rollback()
                    return False
                if scripted:
                    matching = [
                        event
                        for event in schedule
                        if isinstance(event, dict)
                        and str(event.get("event_id") or "") == str(event_id)
                    ]
                    if len(matching) != 1 or (
                        str(matching[0].get("account_id") or "") != str(account_id)
                        or str(matching[0].get("kind") or "") != kind_identifier
                    ):
                        await event_db.rollback()
                        return False
                elif not str(event_id).startswith("organic:"):
                    await event_db.rollback()
                    return False
                if request_identifier:
                    cursor = await event_db.execute(
                        "SELECT 1 FROM live_test_events "
                        "WHERE run_id = ? AND request_id = ? LIMIT 1",
                        (str(run_id), request_identifier),
                    )
                    if await cursor.fetchone() is not None:
                        await event_db.rollback()
                        return False
                cursor = await event_db.execute(
                    "SELECT 1 FROM live_test_events "
                    "WHERE run_id = ? AND event_id = ?",
                    (str(run_id), str(event_id)),
                )
                if await cursor.fetchone() is not None:
                    await event_db.rollback()
                    return False
                cursor = await event_db.execute(
                    "SELECT COUNT(*) AS n FROM live_test_events WHERE run_id = ? "
                    "AND state IN ('reserved', 'rpc_started', 'sent', 'failed', "
                    "'hard_attempt')",
                    (str(run_id),),
                )
                count_row = await cursor.fetchone()
                reserved = int(count_row["n"] if count_row else 0)
                if reserved >= int(run["event_cap"]):
                    await event_db.rollback()
                    return False
                await event_db.execute(
                    "INSERT INTO live_test_events "
                    "(run_id, event_id, account_id, group_id, kind, state, reserved_at, "
                    "request_id, snapshot_sha256, output_sha256, trigger_received_at, "
                    "snapshot_at, profile_id, content_sha256, decode_metadata_sha256) "
                    "VALUES (?, ?, ?, ?, ?, 'reserved', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        str(run_id),
                        str(event_id),
                        str(account_id),
                        int(group_id),
                        kind_identifier,
                        current,
                        request_identifier,
                        snapshot_hash,
                        output_hash,
                        float(trigger_received_at),
                        float(snapshot_at),
                        profile_identifier,
                        content_hash,
                        decode_hash,
                    ),
                )
                await event_db.commit()
                return True
            except BaseException:
                await event_db.rollback()
                raise

    async def mark_live_test_event_rpc_started(
        self,
        run_id: str,
        event_id: str,
        *,
        account_id: str,
        group_id: int,
        kind: str,
        request_id: str = "",
        snapshot_sha256: str = "",
        output_sha256: str = "",
        trigger_received_at: float = 0.0,
        snapshot_at: float = 0.0,
        profile_id: str = "",
        content_sha256: str = "",
        decode_metadata_sha256: str = "",
    ) -> bool:
        """Persist the last durable boundary immediately before the RPC."""

        normalized = {
            "kind": str(kind or "").strip().lower(),
            "request_id": str(request_id or "").strip().lower(),
            "snapshot_sha256": str(snapshot_sha256 or "").strip().lower(),
            "output_sha256": str(output_sha256 or "").strip().lower(),
            "profile_id": str(profile_id or "").strip(),
            "content_sha256": str(content_sha256 or "").strip().lower(),
            "decode_metadata_sha256": str(
                decode_metadata_sha256 or ""
            ).strip().lower(),
        }
        try:
            trigger_value = float(trigger_received_at)
            snapshot_value = float(snapshot_at)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(trigger_value) or not math.isfinite(snapshot_value):
            return False

        async with aiosqlite.connect(self.db_path, timeout=30) as event_db:
            event_db.row_factory = aiosqlite.Row
            await event_db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await event_db.execute(
                    """
                    SELECT account_id, group_id, kind, state, request_id,
                           snapshot_sha256, output_sha256,
                           trigger_received_at, snapshot_at, profile_id,
                           content_sha256, decode_metadata_sha256
                    FROM live_test_events
                    WHERE run_id=? AND event_id=?
                    """,
                    (run_id, event_id),
                )
                row = await cursor.fetchone()
                if row is None or row[3] != "reserved":
                    await event_db.rollback()
                    return False
                expected = (
                    str(account_id),
                    int(group_id),
                    normalized["kind"],
                    normalized["request_id"],
                    normalized["snapshot_sha256"],
                    normalized["output_sha256"],
                    trigger_value,
                    snapshot_value,
                    normalized["profile_id"],
                    normalized["content_sha256"],
                    normalized["decode_metadata_sha256"],
                )
                actual = (
                    str(row[0]),
                    int(row[1]),
                    str(row[2] or "").strip().lower(),
                    str(row[4] or "").strip().lower(),
                    str(row[5] or "").strip().lower(),
                    str(row[6] or "").strip().lower(),
                    float(row[7] or 0.0),
                    float(row[8] or 0.0),
                    str(row[9] or "").strip(),
                    str(row[10] or "").strip().lower(),
                    str(row[11] or "").strip().lower(),
                )
                if actual != expected:
                    await event_db.rollback()
                    return False
                cur = await event_db.execute(
                    """
                    UPDATE live_test_events
                    SET state='rpc_started', detail='rpc_started'
                    WHERE run_id=? AND event_id=? AND state='reserved'
                    """,
                    (run_id, event_id),
                )
                if cur.rowcount != 1:
                    await event_db.rollback()
                    return False
                await event_db.commit()
                return True
            except BaseException:
                await event_db.rollback()
                raise

    async def reconcile_live_test_events(
        self,
        run_id: str,
        reason: str,
        *,
        now: float | None = None,
    ) -> dict[str, int]:
        """Resolve every non-terminal reservation before a run is finalized."""

        completed_at = float(time.time() if now is None else now)
        if not math.isfinite(completed_at):
            raise ValueError("reconciliation timestamp must be finite")
        safe_reason = str(reason or "reconciliation")[:500]
        async with aiosqlite.connect(self.db_path, timeout=30) as event_db:
            await event_db.execute("BEGIN IMMEDIATE")
            try:
                released = await event_db.execute(
                    """
                    UPDATE live_test_events
                    SET state='released', completed_at=?, detail=?
                    WHERE run_id=? AND state='reserved'
                    """,
                    (completed_at, f"reconciled_pre_rpc: {safe_reason}", run_id),
                )
                hard = await event_db.execute(
                    """
                    UPDATE live_test_events
                    SET state='hard_attempt', completed_at=?, detail=?
                    WHERE run_id=? AND state='rpc_started'
                    """,
                    (completed_at, f"reconciled_rpc_unknown: {safe_reason}", run_id),
                )
                await event_db.commit()
                return {
                    "released": int(released.rowcount),
                    "hard_attempt": int(hard.rowcount),
                }
            except BaseException:
                await event_db.rollback()
                raise

    async def release_live_test_event_bound(
        self,
        run_id: str,
        event_id: str,
        *,
        account_id: str,
        group_id: int,
        kind: str,
        request_id: str = "",
        snapshot_sha256: str = "",
        output_sha256: str = "",
        trigger_received_at: float = 0.0,
        snapshot_at: float = 0.0,
        profile_id: str = "",
        content_sha256: str = "",
        decode_metadata_sha256: str = "",
        detail: str = "",
    ) -> bool:
        """Release a pre-RPC reservation using only trusted bound identity."""

        expected = {
            "account_id": str(account_id),
            "group_id": int(group_id),
            "kind": str(kind or "").strip(),
            "request_id": str(request_id or "").strip(),
            "snapshot_sha256": str(snapshot_sha256 or "").strip().lower(),
            "output_sha256": str(output_sha256 or "").strip().lower(),
            "trigger_received_at": float(trigger_received_at),
            "snapshot_at": float(snapshot_at),
            "profile_id": str(profile_id or "").strip(),
            "content_sha256": str(content_sha256 or "").strip().lower(),
            "decode_metadata_sha256": str(
                decode_metadata_sha256 or ""
            ).strip().lower(),
        }
        if any(
            not math.isfinite(expected[key])
            for key in ("trigger_received_at", "snapshot_at")
        ):
            return False
        async with aiosqlite.connect(self.db_path, timeout=30) as event_db:
            event_db.row_factory = aiosqlite.Row
            await event_db.execute("BEGIN IMMEDIATE")
            try:
                cursor = await event_db.execute(
                    """
                    SELECT account_id, group_id, kind, state, request_id,
                           snapshot_sha256, output_sha256,
                           trigger_received_at, snapshot_at, profile_id,
                           content_sha256, decode_metadata_sha256
                    FROM live_test_events
                    WHERE run_id=? AND event_id=?
                    """,
                    (str(run_id), str(event_id)),
                )
                row = await cursor.fetchone()
                if row is None or str(row["state"]) != "reserved":
                    await event_db.rollback()
                    return False
                actual = {
                    "account_id": str(row["account_id"]),
                    "group_id": int(row["group_id"]),
                    "kind": str(row["kind"] or ""),
                    "request_id": str(row["request_id"] or ""),
                    "snapshot_sha256": str(row["snapshot_sha256"] or ""),
                    "output_sha256": str(row["output_sha256"] or ""),
                    "trigger_received_at": float(row["trigger_received_at"] or 0.0),
                    "snapshot_at": float(row["snapshot_at"] or 0.0),
                    "profile_id": str(row["profile_id"] or ""),
                    "content_sha256": str(row["content_sha256"] or ""),
                    "decode_metadata_sha256": str(
                        row["decode_metadata_sha256"] or ""
                    ),
                }
                if actual != expected:
                    await event_db.rollback()
                    return False
                updated = await event_db.execute(
                    """
                    UPDATE live_test_events
                    SET state='released', completed_at=?, detail=?
                    WHERE run_id=? AND event_id=? AND state='reserved'
                    """,
                    (time.time(), str(detail)[:500], str(run_id), str(event_id)),
                )
                if updated.rowcount != 1:
                    await event_db.rollback()
                    return False
                await event_db.commit()
                return True
            except BaseException:
                await event_db.rollback()
                raise

    async def finish_live_test_event(
        self,
        run_id: str,
        event_id: str,
        state: str,
        detail: str = "",
        *,
        kind: str = "",
        request_id: str = "",
        snapshot_sha256: str = "",
        output_sha256: str = "",
        trigger_received_at: float = 0.0,
        snapshot_at: float = 0.0,
        profile_id: str = "",
        content_sha256: str = "",
        decode_metadata_sha256: str = "",
        rpc_started: bool = False,
    ) -> bool:
        if state not in {"sent", "failed", "hard_attempt", "released", "cancelled"}:
            return False
        requested_audit = {
            "kind": str(kind or ""),
            "request_id": str(request_id or ""),
            "snapshot_sha256": str(snapshot_sha256 or ""),
            "output_sha256": str(output_sha256 or ""),
            "profile_id": str(profile_id or ""),
            "content_sha256": str(content_sha256 or ""),
            "decode_metadata_sha256": str(decode_metadata_sha256 or ""),
        }
        normalized_audit = {
            "kind": requested_audit["kind"].strip(),
            "request_id": requested_audit["request_id"].strip(),
            "snapshot_sha256": requested_audit["snapshot_sha256"].strip().lower(),
            "output_sha256": requested_audit["output_sha256"].strip().lower(),
            "profile_id": requested_audit["profile_id"].strip(),
            "content_sha256": requested_audit["content_sha256"].strip().lower(),
            "decode_metadata_sha256": requested_audit[
                "decode_metadata_sha256"
            ].strip().lower(),
        }
        if len(normalized_audit["request_id"]) > 200 or any(
            not self._valid_optional_sha256(normalized_audit[key])
            for key in (
                "snapshot_sha256",
                "output_sha256",
                "content_sha256",
                "decode_metadata_sha256",
            )
        ):
            return False
        async with aiosqlite.connect(self.db_path, timeout=30) as event_db:
            event_db.row_factory = aiosqlite.Row
            try:
                await event_db.execute("BEGIN IMMEDIATE")
                cursor = await event_db.execute(
                    "SELECT state, kind, request_id, snapshot_sha256, output_sha256, "
                    "trigger_received_at, snapshot_at, profile_id, content_sha256, "
                    "decode_metadata_sha256 "
                    "FROM live_test_events WHERE run_id = ? AND event_id = ?",
                    (str(run_id), str(event_id)),
                )
                current = await cursor.fetchone()
                required_state = (
                    "rpc_started"
                    if state in {"sent", "hard_attempt"} or rpc_started
                    else "reserved"
                )
                if current is None or str(current["state"]) != required_state:
                    await event_db.rollback()
                    return False
                if state not in {"released", "cancelled"}:
                    current_kind = str(current["kind"])
                    if current_kind in {"voice", "video"}:
                        if (
                            requested_audit != normalized_audit
                            or any(
                                not normalized_audit[key]
                                for key in (
                                    "kind",
                                    "request_id",
                                    "snapshot_sha256",
                                    "output_sha256",
                                    "profile_id",
                                    "content_sha256",
                                )
                            )
                            or (
                                current_kind == "voice"
                                and bool(normalized_audit["decode_metadata_sha256"])
                            )
                            or (
                                current_kind == "video"
                                and not normalized_audit["decode_metadata_sha256"]
                            )
                            or any(
                                str(current[key] or "") != normalized_audit[key]
                                for key in normalized_audit
                            )
                            or not isinstance(trigger_received_at, (int, float))
                            or isinstance(trigger_received_at, bool)
                            or not isinstance(snapshot_at, (int, float))
                            or isinstance(snapshot_at, bool)
                            or not math.isfinite(float(trigger_received_at))
                            or not math.isfinite(float(snapshot_at))
                            or float(current["trigger_received_at"])
                            != float(trigger_received_at)
                            or float(current["snapshot_at"]) != float(snapshot_at)
                        ):
                            await event_db.rollback()
                            return False
                    elif (
                        normalized_audit["kind"] != current_kind
                        or any(
                            normalized_audit[key]
                            for key in normalized_audit
                            if key != "kind"
                        )
                        or any(
                            value != 0.0
                            for value in (trigger_received_at, snapshot_at)
                        )
                    ):
                        await event_db.rollback()
                        return False
                cursor = await event_db.execute(
                    "UPDATE live_test_events SET state = ?, completed_at = ?, detail = ? "
                    "WHERE run_id = ? AND event_id = ? AND state = ?",
                    (
                        state,
                        time.time(),
                        str(detail)[:500],
                        str(run_id),
                        str(event_id),
                        required_state,
                    ),
                )
                await event_db.commit()
                return cursor.rowcount == 1
            except BaseException:
                await event_db.rollback()
                raise

    @staticmethod
    def _valid_optional_sha256(value: str) -> bool:
        return not value or re.fullmatch(r"[0-9a-f]{64}", value) is not None

    async def get_live_test_event(self, run_id: str, event_id: str) -> dict | None:
        cursor = await self._c.execute(
            "SELECT run_id, event_id, account_id, group_id, kind, state, reserved_at, "
            "completed_at, detail, request_id, snapshot_sha256, output_sha256, "
            "trigger_received_at, snapshot_at, profile_id, content_sha256, "
            "decode_metadata_sha256 "
            "FROM live_test_events WHERE run_id = ? AND event_id = ?",
            (str(run_id), str(event_id)),
        )
        row = await cursor.fetchone()
        return dict(row) if row is not None else None

    async def mark_live_test_needs_reconciliation(
        self, run_id: str, reason: str
    ) -> bool:
        cursor = await self._c.execute(
            "UPDATE live_test_runs SET status = 'needs_reconciliation', "
            "stopped_at = NULL, stop_reason = ? WHERE id = ? AND ("
            "status IN ('running', 'needs_reconciliation', 'lockdown', 'expired') OR "
            "(status = 'failed' AND stop_reason LIKE '%stop_failed%'))",
            (str(reason)[:500], str(run_id)),
        )
        await self._commit()
        return cursor.rowcount == 1

    async def get_live_test_reconciliation_run(self) -> dict | None:
        cursor = await self._c.execute(
            "SELECT id FROM live_test_runs WHERE "
            "status IN ('running', 'needs_reconciliation', 'lockdown') OR "
            "(status = 'expired' AND stop_reason = 'expired') OR "
            "(status = 'failed' AND stop_reason LIKE '%stop_failed%') "
            "ORDER BY started_at ASC LIMIT 1"
        )
        row = await cursor.fetchone()
        if row is None:
            return None
        return await self.get_live_test_run(str(row["id"]))

    async def has_live_test_reconciliation(self) -> bool:
        return await self.get_live_test_reconciliation_run() is not None

    async def finish_live_test_run(
        self,
        run_id: str,
        status: str,
        reason: str = "",
        *,
        stopped_at: float | None = None,
    ) -> bool:
        if status not in {"completed", "stopped", "expired", "failed"}:
            return False
        cursor = await self._c.execute(
            "UPDATE live_test_runs SET status = ?, stopped_at = ?, stop_reason = ? "
            "WHERE id = ? AND status IN "
            "('running', 'needs_reconciliation', 'lockdown', 'expired')",
            (
                status,
                float(time.time() if stopped_at is None else stopped_at),
                str(reason)[:500],
                str(run_id),
            ),
        )
        await self._commit()
        return cursor.rowcount == 1

    async def get_live_test_run(self, run_id: str | None = None) -> dict | None:
        if run_id is None:
            cursor = await self._c.execute(
                "SELECT * FROM live_test_runs ORDER BY started_at DESC LIMIT 1"
            )
        else:
            cursor = await self._c.execute(
                "SELECT * FROM live_test_runs WHERE id = ?", (str(run_id),)
            )
        row = await cursor.fetchone()
        if row is None:
            return None
        result = dict(row)
        try:
            result["account_ids"] = json.loads(result["account_ids"])
            result["schedule"] = json.loads(result["schedule"])
        except (TypeError, json.JSONDecodeError):
            result["account_ids"] = []
            result["schedule"] = []
        counts_cursor = await self._c.execute(
            "SELECT state, COUNT(*) AS n FROM live_test_events "
            "WHERE run_id = ? GROUP BY state",
            (str(result["id"]),),
        )
        counts = {
            str(item["state"]): int(item["n"])
            for item in await counts_cursor.fetchall()
        }
        result["reserved"] = sum(counts.values())
        result["pending"] = counts.get("reserved", 0) + counts.get(
            "rpc_started", 0
        )
        result["sent"] = counts.get("sent", 0)
        result["failed"] = counts.get("failed", 0)
        result["hard_attempt"] = counts.get("hard_attempt", 0)
        result["released"] = counts.get("released", 0)
        result["cancelled"] = counts.get("cancelled", 0)
        result["cap_used"] = sum(
            counts.get(state, 0)
            for state in (
                "reserved",
                "rpc_started",
                "sent",
                "failed",
                "hard_attempt",
            )
        )
        return result

    # ---------- 帳號 ----------

    async def create_account(self, account_id: str, name: str, session_key: str,
                             persona: str = "") -> None:
        now = time.time()
        await self._c.execute(
            "INSERT OR IGNORE INTO accounts "
            "(id, name, session_key, persona, setup_complete, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 0, ?, ?)",
            (account_id, name, session_key, persona, now, now),
        )
        await self._commit()

    async def list_accounts(self) -> list[dict]:
        async with self._c.execute(
            "SELECT id, name, session_key, tg_user_id, tg_username, persona, groups, "
            "setup_complete, enabled, avatar, reply_enabled, proactive_enabled "
            "FROM accounts ORDER BY created_at"
        ) as cursor:
            rows = await cursor.fetchall()
        return [dict(r) for r in rows]

    async def get_account(self, account_id: str) -> dict | None:
        async with self._c.execute(
            "SELECT * FROM accounts WHERE id = ?", (account_id,)
        ) as cursor:
            row = await cursor.fetchone()
        return dict(row) if row else None

    async def update_account(self, account_id: str, **fields) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        await self._write(
            f"UPDATE accounts SET {cols} WHERE id = ?",
            (*fields.values(), account_id),
        )

    async def set_all_accounts_flags(
        self, reply_enabled: int, proactive_enabled: int
    ) -> int:
        """一次寫入切換全部帳號的 回覆／主動 開關，回傳受影響列數。

        緊急全停與全體靜音原本是「逐帳號 update_account」＝N 次獨立交易，
        群組爆量時每一次都可能撞 database is locked。合成單一 UPDATE 只取一次
        寫鎖，要嘛全成功要嘛全失敗。
        """
        await self._write(
            "UPDATE accounts SET reply_enabled = ?, proactive_enabled = ?, "
            "updated_at = ?",
            (int(reply_enabled), int(proactive_enabled), time.time()),
        )
        return int(await self.scalar("SELECT COUNT(*) FROM accounts") or 0)

    async def delete_account(self, account_id: str) -> None:
        await self._c.execute("DELETE FROM accounts WHERE id = ?", (account_id,))
        await self._c.execute("DELETE FROM messages WHERE account_id = ?", (account_id,))
        await self._c.execute("DELETE FROM private_messages WHERE account_id = ?", (account_id,))
        await self._c.execute("DELETE FROM activity WHERE account_id = ?", (account_id,))
        # F10: 群組記憶也歸屬帳號（account_id 欄位），不刪就留下「已刪帳號還記得
        # 那位群友」的殘留——刪帳號後所有歸屬該帳號的私人記憶都要消失。
        await self._c.execute("DELETE FROM group_memory WHERE account_id = ?", (account_id,))
        # 回覆認領（槽位鎖）也歸屬帳號；不刪會卡住該帳號之後的認領判斷
        await self._c.execute("DELETE FROM outbound_claims WHERE account_id = ?", (account_id,))
        await self._commit()

    # ---------- 記憶 ----------

    async def recent_bot_senders(self, group_id: int, limit: int = 6) -> list[int]:
        """最近幾則水軍發言的 sender_id（新→舊）：判自己有沒有連發。"""
        try:
            cursor = await self._c.execute(
                "SELECT sender_id FROM messages WHERE group_id = ? AND role = 'assistant' "
                "ORDER BY timestamp DESC LIMIT ?",
                (int(group_id), int(limit)),
            )
            rows = await cursor.fetchall()
        except Exception:
            return []
        return [int(r[0] or 0) for r in rows]

    async def message_author(self, group_id: int, message_id: int) -> tuple[int, str]:
        """某則訊息的發話者與角色（真人回水軍時要認得出被回的是誰）。

        Telegram 事件裡的 reply_to 常沒有 reply_from，get_reply_message() 在
        快取沒命中時也會失敗，光靠事件抓不到被回覆的對象。訊息表一直有存
        message_id 與 sender_id，直接查。
        """
        if not group_id or not message_id:
            return 0, ""
        try:
            cursor = await self._c.execute(
                "SELECT sender_id, role FROM messages "
                "WHERE group_id = ? AND message_id = ? ORDER BY timestamp DESC LIMIT 1",
                (int(group_id), int(message_id)),
            )
            row = await cursor.fetchone()
        except Exception:
            return 0, ""
        if not row:
            return 0, ""
        return int(row[0] or 0), str(row[1] or "")

    async def add_message(self, account_id: str, group_id: int, sender_id: int,
                          sender_name: str, role: str, content: str,
                          message_id: int = 0, sent_at: float | None = None) -> None:
        # sent_at：Telegram 原始發送時間。
        stamp = float(sent_at) if sent_at and sent_at > 0 else time.time()
        delay = 0.05
        async with self._write_lock:
            for attempt in range(6):
                try:
                    await self._c.execute(
                        "INSERT INTO messages (account_id, group_id, sender_id, sender_name, role, content, timestamp, message_id) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        (account_id, group_id, sender_id, sender_name, role, content, stamp, int(message_id or 0)),
                    )
                    await self._commit()
                    return
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" not in msg and "busy" not in msg:
                        raise
                    try:
                        await self._c.rollback()
                    except sqlite3.Error:
                        pass
                    if attempt == 5:
                        self.lock_failures += 1
                        raise
                    self.lock_retries += 1
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 1.0)

    async def get_recent_messages(self, account_id: str, group_id: int,
                                  limit: int = 30) -> list[dict]:
        rows = await self.rows(
            "SELECT sender_id, sender_name, role, content, timestamp "
            "FROM messages WHERE account_id = ? AND group_id = ? "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (account_id, group_id, limit),
        )
        return [dict(r) for r in reversed(rows)]

    async def last_assistant_message_at(self) -> float:
        """最後一次水軍實際送出的時間（跨群、跨帳號）。

        /health 拿它算「真空幾分鐘」：11-11 15:50 四號全停，群裡照樣有 124 則真人，
        /health 卻全程綠燈，42 分鐘沒人知道。
        """
        try:
            value = await self.scalar(
                "SELECT MAX(timestamp) FROM messages WHERE role = 'assistant'"
            )
            return float(value or 0)
        except Exception:
            return 0.0

    async def get_group_messages(self, group_id: int, limit: int = 100) -> list[dict]:
        """跨所有帳號讀取某群組的實際訊息串（含人類與水軍），按時間順序回傳，供互動分析。

        同一條群訊息會被群內每個水軍帳號各記錄一份；以 (sender_id, TG 訊息 ID)
        去重（F09 事件身分），舊資料無 TG ID 時退回 (sender_id, content, 秒)。
        """
        raw_limit = max(int(limit) * 5, 60)
        rows = await self.rows(
            "SELECT sender_id, sender_name, role, content, timestamp, message_id "
            "FROM messages WHERE group_id = ? "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (group_id, raw_limit),
        )
        seen: set = set()
        deduped: list[dict] = []
        for r in rows:
            # F09: 事件身分 = Telegram 訊息 ID（同一事件任何帳號、任何秒收到都相同）。
            # 舊資料沒有 TG ID（message_id=0）時退回原秒級鍵，標記為估計值。
            tg_id = int(r["message_id"] or 0)
            if tg_id > 0:
                key = (r["sender_id"], tg_id)
            else:
                key = (r["sender_id"], r["content"], int(float(r["timestamp"]) // 1))
            if key in seen:
                continue
            seen.add(key)
            deduped.append(dict(r))
            if len(deduped) >= int(limit):
                break
        deduped.reverse()
        return deduped


    async def get_recent_group_replies(
        self, group_id: int, limit: int = 30
    ) -> list[str]:
        """跨所有帳號讀取群內近期實際送出的文案，供全群動態去重（擴展至最近 30 則，跨天跨輪記憶）。"""
        rows = await self.rows(
            "SELECT content FROM messages "
            "WHERE group_id = ? AND role = 'assistant' "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (group_id, limit),
        )
        return [str(row["content"]) for row in rows]

    async def recent_replies_by_name(
        self, group_id: int, name: str, limit: int = 8
    ) -> list[str]:
        """同一角色自己最近送出的文案（新到舊）。

        對話窗只留 30 則，跨帳號一熱就沖掉自己的發言，光靠 history 抓不到
        「我上一則用什麼開場」；改由 DB 取，開場詞撞車才有東西可比。
        """
        if not name:
            return []
        rows = await self.rows(
            "SELECT content FROM messages "
            "WHERE group_id = ? AND role = 'assistant' AND sender_name = ? "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (int(group_id), str(name), int(limit)),
        )
        return [str(row["content"]) for row in rows]

    async def recent_bot_texts_by_group(
        self, group_id: int, *, hours: float = 48, limit: int = 200
    ) -> list[str]:
        """跨所有帳號讀取群內近 N 小時實際送出的文案，供主動話題持久去重。

        messages 表本來就持久保存所有 bot 發送（role='assistant'），
        重啟後從這裡回填即可，無需新表。
        """
        cutoff = time.time() - float(hours) * 3600
        rows = await self.rows(
            "SELECT content FROM messages "
            "WHERE group_id = ? AND role = 'assistant' AND timestamp >= ? "
            "ORDER BY timestamp DESC, id DESC LIMIT ?",
            (int(group_id), float(cutoff), int(limit)),
        )
        return [str(row["content"]) for row in rows]

    async def bot_msgs_since(
        self, group_id: int, seconds: float, exclude_user_id: int | None = None
    ) -> int:
        """近 N 秒同群水軍發言則數（可排除自己）：撞拍錯峰用。"""
        cutoff = time.time() - float(seconds)
        sql = (
            "SELECT COUNT(*) AS n FROM ("
            "SELECT sender_id, message_id FROM messages "
            "WHERE group_id = ? AND role = 'assistant' AND timestamp >= ? "
            "GROUP BY sender_id, message_id)"
        )
        params: list = [int(group_id), float(cutoff)]
        if exclude_user_id:
            sql = sql.replace("GROUP BY", "AND sender_id != ? GROUP BY")
            params.append(int(exclude_user_id))
        value = await self.scalar(sql, tuple(params))
        return int(value or 0)

    async def last_bot_ts_by_group(self, group_id: int) -> float:
        """同群最後一則水軍發言的時間；拿不到回 0。

        只用來決定「要不要為了避免搶話而錯開」，不看整天有沒有發言過。
        """
        try:
            value = await self.scalar(
                "SELECT MAX(timestamp) FROM messages "
                "WHERE group_id = ? AND role = 'assistant'",
                (int(group_id),),
            )
            return float(value or 0)
        except Exception:
            return 0.0

    # ---------- 去重流量與持久回覆診斷 ----------

    async def record_group_event(
        self, group_id: int, message_id: int, sender_kind: str
    ) -> bool:
        """跨觀察帳號只記一次 Telegram 平台事件，不保存內容或身分。"""
        if not group_id or message_id <= 0 or sender_kind not in {"human", "managed"}:
            return False
        delay = 0.05
        async with self._write_lock:
            for attempt in range(6):
                try:
                    cursor = await self._c.execute(
                        "INSERT OR IGNORE INTO group_events "
                        "(group_id, message_id, sender_kind, observed_at) VALUES (?, ?, ?, ?)",
                        (int(group_id), int(message_id), sender_kind, time.time()),
                    )
                    await self._commit()
                    return cursor.rowcount == 1
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" not in msg and "busy" not in msg:
                        raise
                    try:
                        await self._c.rollback()
                    except sqlite3.Error:
                        pass
                    if attempt == 5:
                        self.lock_failures += 1
                        raise
                    self.lock_retries += 1
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 1.0)
        return False

    async def record_reply_event(
        self,
        *,
        group_id: int,
        message_id: int,
        account_id: str,
        stage: str,
        reason: str,
    ) -> bool:
        """持久保存阶段和原因；绝不保存 prompt、输入或回复正文。"""
        if not group_id or message_id <= 0 or not stage or not reason:
            return False
        async with self._write_lock:
            cursor = await self._c.execute(
                "INSERT OR IGNORE INTO reply_events "
                "(group_id, message_id, account_id, stage, reason, at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (
                    int(group_id),
                    int(message_id),
                    str(account_id),
                    str(stage),
                    str(reason),
                    time.time(),
                ),
            )
            await self._commit()
            return cursor.rowcount == 1

    async def interaction_pressure(
        self, group_id: int, *, now: float | None = None
    ) -> dict[str, int]:
        current = float(now if now is not None else time.time())
        cursor = await self._c.execute(
            "SELECT "
            "SUM(CASE WHEN sender_kind = 'human' AND observed_at >= ? THEN 1 ELSE 0 END) AS human_5m "
            "FROM group_events WHERE group_id = ? AND observed_at >= ?",
            (current - 300, int(group_id), current - 300),
        )
        human_row = await cursor.fetchone()
        cursor = await self._c.execute(
            "SELECT "
            "SUM(CASE WHEN stage = 'sent' AND reason = 'human' AND at >= ? THEN 1 ELSE 0 END) AS human_sent_5m, "
            "SUM(CASE WHEN stage = 'claimed' AND reason = 'human' AND at >= ? AND live THEN 1 ELSE 0 END) AS ordinary_claimed_5m, "
            "SUM(CASE WHEN stage = 'claimed' AND reason = 'human' AND at >= ? AND live THEN 1 ELSE 0 END) AS ordinary_claimed_20s, "
            "SUM(CASE WHEN stage = 'claimed' AND reason = 'human' AND live THEN 1 ELSE 0 END) AS ordinary_claimed_10m, "
            "SUM(CASE WHEN stage = 'sent' AND at >= ? THEN 1 ELSE 0 END) AS sent_20s, "
            "SUM(CASE WHEN stage = 'sent' AND at >= ? THEN 1 ELSE 0 END) AS sent_10m "
            f"FROM ({_LIVE_CLAIM_SQL}) WHERE group_id = ? AND at >= ?",
            (
                current - 300,
                current - 300,
                current - 20,
                current - 20,
                current - 600,
                int(group_id),
                current - 600,
            ),
        )
        reply_row = await cursor.fetchone()
        return {
            "human_5m": int((human_row["human_5m"] if human_row else 0) or 0),
            "human_sent_5m": int((reply_row["human_sent_5m"] if reply_row else 0) or 0),
            "ordinary_claimed_5m": int((reply_row["ordinary_claimed_5m"] if reply_row else 0) or 0),
            "ordinary_claimed_20s": int((reply_row["ordinary_claimed_20s"] if reply_row else 0) or 0),
            "ordinary_claimed_10m": int((reply_row["ordinary_claimed_10m"] if reply_row else 0) or 0),
            "sent_20s": int((reply_row["sent_20s"] if reply_row else 0) or 0),
            "sent_10m": int((reply_row["sent_10m"] if reply_row else 0) or 0),
        }

    async def admit_ordinary_reply(
        self, group_id: int, message_id: int, account_id: str
    ) -> bool:
        """原子执行群级普通回复预算，并记录一次排队占位。"""
        if not group_id or message_id <= 0:
            return False
        now = time.time()
        async with self._event_lock:
            async with aiosqlite.connect(self.db_path, timeout=30) as event_db:
                event_db.row_factory = aiosqlite.Row
                try:
                    await event_db.execute("BEGIN IMMEDIATE")
                    human_cursor = await event_db.execute(
                        "SELECT COUNT(*) AS n FROM group_events "
                        "WHERE group_id = ? AND sender_kind = 'human' AND observed_at >= ?",
                        (int(group_id), now - 300),
                    )
                    human_row = await human_cursor.fetchone()
                    human_5m = int((human_row["n"] if human_row else 0) or 0)
                    claim_cursor = await event_db.execute(
                        "SELECT "
                        "SUM(CASE WHEN at >= ? AND live THEN 1 ELSE 0 END) AS n20, "
                        "SUM(CASE WHEN at >= ? AND live THEN 1 ELSE 0 END) AS n5, "
                        "SUM(CASE WHEN live THEN 1 ELSE 0 END) AS n10 "
                        f"FROM ({_LIVE_CLAIM_SQL}) "
                        "WHERE group_id = ? AND stage = 'claimed' AND reason = 'human' AND at >= ?",
                        (now - hot_claim_window(human_5m), now - 300, int(group_id), now - 600),
                    )
                    claim_row = await claim_cursor.fetchone()
                    claimed_20s = int((claim_row["n20"] if claim_row else 0) or 0)
                    claimed_5m = int((claim_row["n5"] if claim_row else 0) or 0)
                    claimed_10m = int((claim_row["n10"] if claim_row else 0) or 0)
                    # 讓位預算不能固定秒數／固定則數：閘門那端吃「近窗水軍佔比赤字」，
                    # 這裡若不跟著算，閘門放行的會被原子層再擋一次，等於沒改。
                    share_cursor = await event_db.execute(
                        "SELECT COUNT(*) AS total, "
                        "SUM(CASE WHEN role = 'assistant' THEN 1 ELSE 0 END) AS bots "
                        "FROM (SELECT role, sender_id, message_id FROM messages "
                        "WHERE group_id = ? AND timestamp >= ? "
                        "GROUP BY sender_id, message_id)",
                        (int(group_id), now - 180),
                    )
                    share_row = await share_cursor.fetchone()
                    total_n = int((share_row["total"] if share_row else 0) or 0)
                    bot_n = int((share_row["bots"] if share_row else 0) or 0)
                    share = (bot_n / total_n) if total_n else 0.0
                    deficit = max(0.0, min(1.0, (0.30 - share) / 0.30)) if share < 0.30 else 0.0
                    # 回場保底：群很熱但水軍已潛水 ≥6 分鐘 → 本次不受熱場預算限制。
                    # 真人女生不會在男人狂比尺寸時整段閉嘴，固定上限會讓越熱越隱形。
                    last_sent_cursor = await event_db.execute(
                        "SELECT MAX(at) AS last_at FROM reply_events "
                        "WHERE group_id = ? AND stage = 'sent'",
                        (int(group_id),),
                    )
                    last_sent_row = await last_sent_cursor.fetchone()
                    last_sent = float((last_sent_row["last_at"] if last_sent_row else 0) or 0)
                    stale = (
                        human_5m >= 14
                        and last_sent > 0
                        and now - last_sent >= 360
                    )
                    cap_10m = max(8, int(human_5m * 0.6))
                    tight = deficit < 0.2
                    # 群級真空：五分鐘沒有任何回覆送出、真人卻還在講 → 全部預算失效。
                    vacuum = bool(last_sent) and human_5m >= 3 and now - last_sent >= 300
                    if vacuum:
                        pass
                    elif stale:
                        if claimed_10m >= max(12, cap_10m):
                            await event_db.rollback()
                            return False
                    elif claimed_10m >= cap_10m:
                        await event_db.rollback()
                        return False
                    elif claimed_20s >= 1:
                        # 20 秒群級鎖：防四號疊在同一拍，任何時候都留著
                        await event_db.rollback()
                        return False
                    elif tight and human_5m >= 14 and claimed_5m >= hot_budget(human_5m):
                        # 5 分鐘額度是配額：佔比已達標才准擋，缺口大時放行
                        await event_db.rollback()
                        return False
                    cursor = await event_db.execute(
                        "INSERT OR IGNORE INTO reply_events "
                        "(group_id, message_id, account_id, stage, reason, at) "
                        "VALUES (?, ?, ?, 'claimed', 'human', ?)",
                        (int(group_id), int(message_id), str(account_id), now),
                    )
                    await event_db.commit()
                    return cursor.rowcount == 1
                except BaseException:
                    await event_db.rollback()
                    raise

    async def reply_event_summary(self, hours: int = 24) -> dict[str, dict[str, int]]:
        cutoff = time.time() - max(1, int(hours)) * 3600
        cursor = await self._c.execute(
            "SELECT stage, reason, COUNT(*) AS n FROM reply_events "
            "WHERE at >= ? GROUP BY stage, reason ORDER BY stage, reason",
            (cutoff,),
        )
        summary: dict[str, dict[str, int]] = {}
        for row in await cursor.fetchall():
            summary.setdefault(str(row["stage"]), {})[str(row["reason"])] = int(row["n"])
        return summary

    @staticmethod
    def _billing_day() -> str:
        hkt = timezone(timedelta(hours=8))
        return datetime.now(hkt).date().isoformat()

    async def media_spend_total(self, day: str | None = None) -> float:
        billing_day = day or self._billing_day()
        cursor = await self._c.execute(
            "SELECT COALESCE(SUM(reserved_usd), 0) AS total "
            "FROM media_spend WHERE day = ?",
            (billing_day,),
        )
        row = await cursor.fetchone()
        return float(row["total"] if row else 0)

    async def reserve_media_budget(
        self,
        account_id: str,
        kind: str,
        estimated_usd: float,
        daily_cap_usd: float,
        *,
        day: str | None = None,
    ) -> bool:
        """在任何付費生成前原子預約額度；四帳號共用每日上限。"""
        amount = round(float(estimated_usd), 6)
        cap = round(float(daily_cap_usd), 6)
        if (
            not math.isfinite(amount)
            or not math.isfinite(cap)
            or amount <= 0
            or cap <= 0
            or amount > cap
        ):
            return False
        billing_day = day or self._billing_day()
        async with self._media_budget_lock:
            # 使用專用連線，避免其他訊息寫入的 commit 提前提交預算事務。
            async with aiosqlite.connect(
                self.db_path, timeout=30
            ) as budget_db:
                budget_db.row_factory = aiosqlite.Row
                try:
                    # SQLite write lock serializes the cap check across processes.
                    await budget_db.execute("BEGIN IMMEDIATE")
                    cursor = await budget_db.execute(
                        "SELECT COALESCE(SUM(reserved_usd), 0) AS total "
                        "FROM media_spend WHERE day = ?",
                        (billing_day,),
                    )
                    row = await cursor.fetchone()
                    total = float(row["total"] if row else 0)
                    if total + amount > cap + 1e-9:
                        await budget_db.rollback()
                        return False
                    reservation_id = (
                        f"{billing_day}:{time.time_ns()}:{account_id}:{kind}"
                    )
                    await budget_db.execute(
                        "INSERT INTO media_spend "
                        "(reservation_id, day, account_id, kind, reserved_usd, created_at) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (
                            reservation_id,
                            billing_day,
                            account_id,
                            kind,
                            amount,
                            time.time(),
                        ),
                    )
                    await budget_db.commit()
                    return True
                except BaseException:
                    await budget_db.rollback()
                    raise

    # ---------- 私訊 ----------

    async def add_private_message(self, account_id: str, sender_id: int,
                                  sender_name: str, preview: str) -> None:
        await self._c.execute(
            "INSERT INTO private_messages (account_id, sender_id, sender_name, preview, timestamp) "
            "VALUES (?, ?, ?, ?, ?)",
            (account_id, sender_id, sender_name, preview, time.time()),
        )
        await self._commit()

    async def get_private_messages(self, account_id: str, unread_only: bool = False,
                                   limit: int = 50) -> list[dict]:
        where = "read = 0" if unread_only else "1=1"
        cursor = await self._c.execute(
            f"SELECT * FROM private_messages WHERE account_id = ? AND {where} "
            "ORDER BY timestamp DESC LIMIT ?",
            (account_id, limit),
        )
        return [dict(r) for r in await cursor.fetchall()]

    async def mark_private_message_read(self,
                                       message_id: int,
                                       account_id: str | None = None) -> None:
        if account_id is not None:
            await self._c.execute(
                "UPDATE private_messages SET read = 1 WHERE id = ? AND account_id = ?",
                (message_id, account_id),
            )
            await self._commit()
            return
        await self._c.execute(
            "UPDATE private_messages SET read = 1 WHERE id = ?", (message_id,)
        )
        await self._commit()

    # ---------- 活躍節奏（防機器感） ----------

    async def touch_activity(self, account_id: str, group_id: int, kind: str) -> None:
        await self._write(
            "INSERT OR REPLACE INTO activity (account_id, group_id, kind, at) VALUES (?, ?, ?, ?)",
            (account_id, group_id, kind, time.time()),
        )

    async def last_activity(self, account_id: str, group_id: int, kind: str) -> float:
        cursor = await self._c.execute(
            "SELECT at FROM activity WHERE account_id = ? AND group_id = ? AND kind = ?",
            (account_id, group_id, kind),
        )
        row = await cursor.fetchone()
        return row["at"] if row else 0.0

    async def last_group_activity(self, group_id: int, kind: str) -> float:
        cursor = await self._c.execute(
            "SELECT COALESCE(MAX(at), 0) AS at FROM activity "
            "WHERE group_id = ? AND kind = ?",
            (group_id, kind),
        )
        row = await cursor.fetchone()
        return float(row["at"] if row else 0.0)

    async def last_human_activity_by_group(
        self, *, now: float | None = None
    ) -> dict[int, float]:
        """每群最近一次真人活動時間；進程重啟後用於回填降頻記憶。"""
        window = 24 * 3600
        current = float(now if now is not None else time.time())
        cursor = await self._c.execute(
            "SELECT group_id, MAX(observed_at) AS at FROM group_events "
            "WHERE sender_kind = 'human' AND observed_at >= ? "
            "GROUP BY group_id",
            (float(now if now is not None else time.time()) - window,),
        )
        rows = await cursor.fetchall()
        return {
            int(row["group_id"]): float(row["at"])
            for row in rows
            if row["at"]
        }

    async def claim_message_response(
        self, group_id: int, message_id: int, account_id: str
    ) -> bool:
        if not group_id or message_id <= 0:
            return False
        key = f"reply:{group_id}:{message_id}"
        async with self._claim_lock:
            cursor = await self._c.execute(
                "INSERT OR IGNORE INTO outbound_claims "
                "(claim_key, account_id, claimed_at) VALUES (?, ?, ?)",
                (key, account_id, time.time()),
            )
            await self._commit()
            return cursor.rowcount == 1

    async def release_message_response_claim(
        self, group_id: int, message_id: int, account_id: str
    ) -> bool:
        if not group_id or message_id <= 0:
            return False
        key = f"reply:{group_id}:{message_id}"
        async with self._claim_lock:
            cursor = await self._c.execute(
                "DELETE FROM outbound_claims WHERE claim_key = ? AND account_id = ?",
                (key, account_id),
            )
            await self._commit()
            return cursor.rowcount == 1

    @staticmethod
    def _normalize_outbound_text(text: str) -> str:
        normalized = unicodedata.normalize("NFKC", str(text)).casefold()
        return re.sub(r"[\W_]+", "", normalized, flags=re.UNICODE)

    async def claim_group_text(
        self,
        group_id: int,
        text: str,
        account_id: str,
        window_seconds: float = 3600,
    ) -> bool:
        """跨帳號原子認領群組文案，阻止並發重複發送。"""
        normalized = self._normalize_outbound_text(text)
        if not group_id or not normalized or window_seconds <= 0:
            return False
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        key = f"text:{group_id}:{digest}"
        now = time.time()
        cutoff = now - float(window_seconds)
        async with self._claim_lock:
            cursor = await self._c.execute(
                "INSERT INTO outbound_claims (claim_key, account_id, claimed_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(claim_key) DO UPDATE SET "
                "account_id = excluded.account_id, claimed_at = excluded.claimed_at "
                "WHERE outbound_claims.claimed_at < ?",
                (key, account_id, now, cutoff),
            )
            await self._commit()
            return cursor.rowcount == 1

    async def claim_managed_followup(
        self,
        group_id: int,
        message_id: int,
        account_id: str,
        cooldown_seconds: float = 600,
    ) -> bool:
        """舊介面：原子認領並立即完成；僅供相容既有呼叫。"""
        reserved = await self.reserve_managed_followup(
            group_id,
            message_id,
            account_id,
            cooldown_seconds=cooldown_seconds,
        )
        if not reserved:
            return False
        return await self.complete_managed_followup(
            group_id,
            message_id,
            account_id,
            cooldown_seconds=cooldown_seconds,
        )

    async def reserve_managed_followup(
        self,
        group_id: int,
        message_id: int,
        account_id: str,
        pending_seconds: float = 120,
        cooldown_seconds: float = 600,
    ) -> bool:
        """先保留事件；生成或發送失敗可釋放，不提前消耗成功冷卻。"""
        if (
            not group_id
            or message_id <= 0
            or pending_seconds <= 0
            or cooldown_seconds <= 0
        ):
            return False
        now = time.time()
        event_key = f"managed-followup-event:{group_id}:{message_id}"
        pending_key = f"managed-followup-pending:{group_id}"
        cooldown_key = f"managed-followup-cooldown:{group_id}"
        async with self._claim_lock:
            async with aiosqlite.connect(self.db_path, timeout=30) as claim_db:
                try:
                    await claim_db.execute("BEGIN IMMEDIATE")
                    await claim_db.execute(
                        "DELETE FROM outbound_claims WHERE claim_key = ? AND claimed_at < ?",
                        (pending_key, now - float(pending_seconds)),
                    )
                    cursor = await claim_db.execute(
                        "SELECT claim_key, claimed_at FROM outbound_claims "
                        "WHERE claim_key IN (?, ?, ?)",
                        (event_key, pending_key, cooldown_key),
                    )
                    rows = await cursor.fetchall()
                    for claim_key, claimed_at in rows:
                        if claim_key in (event_key, pending_key):
                            await claim_db.rollback()
                            return False
                        if (
                            claim_key == cooldown_key
                            and float(claimed_at) >= now - float(cooldown_seconds)
                        ):
                            await claim_db.rollback()
                            return False
                    await claim_db.executemany(
                        "INSERT INTO outbound_claims "
                        "(claim_key, account_id, claimed_at) VALUES (?, ?, ?)",
                        [
                            (event_key, account_id, now),
                            (pending_key, account_id, now),
                        ],
                    )
                    await claim_db.commit()
                    return True
                except BaseException:
                    await claim_db.rollback()
                    raise

    async def complete_managed_followup(
        self,
        group_id: int,
        message_id: int,
        account_id: str,
        cooldown_seconds: float = 600,
    ) -> bool:
        """Telegram 真正送出後才提交群級冷卻。"""
        if not group_id or message_id <= 0 or cooldown_seconds <= 0:
            return False
        now = time.time()
        event_key = f"managed-followup-event:{group_id}:{message_id}"
        pending_key = f"managed-followup-pending:{group_id}"
        cooldown_key = f"managed-followup-cooldown:{group_id}"
        async with self._claim_lock:
            async with aiosqlite.connect(self.db_path, timeout=30) as claim_db:
                try:
                    await claim_db.execute("BEGIN IMMEDIATE")
                    cursor = await claim_db.execute(
                        "SELECT COUNT(*) FROM outbound_claims "
                        "WHERE claim_key IN (?, ?) AND account_id = ?",
                        (event_key, pending_key, account_id),
                    )
                    row = await cursor.fetchone()
                    if int(row[0] if row else 0) != 2:
                        await claim_db.rollback()
                        return False
                    await claim_db.execute(
                        "DELETE FROM outbound_claims "
                        "WHERE claim_key = ? AND account_id = ?",
                        (pending_key, account_id),
                    )
                    await claim_db.execute(
                        "INSERT INTO outbound_claims "
                        "(claim_key, account_id, claimed_at) VALUES (?, ?, ?) "
                        "ON CONFLICT(claim_key) DO UPDATE SET "
                        "account_id = excluded.account_id, claimed_at = excluded.claimed_at",
                        (cooldown_key, account_id, now),
                    )
                    await claim_db.commit()
                    return True
                except BaseException:
                    await claim_db.rollback()
                    raise

    async def ensure_managed_followup_cooldown(
        self,
        group_id: int,
        account_id: str,
        cooldown_seconds: float = 600,
        *,
        now: float | None = None,
    ) -> None:
        """發送成功後的冷卻兜底：即使 reserve/complete 鏈斷裂也強制寫入群級冷卻。

        觀察到的真實故障：互聊洪水期間 cooldown 行缺失，多條 followup 在
        600 秒內連發。此方法幂等，發送成功後必須呼叫。
        """
        if not group_id or cooldown_seconds <= 0:
            return
        cooldown_key = f"managed-followup-cooldown:{group_id}"
        current = float(now if now is not None else time.time())
        async with self._claim_lock:
            cursor = await self._c.execute(
                "INSERT INTO outbound_claims "
                "(claim_key, account_id, claimed_at) VALUES (?, ?, ?) "
                "ON CONFLICT(claim_key) DO UPDATE SET "
                "account_id = excluded.account_id, "
                "claimed_at = MAX(claimed_at, excluded.claimed_at)",
                (cooldown_key, account_id, current),
            )
            await self._commit()

    async def release_managed_followup(
        self, group_id: int, message_id: int, account_id: str
    ) -> None:
        """生成／發送失敗時釋放事件與暫存，不建立成功冷卻。"""
        event_key = f"managed-followup-event:{group_id}:{message_id}"
        pending_key = f"managed-followup-pending:{group_id}"
        async with self._claim_lock:
            async with aiosqlite.connect(self.db_path, timeout=30) as claim_db:
                try:
                    await claim_db.execute("BEGIN IMMEDIATE")
                    await claim_db.execute(
                        "DELETE FROM outbound_claims "
                        "WHERE claim_key IN (?, ?) AND account_id = ?",
                        (event_key, pending_key, account_id),
                    )
                    await claim_db.commit()
                except BaseException:
                    await claim_db.rollback()
                    raise

    async def claim_proactive_slot(
        self,
        group_id: int,
        slot: int,
        account_id: str,
        min_interval_seconds: float,
        key_suffix: str = "",
    ) -> bool:
        if not group_id or slot < 0:
            return False
        now = time.time()
        key = f"proactive:{group_id}:{slot}"
        if key_suffix:
            key = f"{key}:{key_suffix}"
        cutoff = now - max(0.0, float(min_interval_seconds))
        async with self._claim_lock:
            cursor = await self._c.execute(
                "INSERT OR IGNORE INTO outbound_claims "
                "(claim_key, account_id, claimed_at) "
                "SELECT ?, ?, ? WHERE NOT EXISTS ("
                "SELECT 1 FROM activity WHERE group_id = ? "
                "AND kind = 'proactive' AND at > ?)",
                (key, account_id, now, group_id, cutoff),
            )
            await self._commit()
            return cursor.rowcount == 1

    async def release_proactive_slot(
        self, group_id: int, slot: int, account_id: str, key_suffix: str = ""
    ) -> bool:
        """歸還主動發言的時間窗口（生成不出來／③ 退回時用）。

        沒歸還的話，一次失敗就讓整組人在這個窗口全部閉嘴（實測群裡會靜 20 分鐘）。
        """
        if not group_id or slot < 0:
            return False
        key = f"proactive:{int(group_id)}:{int(slot)}"
        if key_suffix:
            key = f"{key}:{key_suffix}"
        async with self._claim_lock:
            cursor = await self._c.execute(
                "DELETE FROM outbound_claims WHERE claim_key = ? AND account_id = ?",
                (key, account_id),
            )
            await self._commit()
            return cursor.rowcount > 0

    async def claim_daily_voice(
        self,
        account_id: str,
        day_index: int,
        group_id: int | None = None,
        min_interval_seconds: float = 30 * 60,
    ) -> bool:
        """Atomically allow at most one proactive voice per account and HKT day.

        When ``group_id`` is provided, also require that no other account sent a
        voice in that group within ``min_interval_seconds`` (activity table,
        kind ``voice_proactive``) so managed accounts never post near-simultaneous
        voice notes into the same group.
        """
        if not str(account_id).strip() or int(day_index) < 0:
            return False
        key = f"daily-voice:{account_id}:{int(day_index)}"
        now = time.time()
        cutoff = now - max(0.0, float(min_interval_seconds))
        async with self._claim_lock:
            async with aiosqlite.connect(self.db_path, timeout=30) as claim_db:
                try:
                    await claim_db.execute("BEGIN IMMEDIATE")
                    cursor = await claim_db.execute(
                        "INSERT OR IGNORE INTO outbound_claims "
                        "(claim_key, account_id, claimed_at) VALUES (?, ?, ?)",
                        (key, str(account_id), now),
                    )
                    if cursor.rowcount != 1:
                        await claim_db.rollback()
                        return False
                    if group_id:
                        other = await claim_db.execute(
                            "SELECT 1 FROM activity WHERE group_id = ? "
                            "AND kind = 'voice_proactive' AND at > ? LIMIT 1",
                            (int(group_id), cutoff),
                        )
                        if await other.fetchone():
                            await claim_db.execute(
                                "DELETE FROM outbound_claims WHERE claim_key = ?",
                                (key,),
                            )
                            await claim_db.rollback()
                            return False
                    await claim_db.commit()
                    return True
                except BaseException:
                    await claim_db.rollback()
                    raise

    async def stats_for(self, account_id: str) -> dict:
        cursor = await self._c.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE account_id = ? AND role = 'assistant'",
            (account_id,),
        )
        row = await cursor.fetchone()
        return {"sent": row["n"] if row else 0}

    async def record_ai_call(
        self,
        account_id: str,
        purpose: str,
        model: str,
        *,
        latency_ms: float,
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        retries: int = 0,
        cost_status: str = "unknown",
    ) -> None:
        """F16：每次文字／決策模型呼叫都留一筆成本與品質指標。

        媒體走 media_spend 的原子預算（那是預約額），文字與決策以前完全沒帳——
        這裡把用途、模型、耗時、token、重試次數與成本狀態統一記下來。
        cost_status：measured＝有真實帳單／token，reserved＝只有預約額，
        unknown＝兩種都沒有（不能把沒錢的呼叫當已計費）。
        寫入失敗不該拖垮主流程（成本帳是旁路），呼叫方自己 try。
        """
        await self._c.execute(
            "INSERT INTO ai_calls "
            "(account_id, purpose, model, latency_ms, prompt_tokens, "
            "completion_tokens, retries, cost_status, at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(account_id),
                str(purpose),
                str(model),
                float(latency_ms),
                int(prompt_tokens or 0),
                int(completion_tokens or 0),
                int(retries or 0),
                str(cost_status),
                time.time(),
            ),
        )
        await self._commit()

    async def ai_call_summary(self, hours: int = 24) -> dict:
        """F16：近 N 小時模型呼叫的成本／品質彙總（按用途分組）。"""
        cutoff = time.time() - max(1, int(hours)) * 3600
        try:
            cursor = await self._c.execute(
                "SELECT purpose, COUNT(*) AS calls, SUM(retries) AS retries, "
                "SUM(CASE WHEN cost_status = 'measured' THEN 1 ELSE 0 END) AS measured, "
                "SUM(prompt_tokens) AS prompt_tokens, "
                "SUM(completion_tokens) AS completion_tokens, "
                "AVG(latency_ms) AS avg_latency_ms "
                "FROM ai_calls WHERE at >= ? GROUP BY purpose",
                (cutoff,),
            )
            rows = await cursor.fetchall()
        except Exception as e:
            return {
                "by_purpose": {},
                "totals": {
                    "calls": 0, "retries": 0, "measured": 0,
                    "prompt_tokens": 0, "completion_tokens": 0,
                    "avg_latency_ms": 0.0,
                },
                "error": str(e),
            }
        by_purpose = {
            str(row["purpose"]): {
                "calls": int(row["calls"]),
                "retries": int(row["retries"] or 0),
                "measured": int(row["measured"] or 0),
                "prompt_tokens": int(row["prompt_tokens"] or 0),
                "completion_tokens": int(row["completion_tokens"] or 0),
                "avg_latency_ms": round(float(row["avg_latency_ms"] or 0.0), 1),
            }
            for row in rows
        }
        totals = {
            "calls": sum(v["calls"] for v in by_purpose.values()),
            "retries": sum(v["retries"] for v in by_purpose.values()),
            "measured": sum(v["measured"] for v in by_purpose.values()),
            "prompt_tokens": sum(v["prompt_tokens"] for v in by_purpose.values()),
            "completion_tokens": sum(
                v["completion_tokens"] for v in by_purpose.values()
            ),
        }
        return {"hours": int(hours), "totals": totals, "by_purpose": by_purpose}

    async def ai_call_hourly(self, hours: int = 24) -> dict:
        """近 N 小時逐小時的呼叫量、重試與平均延遲（成本與卡頓的走勢）。

        `ai_call_summary` 只給整段總量，看不出「今晚 22 點開始每小時掉到 0」
        或「延遲從 2s 爬到 18s」。這裡按 hour 分桶，給 dashboard 畫趨勢用；
        DB 壞了回空桶而不是拋錯（探針不該被成本統計拖垮）。
        """
        try:
            hours = int(hours)
        except (TypeError, ValueError):
            hours = 24
        hours = max(1, min(hours, 168))
        cutoff = time.time() - hours * 3600
        try:
            cursor = await self._c.execute(
                "SELECT strftime('%Y-%m-%dT%H:00', at, 'unixepoch', '+8 hours') AS hour, "
                "COUNT(*) AS calls, SUM(retries) AS retries, "
                "AVG(latency_ms) AS avg_latency_ms "
                "FROM ai_calls WHERE at >= ? GROUP BY hour ORDER BY hour",
                (cutoff,),
            )
            rows = await cursor.fetchall()
        except Exception as exc:
            return {"hours": hours, "buckets": [], "error": str(exc)}
        buckets = [
            {
                "hour": str(row["hour"]),
                "calls": int(row["calls"] or 0),
                "retries": int(row["retries"] or 0),
                "avg_latency_ms": round(float(row["avg_latency_ms"] or 0.0), 1),
            }
            for row in rows
        ]
        return {"hours": hours, "buckets": buckets}

    # ---------- 維護 ----------

    async def get_group_member_notes(
        self, group_id: int, member_id: int, account_id: str, limit: int = 10
    ) -> list[str]:
        """該帳號與該群友最近的互動備註（群組＋成員＋帳號三層隔離，絕不跨群跨人混用）。

        F10: 回傳「最近 N 筆」而不只是最新一筆——新事實不再蓋掉舊事實
        （「昨晚說要去墾丁」不會被今天的「哈哈」吃掉）。"""
        if not group_id or not member_id or not account_id:
            return []
        cursor = await self._c.execute(
            "SELECT note FROM group_memory "
            "WHERE group_id = ? AND member_id = ? AND account_id = ? "
            "ORDER BY updated_at DESC, id DESC LIMIT ?",
            (int(group_id), int(member_id), account_id, int(limit)),
        )
        rows = await cursor.fetchall()
        return [str(r[0]) for r in rows]

    async def upsert_group_member_note(
        self, group_id: int, member_id: int, account_id: str, note: str
    ) -> bool:
        """把一條群友備註寫入。"""
        note = (note or "").strip()
        if not group_id or not member_id or not account_id or not note:
            return False
        now = time.time()
        delay = 0.05
        async with self._write_lock:
            for attempt in range(6):
                try:
                    dup = await self.scalar(
                        "SELECT 1 FROM group_memory "
                        "WHERE group_id = ? AND member_id = ? AND account_id = ? "
                        "AND note = ? AND updated_at > ? LIMIT 1",
                        (int(group_id), int(member_id), account_id, note, now - 60),
                    )
                    if not dup:
                        await self._c.execute(
                            "INSERT INTO group_memory (group_id, member_id, account_id, note, updated_at) "
                            "VALUES (?, ?, ?, ?, ?)",
                            (int(group_id), int(member_id), account_id, note, now),
                        )
                    await self._commit()
                    return True
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" not in msg and "busy" not in msg:
                        raise
                    try:
                        await self._c.rollback()
                    except sqlite3.Error:
                        pass
                    if attempt == 5:
                        self.lock_failures += 1
                        raise
                    self.lock_retries += 1
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 1.0)
        return False

    async def upsert_group_shared_note(self, group_id: int, account_id: str, note: str) -> bool:
        """把一條群組共同記憶寫入（member_id=0，跨群組隔離）。"""
        if not group_id or not account_id or not note or not note.strip():
            return False
        note = note.strip()
        now = time.time()
        delay = 0.05
        async with self._write_lock:
            for attempt in range(6):
                try:
                    dup = await self.scalar(
                        "SELECT 1 FROM group_memory "
                        "WHERE group_id = ? AND member_id = 0 AND account_id = ? "
                        "AND note = ? AND updated_at > ? LIMIT 1",
                        (int(group_id), account_id, note, now - 60),
                    )
                    if not dup:
                        await self._c.execute(
                            "INSERT INTO group_memory (group_id, member_id, account_id, note, updated_at) "
                            "VALUES (?, 0, ?, ?, ?)",
                            (int(group_id), account_id, note, now),
                        )
                    await self._commit()
                    return True
                except sqlite3.OperationalError as exc:
                    msg = str(exc).lower()
                    if "locked" not in msg and "busy" not in msg:
                        raise
                    try:
                        await self._c.rollback()
                    except sqlite3.Error:
                        pass
                    if attempt == 5:
                        self.lock_failures += 1
                        raise
                    self.lock_retries += 1
                    await asyncio.sleep(delay)
                    delay = min(delay * 2, 1.0)
        return False

    async def get_group_shared_notes(self, group_id: int, account_id: str, limit: int = 10) -> list[str]:
        """讀取群組共同記憶（最近話題、共同活動、故事進度），按群組隔離。"""
        if not group_id or not account_id:
            return []
        cursor = await self._c.execute(
            "SELECT note FROM group_memory "
            "WHERE group_id = ? AND member_id = 0 AND account_id = ? "
            "ORDER BY updated_at DESC, id DESC LIMIT ?",
            (int(group_id), account_id, int(limit)),
        )
        rows = await cursor.fetchall()
        return [str(r[0]) for r in rows]

    async def upsert_group_label(self, group_id: int, label: str) -> bool:
        """控制台給群組取的備註名（Telegram 群名太像或叫不出來時用）。空字串＝刪除。"""
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return False
        text = (label or "").strip()
        if not text:
            await self._c.execute("DELETE FROM group_labels WHERE group_id = ?", (gid,))
            await self._commit()
            return True
        await self._c.execute(
            "INSERT INTO group_labels (group_id, label, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(group_id) DO UPDATE SET "
            "label = excluded.label, updated_at = excluded.updated_at",
            (gid, text[:60], time.time()),
        )
        await self._commit()
        return True

    async def get_group_labels(self) -> dict[int, str]:
        cursor = await self._c.execute("SELECT group_id, label FROM group_labels")
        rows = await cursor.fetchall()
        return {int(r[0]): str(r[1]) for r in rows}

    # ---------- 場景狀態機 ----------

    _SCENE_COLS = (
        "id, group_id, target_member_id, goal, stage, peak_hits, "
        "aftercare_sent, opened_at, stage_entered_at, closed_at, close_reason"
    )

    async def get_open_scene(self, group_id: int, target_member_id: int | None = None) -> dict | None:
        """目前未閉合的場景；指定目標時只回那個人那場，沒指定回「最近推進」的一場。

        多目標並行（2026-11-24）：一個群可同時有多場（各自跟不同群友），
        呼叫方（worker 接某人的訊息）帶 target 取自己那場；群級總覽不帶 target，
        取 stage_entered_at 最新的一場代表「此刻群裡最熱的那齣戲」。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return None
        if target_member_id is not None:
            try:
                target = int(target_member_id)
            except (TypeError, ValueError):
                return None
            cursor = await self._c.execute(
                f"SELECT {self._SCENE_COLS} FROM group_scenes "
                "WHERE group_id = ? AND target_member_id = ? AND closed_at IS NULL",
                (gid, target),
            )
        else:
            cursor = await self._c.execute(
                f"SELECT {self._SCENE_COLS} FROM group_scenes "
                "WHERE group_id = ? AND closed_at IS NULL "
                "ORDER BY stage_entered_at DESC LIMIT 1",
                (gid,),
            )
        row = await cursor.fetchone()
        await cursor.close()
        return dict(row) if row else None

    async def open_scene(self, group_id: int, target_member_id: int, goal: str) -> dict | None:
        """為某個群友開一場。同群該目標已有未閉合場景時回那一場（不覆蓋、不清零）。

        併發下靠 idx_group_scenes_open_target 的唯一性擋重複，衝突就回頭讀。
        同群並行場次有上限 _MAX_PARALLEL_SCENES：超過就不為新目標開場（回 None），
        避免萬人群裡每個露骨真人各開一場把場炸掉。
        """
        try:
            gid = int(group_id)
            target = int(target_member_id or 0)
        except (TypeError, ValueError):
            return None
        existing = await self.get_open_scene(gid, target)
        if existing:
            return existing
        # 並行上限：群內未閉合場景已達上限且這是新目標 → 不開
        if _MAX_PARALLEL_SCENES > 0:
            cursor = await self._c.execute(
                "SELECT COUNT(DISTINCT target_member_id) AS n FROM group_scenes "
                "WHERE group_id = ? AND closed_at IS NULL",
                (gid,),
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row and int(row["n"] or 0) >= _MAX_PARALLEL_SCENES:
                return None
        now = time.time()
        scene_id = f"{gid}:{target}:{int(now * 1000)}:{secrets.token_hex(3)}"
        try:
            await self._c.execute(
                "INSERT INTO group_scenes "
                "(id, group_id, target_member_id, goal, stage, opened_at, stage_entered_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (scene_id, gid, target, str(goal)[:60], "warm", now, now),
            )
            await self._commit()
        except Exception:
            # 唯一索引衝突（另一號搶先開了同一目標）：回滾後讀既有那場
            try:
                await self._c.rollback()
            except Exception:
                pass
            return await self.get_open_scene(gid, target)
        return await self.get_open_scene(gid, target)

    async def transition_scene(
        self,
        scene_id: str,
        from_stage: str,
        to_stage: str,
        reason: str = "",
        *,
        peak_inc: int = 0,
        aftercare_inc: int = 0,
    ) -> bool:
        """CAS 推進：只有 `stage` 仍等於 `from_stage` 才寫得進去。

        多個號是獨立 worker，讀-改-寫會在中間被別人插隊，
        所以條件放在 SQL 的 WHERE 裡，搶輸的一方回 False 由呼叫方放棄。
        """
        now = time.time()
        closed = "closed" if to_stage == "closed" else None
        cursor = await self._c.execute(
            "UPDATE group_scenes SET stage = ?, stage_entered_at = ?, "
            "peak_hits = peak_hits + ?, aftercare_sent = aftercare_sent + ?, "
            "closed_at = ?, close_reason = ? "
            "WHERE id = ? AND stage = ? AND closed_at IS NULL",
            (
                to_stage,
                now,
                int(peak_inc),
                int(aftercare_inc),
                now if closed else None,
                (reason or "")[:40] or None,
                scene_id,
                from_stage,
            ),
        )
        changed = cursor.rowcount > 0
        await self._commit()
        return changed

    async def touch_scene_stage_time(self, scene_id: str) -> None:
        """warm/build 階段每發一則就續命，避免沒轉階段卻被 idle 判死。"""
        await self._c.execute(
            "UPDATE group_scenes SET stage_entered_at = ? "
            "WHERE id = ? AND closed_at IS NULL",
            (time.time(), scene_id),
        )
        await self._commit()

    async def scene_cooldown_left(
        self, group_id: int, cooldown_seconds: float, target_member_id: int | None = None
    ) -> float:
        """關場後的冷卻剩餘秒數（同一 target 短期不要立刻重開）。

        多目標並行：帶 target 時只看那個人上一場的關閉時間，A 的冷卻不誤擋 B；
        不帶時退回群級（最後一場），維持舊呼叫點語意。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return 0.0
        if target_member_id is not None:
            try:
                target = int(target_member_id)
            except (TypeError, ValueError):
                return 0.0
            cursor = await self._c.execute(
                "SELECT closed_at FROM group_scenes "
                "WHERE group_id = ? AND target_member_id = ? AND closed_at IS NOT NULL "
                "ORDER BY closed_at DESC LIMIT 1",
                (gid, target),
            )
        else:
            cursor = await self._c.execute(
                "SELECT closed_at FROM group_scenes "
                "WHERE group_id = ? AND closed_at IS NOT NULL "
                "ORDER BY closed_at DESC LIMIT 1",
                (gid,),
            )
        row = await cursor.fetchone()
        await cursor.close()
        if not row or not row["closed_at"]:
            return 0.0
        return max(0.0, cooldown_seconds - (time.time() - float(row["closed_at"])))

    async def expire_scenes(self, max_age_seconds: float) -> int:
        """清掉殘留的未閉合場景（重啟後沒有 worker 接手時）。"""
        cutoff = time.time() - max_age_seconds
        cursor = await self._c.execute(
            "UPDATE group_scenes SET stage = 'closed', closed_at = ?, "
            "close_reason = 'expired' WHERE closed_at IS NULL AND opened_at < ?",
            (time.time(), cutoff),
        )
        count = cursor.rowcount
        await self._commit()
        return count


    async def group_last_human_ts(self, group_id: int) -> float:
        """群內最後一則真人訊息的時間（重啟後回填 last_human_activity 用）。

        重啟會把 last_human_activity 清空 → 每群都被判成「從沒真人」（tier=paused），
        加上當日額度已從 DB 回填，重啟後四號會一路 pskip_ratelimit 到下一句真人
        訊息進來為止；21:36–21:43 群裡剛好沒人講話，就成了整組 8 分鐘真空。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return 0.0
        cursor = await self._c.execute(
            "SELECT MAX(timestamp) AS at FROM messages "
            "WHERE group_id = ? AND role != 'assistant'",
            (gid,),
        )
        row = await cursor.fetchone()
        return float(row["at"] or 0.0) if row else 0.0

    async def group_human_count_since(self, group_id: int, since: float) -> int:
        """群內 since 之後的真人訊息數（跨帳號以事件身分去重）。

        主動發言額度要用「今天真人講了幾句」換算佔比，固定每日條數在真人一天
        近兩千句的群裡只有一成多佔比，撞頂就整組消失。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return 0
        cursor = await self._c.execute(
            "SELECT COUNT(DISTINCT sender_id || ':' || message_id) AS n FROM messages "
            "WHERE group_id = ? AND role = 'user' AND timestamp >= ? AND message_id > 0",
            (gid, float(since)),
        )
        row = await cursor.fetchone()
        try:
            return int((row["n"] if row else 0) or 0)
        except (TypeError, ValueError, IndexError):
            return 0

    async def group_bot_last_spoke(self, group_id: int) -> dict[int, float]:
        """群內每個水軍帳號最近一次發言的時間（輪替用：誰最久沒講話誰優先）。

        只看 role='assistant' 的訊息；sender_id 是發話那隻的 TG id，
        所以同一條訊息被其他帳號重複記錄也不影響 MAX。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return {}
        rows = await self.rows(
            "SELECT sender_id, MAX(timestamp) AS at FROM messages "
            "WHERE group_id = ? AND role = 'assistant' GROUP BY sender_id",
            (gid,),
        )
        return {
            int(r["sender_id"]): float(r["at"] or 0.0)
            for r in rows
            if int(r["sender_id"] or 0) > 0
        }

    async def group_traffic_window(
        self, group_id: int, window: float = 180.0
    ) -> list[dict]:
        """近窗訊息（去重後）給佔比判斷用：回 role/sender_id，只要夠算比例。

        讓位秒數要隨「群裡水軍還差多少」浮動，不能問一句固定的 90 秒——
        主動迴圈每兩分鐘就有一隻開口，固定窗在主動密度下等於永遠不讓答。
        """
        try:
            gid = int(group_id)
        except (TypeError, ValueError):
            return []
        since = time.time() - float(window)
        cursor = await self._c.execute(
            "SELECT sender_id, role, message_id FROM messages "
            "WHERE group_id = ? AND timestamp >= ? "
            "ORDER BY timestamp DESC LIMIT 400",
            (gid, since),
        )
        rows = list(await cursor.fetchall())
        seen: set = set()
        out: list[dict] = []
        for r in rows:
            key = (int(r["sender_id"] or 0), int(r["message_id"] or 0))
            if key in seen:
                continue
            seen.add(key)
            out.append({"sender_id": r["sender_id"], "role": r["role"]})
        return out

    async def set_record_review(
        self, record_key: str, group_id: int, reviewed: bool, reviewed_by: str = "admin"
    ) -> None:
        """標記／取消標記某則紀錄為已檢視。

        record_key 是跨帳號穩定的自然鍵（見 dashboard 的 record_key_of）：同一則
        Telegram 訊息被三個帳號各記一列，用列 id 會重複計算，所以不用列 id。
        """
        key = str(record_key or "").strip()
        if not key:
            return
        if reviewed:
            await self._c.execute(
                "INSERT INTO record_reviews (record_key, group_id, reviewed_at, reviewed_by) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(record_key) DO UPDATE SET "
                "reviewed_at = excluded.reviewed_at, reviewed_by = excluded.reviewed_by",
                (key, int(group_id), time.time(), str(reviewed_by)),
            )
        else:
            await self._c.execute(
                "DELETE FROM record_reviews WHERE record_key = ?", (key,)
            )
        await self._commit()

    async def list_record_reviews(self, group_id: int) -> set[str]:
        """這個群已被標記已檢視的 record_key 集合。"""
        cursor = await self._c.execute(
            "SELECT record_key FROM record_reviews WHERE group_id = ?",
            (int(group_id),),
        )
        return {str(row["record_key"]) for row in await cursor.fetchall()}

    async def group_overview(self, exclude_senders: tuple[int, ...] = ()) -> list[dict]:
        """每個群一行的活動概況（控制台群組總管用）。

        只掃 messages 一張表：訊息數、去重後真人數、最後訊息/最後真人訊息時間。
        exclude_senders＝水軍自己的 TG id：歷史資料裡水軍訊息曾被記成 user，
        扣掉才不會把三隻水軍算成「真人 4 人」。
        """
        excluded = tuple(int(s) for s in exclude_senders if int(s or 0) > 0)
        params: list = []
        # 把「這則算不算真人」先算成一欄，避免同一段條件在 SQL 裡出現兩次、參數對不上
        if excluded:
            placeholders = ",".join("?" for _ in excluded)
            human_expr = f"(role <> 'assistant' AND sender_id NOT IN ({placeholders}))"
            params.extend(excluded)
        else:
            human_expr = "(role <> 'assistant')"
        cursor = await self._c.execute(
            "SELECT group_id, COUNT(*) AS msg_count, MAX(timestamp) AS last_ts, "
            "MAX(CASE WHEN is_human THEN timestamp END) AS last_human_ts, "
            "COUNT(DISTINCT CASE WHEN is_human THEN sender_id END) AS human_senders "
            f"FROM (SELECT group_id, timestamp, sender_id, {human_expr} AS is_human "
            "      FROM messages) "
            "GROUP BY group_id",
            tuple(params),
        )
        rows = await cursor.fetchall()
        return [
            {
                "group_id": int(r["group_id"]),
                "msg_count": int(r["msg_count"] or 0),
                "last_ts": float(r["last_ts"] or 0.0),
                "last_human_ts": float(r["last_human_ts"] or 0.0),
                "human_senders": int(r["human_senders"] or 0),
            }
            for r in rows
        ]

    async def cleanup_expired(self, ttl_hours: int, messages_retention_hours: int = 0) -> None:
        # F13：messages（去重來源）與一般記憶分開保留。proactive 去重回看
        # 48h，若 messages 跟其他表一起只留 24h，去重窗口就斷了；傳
        # messages_retention_hours（＝ config.dedup_retention_hours）讓
        # messages 保留到去重窗口結束，其余表照 ttl_hours 清。
        cutoff = time.time() - float(ttl_hours) * 3600
        messages_cutoff = time.time() - (
            float(ttl_hours)
            if messages_retention_hours <= 0
            else max(float(ttl_hours), float(messages_retention_hours))
        ) * 3600
        await self._c.execute("DELETE FROM messages WHERE timestamp < ?", (messages_cutoff,))
        await self._c.execute("DELETE FROM group_memory WHERE updated_at < ?", (cutoff,))
        await self._c.execute("DELETE FROM private_messages WHERE timestamp < ?", (cutoff,))
        await self._c.execute("DELETE FROM group_events WHERE observed_at < ?", (cutoff,))
        await self._c.execute("DELETE FROM reply_events WHERE at < ?", (cutoff,))
        # F16 成本帳也是旁路帳，一樣會漲：ai_calls 跟 messages 用同一保留期
        # （去重回看窗口），太舊的成本記錄對 24h 儀表板沒用，一併清掉。
        await self._c.execute("DELETE FROM ai_calls WHERE at < ?", (messages_cutoff,))
        await self._commit()
