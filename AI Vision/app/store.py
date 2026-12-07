from queue import Empty, Full, LifoQueue
from threading import Lock
from time import monotonic
from typing import Callable, TypeVar

import psycopg
from psycopg.rows import dict_row
from psycopg import sql

from app import settings

T = TypeVar("T")


def _table(name: str) -> sql.Composed:
    return sql.SQL("{}.{}").format(sql.Identifier(settings.DB_SCHEMA), sql.Identifier(name))


def _connect() -> psycopg.Connection:
    return psycopg.connect(
        host=settings.DB_HOST,
        port=settings.DB_PORT,
        dbname=settings.DB_NAME,
        user=settings.DB_USER,
        password=settings.DB_PASSWORD,
        connect_timeout=5,
        row_factory=dict_row,
    )


class ReferenceLimitReached(ValueError):
    pass


class ReferenceStore:
    """Derived CLIP embeddings in the same PostgreSQL database used by SMGS BE."""

    def __init__(self) -> None:
        self._pool: LifoQueue[psycopg.Connection] = LifoQueue(maxsize=settings.DB_POOL_MAX_SIZE)
        self._cache_lock = Lock()
        self._embeddings_cache: dict[str, tuple[float, list[dict[str, object]]]] = {}

    def invalidate_cache(self, model_id: str | None = None) -> None:
        with self._cache_lock:
            if model_id is None:
                self._embeddings_cache.clear()
            else:
                self._embeddings_cache.pop(model_id, None)

    def close(self) -> None:
        self.invalidate_cache()
        while True:
            try:
                conn = self._pool.get_nowait()
            except Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def _acquire(self) -> tuple[psycopg.Connection, bool]:
        while True:
            try:
                conn = self._pool.get_nowait()
            except Empty:
                return _connect(), False
            if getattr(conn, "closed", False):
                continue
            return conn, True

    def _release(self, conn: psycopg.Connection, *, discard: bool = False) -> None:
        if discard or getattr(conn, "closed", False):
            try:
                conn.close()
            except Exception:
                pass
            return
        try:
            self._pool.put_nowait(conn)
        except Full:
            try:
                conn.close()
            except Exception:
                pass

    def _run_with_connection(self, fn: Callable[[psycopg.Connection], T]) -> T:
        conn, from_pool = self._acquire()
        try:
            result = fn(conn)
            conn.commit()
            self._release(conn)
            return result
        except (psycopg.OperationalError, psycopg.InterfaceError):
            self._release(conn, discard=True)
            if not from_pool:
                raise
            # Stale pooled connection (e.g. idle timeout): retry once with a fresh connection.
            fresh = _connect()
            try:
                result = fn(fresh)
                fresh.commit()
                self._release(fresh)
                return result
            except Exception:
                try:
                    fresh.rollback()
                except Exception:
                    pass
                self._release(fresh, discard=True)
                raise
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            self._release(conn, discard=getattr(conn, "closed", False))
            raise

    def initialize(self) -> None:
        with _connect() as connection:
            # A pre-provisioned service schema needs no database-wide CREATE.
            exists = connection.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (settings.DB_SCHEMA,)).fetchone()
            if exists is None:
                connection.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {} ").format(sql.Identifier(settings.DB_SCHEMA)))
            connection.execute(sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    id BIGSERIAL PRIMARY KEY,
                    artifact_id INTEGER NOT NULL,
                    image_name VARCHAR(255) NOT NULL,
                    embedding BYTEA NOT NULL,
                    dimensions INTEGER NOT NULL,
                    model_id TEXT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """).format(_table("artifact_reference_embeddings")))
            connection.execute(sql.SQL(
                "CREATE INDEX IF NOT EXISTS ix_ai_vision_embeddings_artifact_id "
                "ON {} (artifact_id)"
            ).format(_table("artifact_reference_embeddings")))
            connection.execute(sql.SQL(
                "CREATE INDEX IF NOT EXISTS ix_ai_vision_embeddings_model_id "
                "ON {} (model_id)"
            ).format(_table("artifact_reference_embeddings")))

    def count(self, model_id: str) -> int:
        if settings.REFERENCE_CACHE_TTL_SECONDS > 0:
            with self._cache_lock:
                cached = self._embeddings_cache.get(model_id)
                if cached is not None and monotonic() < cached[0]:
                    return len(cached[1])

        def _query(connection: psycopg.Connection) -> int:
            row = connection.execute(
                sql.SQL("SELECT COUNT(*) AS count FROM {} WHERE model_id = %s").format(
                    _table("artifact_reference_embeddings")
                ), (model_id,),
            ).fetchone()
            return int(row["count"])

        return self._run_with_connection(_query)

    def count_for_artifact(self, artifact_id: int, model_id: str) -> int:
        def _query(connection: psycopg.Connection) -> int:
            row = connection.execute(
                sql.SQL("SELECT COUNT(*) AS count FROM {} WHERE artifact_id = %s AND model_id = %s").format(
                    _table("artifact_reference_embeddings")
                ), (artifact_id, model_id),
            ).fetchone()
            return int(row["count"])

        return self._run_with_connection(_query)

    def add(self, artifact_id: int, image_name: str, embedding: bytes, dimensions: int,
            model_id: str, limit: int | None = None) -> int:
        def _insert(connection: psycopg.Connection) -> int:
            if limit is not None:
                # Serialize quota checks across processes, not just within one API worker.
                lock_key = f"{settings.DB_SCHEMA}:{model_id}:{artifact_id}"
                connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock_key,))
                existing = connection.execute(sql.SQL(
                    "SELECT id FROM {} WHERE artifact_id = %s AND model_id = %s AND embedding = %s LIMIT 1"
                ).format(_table("artifact_reference_embeddings")), (artifact_id, model_id, embedding)).fetchone()
                if existing:
                    return int(existing["id"])
                count = connection.execute(sql.SQL(
                    "SELECT COUNT(*) AS count FROM {} WHERE artifact_id = %s AND model_id = %s"
                ).format(_table("artifact_reference_embeddings")), (artifact_id, model_id)).fetchone()
                if int(count["count"]) >= limit:
                    raise ReferenceLimitReached("Hiện vật đã đạt giới hạn ảnh tham chiếu.")
            row = connection.execute(
                sql.SQL("""
                    INSERT INTO {} (artifact_id, image_name, embedding, dimensions, model_id)
                    VALUES (%s, %s, %s, %s, %s)
                    RETURNING id
                """).format(_table("artifact_reference_embeddings")),
                (artifact_id, image_name[:255], embedding, dimensions, model_id),
            ).fetchone()
            return int(row["id"])

        reference_id = self._run_with_connection(_insert)
        self.invalidate_cache(model_id)
        return reference_id

    def list_embeddings(self, model_id: str) -> list[dict[str, object]]:
        ttl = settings.REFERENCE_CACHE_TTL_SECONDS
        if ttl > 0:
            with self._cache_lock:
                cached = self._embeddings_cache.get(model_id)
                if cached is not None and monotonic() < cached[0]:
                    return cached[1]

        def _query(connection: psycopg.Connection) -> list[dict[str, object]]:
            rows = connection.execute(
                sql.SQL("""
                    SELECT id, artifact_id, image_name, embedding, dimensions
                    FROM {} WHERE model_id = %s ORDER BY id
                """).format(_table("artifact_reference_embeddings")), (model_id,),
            ).fetchall()
            return [dict(row) for row in rows]

        rows = self._run_with_connection(_query)
        if ttl > 0:
            with self._cache_lock:
                self._embeddings_cache[model_id] = (monotonic() + ttl, rows)
        return rows

    def delete_artifact(self, artifact_id: int) -> int:
        def _delete(connection: psycopg.Connection) -> int:
            cursor = connection.execute(
                sql.SQL("DELETE FROM {} WHERE artifact_id = %s").format(
                    _table("artifact_reference_embeddings")
                ), (artifact_id,),
            )
            return cursor.rowcount

        deleted = self._run_with_connection(_delete)
        self.invalidate_cache()
        return deleted
