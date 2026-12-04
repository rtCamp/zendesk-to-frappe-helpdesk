import hashlib
import json
import re
from contextlib import contextmanager
from typing import Any, ClassVar

import frappe
from frappe.contacts.doctype.address.address import make_autoname

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.csv_generator import CSVGenerator
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import NAME_LENGTH, get_logger, plain, read_config

# One INSERT stays well under MariaDB's max_allowed_packet (16 MB by default). The limit is in bytes of
# the UTF-8 statement, which can be four times its length in characters.
INSERT_MAX_BYTES = 4 * 1024 * 1024
INSERT_MAX_ROWS = 1000
HASH_POOL_SIZE = 50000  # Record names generated at a time: a pool is cheaper than one hash per record.


# Helpdesk keeps a ticket's internal notes as core Comments of type "Comment" that reference the ticket.
NOTE = "Comment"
NOTE_FILTERS = {"reference_doctype": "HD Ticket", "comment_type": "Comment"}

# Values the migration sanitised itself before the insert: comment HTML, and a macro's response, which the macro
# step checks as stored. Sanitising them again only costs time.
SANITISED = {("Communication", "content"), (NOTE, "content"), (targets.MACRO, targets.MACRO_FIELDS["response"])}
# Columns that hold a document's name, matched exactly wherever the name is used.
NAME_COLUMNS = {"name", "parent", "_user_tags"}
NAME_FIELDTYPES = {"Link", "Dynamic Link"}
# Fields whose column holds 140 characters unless the field sets another length.
LIMITED_FIELDTYPES = {"Data", "Select"}
# Fields Frappe stores as typed, and structured values that are not HTML.
KEPT_FIELDTYPES = {"Attach", "Attach Image", "Barcode", "Code", "JSON"}


def note_row(name: str, ticket: str, author: str, author_name: str, content: str, created) -> dict:
    """The Comment row for one internal note on a ticket, as Helpdesk's own comment box writes it."""
    return {
        "name": name,
        "doctype": NOTE,
        "comment_type": "Comment",
        "comment_email": author,
        "comment_by": author_name,
        "content": content,
        "reference_doctype": "HD Ticket",
        "reference_name": ticket,
        "owner": author,
        "modified_by": author,
        "creation": created,
        "modified": created,
    }


IFNULL_CALL = re.compile(r"ifnull\(", re.IGNORECASE)
IDENTIFIER = re.compile(r"\w+")


def insert_ignore(doctype: str, fields: list[str], values: list[list]):
    """INSERT IGNORE the rows in as few statements as fit, as frappe.db.bulk_insert(ignore_duplicates=True) does.

    The rows are rendered with the driver's own escaping. The query builder creates an object per value,
    which costs about a quarter of the time of a ticket load. Text is made safe first, as a normal save would.
    """
    from pymysql.converters import escape_item

    if not values:
        return
    if bad := [field for field in fields if not IDENTIFIER.fullmatch(field)]:
        raise ValueError(f"Not a column name: {', '.join(bad)}")
    values = safe_values(doctype, fields, values)
    head = "INSERT IGNORE INTO `tab{}` ({}) VALUES ".format(doctype, ", ".join(f"`{field}`" for field in fields))
    chunk, size = [], 0
    for row in values:
        rendered = "(" + ",".join(escape_item(_sql_value(value), "utf8mb4") for value in row) + ")"
        # frappe.db.sql rewrites "ifnull(" to "coalesce(" anywhere in a statement, inside these values too.
        # MariaDB reads "\(" in a string as "(", so the stored text stays as it was.
        rendered = IFNULL_CALL.sub(lambda match: match.group(0)[:-1] + "\\(", rendered)
        rendered_bytes = len(rendered.encode("utf-8"))
        if chunk and (len(chunk) >= INSERT_MAX_ROWS or size + rendered_bytes > INSERT_MAX_BYTES):
            frappe.db.sql(head + ",".join(chunk))  # nosemgrep
            chunk, size = [], 0
        chunk.append(rendered)
        size += rendered_bytes + 1
    frappe.db.sql(head + ",".join(chunk))  # nosemgrep


