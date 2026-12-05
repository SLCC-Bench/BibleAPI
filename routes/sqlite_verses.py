"""Read verse rows from standard and edition-specific SQLite tables."""


def read_sqlite_verses(cursor):
    names = [row[0] for row in cursor.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
        if row[0].casefold().startswith('verses')]
    names.sort(key=lambda name: (name.casefold() != 'verses', name.casefold(), name))
    book_columns = {row[1].casefold() for row in cursor.execute('PRAGMA table_info(books)')}
    sorting = 'b.sorting_order' if 'sorting_order' in book_columns else 'b.book_number'
    for name in names:
        # Names come from SQLite metadata, but still require identifier quoting.
        quoted = '"' + name.replace('"', '""') + '"'
        columns = {row[1].casefold() for row in cursor.execute('PRAGMA table_info(' + quoted + ')')}
        if not {'book_number', 'chapter', 'verse', 'text'}.issubset(columns):
            continue
        rows = cursor.execute(
            f'SELECT b.book_number, {sorting}, b.long_name, v.chapter, v.verse, v.text '
            f'FROM {quoted} v JOIN books b ON v.book_number = b.book_number').fetchall()
        if rows:
            return rows
    raise ValueError('Uploaded Bible must contain verses linked to its books in a verses-prefixed table.')
