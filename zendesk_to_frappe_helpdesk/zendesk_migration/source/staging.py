"""The DuckDB files in the site's private folder: the pull file a pull appends to, and the pulled files
migrations read.

A pull appends each page of records to the pull file as one bulk insert, with a running `_seq` per table.
The pull file records the account it holds and an id (identify()), so a cursor saved with one file is never
used with another.

Sealing writes a pulled file from the pull file. Every table is sorted by the column the steps look rows up
by (ticket_id, else id). `_seq` is kept as `ctid`, the order the steps break ties by. With `dedupe`, only the
latest copy of each record is kept. A record is identified by its id, by its name for tags, else by all its
values. The latest copy has the newest updated_at, then the highest `_seq`.

No pull file or pulled file is deleted here on its own: they go only when someone deletes them (delete()). Only
the module's own temporary files (a seal's part file, a spill folder) are removed as it works.

DuckDB takes up to 80% of the machine's memory unless told otherwise. Here a writer and a seal each get a
share (SETTINGS), and spill to a folder beside their file.

The tables keep the names and columns of Airbyte's Zendesk export, so the source adapter reads a pulled
file as it reads PostgreSQL (source/duck.py).
"""

import contextlib
import datetime
import decimal
import glob
import json
import os
import shutil
import uuid

import duckdb
import frappe

FOLDER = "zendesk_migration"
PULL_FILE = "pull.duckdb"

# Each connection's share of the machine. The checkpoint threshold keeps a writer from stopping to checkpoint
# every few pages. Measured, that gives 2.6 times the pages per second and half the file size.
SETTINGS = {
    "writer": {"memory_limit": "1GB", "threads": 2, "checkpoint_threshold": "1GB"},
    "seal": {"memory_limit": "2GB", "threads": 2},
}

# PostgreSQL column type -> the DuckDB type that holds it (copy_from_postgres).
POSTGRES_TYPES = {
    "bigint": "BIGINT",
    "integer": "BIGINT",
    "smallint": "BIGINT",
    "numeric": "DOUBLE",
    "double precision": "DOUBLE",
    "real": "DOUBLE",
    "boolean": "BOOLEAN",
    "json": "JSON",
    "jsonb": "JSON",
    "ARRAY": "JSON",
    "timestamp with time zone": "TIMESTAMPTZ",
    "timestamp without time zone": "TIMESTAMP",
    "date": "DATE",
}


class StagingError(Exception):
    pass


def folder() -> str:
    path = frappe.get_site_path("private", FOLDER)
    os.makedirs(path, exist_ok=True)
    return os.path.abspath(path)


def path_of(name: str) -> str:
    """Return the path of a file by its name in the folder. An absolute path is returned as it is."""
    return name if os.path.isabs(name) else os.path.join(folder(), name)


def open_file(path: str, kind: str) -> duckdb.DuckDBPyConnection:
    """Open a connection that writes *path* within its share of memory and threads, spilling beside it."""
    config = {**SETTINGS[kind], "temp_directory": f"{path}.tmp"}
    db = duckdb.connect(path, config={key: str(value) for key, value in config.items()})
    db.execute("SET TimeZone = 'UTC'")
    return db


def sealed_name(label: str) -> str:
    return f"export-{frappe.scrub(label)}.duckdb"


