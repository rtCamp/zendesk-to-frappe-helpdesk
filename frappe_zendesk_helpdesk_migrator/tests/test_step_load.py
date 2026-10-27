"""Step tests for loading tickets on the dummy export: resume, parallel ranges, index handling and post-load work."""

from unittest.mock import patch

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration.load_state import (
    TABLE,
    Checkpoint,
    IndexGuard,
    checkpoints,
    pending_index_doctypes,
)
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import LOAD_INDEX_DOCTYPES, TicketMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import get_logger

from .test_step_tickets import migrate_tickets, ticket_side_counts
from .utils import StepTestCase, clean_tickets, count, ensure_people, table_indexes

PAGE = 300  # The dummy export's 2,000 tickets make 7 pages.


def clear_load_state():
    frappe.db.sql(f"DELETE FROM `{TABLE}` WHERE job LIKE 'tickets|%%'")  # nosemgrep
    frappe.db.commit()


class LoadTestCase(StepTestCase):
    def setUp(self):
        ensure_people(self.src)
        clean_tickets()
        Checkpoint("tickets|")  # Creates the state table if needed.
        clear_load_state()
        self.total = self.src.value("SELECT COUNT(*) FROM {tickets}")
        self.ids = [row["id"] for row in self.src.rows("SELECT id FROM {tickets} ORDER BY id")]

    def page_spy(self, crash_on_save=None):
        """Record each page TicketMigration inserts, and optionally fail the checkpoint save of page N.

        The save fails after the page's rows are inserted and before its commit. That leaves what a process
        killed mid-page leaves once the database rolls the open transaction back.
        """
        pages = []
        original_insert = TicketMigration.insert_ticket_page
        original_save = Checkpoint.save

        def insert(migration, rows, checkpoint=None, rows_done=0):
            pages.append(len(rows))
            return original_insert(migration, rows, checkpoint, rows_done)

        def save(checkpoint, last_id, rows_done):
            if crash_on_save and len(pages) == crash_on_save:
                raise RuntimeError("simulated crash before the page's commit")
            return original_save(checkpoint, last_id, rows_done)

        return (
            pages,
            patch.object(TicketMigration, "insert_ticket_page", insert),
            patch.object(Checkpoint, "save", save),
        )


class TestResume(LoadTestCase):
    """A crash loses at most the page in flight, and the next run continues after the last commit."""

    def test_crash_then_resume(self):
        pages, insert_spy, save_spy = self.page_spy(crash_on_save=3)
        with insert_spy, save_spy, self.assertRaises(RuntimeError):
            migrate_tickets(self, limit=PAGE)
        frappe.db.rollback()  # The killed process's open transaction is gone.

        self.assertEqual(count("HD Ticket"), 2 * PAGE)
        (state,) = checkpoints("tickets|")
        self.assertEqual((state.last_id, state.rows_done, state.finished), (self.ids[2 * PAGE - 1], 2 * PAGE, 0))

        pages, insert_spy, save_spy = self.page_spy()
        with insert_spy, save_spy:
            self.assertEqual(migrate_tickets(self, limit=PAGE), 0)
        self.assertEqual(len(pages), 5)  # Pages 3 to 7 only.
        self.assertEqual(count("HD Ticket"), self.total)
        self.assertEqual(
            count("Communication", {"reference_doctype": "HD Ticket"}),
            self.src.value("SELECT COUNT(*) FROM {comments} WHERE public"),
        )
        (state,) = checkpoints("tickets|")
        self.assertEqual((state.rows_done, state.finished), (self.total, 1))

    def test_finished_run_starts_over_and_restart_ignores_the_checkpoint(self):
        self.assertEqual(migrate_tickets(self, limit=PAGE), 0)
        pages, insert_spy, save_spy = self.page_spy()
        with insert_spy, save_spy:
            self.assertEqual(migrate_tickets(self, limit=PAGE), 0)
        self.assertEqual(len(pages), 7)

        pages, insert_spy, save_spy = self.page_spy(crash_on_save=2)
        with insert_spy, save_spy, self.assertRaises(RuntimeError):
            migrate_tickets(self, limit=PAGE)
        frappe.db.rollback()
        pages, insert_spy, save_spy = self.page_spy()
        with insert_spy, save_spy:
            self.assertEqual(migrate_tickets(self, limit=PAGE, restart=True), 0)
        self.assertEqual(len(pages), 7)
        self.assertEqual(count("HD Ticket"), self.total)


