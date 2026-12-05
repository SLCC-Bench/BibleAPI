import sqlite3
import unittest
from routes.sqlite_verses import read_sqlite_verses


class SQLiteVerseTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE books (book_number INTEGER, long_name TEXT)')
        self.db.execute("INSERT INTO books VALUES (10, 'Genesis')")

    def table(self, name, text=None):
        quoted = '"' + name.replace('"', '""') + '"'
        self.db.execute(f'CREATE TABLE {quoted} (book_number, chapter, verse, text)')
        if text is not None:
            self.db.execute(f'INSERT INTO {quoted} VALUES (10, 1, 1, ?)', (text,))

    def test_empty_standard_uses_edition_table_with_apostrophe(self):
        self.table('verses')
        self.table("verses_ASV'14", 'Alternate')
        self.assertEqual(read_sqlite_verses(self.db.cursor())[0][-1], 'Alternate')

    def test_standard_table_is_preferred(self):
        self.table('verses_other', 'Alternate')
        self.table('verses', 'Standard')
        self.assertEqual(read_sqlite_verses(self.db.cursor())[0][-1], 'Standard')

    def test_missing_standard_skips_incompatible_prefix_table(self):
        self.db.execute('CREATE TABLE verses_metadata (name TEXT)')
        self.table('verses_edition"name', 'Alternate')
        self.assertEqual(read_sqlite_verses(self.db.cursor())[0][-1], 'Alternate')

    def test_empty_tables_are_rejected(self):
        self.table('verses')
        with self.assertRaisesRegex(ValueError, 'verses-prefixed'):
            read_sqlite_verses(self.db.cursor())
