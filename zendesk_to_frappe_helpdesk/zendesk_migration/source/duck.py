"""A pulled file, the DuckDB file a pull from Zendesk seals, read the way the steps read PostgreSQL.

The steps write PostgreSQL's SQL and use psycopg2. This module gives a DuckDB file the same face, so they
run unchanged on either: a connection whose cursors take psycopg2 `sql` objects and `%s` parameters, and
return tuples, or dicts with RealDictCursor, with JSON parsed as psycopg2 parses it. PostgreSQL's JSON
functions are temporary macros on each connection, and REWRITES holds the few spellings DuckDB reads
differently; everything else is SQL both read alike.

The file is attached read only under one name, CATALOG, so the adapter's temporary views can shadow its
tables and still read them by their full name (qualified()). A cursor fetches its whole result at once,
as psycopg2's client-side cursors do, so several cursors on one connection never disturb each other.
"""

import contextlib
import json
import os
import re
import shutil
import threading
import uuid

import duckdb
from psycopg2 import sql

CATALOG = "export"

# One connection's share of the machine. A migration opens several connections beside the site's own work.
SETTINGS = {"memory_limit": "1GB", "threads": "2", "TimeZone": "UTC"}

MACROS = (
    "CREATE TEMP MACRO jsonb_typeof(x) AS lower(json_type(x))",
    "CREATE TEMP MACRO jsonb_array_length(x) AS json_array_length(x)",
    "CREATE TEMP MACRO json_build_array(a, b) AS json_array(a, b)",
    "CREATE TEMP MACRO btrim(x) AS trim(x)",
    # Set-returning functions, read as `fn(...) AS alias(value)`. Where PostgreSQL raises on a value of the
    # wrong JSON kind, these return no rows. The steps' queries never pass such a value.
    "CREATE TEMP MACRO jsonb_array_elements(x) AS TABLE "
    "SELECT unnest(CASE WHEN json_type(x) = 'ARRAY' THEN CAST(x AS JSON[]) END) AS value",
    "CREATE TEMP MACRO jsonb_array_elements_text(x) AS TABLE SELECT json_extract_string(e, '$') AS value "
    "FROM (SELECT unnest(CASE WHEN json_type(x) = 'ARRAY' THEN CAST(x AS JSON[]) END) AS e)",
    "CREATE TEMP MACRO jsonb_object_keys(x) AS TABLE SELECT unnest(json_keys(x)) AS key",
    "CREATE TEMP MACRO jsonb_each(x) AS TABLE SELECT key, value FROM json_each(x)",
)

# Applied with every string literal set aside as \x00<n>\x00 (LITERAL, HIDDEN), so no literal's text is ever
# read as SQL. LIT matches one such set-aside literal.
LIT = r"\x00\d+\x00"
REWRITES = (
    (re.compile(r"::\s*jsonb\b", re.IGNORECASE), "::JSON"),
    (re.compile(r"::\s*tid\b", re.IGNORECASE), "::BIGINT"),  # the adapter's empty views type ctid as tid
    # profile.role_in spells a role as a hex-decoded literal.
    (re.compile(rf"convert_from\(decode\(({LIT}), {LIT}\), {LIT}\)"), r"decode(from_hex(\1))"),
    # PostgreSQL's ~ and !~ find the pattern anywhere in the value, DuckDB's match the whole value.
    (re.compile(rf"(!?~) (%s|{LIT})"), r"\1 ('(?s).*(?:' || \2 || ').*')"),
    # A JSON path operator binds more loosely in DuckDB than in PostgreSQL, so `x->>'id' = ANY(...)` would
    # compare 'id'. Each path is therefore wrapped in parentheses.
    (
        re.compile(
            rf'((?<![\w."])(?:"(?:[^"]|"")+"|[A-Za-z_]\w*)(?:\.(?:"(?:[^"]|"")+"|[A-Za-z_]\w*))*(?:\s*->>?\s*(?:{LIT}|\d+))+)'
        ),
        r"(\1)",
    ),
)

LITERAL = re.compile(r"'(?:[^']|'')*'")
HIDDEN = re.compile(r"\x00(\d+)\x00")
PLACEHOLDER = re.compile(r"%%|%s|%\((\w+)\)s")


def is_duck(conn_or_cursor) -> bool:
    return isinstance(conn_or_cursor, Connection | Cursor)


def connect(path: str) -> "Connection":
    return Connection(path)


def qualified(cur, table: str) -> sql.Identifier:
    """Return *table* by its full name, which a temporary view of that name does not shadow.

    The file's table is preferred, else this session's temporary table."""
    cur.execute(
        "SELECT table_catalog FROM information_schema.tables WHERE table_name = %s AND table_schema = 'main' "
        "AND table_catalog IN ('temp', %s) ORDER BY table_catalog = %s DESC",
        [table, CATALOG, CATALOG],
    )
    row = cur.fetchone()
    return sql.Identifier(row[0] if row else CATALOG, "main", table)


def literal(value) -> str:
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return "'" + value.replace("'", "''") + "'"
    raise TypeError(f"no SQL literal for a {type(value).__name__}")


def render(query) -> str:
    """Render a psycopg2 `sql` object as text, as psycopg2 would send it, without a PostgreSQL connection."""
    if isinstance(query, str):
        return query
    if isinstance(query, sql.Composed):
        return "".join(render(part) for part in query.seq)
    if isinstance(query, sql.SQL):
        return query.string
    if isinstance(query, sql.Identifier):
        return ".".join('"' + part.replace('"', '""') + '"' for part in query.strings)
    if isinstance(query, sql.Placeholder):
        return f"%({query.name})s" if query.name else "%s"
    if isinstance(query, sql.Literal):
        return literal(query.wrapped)
    raise TypeError(f"cannot render a {type(query).__name__}")


