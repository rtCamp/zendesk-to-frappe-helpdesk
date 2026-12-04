"""Step tests: source preparation and paging, against the dummy Zendesk export."""

from psycopg2 import sql

from zendesk_to_frappe_helpdesk.zendesk_migration.source.indexes import SOURCE_INDEXES, SourceIndexMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.user.customer_migrate import CustomerMigration

from .utils import StepTestCase


class TestSourceIndex(StepTestCase):
    def setUp(self):
        # Start without the indexes, so the test sees the command create them.
        migration = SourceIndexMigration()
        self.expected = {f"zdm_{table}_{'_'.join(columns)}"[:63] for table, columns in migration.targets()}
        with migration.postgres_conn.cursor() as cursor:
            # Fail rather than wait for ever when another session still reads the tables.
            cursor.execute("SET LOCAL lock_timeout = '60s'")
            for name in self.expected:
                cursor.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(name)))
        migration.postgres_conn.commit()

    def test_indexes_are_created_and_a_second_run_is_safe(self):
        self.assertEqual(self.run_step(SourceIndexMigration), 0)
        self.assertEqual(self.run_step(SourceIndexMigration), 0)
        existing = {
            row["indexname"]
            for row in self.src.rows("SELECT indexname FROM pg_indexes WHERE schemaname = current_schema()")
        }
        # Every entity the dummy export has gets its indexes.
        self.assertEqual(len(self.expected), sum(len(sets) for sets in SOURCE_INDEXES.values()))
        self.assertEqual(self.expected - existing, set())


class TestKeysetPaging(StepTestCase):
    """Pages continue after the last key of the page before: no row is skipped or repeated."""

    def test_pages_cover_every_ticket_once_in_order(self):
        migration = SourceIndexMigration()
        select = sql.SQL("SELECT id FROM {}").format(sql.Identifier("zendesk_incremental_tickets"))
        seen, start = [], 0
        while True:
            page = migration._pg_page("tickets", select, start, 7)
            seen.extend(row[0] for row in page)
            if len(page) < 7:
                break
            start += 7
        self.assertEqual(seen, [row["id"] for row in self.src.rows("SELECT id FROM {tickets} ORDER BY id")])

    def test_first_page_honours_start_as_an_offset(self):
        migration = SourceIndexMigration()
        select = sql.SQL("SELECT id FROM {}").format(sql.Identifier("zendesk_incremental_tickets"))
        ids = [row["id"] for row in self.src.rows("SELECT id FROM {tickets} ORDER BY id")]
        self.assertEqual([row[0] for row in migration._pg_page("tickets", select, 10, 5)], ids[10:15])

    def test_customer_pages_hold_each_latest_end_user_once(self):
        """Duplicate user ids and emails must not repeat or drop a customer across pages.

        Airbyte appends rows, so one user id can have several rows. An address a user no longer has belongs
        to no one.
        """
        size = 7  # Small pages, so many boundaries fall between rows of one user id.
        migration = CustomerMigration()
        emails, start = [], 0
        while True:
            page = list(migration.get_data(start=start, limit=size))
            emails.extend(user["email"] for user in page)
            if len(page) < size:
                break
            start += size
        self.assertEqual(len(emails), len(set(emails)))
        self.assertEqual(set(emails), set(self.src.customer_users))
        latest = {email: row["id"] for email, row in self.src.customer_users.items()}
        ids = {user["email"]: user["id"] for user in migration.get_data(start=0, limit=None)}
        self.assertEqual(ids, latest)