class TestParallelRanges(LoadTestCase):
    """Id ranges loaded as separate jobs give the same data as one run."""

    def test_three_ranges_load_the_same_rows_as_one_run(self):
        self.assertEqual(migrate_tickets(self), 0)
        single = ticket_side_counts()
        clean_tickets()
        clear_load_state()

        self.assertEqual(migrate_tickets(self, workers=3, inline=True), 0)
        self.assertEqual(ticket_side_counts(), single)
        states = checkpoints("tickets|")
        self.assertEqual(len(states), 3)
        self.assertTrue(all(state.finished for state in states))
        self.assertEqual(sum(state.rows_done for state in states), self.total)
        ranges = sorted(tuple(int(bound) for bound in state.job.rsplit("|ids=", 1)[1].split("..")) for state in states)
        self.assertEqual(ranges[0][0], self.ids[0])
        self.assertEqual(ranges[-1][1], self.ids[-1])
        self.assertTrue(all(ranges[position][1] + 1 == ranges[position + 1][0] for position in range(len(ranges) - 1)))


class TestDropIndexes(LoadTestCase):
    """Secondary indexes are dropped for the load and always come back."""

    def setUp(self):
        super().setUp()
        self.before = {doctype: table_indexes(doctype) for doctype in LOAD_INDEX_DOCTYPES}

    def secondary(self, doctype):
        return {index for index in self.before[doctype] if "|index|" in index}

    def test_dropped_during_the_load_and_restored_after(self):
        during = {}
        original = TicketMigration.load_tickets

        def load(migration):
            during.update({doctype: table_indexes(doctype) for doctype in LOAD_INDEX_DOCTYPES})
            return original(migration)

        with patch.object(TicketMigration, "load_tickets", load):
            self.assertEqual(migrate_tickets(self, drop_indexes=True), 0)
        for doctype in LOAD_INDEX_DOCTYPES:
            self.assertTrue(self.secondary(doctype), doctype)
            self.assertEqual(during[doctype] & self.secondary(doctype), set(), doctype)
            self.assertEqual(table_indexes(doctype), self.before[doctype], doctype)
        self.assertEqual(count("HD Ticket"), self.total)

    def test_restored_when_the_load_fails(self):
        def fail(migration):
            raise RuntimeError("load failed")

        with patch.object(TicketMigration, "load_tickets", fail), self.assertRaises(RuntimeError):
            migrate_tickets(self, drop_indexes=True)
        for doctype in LOAD_INDEX_DOCTYPES:
            self.assertEqual(table_indexes(doctype), self.before[doctype], doctype)

    def test_a_killed_run_leaves_a_record_to_restore_from(self):
        migration = object.__new__(TicketMigration)
        migration._logger = get_logger()
        IndexGuard(migration, LOAD_INDEX_DOCTYPES).drop()  # Then the process dies without a restore.
        self.assertEqual(set(pending_index_doctypes()), set(LOAD_INDEX_DOCTYPES))

        # What `ticket restore-indexes` does.
        restorer = object.__new__(TicketMigration)
        restorer._logger = get_logger()
        IndexGuard(restorer, pending_index_doctypes()).restore()
        self.assertEqual(pending_index_doctypes(), [])
        for doctype in LOAD_INDEX_DOCTYPES:
            self.assertEqual(table_indexes(doctype), self.before[doctype], doctype)

    def test_a_table_without_secondary_indexes_leaves_no_record(self):
        migration = object.__new__(TicketMigration)
        migration._logger = get_logger()
        with patch.object(TicketMigration, "_get_table_indexes", lambda self, doctype: [], create=True):
            guard = IndexGuard(migration, ["HD Ticket"])
            guard.drop()
            self.assertEqual(pending_index_doctypes(), ["HD Ticket"])
            guard.restore()
        self.assertEqual(pending_index_doctypes(), [])
        self.assertEqual(table_indexes("HD Ticket"), self.before["HD Ticket"])


class TestPostLoad(LoadTestCase):
    """The cache that a bulk load without document hooks leaves stale is refreshed."""

    def test_attachment_cache_cleared(self):
        from helpdesk.helpdesk.doctype.hd_ticket.api import get_attachments

        from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.post_load import run_post_load

        self.assertEqual(migrate_tickets(self), 0)
        with patch.object(get_attachments, "clear_cache") as cleared:
            run_post_load()
        cleared.assert_called_once()
