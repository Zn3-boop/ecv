from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

EVIDENCE_LEVEL_A = "A"
EVIDENCE_LEVEL_B = "B"
EVIDENCE_LEVEL_C = "C"
EVIDENCE_LEVEL_D = "D"

SIGNAL_STATUS_OPEN = "open"
SIGNAL_STATUS_PROCESSING = "processing"
SIGNAL_STATUS_RESOLVED = "resolved"

# ============================================================
# SQLite 持久化：复用 apps/server/data/agent.db 基建
# （与 services/storage.py / services/session_store.py 同一套：
#   标准库 sqlite3 + data/ 目录 + 备份逻辑直接覆盖本表）。
# 并发展护交给 SQLite 自身的锁机制（BEGIN IMMEDIATE / busy_timeout），
# FileLock 代码已全部删除。
# ============================================================

_MEMORY_DDL = """
CREATE TABLE IF NOT EXISTS agent_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL DEFAULT '{}',
    level TEXT NOT NULL DEFAULT 'C',
    owner TEXT NOT NULL DEFAULT '',
    expire_at TEXT,
    page_revision TEXT NOT NULL DEFAULT '[]',
    timestamp REAL NOT NULL,
    UNIQUE(user_id, key)
);
CREATE INDEX IF NOT EXISTS idx_mem_uid ON agent_memory(user_id);
CREATE INDEX IF NOT EXISTS idx_mem_level ON agent_memory(level);
CREATE INDEX IF NOT EXISTS idx_mem_expire ON agent_memory(expire_at);

CREATE TABLE IF NOT EXISTS memory_signal (
    signal_id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL DEFAULT '',
    signal_type TEXT NOT NULL DEFAULT '',
    related_keys TEXT NOT NULL DEFAULT '[]',
    entity_key TEXT NOT NULL DEFAULT '',
    evidence_level TEXT NOT NULL DEFAULT '',
    owner TEXT NOT NULL DEFAULT '',
    detail TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'open',
    comment TEXT NOT NULL DEFAULT '',
    timestamp REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_sig_user ON memory_signal(user_id);
CREATE INDEX IF NOT EXISTS idx_sig_status ON memory_signal(status);
"""

_SIGNAL_COLUMNS = [
    "signal_id", "user_id", "signal_type", "related_keys", "entity_key",
    "evidence_level", "owner", "detail", "status", "comment", "timestamp",
]


def _default_db_path() -> str:
    """默认复用 apps/server/data/agent.db（与 storage.py / session_store.py 同库）。

    若显式配置了 GRAPH_MEMORY_STORE_DIR（历史部署语义：记忆目录），
    则数据库放在该目录下 memory_store.db，保持目录隔离。
    """
    store_dir = os.getenv("GRAPH_MEMORY_STORE_DIR", "")
    if store_dir:
        return os.path.join(store_dir, "memory_store.db")
    data_dir = Path(__file__).resolve().parents[3] / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return str(data_dir / "agent.db")


class MemoryStore:
    """
    长期记忆 Store：跨会话持久记忆。
    namespace 按 ("user", user_id) 隔离。
    存储介质为 SQLite（默认复用 data/agent.db），并发安全由 SQLite 事务保证，
    不再使用 FileLock。value 与 page_revision 以 JSON 文本存于单行。
    """

    def __init__(self, store_dir: str = "", db_path: str = ""):
        # store_dir 参数保留兼容：调用方传入目录时（测试 tmp 目录 / 旧配置），
        # 在该目录下建 memory_store.db，保证测试隔离。
        self.store_dir = store_dir or os.getenv("GRAPH_MEMORY_STORE_DIR", "")
        if db_path:
            self.db_path = db_path
        elif self.store_dir:
            self.db_path = os.path.join(self.store_dir, "memory_store.db")
        else:
            self.db_path = _default_db_path()
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

    # --------------------------------------------------------
    # SQLite 基建
    # --------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        """每个操作独立连接（与 session_store.py 同模式），busy_timeout 兜底排队写。"""
        conn = sqlite3.connect(self.db_path, timeout=10)
        conn.execute("PRAGMA busy_timeout=10000")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_MEMORY_DDL)
            conn.commit()
        finally:
            conn.close()