def quote(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def plain(value):
    """Convert a value to one JSON can carry to read_json."""
    if isinstance(value, datetime.datetime | datetime.date):
        return value.isoformat()
    if isinstance(value, decimal.Decimal):
        return float(value)
    return str(value)


class Writer:
    """Appends records to a pull file, one bulk insert per page."""

    def __init__(self, path: str):
        self.path = path
        self.db = open_file(path, "writer")
        # Page files left by a writer that was killed. One that cannot be removed does no harm.
        for stale in glob.glob(f"{glob.escape(path)}.page-*.ndjson"):
            with contextlib.suppress(OSError):
                os.remove(stale)
        self.page_file = f"{path}.page-{os.getpid()}.ndjson"

    def close(self):
        self.db.close()
        if os.path.exists(self.page_file):
            os.remove(self.page_file)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False

    def identify(self, account: str) -> str:
        """Return the pull file's id, given to it on first use for *account*.

        Raises StagingError when the file holds another account."""
        self.db.execute("CREATE TABLE IF NOT EXISTS _pull (account VARCHAR, id VARCHAR)")
        row = self.db.execute("SELECT account, id FROM _pull").fetchone()
        if not row:
            row = (account, uuid.uuid4().hex)
            self.db.execute("INSERT INTO _pull VALUES (?, ?)", list(row))
        if row[0] != account:
            raise StagingError(
                f"The pull file holds {row[0]}, not {account}: delete it in All runs, Pulled files, to pull this "
                "account, or set the account back."
            )
        return row[1]

    def columns(self, table: str) -> list[str]:
        return [
            row[0]
            for row in self.db.execute(
                "SELECT column_name FROM duckdb_columns() WHERE table_name = ? ORDER BY column_index", [table]
            ).fetchall()
        ]

    def ensure(self, table: str, columns: dict[str, str]):
        """Create *table* with *columns* (name -> DuckDB type), or add the columns it lacks."""
        present = self.columns(table)
        if not present:
            spec = ", ".join(f"{quote(column)} {kind}" for column, kind in {"_seq": "BIGINT", **columns}.items())
            self.db.execute(f"CREATE TABLE {quote(table)} ({spec})")
            return
        for column, kind in columns.items():
            if column not in present:
                self.db.execute(f"ALTER TABLE {quote(table)} ADD COLUMN {quote(column)} {kind}")

    def clear(self, table: str):
        """Empty *table*, so a stream read whole on every pull starts again."""
        if self.columns(table):
            self.db.execute(f"DELETE FROM {quote(table)}")

    def updated_after(self, table: str, since: int, after: int, limit: int) -> list[tuple[int, int]]:
        """The records of *table* after (*since*, *after*), as (latest update time in Unix seconds, id), in that
        order, at most *limit* of them. A record pulled more than once counts once, at its latest update."""
        if not self.columns(table):
            return []
        return self.db.execute(
            f"SELECT updated, id FROM (SELECT id, coalesce(floor(epoch(max(updated_at))), 0)::BIGINT AS updated "
            f"FROM {quote(table)} WHERE id IS NOT NULL GROUP BY id) "
            "WHERE updated > ? OR (updated = ? AND id > ?) ORDER BY updated, id LIMIT ?",
            [since, since, after, limit],
        ).fetchall()

    def uncommented_tickets(
        self, tickets: str, comments: str, after: int, upto: int | None, limit: int
    ) -> tuple[list[tuple[int, int]], int]:
        """Tickets of *tickets* whose first comment is not in *comments*. Every Zendesk ticket starts with one, its
        description, made with the ticket, so a ticket without it lacks its earliest comments (FIRST_COMMENT).
        Deleted tickets are left out, as are tickets already looked at: those with a copy placed at or before
        *after*.

        Returns ([(place in the file, id)], the last place in the file now): at most *limit* tickets placed after
        *after* and up to *upto* (or the last place, when None), in that order."""
        if not self.columns(tickets):
            return [], 0
        top = self.db.execute(f"SELECT coalesce(max(_seq), 0) FROM {quote(tickets)}").fetchone()[0]
        upto = top if upto is None else upto
        have = f"AND NOT {first_comment(quote(comments), 't')}" if self.columns(comments) else ""
        rows = self.db.execute(
            f"SELECT min(t._seq) AS place, t.id FROM {quote(tickets)} t WHERE t._seq > ? AND t._seq <= ? "
            f"AND t.id IS NOT NULL AND coalesce(t.status::VARCHAR, '') <> 'deleted' {have} "
            f"AND t.id NOT IN (SELECT id FROM {quote(tickets)} WHERE _seq <= ? AND id IS NOT NULL) "
            "GROUP BY t.id ORDER BY place LIMIT ?",
            [after, upto, after, limit],
        ).fetchall()
        return [(int(place), int(ticket)) for place, ticket in rows], int(top)

    def write(self, table: str, columns: dict[str, str], rows: list[dict]):
        """Append *rows* to *table* in one insert."""
        if not rows:
            return
        self.ensure(table, columns)
        start = self.db.execute(f"SELECT coalesce(max(_seq), 0) FROM {quote(table)}").fetchone()[0]
        with open(self.page_file, "w") as page:
            for seq, row in enumerate(rows, start + 1):
                record = {"_seq": seq, **{column: row.get(column) for column in columns}}
                page.write(json.dumps(record, default=plain) + "\n")
        spec = ", ".join(f"{quote(column)}: '{kind}'" for column, kind in {"_seq": "BIGINT", **columns}.items())
        self.db.execute(
            f"INSERT INTO {quote(table)} BY NAME SELECT * FROM read_json(?, format = 'newline_delimited', "
            f"columns = {{{spec}}})",
            [self.page_file],
        )


# Seconds a ticket's first comment may come after the ticket's own creation time.
FIRST_COMMENT = 1


def first_comment(comments: str, ticket: str) -> str:
    """SQL that is true when the ticket aliased *ticket* has its first comment in the table *comments*: one made
    when the ticket was. A ticket without a creation time counts any comment."""
    return (
        f"EXISTS (SELECT 1 FROM {comments} c WHERE c.ticket_id = {ticket}.id AND ({ticket}.created_at IS NULL "
        f"OR c.created_at <= {ticket}.created_at + INTERVAL {FIRST_COMMENT} SECOND))"
    )


def sort_keys(columns: list[str]) -> list[str]:
    """Return the columns the steps look rows up by: ticket_id for a ticket's records, else id, then pull order."""
    keys = [column for column in ("ticket_id", "id") if column in columns]
    return [*keys, "_seq"]


def seal(source: str, target: str, dedupe: bool = True, keep_all: tuple = ()) -> dict[str, int]:
    """Write *target* from the pull file *source* and return each table's row count.

    Each table is sorted, `_seq` becomes `ctid`, and with *dedupe* only the latest copy of each record is kept,
    except in the tables *keep_all* names, which keep every copy (a reset reads every email a user ever had). The
    file is written beside *target* first, so a seal cut short leaves no half-written file under its name."""
    partial = f"{target}.part"
    remove(partial)
    counts = {}
    db = open_file(partial, "seal")
    try:
        path = source.replace("'", "''")  # A quote in the path is doubled inside the SQL string.
        db.execute(f"ATTACH '{path}' AS pulled (READ_ONLY)")
        tables = db.execute(
            "SELECT table_name FROM duckdb_tables() WHERE database_name = 'pulled' "
            "AND NOT starts_with(table_name, '_') ORDER BY 1"
        ).fetchall()
        for (table,) in tables:
            columns = [
                row[0]
                for row in db.execute(
                    "SELECT column_name FROM duckdb_columns() WHERE database_name = 'pulled' AND table_name = ?",
                    [table],
                ).fetchall()
            ]
            query = f"SELECT * EXCLUDE (_seq), _seq AS ctid FROM pulled.main.{quote(table)}"
            if dedupe and table not in keep_all:
                # A record is identified by its id, else its name (tags), else all its values (email
                # notifications). The latest copy is the one the steps would choose, by updated_at, then pull
                # order.
                key = next(
                    ([column] for column in ("id", "name") if column in columns),
                    [column for column in columns if column != "_seq"],
                )
                latest = "updated_at DESC NULLS LAST, _seq DESC" if "updated_at" in columns else "_seq DESC"
                partition = ", ".join(quote(column) for column in key)
                query += f" QUALIFY row_number() OVER (PARTITION BY {partition} ORDER BY {latest}) = 1"
            order = ", ".join(quote(column) for column in sort_keys(columns))
            db.execute(f"CREATE TABLE {quote(table)} AS {query} ORDER BY {order}")
            counts[table] = db.execute(f"SELECT count(*) FROM {quote(table)}").fetchone()[0]
    finally:
        db.close()
        remove_spill(partial)
    os.replace(partial, target)
    return counts


def delete(name: str) -> bool:
    """Delete one file in the folder, with DuckDB's log and spill folder beside it.

    Returns False when the file was already gone."""
    path = path_of(name)
    if os.path.dirname(path) != folder():
        raise StagingError(f"{name} is not a file in {folder()}")
    existed = os.path.exists(path)
    remove(path)
    return existed


def remove(path: str):
    """Remove one of this module's DuckDB files with its log, spill folder and page files, where they exist.

    Page files include those a killed writer left behind."""
    for leftover in (path, f"{path}.wal", *glob.glob(f"{glob.escape(path)}.page-*.ndjson")):
        if os.path.exists(leftover):
            os.remove(leftover)
    remove_spill(path)


def remove_spill(path: str):
    if os.path.isdir(f"{path}.tmp"):
        shutil.rmtree(f"{path}.tmp")


def size_of(name: str) -> int:
    path = path_of(name)
    return os.path.getsize(path) if os.path.exists(path) else 0


def has_table(name: str, table: str) -> bool:
    """Return whether the file *name* holds *table*. A fields pull's file has no tickets table, for example."""
    path = path_of(name)
    if not os.path.exists(path):
        return False
    with contextlib.closing(duckdb.connect(path, read_only=True)) as db:
        return bool(
            db.execute("SELECT count(*) FROM information_schema.tables WHERE table_name = ?", [table]).fetchone()[0]
        )


def copy_from_postgres(conn, target: str) -> dict[str, int]:
    """Copy a PostgreSQL export as it is into the sealed file *target*.

    Every table in the export's schema is copied, duplicates included. This moves an export off PostgreSQL,
    and gives the tests their second backend."""
    pull = f"{target}.pull"
    remove(pull)
    with conn.cursor() as cur:
        cur.execute(
            "SELECT table_name, column_name, data_type FROM information_schema.columns "
            "WHERE table_schema = current_schema() ORDER BY table_name, ordinal_position"
        )
        layout: dict[str, dict[str, str]] = {}
        for table, column, kind in cur.fetchall():
            layout.setdefault(table, {})[column] = POSTGRES_TYPES.get(kind, "VARCHAR")
    try:
        with Writer(pull) as writer:
            for table, columns in layout.items():
                writer.ensure(table, columns)
                with conn.cursor(name=f"stage_{table}") as cur:
                    cur.itersize = 5000
                    cur.execute(f"SELECT {', '.join(quote(c) for c in columns)} FROM {quote(table)}")
                    while rows := cur.fetchmany(5000):
                        writer.write(table, columns, [dict(zip(columns, row, strict=True)) for row in rows])
        return seal(pull, target, dedupe=False)
    finally:
        remove(pull)
