import unittest
from unittest.mock import MagicMock, patch
import psycopg
from app.store import ReferenceStore


class SchemaStartupTests(unittest.TestCase):
    def test_existing_schema_does_not_require_database_create_permission(self):
        connection = MagicMock()
        connection.execute.return_value.fetchone.return_value = {'exists': 1}
        with patch('app.store._connect') as connect:
            connect.return_value.__enter__.return_value = connection
            ReferenceStore().initialize()
        queries = [str(call.args[0]) for call in connection.execute.call_args_list]
        self.assertIn('pg_namespace', queries[0])
        self.assertFalse(any('CREATE SCHEMA' in query for query in queries))
        self.assertTrue(any('CREATE TABLE' in query for query in queries))

    def test_embeddings_cache_avoids_repeated_db_reads_and_invalidates_on_write(self):
        connection = MagicMock()
        connection.closed = False
        rows = [{'id': 1, 'artifact_id': 7, 'image_name': 'a.jpg', 'embedding': b'\x00' * 8, 'dimensions': 2}]
        connection.execute.return_value.fetchall.return_value = rows
        connection.execute.return_value.fetchone.return_value = {'id': 2}
        connection.execute.return_value.rowcount = 1

        store = ReferenceStore()
        with patch('app.store._connect', return_value=connection) as connect:
            first = store.list_embeddings('model-a')
            second = store.list_embeddings('model-a')
            count = store.count('model-a')
            self.assertEqual(first, second)
            self.assertEqual(count, 1)
            self.assertEqual(connect.call_count, 1)
            self.assertEqual(connection.execute.call_count, 1)

            # Writing a reference invalidates cache and reuses the pooled connection.
            store.add(7, 'b.jpg', b'\x01' * 8, 2, 'model-a')
            store.list_embeddings('model-a')
            self.assertEqual(connect.call_count, 1)
            self.assertEqual(connection.execute.call_count, 3)

            # Deleting invalidates cache too.
            store.delete_artifact(7)
            store.list_embeddings('model-a')
            self.assertEqual(connect.call_count, 1)
            self.assertEqual(connection.execute.call_count, 5)
        store.close()

    def test_stale_pooled_connection_retries_once_with_fresh_connection(self):
        stale = MagicMock()
        stale.closed = False
        stale.execute.side_effect = psycopg.OperationalError('server closed the connection unexpectedly')

        fresh = MagicMock()
        fresh.closed = False
        fresh.execute.return_value.fetchall.return_value = [
            {'id': 1, 'artifact_id': 5, 'image_name': 'x.jpg', 'embedding': b'\x00' * 8, 'dimensions': 2}
        ]

        store = ReferenceStore()
        store._pool.put_nowait(stale)
        with patch('app.store._connect', return_value=fresh) as connect:
            rows = store.list_embeddings('model-a')
            self.assertEqual(len(rows), 1)
            self.assertEqual(connect.call_count, 1)
            stale.close.assert_called_once()
        store.close()