# --------------------------------------------------------
    # 基础记忆读写（同步，供同步测试/旧调用方；async 走下方 a* 包装）
    # --------------------------------------------------------

    def put(
        self,
        user_id: str,
        key: str,
        value: dict[str, Any],
        level: str = EVIDENCE_LEVEL_A,
        owner: str = "",
        expire_at: str | None = None,
    ) -> None:
        if level == EVIDENCE_LEVEL_D:
            logger.debug(f"D级推论禁止固化到长期记忆: key={key}")
            return
        if not owner and level in (EVIDENCE_LEVEL_A, EVIDENCE_LEVEL_B):
            logger.warning(f"无owner实体写入长期记忆: key={key}, level={level}, 标记腐烂")

        conn = self._connect()
        try:
            # BEGIN IMMEDIATE：事务一开始就拿写锁，替代原 FileLock 的互斥语义，
            # 防止多进程并发覆盖 page_revision（read-check-write 原子化）。
            conn.execute("BEGIN IMMEDIATE")
            cur = conn.cursor()

            page_revision: list[dict] = []
            if level in (EVIDENCE_LEVEL_A, EVIDENCE_LEVEL_B):
                row = cur.execute(
                    "SELECT value, timestamp, page_revision FROM agent_memory WHERE user_id=? AND key=?",
                    (user_id, key),
                ).fetchone()
                if row:
                    try:
                        old_value = json.loads(row[0]) if row[0] else {}
                    except (TypeError, json.JSONDecodeError):
                        old_value = {}
                    page_revision.append({
                        "value": old_value,
                        "timestamp": row[1] or 0,
                    })
                    try:
                        old_revisions = json.loads(row[2]) if row[2] else []
                        if old_revisions:
                            page_revision.extend(old_revisions)
                    except (TypeError, json.JSONDecodeError) as e:
                        logger.warning(f"读取旧记忆revision失败 key={key} err={e}")

            cur.execute(
                """
                INSERT INTO agent_memory (user_id, key, value, level, owner, expire_at, page_revision, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, key) DO UPDATE SET
                    value=excluded.value,
                    level=excluded.level,
                    owner=excluded.owner,
                    expire_at=excluded.expire_at,
                    page_revision=excluded.page_revision,
                    timestamp=excluded.timestamp
                """,
                (
                    user_id,
                    key,
                    json.dumps(value, ensure_ascii=False, default=str),
                    level,
                    owner,
                    expire_at,
                    json.dumps(page_revision, ensure_ascii=False),
                    time.time(),
                ),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get(self, user_id: str, key: str) -> dict[str, Any] | None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT key, value, level, owner, expire_at, page_revision, timestamp"
                " FROM agent_memory WHERE user_id=? AND key=?",
                (user_id, key),
            ).fetchone()
            if row is None:
                return None
            k, value_json, level, owner, expire_at, rev_json, ts = row
            return {
                "key": k,
                "value": json.loads(value_json or "{}"),
                "level": level,
                "owner": owner,
                "expire_at": expire_at,
                "page_revision": json.loads(rev_json or "[]"),
                "timestamp": ts,
            }
        finally:
            conn.close()

    def list_keys(self, user_id: str) -> list[str]:
        conn = self._connect()
        try:
            rows = conn.execute(
                "SELECT key FROM agent_memory WHERE user_id=? ORDER BY key",
                (user_id,),
            ).fetchall()
            return [r[0] for r in rows]
        finally:
            conn.close()

    def delete(self, user_id: str, key: str) -> bool:
        conn = self._connect()
        try:
            cur = conn.execute(
                "DELETE FROM agent_memory WHERE user_id=? AND key=?",
                (user_id, key),
            )
            conn.commit()
            return cur.rowcount > 0
        finally:
            conn.close()

    # ============================================================
    # async 版本：把同步 sqlite3 读写丢进线程池，
    # 避免在 async 节点里直接同步调用阻塞 asyncio 事件循环（高频坑）。
    # 注意：run_in_executor 壳子保留，因为同步 sqlite3 依然会阻塞事件循环。
    # 同步方法 put/get/... 原样保留，供同步测试与旧调用方使用。
    # ============================================================

    @staticmethod
    def _run_in_executor(func, *args, **kwargs):
        loop = asyncio.get_running_loop()
        return loop.run_in_executor(None, lambda: func(*args, **kwargs))

    async def aput(
        self,
        user_id: str,
        key: str,
        value: dict[str, Any],
        level: str = EVIDENCE_LEVEL_A,
        owner: str = "",
        expire_at: str | None = None,
    ) -> None:
        await self._run_in_executor(
            self.put, user_id, key, value, level, owner, expire_at
        )

    async def aget(self, user_id: str, key: str) -> dict[str, Any] | None:
        return await self._run_in_executor(self.get, user_id, key)

    async def alist_keys(self, user_id: str) -> list[str]:
        return await self._run_in_executor(self.list_keys, user_id)

    async def adelete(self, user_id: str, key: str) -> bool:
        return await self._run_in_executor(self.delete, user_id, key)

    async def aput_evidence_a(
        self,
        user_id: str,
        raw_query: str,
        tool_result: dict[str, Any],
        trace_id: str,
        owner: str = "",
    ) -> None:
        await self._run_in_executor(
            self.put_evidence_a, user_id, raw_query, tool_result, trace_id, owner
        )

    async def aput_evidence_b(
        self,
        user_id: str,
        tool_name: str,
        tool_args_hash: str,
        tool_result: dict[str, Any],
        trace_id: str,
        owner: str = "",
    ) -> None:
        await self._run_in_executor(
            self.put_evidence_b,
            user_id,
            tool_name,
            tool_args_hash,
            tool_result,
            trace_id,
            owner,
        )

    async def aput_user_preference(
        self,
        user_id: str,
        app_name: str,
        launch_count: int = 1,
        owner: str = "",
    ) -> None:
        await self._run_in_executor(
            self.put_user_preference, user_id, app_name, launch_count, owner
        )
    def put_evidence_a(
        self,
        user_id: str,
        raw_query: str,
        tool_result: dict[str, Any],
        trace_id: str,
        owner: str = "",
    ) -> None:
        ts = int(time.time() * 1000)
        self.put(
            user_id,
            key=f"evidence_A_{ts}",
            value={
                "raw_query": raw_query,
                "tool_result": tool_result,
                "trace_id": trace_id,
            },
            level=EVIDENCE_LEVEL_A,
            owner=owner,
        )

    def put_evidence_b(
        self,
        user_id: str,
        tool_name: str,
        tool_args_hash: str,
        tool_result: dict[str, Any],
        trace_id: str,
        owner: str = "",
    ) -> None:
        ts = int(time.time() * 1000)
        self.put(
            user_id,
            key=f"evidence_B_{ts}",
            value={
                "tool_name": tool_name,
                "tool_args_hash": tool_args_hash,
                "tool_result_ok": tool_result.get("ok", False),
                "trace_id": trace_id,
            },
            level=EVIDENCE_LEVEL_B,
            owner=owner,
        )

    def put_user_preference(
        self,
        user_id: str,
        app_name: str,
        launch_count: int = 1,
        owner: str = "",
    ) -> None:
        existing = self.get(user_id, f"pref_app_{app_name}")
        if existing:
            launch_count = existing["value"].get("launch_count", 0) + 1
        self.put(
            user_id,
            key=f"pref_app_{app_name}",
            value={"app_name": app_name, "launch_count": launch_count},
            level=EVIDENCE_LEVEL_C,
            owner=owner,
        )


