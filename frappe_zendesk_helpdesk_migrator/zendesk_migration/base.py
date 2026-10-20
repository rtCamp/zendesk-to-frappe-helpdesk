import hashlib
import json
from collections.abc import Iterable
from contextlib import contextmanager
from typing import Any, ClassVar

import frappe
from frappe.contacts.doctype.address.address import make_autoname

from frappe_zendesk_helpdesk_migrator.zendesk_migration.csv_generator import CSVGenerator
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import get_logger, read_config

# One INSERT stays well under MariaDB's max_allowed_packet (16 MB by default).
INSERT_MAX_BYTES = 4 * 1024 * 1024
INSERT_MAX_ROWS = 1000


def insert_ignore(doctype: str, fields: list[str], values: list[list]):
    """INSERT IGNORE the rows in as few statements as fit, as frappe.db.bulk_insert(ignore_duplicates=True)
    does, but rendered with the driver's own escaping: the query builder's object per value cost about a
    quarter of a ticket load."""
    from pymysql.converters import escape_item

    if not values:
        return
    head = "INSERT IGNORE INTO `tab{}` ({}) VALUES ".format(doctype, ", ".join(f"`{f}`" for f in fields))
    chunk, size = [], 0
    for row in values:
        rendered = "(" + ",".join(escape_item(_sql_value(v), "utf8mb4") for v in row) + ")"
        if chunk and (len(chunk) >= INSERT_MAX_ROWS or size + len(rendered) > INSERT_MAX_BYTES):
            frappe.db.sql(head + ",".join(chunk))  # nosemgrep
            chunk, size = [], 0
        chunk.append(rendered)
        size += len(rendered) + 1
    frappe.db.sql(head + ",".join(chunk))  # nosemgrep


