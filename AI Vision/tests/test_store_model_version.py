import os
import unittest
from uuid import uuid4

try:
    from app import settings
    from app.store import ReferenceStore, _connect
    from psycopg import sql
except ModuleNotFoundError:
    settings = ReferenceStore = _connect = sql = None


@unittest.skipUnless(
    ReferenceStore is not None and os.getenv("AI_SYSTEM_DB_PASSWORD") and os.getenv("AI_RUN_DB_TESTS") == "1",
    "requires psycopg and the shared PostgreSQL test database",
)
class ReferenceStoreModelVersionTests(unittest.TestCase):
    def setUp(self):
        self.original_schema = settings.DB_SCHEMA
        settings.DB_SCHEMA = f"test_vision_{uuid4().hex[:12]}"
        self.store = ReferenceStore()
        self.store.initialize()

    def tearDown(self):
        with _connect() as connection:
            connection.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(settings.DB_SCHEMA))
            )
        settings.DB_SCHEMA = self.original_schema

    def test_embeddings_are_isolated_by_model_version(self):
        self.store.add(7, "onnx.jpg", b"\x00", 1, "clip-onnx-commit-a")
        self.store.add(7, "other.jpg", b"\x00", 1, "clip-onnx-commit-b")

        self.assertEqual(self.store.count("clip-onnx-commit-a"), 1)
        self.assertEqual(self.store.count_for_artifact(7, "clip-onnx-commit-a"), 1)
        rows = self.store.list_embeddings("clip-onnx-commit-a")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["image_name"], "onnx.jpg")
        self.assertEqual(self.store.delete_artifact(7), 2)

    def test_quota_is_atomic_across_concurrent_uploads(self):
        from concurrent.futures import ThreadPoolExecutor
        from app.store import ReferenceLimitReached
        def upload(index):
            try:
                return self.store.add(7, 'race.png', bytes([index]), 1, 'model-a', limit=2)
            except ReferenceLimitReached:
                return None
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(upload, range(8)))
        self.assertEqual(sum(result is not None for result in results), 2)
        self.assertEqual(self.store.count_for_artifact(7, 'model-a'), 2)
        index = next(i for i, result in enumerate(results) if result is not None)
        self.assertEqual(self.store.add(7, 'retry.png', bytes([index]), 1, 'model-a', limit=2), results[index])


if __name__ == "__main__":
    unittest.main()
