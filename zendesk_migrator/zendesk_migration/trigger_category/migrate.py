from frappe import db, session
from frappe.utils import convert_utc_to_system_timezone, get_datetime
from rich.progress import Progress

from .. import targets
from ..base import ZendeskMigrationBase


class TriggerCategoryMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        self._hash_pool = []

        self._hash_pool_size = 50000  # Adjust pool size as needed to balance memory and performance
        kwargs.setdefault("collection_name", "zendesk_trigger_categories")
        super().__init__(targets.TRIGGER_CATEGORY, **kwargs)

    def get_data(self, start: int | None = None, limit: int | None = None):
        _start = start if start is not None else self.start
        _limit = limit if limit is not None else self.limit

        yield from self._get_data_postgres(_start, _limit)

    def _get_data_postgres(self, start: int, limit: int | None):
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        select = sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.collection_name))
        rows = self._pg_page("trigger_categories", select, start, limit, cursor_factory=RealDictCursor)

        for category in rows:
            yield {
                **category,
                "id": category.get("id"),
                "creation": category.get("created_at"),
                "modified": category.get("updated_at"),
            }

    def migrate(self):
        if not targets.extended():
            self._logger.info("Trigger categories skipped: %s.", targets.SKIP_REASON)
            return
        page_size = self.limit or 1000
        current_start = self.start
        from psycopg2 import sql as _sql

        with self.postgres_conn.cursor() as _cur:
            _cur.execute(_sql.SQL("SELECT COUNT(*) FROM {}").format(_sql.Identifier(self.collection_name)))
            collection_total = _cur.fetchone()[0]
        total = max(0, collection_total - self.start)

        if self.dry_run:
            self._logger.info("Performing a dry run. No changes will be made to the database.")

        self._logger.info("Starting migration of trigger categories. Count {0}".format(total))

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating trigger categories...", total=total)

            while True:
                batch = []
                for doc in self.get_data(start=current_start, limit=page_size):
                    frappe_doc = {
                        "doctype": self.doctype,
                        targets.TRIGGER_CATEGORY_FIELDS["name"]: doc.get("name"),
                        "name": doc.get("id"),
                        targets.TRIGGER_CATEGORY_FIELDS["order"]: doc.get("position"),
                        "creation": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("creation"))
                        else None,
                        "modified": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("modified"))
                        else None,
                        "modified_by": session.user,
                        "owner": session.user,
                        "docstatus": 0,
                    }
                    batch.append(frappe_doc)

                if not batch:
                    break

                self.bulk_insert(batch)
                db.commit()  # nosemgrep
                progress.update(task, advance=len(batch))

                if len(batch) < page_size:
                    break

                current_start += page_size
