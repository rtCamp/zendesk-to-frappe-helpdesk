from frappe import db, session
from frappe.utils import get_datetime
from rich.progress import Progress

from ..base import ZendeskMigrationBase


class TagMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        self._hash_pool = []

        self._hash_pool_size = 50000  # Adjust pool size as needed to balance memory and performance
        kwargs.setdefault("collection_name", "zendesk_tags")
        super().__init__("Tag", **kwargs)

    def get_data(self, start: int | None = None, limit: int | None = None):
        return self._get_data_postgres(start, limit)

    def _get_data_postgres(self, start: int | None = None, limit: int | None = None):
        from psycopg2 import sql

        _start = start if start is not None else self.start
        _limit = limit if limit is not None else self.limit

        select = sql.SQL("SELECT name FROM {}").format(sql.Identifier(self.collection_name))
        for row in self._pg_page("tags", select, _start, _limit, keys=("name",)):
            yield {"name": row[0]}

    def get_count(self):
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT COUNT(*) FROM {}").format(sql.Identifier(self.collection_name)))
            return cursor.fetchone()[0]

    def migrate(self):
        page_size = self.limit or 1000
        current_start = self.start
        collection_total = self.get_count()
        total = max(0, collection_total - self.start)

        if self.dry_run:
            self._logger.info("Performing a dry run. No changes will be made to the database.")

        self._logger.info("Starting migration of tags. Count {0}".format(total))

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating tags...", total=total)

            while True:
                batch = []
                for doc in self.get_data(start=current_start, limit=page_size):
                    frappe_doc = {
                        "doctype": self.doctype,
                        "name": doc.get("name"),
                        "creation": get_datetime(),
                        "modified": get_datetime(),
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