_store_instance: MemoryStore | None = None


def get_memory_store() -> MemoryStore:
    global _store_instance
    if _store_instance is None:
        _store_instance = MemoryStore()
    return _store_instance


class SelfGoverningMemoryStore:
    """
    自治理记忆仓库：信号持久化到 SQLite 的 memory_signal 表，进程重启不丢失。
    与记忆本体共用同一数据库（agent.db 基建），不再使用 signals.json + FileLock。
    self._signals 是内存缓存（读多写少），每次变更同步 upsert 到 DB。
    """

    def __init__(self, base_store: MemoryStore | None = None):
        self.store = base_store or get_memory_store()
        self._signals: dict[str, dict[str, Any]] = self._load_signals()

    # --------------------------------------------------------
    # SQLite 信号持久化
    # --------------------------------------------------------

    def _load_signals(self) -> dict[str, dict[str, Any]]:
        """从 memory_signal 表全量加载到内存缓存。"""
        conn = sqlite3.connect(self.store.db_path, timeout=10)
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            rows = conn.execute(
                "SELECT " + ", ".join(_SIGNAL_COLUMNS) + " FROM memory_signal"
            ).fetchall()
            signals: dict[str, dict[str, Any]] = {}
            for r in rows:
                d = dict(zip(_SIGNAL_COLUMNS, r))
                try:
                    d["related_keys"] = json.loads(d["related_keys"] or "[]")
                except (TypeError, json.JSONDecodeError):
                    d["related_keys"] = []
                signals[d["signal_id"]] = d
            return signals
        except Exception as e:
            logger.warning(f"加载信号表失败，重置空集合 err={e}")
            return {}
        finally:
            conn.close()

    def _upsert_signal_db(self, sig: dict[str, Any]) -> None:
        """把单条信号 upsert 到 memory_signal 表。"""
        conn = sqlite3.connect(self.store.db_path, timeout=10)
        try:
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute(
                """
                INSERT INTO memory_signal
                    (signal_id, user_id, signal_type, related_keys, entity_key,
                     evidence_level, owner, detail, status, comment, timestamp)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(signal_id) DO UPDATE SET
                    user_id=excluded.user_id,
                    signal_type=excluded.signal_type,
                    related_keys=excluded.related_keys,
                    entity_key=excluded.entity_key,
                    evidence_level=excluded.evidence_level,
                    owner=excluded.owner,
                    detail=excluded.detail,
                    status=excluded.status,
                    comment=excluded.comment,
                    timestamp=excluded.timestamp
                """,
                (
                    sig["signal_id"],
                    sig.get("user_id", ""),
                    sig.get("signal_type", ""),
                    json.dumps(sig.get("related_keys", []), ensure_ascii=False),
                    sig.get("entity_key", ""),
                    sig.get("evidence_level", ""),
                    sig.get("owner", ""),
                    sig.get("detail", ""),
                    sig.get("status", SIGNAL_STATUS_OPEN),
                    sig.get("comment", ""),
                    sig.get("timestamp", time.time()),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _dump_signals(self) -> None:
        """把内存中的全部信号整体回写数据库（保留此方法名兼容旧调用方/测试 fixture）。"""
        for sig in self._signals.values():
            self._upsert_signal_db(sig)

    def delete(self, user_id: str, key: str) -> bool:
        """删除一条记忆（转发到底层 MemoryStore）。governor 处理 pollution 信号时使用。"""
        return self.store.delete(user_id, key)
    # ============================================================
    # async 版本（SelfGoverningMemoryStore）：同样丢线程池，
    # 避免在 async 节点/API 路由中同步阻塞事件循环。
    # ============================================================

    async def aput_memory(
        self,
        user_id: str,
        key: str,
        value: dict[str, Any],
        evidence_level: str = EVIDENCE_LEVEL_A,
        source: str = "",
        expire_at: str | None = None,
        owner: str = "",
    ) -> dict[str, Any]:
        return await MemoryStore._run_in_executor(
            self.put_memory, user_id, key, value, evidence_level, source,
            expire_at, owner,
        )

    async def afull_scan(self, user_id: str = "") -> dict[str, Any]:
        return await MemoryStore._run_in_executor(self.full_scan, user_id)

    async def aget_open_signals(self, user_id: str = "") -> list[dict[str, Any]]:
        return await MemoryStore._run_in_executor(self.get_open_signals, user_id)

    async def aupdate_signal_status(
        self,
        sig_id: str,
        status: str,
        owner: str = "",
        comment: str = "",
    ) -> bool:
        return await MemoryStore._run_in_executor(
            self.update_signal_status, sig_id, status, owner, comment
        )

    async def agenerate_correction_signal(
        self,
        user_id: str,
        signal_type: str,
        related_keys: list[str],
        detail: str,
        entity_key: str = "",
        evidence_level: str = "",
        owner: str = "",
    ) -> str:
        return await MemoryStore._run_in_executor(
            self.generate_correction_signal,
            user_id, signal_type, related_keys, detail,
            entity_key, evidence_level, owner,
        )

    async def adelete(self, user_id: str, key: str) -> bool:
        return await MemoryStore._run_in_executor(self.delete, user_id, key)

    def get_open_signals(self, user_id: str = "") -> list[dict[str, Any]]:
        """返回本自治理仓库信号池中的待处理（open）校正信号。"""
        if not self._signals:
            return []
        open_sigs = [s for s in self._signals.values() if s.get("status") == SIGNAL_STATUS_OPEN]
        if user_id:
            open_sigs = [s for s in open_sigs if s.get("user_id") == user_id]
        return open_sigs

    def put_memory(
        self,
        user_id: str,
        key: str,
        value: dict[str, Any],
        evidence_level: str = EVIDENCE_LEVEL_A,
        source: str = "",
        expire_at: str | None = None,
        owner: str = "",
    ) -> dict[str, Any]:
        if evidence_level == EVIDENCE_LEVEL_D:
            logger.debug(f"D级推论禁止固化到长期记忆: key={key}")
            return {"conflict": [], "expired": [], "namespace": ("user", user_id)}
        self.store.put(user_id, key, value, level=evidence_level, owner=owner, expire_at=expire_at)
        conflict_items = self._detect_conflict(user_id)
        expired_items = self._detect_expired(user_id)
        return {
            "conflict": conflict_items,
            "expired": expired_items,
            "namespace": ("user", user_id),
        }

    def _detect_conflict(self, user_id: str) -> list[dict[str, Any]]:
        keys = self.store.list_keys(user_id)
        conflicts = []
        group: dict[str, int] = {}
        for k in keys:
            base = k.split("_")[0] if "_" in k else k
            group[base] = group.get(base, 0) + 1
        for gk, count in group.items():
            if count >= 2:
                conflicts.append({"entity_key": gk, "count": count})
        return conflicts

    def _detect_expired(self, user_id: str) -> list[dict[str, Any]]:
        keys = self.store.list_keys(user_id)
        now_ts = time.time()
        expired = []
        for k in keys:
            entry = self.store.get(user_id, k)
            if entry and isinstance(entry, dict):
                exp = entry.get("expire_at")
                if not exp and isinstance(entry.get("value"), dict):
                    exp = entry["value"].get("expire_at")
                if exp:
                    try:
                        from datetime import datetime
                        exp_dt = datetime.fromisoformat(exp).timestamp()
                        if now_ts > exp_dt:
                            expired.append({"key": k, "expire_at": exp})
                    except (ValueError, TypeError):
                        pass
        return expired
    def generate_correction_signal(
        self,
        user_id: str,
        signal_type: str,
        related_keys: list[str],
        detail: str,
        entity_key: str = "",
        evidence_level: str = "",
        owner: str = "",
    ) -> str:
        import uuid as _uuid
        sig_id = f"sig_{_uuid.uuid4().hex[:12]}"
        sig = {
            "signal_id": sig_id,
            "signal_type": signal_type,
            "user_id": user_id,
            "related_keys": related_keys,
            "entity_key": entity_key,
            "evidence_level": evidence_level,
            "owner": owner,
            "detail": detail,
            "status": SIGNAL_STATUS_OPEN,
            "timestamp": time.time(),
        }
        self._signals[sig_id] = sig
        self._upsert_signal_db(sig)
        logger.info(f"CorrectionSignal generated: {sig_id} type={signal_type} status=open user={user_id}")
        return sig_id

    def update_signal_status(
        self,
        sig_id: str,
        status: str,
        owner: str = "",
        comment: str = "",
    ) -> bool:
        sig = self._signals.get(sig_id)
        if not sig:
            return False
        valid_transitions = {
            SIGNAL_STATUS_OPEN: [SIGNAL_STATUS_PROCESSING, SIGNAL_STATUS_RESOLVED],
            SIGNAL_STATUS_PROCESSING: [SIGNAL_STATUS_RESOLVED],
        }
        current = sig.get("status", "")
        if status not in valid_transitions.get(current, []):
            logger.warning(f"Invalid signal transition: {sig_id} {current} -> {status}")
            return False
        sig["status"] = status
        if owner:
            sig["owner"] = owner
        if comment:
            sig["comment"] = comment
        self._upsert_signal_db(sig)
        logger.info(f"CorrectionSignal updated: {sig_id} status={status}")
        return True

    def get_signal(self, sig_id: str) -> dict[str, Any] | None:
        return self._signals.get(sig_id)

    def list_signals(self, user_id: str = "") -> list[dict[str, Any]]:
        lst = list(self._signals.values())
        if user_id:
            return [s for s in lst if s.get("user_id") == user_id]
        return lst

    def full_scan(self, user_id: str = "") -> dict[str, Any]:
        scan_result: dict[str, Any] = {"conflict": [], "expired": [], "signal_generated": 0}
        if user_id:
            cf = self._detect_conflict(user_id)
            exp = self._detect_expired(user_id)
            scan_result["conflict"].extend(cf)
            scan_result["expired"].extend(exp)
            for c in cf:
                self.generate_correction_signal(
                    user_id, "conflict", [c["entity_key"]], f"检测到实体冲突 {c}",
                    entity_key=c["entity_key"],
                )
                scan_result["signal_generated"] += 1
            for e in exp:
                self.generate_correction_signal(
                    user_id, "expired", [e["key"]], f"检测到过期记录 {e}",
                    entity_key=e["key"],
                )
                scan_result["signal_generated"] += 1
        return scan_result


_governing_store_instance: SelfGoverningMemoryStore | None = None


def get_governing_store() -> SelfGoverningMemoryStore:
    global _governing_store_instance
    if _governing_store_instance is None:
        _governing_store_instance = SelfGoverningMemoryStore()
    return _governing_store_instance