def _sql_value(value):
    """A value as frappe.db.bulk_insert's query builder renders it (same functions), so either path stores
    the same: datetimes with microseconds, times without, mappings and lists as JSON text."""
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
        db_type = self.config.get("env", {}).get("db_type")
        if db_type and db_type != "postgres":
            frappe.throw(frappe._("Only Postgres exports are supported."))
        self.postgres_conn = self.connect_postgres()
        self.error_csv = error_csv or CSVGenerator(
            columns=self.ERROR_CSV_COLUMNS,
            filename=f"migration_errors_{self.doctype.lower().replace(' ', '_')}",
            delete_old_file=True,
        )
        for key, value in kwargs.items():
            setattr(self, key, value)
        self._keyset_after: dict = {}

    @staticmethod
    def deterministic_name(kind: str, *parts) -> str:
        """Stable document name for a migrated row, so re-runs hit the same name instead of adding a copy."""
        digest = hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()[:16]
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

        Callers page as before, with *start* growing by *limit* on each call. The first page (or
        any start this object has not reached itself) skips with OFFSET; every later page
        continues after the last key of the page before (keyset pagination), so a page costs the
        same at any depth and no row is skipped or repeated.

        *select* is a psycopg2 ``sql.Composable`` such as ``SELECT * FROM {table}``; *conditions*
        are extra ``sql.Composable`` WHERE terms with their values in *params*.
        """
        from psycopg2 import sql

        conditions = list(conditions or [])
        params = list(params or [])
        after = self._keyset_after.get((query_id, start)) if start else None
        if after is not None:
            key_cols = sql.SQL(", ").join(sql.Identifier(k) for k in keys)
            conditions.append(
                sql.SQL("({}) > ({})").format(key_cols, sql.SQL(", ").join(sql.Placeholder() * len(keys)))
            )
            params.extend(after)
        query = select
        if conditions:
            query += sql.SQL(" WHERE ") + sql.SQL(" AND ").join(conditions)
        query += sql.SQL(" ORDER BY ") + sql.SQL(", ").join(sql.Identifier(k) for k in keys)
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
            values = [last[k] for k in keys] if isinstance(last, dict) else list(last[: len(keys)])
            self._keyset_after[(query_id, start + limit)] = values
        return rows

    def _get_hash(self, length=10):
        """Get hash from pool, regenerating pool if needed. Avoids expensive per-record hash generation."""
        if not hasattr(self, "_hash_pool_size"):
            return make_autoname("hash")
        if not self._hash_pool:
            self._hash_pool = [make_autoname("hash") for _ in range(self._hash_pool_size)]
        return self._hash_pool.pop()

    def get_config(self) -> dict[str, Any]:
        """Reads config.toml from site root or bench root."""
        config = read_config()
        if config is None:
            frappe.throw(frappe._("config.toml not found in site or bench root."))
        return config

    def connect_postgres(self):
        """A transactional connection to the export, under the active profile's source mapping."""
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.source.adapter import connect

        try:
            return connect(readonly=False)
        except Exception as e:
            frappe.throw(frappe._("Failed to connect to the export: {0}").format(str(e)))

    def run(self):
        """Template method: runs migration then flushes the error CSV."""
        self.migrate()
        self.error_csv.force_flush()

    def migrate(self):
        """Override in subclasses to implement migration logic."""
        raise NotImplementedError

    def bulk_insert(self, batch: list[dict[str, Any]], doctype: str | None = None):
        """Tries a bulk insert for the batch; falls back to per-record inserts on failure."""
        if self.dry_run:
            return
        all_fields = set()
        for record in batch:
            all_fields.update(k for k in record.keys() if k != "doctype")
        fields = sorted(list(all_fields))
        values = [[record.get(field) for field in fields] for record in batch]
        try:
            insert_ignore(doctype or self.doctype, fields, values)
        except (frappe.QueryDeadlockError, frappe.QueryTimeoutError):
            # The database rolled the whole transaction back: inserting row by row now would commit
            # this batch without the rows inserted before it. The caller retries the page.
            raise
        except Exception as e:
            self._logger.error("Bulk insert failed for batch. Error: %s. Falling back to individual inserts.", str(e))
            # Batch failed — retry each record individually to isolate failures
            for record in batch:
                self._insert_record(record, doctype=doctype or self.doctype)

    def _insert_record(self, record: dict, doctype: str | None = None):
        """Insert a single record via frappe.get_doc().insert() and log any error to the error CSV."""
        if self.dry_run:
            return
        record_id = record.get("name", "__newname")
        try:
            doc = frappe.get_doc({**record, "doctype": doctype or self.doctype})
            doc.flags.name_set = True
            doc.insert(ignore_permissions=True, ignore_if_duplicate=True)
        except Exception as e:
            error_msg = str(e)
            self._logger.error("[%s] Failed to insert record '%s': %s", doctype or self.doctype, record_id, error_msg)
            self.error_csv.add_row([record_id, error_msg, json.dumps(record, default=str)])

    # ------------------------------------------------------------------
    # Index management helpers
    # ------------------------------------------------------------------

    def _get_table_indexes(self, doctype: str) -> list[dict]:
        """Return all non-PRIMARY indexes on *tab{doctype}* as a list of dicts.

        Each dict has the keys ``key_name``, ``non_unique``, ``index_type``,
        and ``columns`` (a list of ``(seq, column_name, sub_part)`` tuples
        sorted by sequence position).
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
            index_map[key_name]["columns"].append((row["Seq_in_index"], row["Column_name"], row.get("Sub_part")))
        for idx in index_map.values():
            idx["columns"].sort(key=lambda c: c[0])
        return list(index_map.values())

    def _drop_doctype_indexes(self, doctype: str) -> list[dict]:
        """Drop all non-PRIMARY indexes on *tab{doctype}*.

        Returns the index definitions so they can be recreated later via
        :meth:`_restore_doctype_indexes`.
        """
        indexes = self._get_table_indexes(doctype)
        if not indexes:
            return indexes
        table = f"tab{doctype}"
        for idx in indexes:
            frappe.db.sql(f"DROP INDEX `{idx['key_name']}` ON `{table}`")  # nosemgrep
            self._logger.info("Dropped index '%s' on `%s`", idx["key_name"], table)
        frappe.db.commit()  # nosemgrep
        return indexes

    def _restore_doctype_indexes(self, doctype: str, indexes: list[dict]) -> None:
        """Recreate indexes previously returned by :meth:`_drop_doctype_indexes`.

        Raises after trying every index if any could not be recreated: a missing unique index lets
        later writes break the table's constraints silently.
        """
        if not indexes:
            return
        failed = []
        table = f"tab{doctype}"
        for idx in indexes:
            cols = ", ".join(f"`{col}`({sub_part})" if sub_part else f"`{col}`" for _, col, sub_part in idx["columns"])
            index_type = idx["index_type"]
            if index_type == "FULLTEXT":
                ddl = f"CREATE FULLTEXT INDEX `{idx['key_name']}` ON `{table}` ({cols})"
            elif index_type == "SPATIAL":
                ddl = f"CREATE SPATIAL INDEX `{idx['key_name']}` ON `{table}` ({cols})"
            else:
                unique = "UNIQUE " if not idx["non_unique"] else ""
                ddl = f"CREATE {unique}INDEX `{idx['key_name']}` USING {index_type} ON `{table}` ({cols})"
            try:
                frappe.db.sql(ddl)  # nosemgrep
                self._logger.info("Restored index '%s' on `%s`", idx["key_name"], table)
            except Exception as e:
                self._logger.error("Failed to restore index '%s' on `%s`: %s", idx["key_name"], table, e)
                failed.append(idx["key_name"])
        frappe.db.commit()  # nosemgrep
        if failed:
            raise RuntimeError(f"Could not restore indexes {failed} on `{table}`; fix the data and recreate them")

    @contextmanager
    def managed_indexes(self, *doctypes: str):
        """Context manager that drops indexes for *doctypes* on enter and
        restores them on exit — whether the block completes normally or raises.

        Usage::

            with self.managed_indexes(self.doctype, "HD Agent"):
                # heavy bulk inserts here
                ...
        """
        dropped: dict[str, list[dict]] = {}
        for doctype in doctypes:
            try:
                dropped[doctype] = self._drop_doctype_indexes(doctype)
            except Exception as e:
                self._logger.error("Failed to drop indexes for '%s': %s", doctype, e)
                dropped[doctype] = []
        try:
            yield
        finally:
            for doctype, indexes in dropped.items():
                if indexes:
                    self._restore_doctype_indexes(doctype, indexes)

    def add_tag(self, doctype: str, name: str, tag: str):
        from frappe.utils import unique

        tl = frappe.get_doc(doctype, name).get_tags()
        if tag not in tl:
            tl.append(tag)
            if not frappe.db.exists("Tag", tag):
                frappe.get_doc({"doctype": "Tag", "name": tag}).insert(ignore_permissions=True)
            if not tl:
                tags = ""
            else:
                tl = unique(x for x in tl if x)
                tags = ",".join(tl)
            try:
                frappe.db.set_value(doctype, name, "_user_tags", tags, update_modified=False)
                doc = frappe.get_lazy_doc(doctype, name)
                new_tags = {tag.strip() for tag in tags.split(",") if tag}
                existing_tags = [
                    tag.tag
                    for tag in frappe.get_all(
                        "Tag Link", filters={"document_type": doc.doctype, "document_name": doc.name}, fields=["tag"]
                    )
                ]
                added_tags = set(new_tags) - set(existing_tags)
                for tag in added_tags:
                    frappe.get_doc(
                        {
                            "doctype": "Tag Link",
                            "document_type": doc.doctype,
                            "document_name": doc.name,
                            "title": doc.get_title()[:140] or "",
                            "tag": tag,
                        }
                    ).insert(ignore_permissions=True)
            except Exception:
                pass
