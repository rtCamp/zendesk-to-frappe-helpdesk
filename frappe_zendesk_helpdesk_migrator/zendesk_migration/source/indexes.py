from psycopg2 import sql

from ..base import ZendeskMigrationBase
from ..profile import active_profile
from . import duck
from .adapter import column_of, table_of

# Entity -> field lists to index. Airbyte creates no indexes. Every ticket batch looks up comments,
# metric events, scores and notifications by ticket_id. Loaders page by id, and customers are
# de-duplicated by email.
SOURCE_INDEXES = {
    "tickets": [("id",)],
    "comments": [("ticket_id",), ("id",)],
    "metrics": [("ticket_id",)],
    "scores": [("ticket_id",)],
    "notifications": [("ticket_id",)],
    "users": [("id",), ("email", "id")],
    "group_memberships": [("user_id",)],
}


class SourceIndexMigration(ZendeskMigrationBase):
    """Create the Postgres indexes the migration's lookups rely on. Safe to run again.

    The indexes go on the export's own tables and columns, named by schema so this session's views do not
    shadow them."""

    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "")
        super().__init__("Zendesk Source", **kwargs)

    def targets(self) -> list[tuple[str, tuple[str, ...]]]:
        """Return the (table, columns) pairs to index, mapped to the export's names.

        Tables and columns the export does not have are left out."""
        mapping = active_profile().source
        with self.postgres_conn.cursor() as cursor:
            cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
            tables = {row[0] for row in cursor.fetchall()}
        out = []
        for entity, field_sets in SOURCE_INDEXES.items():
            table = table_of(entity, mapping)
            for fields in field_sets:
                columns = tuple(column_of(entity, field, mapping) for field in fields)
                if table in tables and all(columns):
                    out.append((table, columns))
        return out

    def migrate(self):
        if duck.is_duck(self.postgres_conn):
            self._logger.info("The export is a sealed pull, sorted for the steps' lookups: no index to create.")
            return
        with self.postgres_conn.cursor() as cursor:
            cursor.execute("SELECT current_schema()")
            schema = cursor.fetchone()[0]
        targets = self.targets()
        for table, columns in targets:
            name = f"zdm_{table}_{'_'.join(columns)}"[:63]
            query = sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} ({})").format(
                sql.Identifier(name),
                sql.Identifier(schema, table),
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
                for table in dict.fromkeys(table for table, _ in targets):
                    cursor.execute(sql.SQL("ANALYZE {}").format(sql.Identifier(schema, table)))
            self.postgres_conn.commit()
