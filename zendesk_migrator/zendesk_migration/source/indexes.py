from psycopg2 import sql

from ..base import ZendeskMigrationBase

# Table -> column lists to index. Airbyte creates no indexes, and every ticket batch looks comments,
# metric events, scores and notifications up by ticket_id; loaders page by id; customers are
# de-duplicated by email.
SOURCE_INDEXES = {
    "zendesk_incremental_tickets": [("id",)],
    "zendesk_ticket_comments": [("ticket_id",), ("id",)],
    "zendesk_ticket_metric_events": [("ticket_id",)],
    "zendesk_ticket_scores": [("ticket_id",)],
    "zendesk_email_notifications": [("ticket_id",)],
    "zendesk_incremental_users": [("id",), ("email", "id")],
    "zendesk_group_memberships": [("user_id",)],
}


class SourceIndexMigration(ZendeskMigrationBase):
    """Creates the Postgres indexes the migration's lookups rely on. Safe to run again."""

    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "")
        super().__init__("Zendesk Source", **kwargs)

    def migrate(self):
        with self.postgres_conn.cursor() as cursor:
            cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
            tables = {row[0] for row in cursor.fetchall()}

        for table, column_sets in SOURCE_INDEXES.items():
            if table not in tables:
                self._logger.warning("Table %s not found; skipping its indexes.", table)
                continue
            for columns in column_sets:
                name = f"zdm_{table}_{'_'.join(columns)}"[:63]
                query = sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} ({})").format(
                    sql.Identifier(name),
                    sql.Identifier(table),
                    sql.SQL(", ").join(sql.Identifier(c) for c in columns),
                )
                if self.dry_run:
                    self._logger.info("[Dry Run] %s", query.as_string(self.postgres_conn))
                    continue
                with self.postgres_conn.cursor() as cursor:
                    cursor.execute(query)
                self.postgres_conn.commit()
                self._logger.info("Index %s on %s(%s) is in place.", name, table, ", ".join(columns))

        if not self.dry_run:
            with self.postgres_conn.cursor() as cursor:
                for table in SOURCE_INDEXES:
                    if table in tables:
                        cursor.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(table)))
            self.postgres_conn.commit()