def translate(query, with_params: bool) -> str:
    """Translate *query* into DuckDB's SQL.

    The query is rendered and its literals are set aside. The rewrites apply to the rest, the literals are
    put back, and psycopg2's placeholders become DuckDB's."""
    literals = []

    def hide(match):
        literals.append(match.group(0))
        return f"\x00{len(literals) - 1}\x00"

    text = LITERAL.sub(hide, render(query))
    for pattern, replacement in REWRITES:
        text = pattern.sub(replacement, text)
    text = HIDDEN.sub(lambda match: literals[int(match.group(1))], text)
    if not with_params:  # psycopg2 treats % as special only when parameters are given, then everywhere.
        return text

    def swap(match):
        token = match.group(0)
        if token == "%%":
            return "%"
        return "?" if token == "%s" else "$" + match.group(1)

    return PLACEHOLDER.sub(swap, text)


def arguments(params):
    """Return *params* as DuckDB takes them, with tuples turned into lists."""
    if params is None:
        return None
    if isinstance(params, dict):
        return {key: list(value) if isinstance(value, tuple) else value for key, value in params.items()}
    return [list(value) if isinstance(value, tuple) else value for value in params]


def parse_json(value):
    return json.loads(value) if isinstance(value, str) else value


def parse_json_list(value):
    return None if value is None else [parse_json(v) for v in value]


def converters(description) -> list:
    """Return, per column, the function that turns a value into what psycopg2 returns, or None to keep it.

    JSON columns are parsed, and any other column is kept as it is."""
    kinds = {"JSON": parse_json, "JSON[]": parse_json_list}
    return [kinds.get(str(column[1])) for column in description]


class Connection:
    """The part of psycopg2's connection the migrator uses: cursors and transactions.

    A read-only export never needs a transaction, so commit and rollback do nothing."""

    def __init__(self, path: str):
        self.path = path
        self.db = duckdb.connect()
        for name, value in SETTINGS.items():
            self.db.execute(f"SET {name} = {literal(value)}")
        # Each connection gets its own spill folder, because connections sharing one remove each other's spill
        # files when they close.
        self.spill = os.path.join(f"{path}.tmp", f"{os.getpid()}-{uuid.uuid4().hex[:8]}")
        os.makedirs(self.spill, exist_ok=True)  # DuckDB creates only the last folder of the path.
        self.db.execute(f"SET temp_directory = {literal(self.spill)}")
        self.db.execute(f"ATTACH {literal(path)} AS {CATALOG} (READ_ONLY)")
        self.db.execute(f"USE {CATALOG}")
        for macro in MACROS:
            self.db.execute(macro)
        self.lock = threading.Lock()
        self.closed = 0

    def cursor(self, cursor_factory=None, **_kwargs) -> "Cursor":
        from psycopg2.extras import RealDictCursor

        return Cursor(self, as_dicts=cursor_factory is RealDictCursor)

    def set_session(self, **_kwargs):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass

    def close(self):
        if not self.closed:
            self.db.close()
            shutil.rmtree(self.spill, ignore_errors=True)
            with contextlib.suppress(OSError):  # The shared parent goes once no connection spills there.
                os.rmdir(os.path.dirname(self.spill))
            self.closed = 1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Cursor:
    def __init__(self, connection: Connection, as_dicts: bool = False):
        self.connection = connection
        self.as_dicts = as_dicts
        self.description = None
        self.rows: list = []
        self.at = 0

    def execute(self, query, params=None):
        text = translate(query, params is not None)
        with self.connection.lock:
            result = self.connection.db.execute(text, arguments(params))
            self.description = result.description
            rows = result.fetchall() if result.description else []
        if self.description:
            convert = converters(self.description)
            if any(convert):
                rows = [
                    tuple(
                        converter(value) if converter else value for converter, value in zip(convert, row, strict=True)
                    )
                    for row in rows
                ]
            if self.as_dicts:
                names = [column[0] for column in self.description]
                rows = [dict(zip(names, row, strict=True)) for row in rows]
        self.rows, self.at = rows, 0

    def fetchone(self):
        if self.at >= len(self.rows):
            return None
        self.at += 1
        return self.rows[self.at - 1]

    def fetchmany(self, size: int = 1) -> list:
        out = self.rows[self.at : self.at + size]
        self.at += len(out)
        return out

    def fetchall(self) -> list:
        out = self.rows[self.at :]
        self.at = len(self.rows)
        return out

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row

    def close(self):
        self.rows = []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def table_columns(cur, table: str) -> list[str]:
    """Return the columns of *table* as this session sees it, in order, or [] when there is no such table.

    A temporary view of that name takes precedence over the file's table."""
    cur.execute(
        "SELECT table_catalog, column_name FROM information_schema.columns WHERE table_name = %s "
        "AND table_schema = 'main' AND table_catalog IN ('temp', %s) "
        "ORDER BY table_catalog = 'temp' DESC, ordinal_position",
        [table, CATALOG],
    )
    rows = cur.fetchall()
    return [column for catalog, column in rows if catalog == rows[0][0]] if rows else []


def visible_tables(cur, names: list[str]) -> set[str]:
    """Return which of *names* this session can read, among the file's tables and its own temporary views."""
    cur.execute(
        "SELECT DISTINCT table_name FROM information_schema.tables WHERE table_schema = 'main' "
        "AND table_catalog IN ('temp', %s) AND table_name = ANY(%s)",
        [CATALOG, list(names)],
    )
    return {row[0] for row in cur.fetchall()}
