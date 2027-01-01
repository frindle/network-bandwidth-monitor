import os
import sqlite3
import tempfile
import threading
import unittest
from unittest import mock

from app import database


class DbWait(unittest.TestCase):
    def test_a_writer_waits_for_a_lock_held_past_five_seconds(self):
        path = os.path.join(tempfile.mkdtemp(), 't.db')
        with mock.patch.object(database, 'DB_PATH', path):
            with database._db() as conn:
                conn.execute('CREATE TABLE t (x)')
            holder = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
            holder.execute('BEGIN IMMEDIATE')
            threading.Timer(6, lambda: holder.execute('COMMIT')).start()
            with database._db() as conn:
                conn.execute('INSERT INTO t VALUES (1)')
            with database._db() as conn:
                self.assertEqual(conn.execute('SELECT COUNT(*) FROM t').fetchone()[0], 1)


if __name__ == '__main__':
    unittest.main()