def safe_values(doctype: str, fields: list[str], values: list[list]) -> list[list]:
    """The rows with the markup in their text made harmless, as Frappe does to every value on a normal save.

    A raw insert skips that, and Desk shows titles, names and link values as HTML, so a Zendesk subject or user
    name holding a script would run in an agent's browser. Text gets Frappe's own sanitising. A name, or a value
    that links to one, loses its angle brackets instead, the same way every step names it (utils.plain).
    """
    from functools import partial

    meta = frappe.get_meta(doctype)
    cleaners = []
    for index, field in enumerate(fields):
        if (doctype, field) in SANITISED:
            continue
        if field in NAME_COLUMNS:
            cleaners.append((index, plain))
            continue
        df = meta.get_field(field)
        if not df or df.get("ignore_xss_filter") or df.fieldtype in KEPT_FIELDTYPES or df.options == "Email":
            continue
        if df.fieldtype in NAME_FIELDTYPES:
            cleaners.append((index, plain))
        else:
            length = df.length or (NAME_LENGTH if df.fieldtype in LIMITED_FIELDTYPES else None)
            cleaners.append((index, partial(safe_text, linkify=df.fieldtype == "Text Editor", length=length)))
    if not cleaners:
        return values
    rows = []
    for row in values:
        for index, clean in cleaners:
            value = row[index]
            if isinstance(value, str) and ("<" in value or ">" in value):
                row = list(row)
                row[index] = clean(value)
        rows.append(row)
    return rows


def safe_text(value, linkify: bool = False, length: int | None = None):
    """A text value as a normal save stores it: markup sanitised by Frappe's rules. Text with no markup is kept.

    Sanitising escapes characters, so it can lengthen a value its column could hold. With *length*, the result is
    cut back to it, before any entity or tag the cut would split, so the database never truncates it mid-way."""
    from frappe.utils.html_utils import sanitize_html

    if not (isinstance(value, str) and ("<" in value or ">" in value)):
        return value
    value = sanitize_html(value, linkify=linkify)
    if length and len(value) > length:
        value = value[:length]
        for start, end in (("&", ";"), ("<", ">")):
            cut = value.rfind(start)
            if cut != -1 and end not in value[cut:]:
                value = value[:cut]
    return value


def _sql_value(value):
    """Convert a value as frappe.db.bulk_insert's query builder does, with the same functions.

    Either path stores the same data. Datetimes keep their microseconds, times drop them, and mappings
    and lists become JSON text.
    """
    import datetime

    from frappe.query_builder.terms import format_time, format_timedelta

    if isinstance(value, datetime.datetime):
        return frappe.db.format_datetime(value)
    if isinstance(value, datetime.time):
        return format_time(value)
    if isinstance(value, datetime.timedelta):
        return format_timedelta(value)
    if isinstance(value, dict | list | tuple):
        return frappe.as_json(value, indent=None)
    return value


