from frappe import db, session
from frappe.utils import get_datetime
from rich.progress import Progress

from ..base import ZendeskMigrationBase
from ..utils import helpdesk_tag_fields, ticket_tags


class TagMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_tags")
        super().__init__("Tag", **kwargs)

    def get_data(self, start: int | None = None, limit: int | None = None):
        return self._get_data_postgres(start, limit)

    def _get_data_postgres(self, start: int | None = None, limit: int | None = None):
        from psycopg2 import sql

        start = self.start if start is None else start
        limit = self.limit if limit is None else limit

        select = sql.SQL("SELECT name FROM {}").format(sql.Identifier(self.collection_name))
        for row in self._pg_page("tags", select, start, limit, keys=("name",)):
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
                extra = helpdesk_tag_fields()
                rows = list(self.get_data(start=current_start, limit=page_size))
                # Named as tickets, rules, the plan and reset name them: plain, trimmed, cut to a name's length.
                for name in ticket_tags(row.get("name") for row in rows):
                    frappe_doc = {
                        "doctype": self.doctype,
                        "name": name,
                        **extra,
                        "creation": get_datetime(),
                        "modified": get_datetime(),
                        "modified_by": session.user,
                        "owner": session.user,
                        "docstatus": 0,
                    }
                    batch.append(frappe_doc)

                if not rows:
                    break

                if batch:
                    self.bulk_insert(batch)
                db.commit()  # nosemgrep
                progress.update(task, advance=len(rows))

                if len(rows) < page_size:
                    break

                current_start += page_size