class ZendeskMigrationBase:
    ERROR_CSV_COLUMNS: ClassVar[list[str]] = ["record_id", "error", "record_data"]

    def __init__(
        self,
        doctype: str,
        collection_name: str,
        start: int = 0,
        limit: int = 1000,
        dry_run: bool = False,
        error_csv: CSVGenerator | None = None,
        **kwargs,
    ):
        self.doctype = doctype
        self.collection_name = collection_name
        self.start = start
        self.limit = limit
        self._hash_pool = []
        self.dry_run = dry_run
        self._logger = get_logger()
        self.config = self.get_config()
        self.postgres_conn = self.connect_postgres()
        self.error_csv = error_csv or CSVGenerator(
            columns=self.ERROR_CSV_COLUMNS,
            filename=f"migration_errors_{self.doctype.lower().replace(' ', '_')}",
            delete_old_file=True,
        )
        for key, value in kwargs.items():
            setattr(self, key, value)
        self._keyset_after: dict = {}

    def _prefetch_group_ids(self):
        """Load the export's groups once, as Zendesk group id -> team name, in group_id_map."""
        from psycopg2 import sql

        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import team_names

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT id, name FROM {}").format(sql.Identifier(self.group_collection_name)))
            self.group_id_map = team_names(cursor.fetchall())

    def left_out(self, item: str):
        """Note something the target cannot hold as it is, in the step's left_out_items: logged once, listed by
        `plan`."""
        if item not in self.left_out_items:
            self.left_out_items.append(item)
            self._logger.warning("Left out: %s", item)

    @staticmethod
    def deterministic_name(kind: str, *parts) -> str:
        """Stable document name for a migrated row, so re-runs hit the same name instead of adding a copy."""
        digest = hashlib.sha1("|".join(str(part) for part in parts).encode()).hexdigest()[:16]
        return f"zd-{kind}-{digest}"

    def _pg_page(
        self,
        query_id: str,
        select,
        start: int,
        limit: int | None,
        keys: tuple[str, ...] = ("id",),
        conditions: list | None = None,
        params: list | None = None,
        cursor_factory=None,
    ) -> list:
        """Fetch one page of a Postgres query, ordered by *keys*.

        Callers pass a *start* that grows by *limit* on each call. The first page, or any start this
        object has not reached itself, skips rows with OFFSET. Every later page continues after the last
        key of the page before (keyset pagination). A page then costs the same at any depth, and no row
        is skipped or repeated.

        *select* is a psycopg2 ``sql.Composable`` such as ``SELECT * FROM {table}``; *conditions*
        are extra ``sql.Composable`` WHERE terms with their values in *params*.
        """
        from psycopg2 import sql

        conditions = list(conditions or [])
        params = list(params or [])
        after = self._keyset_after.get((query_id, start)) if start else None
        if after is not None:
            key_columns = sql.SQL(", ").join(sql.Identifier(key) for key in keys)
            conditions.append(
                sql.SQL("({}) > ({})").format(key_columns, sql.SQL(", ").join(sql.Placeholder() * len(keys)))
            )
            params.extend(after)
        query = select
        if conditions:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)
        query += sql.SQL(" ORDER BY ") + sql.SQL(", ").join(sql.Identifier(key) for key in keys)
        if after is None and start:
            query += sql.SQL(" OFFSET %s")
            params.append(start)
        if limit:
            query += sql.SQL(" LIMIT %s")
            params.append(limit)

        with self.postgres_conn.cursor(cursor_factory=cursor_factory) as cursor:
            cursor.execute(query, params)
            rows = cursor.fetchall()
        if rows and limit:
            last = rows[-1]
            values = [last[key] for key in keys] if isinstance(last, dict) else list(last[: len(keys)])
            self._keyset_after[(query_id, start + limit)] = values
        return rows

    def _get_hash(self):
        """Take a record name from a pool of hashes, refilling the pool when it is empty.

        Generating the hashes in bulk is cheaper than one per record.
        """
        if not self._hash_pool:
            self._hash_pool = [make_autoname("hash") for _ in range(HASH_POOL_SIZE)]
        return self._hash_pool.pop()

    def get_config(self) -> dict[str, Any]:
        """The migration config from read_config(). Throws when there is none."""
        config = read_config()
        if config is None:
            frappe.throw(frappe._("config.toml not found in site or bench root."))
        return config

    def connect_postgres(self):
        """A transactional connection to the export, under the active profile's source mapping."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.source.adapter import connect

        try:
            return connect(readonly=False)
        except Exception as error:
            frappe.throw(frappe._("Failed to connect to the export: {0}").format(str(error)))

    def run(self):
        """Run the migration, then flush the error CSV."""
        self.migrate()
        self.error_csv.force_flush()

    def migrate(self):
        """Implemented by each subclass."""
        raise NotImplementedError

    def bulk_insert(self, batch: list[dict[str, Any]], doctype: str | None = None):
        """Insert the batch in bulk. If that fails, insert the records one by one."""
        if self.dry_run:
            return
        all_fields = set()
        for record in batch:
            all_fields.update(key for key in record.keys() if key != "doctype")
        fields = sorted(all_fields)
        values = [[record.get(field) for field in fields] for record in batch]
        try:
            insert_ignore(doctype or self.doctype, fields, values)
        except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            # The database rolled the whole transaction back. Inserting row by row now would commit this
            # batch without the rows inserted before it, so the caller retries the page instead.
            raise
        except Exception as error:
            self._logger.error(
                "Bulk insert failed for batch. Error: %s. Falling back to individual inserts.", str(error)
            )
            for record in batch:
                self._insert_row(record, doctype=doctype or self.doctype)

    def _insert_row(self, record: dict, doctype: str):
        """Insert one record of a failed batch as the batch was inserted, and log it to the error CSV if it fails.

        frappe.get_doc().insert() is not used: it replaces the record's creation, owner and modified, and runs
        the doctype's hooks, such as Helpdesk's acknowledgement email for a new ticket.
        """
        fields = sorted(key for key in record if key != "doctype")
        try:
            insert_ignore(doctype, fields, [[record[field] for field in fields]])
        except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            raise
        except Exception as error:
            record_id = record.get("name", "__newname")
            self._logger.error("[%s] Failed to insert record '%s': %s", doctype, record_id, str(error))
            self.error_csv.add_row([record_id, str(error), json.dumps(record, default=str)])

    def _insert_record(self, record: dict, doctype: str | None = None):
        """Insert a single record with frappe.get_doc().insert() and log any error to the error CSV."""
        if self.dry_run:
            return
        record_id = record.get("name", "__newname")
        try:
            doc = frappe.get_doc({**record, "doctype": doctype or self.doctype})
            doc.flags.name_set = True
            doc.insert(ignore_permissions=True, ignore_if_duplicate=True)
        except Exception as error:
            error_msg = str(error)
            self._logger.error("[%s] Failed to insert record '%s': %s", doctype or self.doctype, record_id, error_msg)
            self.error_csv.add_row([record_id, error_msg, json.dumps(record, default=str)])

    def _get_table_indexes(self, doctype: str) -> list[dict]:
        """Return all non-PRIMARY indexes on *tab{doctype}* as a list of dicts.

        Each dict has the keys ``key_name``, ``non_unique``, ``index_type`` and ``columns``. ``columns``
        is a list of ``(seq, column_name, sub_part, collation)`` tuples sorted by sequence position, where a
        collation of "D" marks a descending column.
        """
        table = f"tab{doctype}"
        rows = frappe.db.sql(f"SHOW INDEX FROM `{table}`", as_dict=True)  # nosemgrep
        index_map: dict[str, dict] = {}
        for row in rows:
            key_name = row["Key_name"]
            if key_name == "PRIMARY":
                continue
            if key_name not in index_map:
                index_map[key_name] = {
                    "key_name": key_name,
                    "non_unique": row["Non_unique"],
                    "index_type": row["Index_type"],
                    "columns": [],
                }
            index_map[key_name]["columns"].append(
                (row["Seq_in_index"], row["Column_name"], row.get("Sub_part"), row.get("Collation"))
            )
        for index in index_map.values():
            index["columns"].sort(key=lambda column: column[0])
        return list(index_map.values())

    @staticmethod
    def _index_column(column) -> str:
        """One column of an index definition, with its prefix length and direction.

        A recorded definition of three elements has no collation and is ascending.
        """
        _, name, sub_part, *rest = column
        text = f"`{name}`({sub_part})" if sub_part else f"`{name}`"
        return f"{text} DESC" if rest and rest[0] == "D" else text

    def _restore_doctype_indexes(self, doctype: str, indexes: list[dict]) -> None:
        """Recreate indexes previously read by :meth:`_get_table_indexes`.

        Raises after trying every index if any could not be recreated, because a missing unique index
        lets later writes break the table's constraints silently.
        """
        if not indexes:
            return
        failed = []
        table = f"tab{doctype}"
        for index in indexes:
            columns = ", ".join(self._index_column(column) for column in index["columns"])
            index_type = index["index_type"]
            if index_type == "FULLTEXT":
                ddl = f"CREATE FULLTEXT INDEX `{index['key_name']}` ON `{table}` ({columns})"
            elif index_type == "SPATIAL":
                ddl = f"CREATE SPATIAL INDEX `{index['key_name']}` ON `{table}` ({columns})"
            else:
                unique = "UNIQUE " if not index["non_unique"] else ""
                ddl = f"CREATE {unique}INDEX `{index['key_name']}` USING {index_type} ON `{table}` ({columns})"
            try:
                frappe.db.sql(ddl)  # nosemgrep
                self._logger.info("Restored index '%s' on `%s`", index["key_name"], table)
            except Exception as error:
                self._logger.error("Failed to restore index '%s' on `%s`: %s", index["key_name"], table, error)
                failed.append(index["key_name"])
        frappe.db.commit()  # nosemgrep
        if failed:
            raise RuntimeError(f"Could not restore indexes {failed} on `{table}`; fix the data and recreate them")

    @contextmanager
    def managed_indexes(self, *doctypes: str):
        """Drop the non-unique indexes of *doctypes* on enter and restore them on exit, even when the block raises.

        Unique indexes stay, because INSERT IGNORE relies on them to skip records already present. The
        definitions are recorded before any index is dropped, so `ticket restore-indexes` recovers them
        after a run that was killed.
        """
        from zendesk_to_frappe_helpdesk.zendesk_migration.load_state import IndexGuard

        guard = IndexGuard(self, doctypes)
        guard.drop()
        try:
            yield
        finally:
            guard.restore()
