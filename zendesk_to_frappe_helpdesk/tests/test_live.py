"""Pull and migrate together: the ready rule, the batch writer, the breaker, and whole runs against the fake API.

The whole runs assume that something fails and check that the run still ends where an undisturbed run ends: a
crash in the middle of a batch, deadlocks, Zendesk answering 500, a ticket the database refuses, and a sample
that differs from Zendesk.
"""

import datetime
import json
import os
import tempfile
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

from zendesk_to_frappe_helpdesk.connector import jobs, live, mapping, pull, runs
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration import ledger, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile, use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.source import ready, staging, streams
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import live as live_tickets

from .fingerprint import baseline_path, clean_all, differences, fingerprint
from .test_pull import PullTestCase, run_inline
from .utils import DUMMY_PROFILE

UTC = datetime.UTC
RANDOMLY_NAMED = {"Assignment Rule Day", "Assignment Rule User", "Has Role", targets.VIEW_TEAM}


def stamp(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text).replace(tzinfo=UTC)


class TestCompatibleMapping(UnitTestCase):
    """A run under way takes a changed mapping only when the change adds value maps."""

    old: ClassVar[dict] = {
        "source": {"tables": {}},
        "values": {"status": {"open": "Open"}, "priority": {"high": "High"}},
    }

    def test_a_new_value_map_is_taken(self):
        new = {**self.old, "values": {**self.old["values"], "status": {"open": "Open", "deleted": "Closed"}}}
        self.assertEqual(live.compatible(self.old, new), "")

    def test_a_changed_value_map_is_refused(self):
        new = {**self.old, "values": {**self.old["values"], "status": {"open": "Replied"}}}
        self.assertIn("status open", live.compatible(self.old, new))

    def test_any_other_change_is_refused(self):
        new = {**self.old, "source": {"tables": {"tickets": "other"}}}
        self.assertTrue(live.compatible(self.old, new))

    def test_what_the_export_shows_is_not_a_change_of_mapping(self):
        # Hosts, custom statuses, AI intents and attachment file names come from the data, which grows during a run.
        old = {**self.old, "ai": {"sub_intents": {}, "intents": []}, "zendesk": {"hosts": []}}
        new = {**self.old, "ai": {"sub_intents": {}, "intents": ["billing"]}, "zendesk": {"hosts": ["acme.test"]}}
        self.assertEqual(live.compatible(old, new), "")


class TestBreaker(UnitTestCase):
    def test_a_few_failed_tickets_among_many_do_not_trip_it(self):
        breaker = live.Breaker()
        for _ in range(10):
            breaker.tickets(98, ["value too long", "duplicate key"])  # Tripping raises Tripped.
        self.assertEqual(sum(breaker.recent), 20)  # It counted every failure, and 2% is under its share.

    def test_many_failed_tickets_trip_it(self):
        breaker = live.Breaker()
        with self.assertRaises(live.Tripped):
            for index in range(100):
                breaker.tickets(5, [f"reason {index}"])

    def test_the_same_error_again_and_again_trips_it(self):
        breaker = live.Breaker()
        with self.assertRaises(live.Tripped):
            breaker.tickets(0, ["the same reason"] * live.SAME_ERROR)

    def test_a_database_that_stays_unreachable_trips_it(self):
        breaker = live.Breaker()
        breaker.database_down()
        breaker.unreachable_since -= live.DATABASE_PATIENCE + 1
        with self.assertRaises(live.Tripped):
            breaker.database_down()


class TestErrorKinds(UnitTestCase):
    def test_locks_and_lost_connections_are_retried_and_bad_data_is_split(self):
        import pymysql

        self.assertTrue(live_tickets.is_transient(frappe.QueryDeadlockError()))
        self.assertTrue(live_tickets.is_transient(pymysql.err.OperationalError(2006, "server has gone away")))
        self.assertFalse(live_tickets.is_transient(pymysql.err.DataError(1406, "Data too long")))
        self.assertTrue(live_tickets.is_bad_data(pymysql.err.DataError(1406, "Data too long")))
        self.assertTrue(live_tickets.is_bad_data(pymysql.err.IntegrityError(1062, "Duplicate entry")))
        self.assertTrue(live_tickets.is_bad_data(live_tickets.BatchRejected("rows did not land")))
        self.assertFalse(live_tickets.is_bad_data(pymysql.err.ProgrammingError(1054, "Unknown column")))

    def test_running_out_of_memory_is_retried(self):
        import duckdb

        settled = []
        with (
            patch.object(jobs, "start_attempt", return_value=SimpleNamespace()),
            patch.object(live, "Conductor", side_effect=duckdb.OutOfMemoryException("could not allocate block")),
            patch.object(jobs, "settle", side_effect=lambda name, attempt, error: settled.append(error)),
        ):
            live.live_job("run", 1)
        self.assertIsInstance(settled[0], jobs.Retry)


class TestBatchSplitting(UnitTestCase):
    """A batch the database refuses is split until the ticket at fault is alone; every other ticket is written."""

    def writer(self, bad: set):
        migration = live_tickets.LiveTicketMigration.__new__(live_tickets.LiveTicketMigration)
        migration._logger = SimpleNamespace(warning=lambda *args: None)
        migration.written, migration.failures = [], []

        def write_with_retry(names, built):
            if bad & set(names):
                raise live_tickets.BatchRejected("refused")
            migration.written.extend(names)

        migration.write_with_retry = write_with_retry
        migration.record_failures = lambda failures: migration.failures.extend(name for name, _ in failures)
        return migration

    def test_one_bad_ticket_fails_alone(self):
        migration = self.writer({7})
        migration.write(list(range(1, 17)), {})
        self.assertEqual(migration.failures, [7])
        self.assertEqual(sorted(migration.written), [n for n in range(1, 17) if n != 7])

    def test_a_database_that_keeps_failing_is_not_split(self):
        migration = self.writer(set())

        def unavailable(names, built):
            raise live_tickets.DatabaseUnavailable("gone")

        migration.write_with_retry = unavailable
        with self.assertRaises(live_tickets.DatabaseUnavailable):
            migration.write([1, 2, 3], {})
        self.assertEqual(migration.failures, [])

    def test_a_lost_connection_is_replaced_and_the_batch_tried_again(self):
        import pymysql

        migration = live_tickets.LiveTicketMigration.__new__(live_tickets.LiveTicketMigration)
        migration._logger = SimpleNamespace(warning=lambda *args: None)
        tries, reconnects = [], []

        def write_once(names, built):
            tries.append(names)
            if len(tries) == 1:
                raise pymysql.err.OperationalError(2013, "Lost connection to MySQL server during query")

        migration.write_once = write_once
        migration.reconnect = lambda: reconnects.append(1)
        with (
            patch.object(live_tickets.db, "rollback", side_effect=pymysql.err.InterfaceError(0, "")),
            patch.object(live_tickets.time, "sleep"),
        ):
            migration.write_with_retry([1, 2], {})
        self.assertEqual((len(tries), len(reconnects)), (2, 1))


class TestAttachmentCount(UnitTestCase):
    def test_each_copy_adds_the_files_it_wrote_to_the_row(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration import attachments

        conductor = live.Conductor.__new__(live.Conductor)
        row = frappe._dict(target="File", ok=0, status="Pending", started_on=None, db_update=lambda: None)
        conductor.rows = {f"{live.STEP_PREFIX}attachments": row}
        conductor.options = {"ticket_file_copies": False}
        files = iter([10, 14, 14, 20])  # Before and after a round's copy, then before and after the final one.
        steps = []
        with (
            patch.object(attachments, "AttachmentMigration", return_value=SimpleNamespace(run=lambda: None)),
            patch.object(frappe.db, "count", lambda doctype: next(files)),
            patch.object(frappe.db, "commit"),
        ):
            conductor.copy_attachments(steps, None)
            conductor.copy_attachments(steps, None)
        self.assertEqual((row.ok, row.status, len(steps)), (10, "Running", 2))
        self.assertIsNotNone(row.started_on)

    def test_failed_attachments_are_counted_and_the_final_copy_says_how_many_are_left(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration import attachments
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ERROR_COUNTER

        conductor = live.Conductor.__new__(live.Conductor)
        row = frappe._dict(target="File", ok=0, failed=0, status="Pending", started_on=None, db_update=lambda: None)
        conductor.rows = {f"{live.STEP_PREFIX}attachments": row}
        conductor.options = {"ticket_file_copies": False}
        # Two rounds fail 3 and 2 attachments; the final copy retries all 5 and still fails 4.
        failures = iter([3, 2, 4])

        def run():
            ERROR_COUNTER.count += next(failures)

        with (
            patch.object(attachments, "AttachmentMigration", return_value=SimpleNamespace(run=run)),
            patch.object(frappe.db, "count", return_value=0),
            patch.object(frappe.db, "commit"),
            patch.object(ERROR_COUNTER, "count", 0),
        ):
            conductor.copy_attachments([], None)
            conductor.copy_attachments([], None)
            self.assertEqual(row.failed, 5)
            conductor.copy_attachments([], None, final=True)
        self.assertEqual(row.failed, 4)


class TestLedgerAccount(UnitTestCase):
    """The ledger is keyed by Zendesk id, so it may hold one account's tickets only."""

    A, B = "https://a.zendesk.com", "https://b.zendesk.com"

    def setUp(self):
        ledger.ensure_table()
        ledger.clear()
        frappe.db.commit()

    def tearDown(self):
        ledger.clear()
        frappe.db.commit()

    def test_another_account_is_refused_while_the_ledger_holds_tickets(self):
        ledger.claim(self.A)
        ledger.claim(self.B)  # Nothing migrated yet: the site may still switch accounts.
        ledger.record("MIG-RUN-TEST", [(5, ledger.MIGRATED, None, None)])
        ledger.claim(self.B)
        with self.assertRaises(staging.StagingError) as refused:
            ledger.claim(self.A)
        self.assertIn(self.B, str(refused.exception))
        # The page refuses before anything is queued, with the same reason.
        self.assertEqual(ledger.refusal(self.A), str(refused.exception))
        self.assertEqual(ledger.refusal(self.B), "")
        # A reset clears the ledger and its account, after which any account may be migrated.
        ledger.clear()
        ledger.claim(self.A)


class TestResumeAfterOtherRuns(UnitTestCase):
    def tearDown(self):
        frappe.db.rollback()

    def test_a_migration_does_not_resume_after_a_pull_and_migrate_run_wrote(self):
        started = frappe.utils.add_to_date(frappe.utils.now_datetime(), hours=-2)
        migration = frappe.get_doc(
            {"doctype": jobs.RUN, "run_type": "Migration", "status": "Failed", "started_on": started}
        ).insert(ignore_permissions=True)
        frappe.get_doc(
            {"doctype": jobs.RUN, "run_type": live.LIVE, "status": "Succeeded", "heartbeat": frappe.utils.now()}
        ).insert(ignore_permissions=True)
        with (
            patch.object(jobs, "busy", return_value=False),
            self.assertRaisesRegex(frappe.ValidationError, "make a new plan"),
        ):
            jobs.resume(migration.name)


class TestReport(UnitTestCase):
    def test_a_reconciliation_that_could_not_run_says_why(self):
        reason = "Tickets use values with no Helpdesk type: type Question. Map them in values."
        run = frappe.get_doc(
            {
                "doctype": jobs.RUN,
                "name": "MIG-RUN-TEST",
                "run_type": live.LIVE,
                "status": "Partial",
                "reconciliation": json.dumps({"ok": False, "error": reason}),
            }
        )
        with patch.object(runs.frappe, "get_doc", return_value=run):
            text = runs.report("MIG-RUN-TEST")
        self.assertIn(f"Reconciliation: not run: {reason}", text)
        self.assertNotIn("missing 0", text)


class TestReadyRule(UnitTestCase):
    """Which pulled tickets are ready, parked, left out or still waiting, and what a slice holds."""

    profile: ClassVar[SimpleNamespace] = SimpleNamespace(
        status_map={"open": ("Open", "Open"), "closed": ("Closed", "Resolved"), "deleted": ("Closed", "Resolved")},
        priority_map={"high": "High"},
        type_map={"question": "Question"},
    )

    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()  # A throwaway folder: nothing of the site's is touched.
        self.path = os.path.join(self.folder.name, "pull.duckdb")
        self.writer = staging.Writer(self.path)
        tickets, comments, users = (streams.by_entity(entity) for entity in ("tickets", "comments", "users"))
        self.writer.write(users.table, users.columns, [{"id": 1, "email": "a@example.com"}])
        self.writer.write(
            tickets.table,
            tickets.columns,
            [
                {"id": 10, "status": "open", "requester_id": 1, "updated_at": "2024-01-01T10:00:00Z"},
                {"id": 10, "status": "closed", "requester_id": 1, "updated_at": "2024-01-02T10:00:00Z"},
                {"id": 11, "status": "weird", "requester_id": 1, "updated_at": "2024-01-01T10:00:00Z"},
                {"id": 12, "status": "open", "requester_id": 2, "updated_at": "2024-01-01T10:00:00Z"},
                {"id": 13, "status": "deleted", "requester_id": 1, "updated_at": "2024-01-01T10:00:00Z"},
                {"id": 14, "status": "open", "requester_id": 1, "updated_at": "2024-03-01T10:00:00Z"},
                {"id": 15, "status": "open", "priority": "urgent", "updated_at": "2024-01-01T10:00:00Z"},
            ],
        )
        self.writer.write(
            comments.table,
            comments.columns,
            [
                {"id": 100, "ticket_id": 10, "created_at": "2024-01-01T09:00:00Z", "public": True},
                {"id": 100, "ticket_id": 10, "created_at": "2024-01-01T09:00:00Z", "public": True},  # a repeat
                {"id": 101, "ticket_id": 10, "created_at": "2024-01-02T09:00:00Z", "public": True},
                {"id": 102, "ticket_id": 10, "created_at": "2024-01-05T09:00:00Z", "public": True},  # a later copy's
                {"id": 103, "ticket_id": 14, "created_at": "2024-02-01T09:00:00Z", "public": True},
            ],
        )

    def tearDown(self):
        self.writer.close()
        self.folder.cleanup()

    def test_tickets_are_sorted_by_what_they_need(self):
        found = ready.classify(self.writer.db, stamp("2024-02-01T00:00:00"), self.profile, 100)
        self.assertEqual(found["ready"], [10])
        parked = dict(found["parked"])
        self.assertIn("status weird", parked[11])
        self.assertIn("requester 2", parked[12])
        self.assertIn("priority urgent", parked[15])
        self.assertEqual(found["left_out"], [(13, "Deleted in Zendesk")])
        self.assertEqual(found["waiting"], 1)  # 14's comments are not all in before 2024-02-01
        self.assertEqual(found["unmapped"]["status"], {"weird": 1})
        self.assertEqual(found["unmapped"]["priority"], {"urgent": 1})

    def test_a_ticket_without_comments_waits_until_the_comments_stream_looked_it_up(self):
        tickets = streams.by_entity("tickets")
        # An imported ticket: last updated long ago, and no comment in the file yet. It is the 8th ticket row.
        self.writer.write(
            tickets.table,
            tickets.columns,
            [{"id": 16, "status": "open", "requester_id": 1, "updated_at": "2024-01-01T10:00:00Z"}],
        )
        before = stamp("2024-02-01T00:00:00")
        found = ready.classify(self.writer.db, before, self.profile, 100, checked=7)
        self.assertEqual((found["ready"], found["waiting"]), ([10], 2))
        found = ready.classify(self.writer.db, before, self.profile, 100, checked=8)
        self.assertEqual((found["ready"], found["waiting"]), ([10, 16], 1))

    def test_a_missing_user_no_longer_parks_a_ticket_when_relaxed(self):
        found = ready.classify(self.writer.db, stamp("2024-02-01T00:00:00"), self.profile, 100, relax_users=True)
        self.assertIn(12, found["ready"])

    def test_decided_tickets_are_not_looked_at_again(self):
        ready.add_done(self.writer.db, [10, 13])
        found = ready.classify(self.writer.db, stamp("2024-02-01T00:00:00"), self.profile, 100)
        self.assertEqual(found["ready"], [])
        self.assertEqual(found["left_out"], [])

    def test_a_slice_holds_the_latest_copy_and_the_comments_it_had(self):
        import duckdb

        target = os.path.join(self.folder.name, "slice.duckdb")
        counts = ready.build_slice(self.writer.db, target, [10])
        tickets, comments = streams.by_entity("tickets").table, streams.by_entity("comments").table
        self.assertEqual(counts[tickets], 1)
        with duckdb.connect(target, read_only=True) as db:
            self.assertEqual(db.execute(f'SELECT status FROM "{tickets}"').fetchall(), [("closed",)])
            self.assertEqual(
                [row[0] for row in db.execute(f'SELECT id FROM "{comments}" ORDER BY id').fetchall()], [100, 101]
            )
            self.assertIn("ctid", [row[0] for row in db.execute(f'DESCRIBE "{tickets}"').fetchall()])

    def stored(self, target: str, entity: str, column: str = "id") -> list:
        """The values of *column* in the slice's table for *entity*, in the order they are stored."""
        import duckdb

        with duckdb.connect(target, read_only=True) as db:
            return [
                row[0] for row in db.execute(f'SELECT {column} FROM "{streams.by_entity(entity).table}"').fetchall()
            ]

    def test_a_slice_copied_in_parts_keeps_its_order(self):
        target = os.path.join(self.folder.name, "slice.duckdb")
        parts = []
        with patch.object(ready, "SLICE_PART", 1):
            ready.build_slice(self.writer.db, target, [14, 10], on_part=lambda: parts.append(1))
        self.assertEqual(len(parts), 4)  # tickets and comments, two tickets each
        self.assertEqual(self.stored(target, "tickets"), [10, 14])
        self.assertEqual(self.stored(target, "comments"), [100, 101, 103])  # one copy of 100, not 102

    def test_a_part_too_big_for_memory_is_halved(self):
        import duckdb

        target = os.path.join(self.folder.name, "slice.duckdb")
        comments, original, sources = streams.by_entity("comments").table, ready.append_latest, []

        def tight(db, source, name):
            if name == comments:
                sources.append(source)
                if "BETWEEN 10 AND 14" in source:  # Both tickets at once do not fit.
                    raise duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block")
            return original(db, source, name)

        with patch.object(ready, "append_latest", tight):
            ready.build_slice(self.writer.db, target, [10, 14])
        self.assertEqual(len(sources), 3)  # the whole part, then each half
        self.assertEqual(self.stored(target, "comments"), [100, 101, 103])

    def test_one_ticket_too_big_for_memory_raises(self):
        import duckdb

        target = os.path.join(self.folder.name, "slice.duckdb")

        def no_room(db, source, name):
            raise duckdb.OutOfMemoryException("Out of Memory Error: could not allocate block")

        with patch.object(ready, "append_latest", no_room), self.assertRaises(duckdb.OutOfMemoryException):
            ready.build_slice(self.writer.db, target, [10, 14])
        self.assertEqual(
            self.writer.db.execute("SELECT count(*) FROM duckdb_databases() WHERE database_name = 'slice'").fetchone()[
                0
            ],
            0,
        )

    def test_a_migrated_ticket_sent_again_is_found(self):
        ready.add_done(self.writer.db, [10])
        newer, top = ready.newer_copies(self.writer.db, 0)
        self.assertEqual([row[0] for row in newer], [10])
        self.assertEqual(ready.newer_copies(self.writer.db, top)[0], [])


class LiveTestCase(PullTestCase):
    """A whole pull and migrate run against the fake API, on a cleaned site."""

    def setUp(self):
        super().setUp()
        use_profile(DUMMY_PROFILE)
        profile = active_profile()
        self.live_patches = [
            patch.object(mapping, "build_profile", lambda: profile),
            patch.object(live, "workers_for", lambda name: 2),
            patch.object(frappe.utils.scheduler, "is_scheduler_inactive", lambda: False),
            patch.object(live.time, "sleep", lambda seconds: None),
            patch.object(live, "POLL", dict.fromkeys(live.POLL, 0)),
            patch.object(frappe, "enqueue", side_effect=self.enqueue),
        ]
        for active_patch in self.live_patches:
            active_patch.start()
        self.batch_size = frappe.db.get_single_value(conf.SETTINGS, "batch_size")
        frappe.db.set_single_value(conf.SETTINGS, {"mapping_locked": 1, "batch_size": 200})
        ledger.ensure_table()
        ledger.clear()
        clean_all(self.src)
        from .test_step_tickets import reset_ticket_sequence

        reset_ticket_sequence()
        frappe.db.commit()

    def tearDown(self):
        for active_patch in self.live_patches:
            active_patch.stop()
        frappe.db.set_single_value(conf.SETTINGS, {"mapping_locked": 0, "batch_size": self.batch_size})
        ledger.clear()
        frappe.db.commit()
        super().tearDown()

    @staticmethod
    def enqueue(method, **kwargs):
        if method == jobs.METHODS[live.LIVE][0]:
            live.live_job(kwargs["name"], kwargs["attempt"])
        else:
            run_inline(method, **kwargs)

    def compare_with_baseline(self):
        """Whatever differs from the pull-then-migrate baseline may only be a name drawn in another order."""
        import json

        path = baseline_path()
        if not os.path.exists(path):
            self.skipTest(f"no baseline for this target yet: {os.path.basename(path)}")
        with open(path) as baseline_file:
            baseline = json.load(baseline_file)
        found = differences(baseline["doctypes"], fingerprint(self.src, baseline["volatile"]))
        # These rows get random names, drawn in the order the rows are created. A run that pulls and migrates
        # together creates them in another order than the baseline's pull-first run, so only their names differ.
        return {
            doctype: diff
            for doctype, diff in found.items()
            if not (doctype in RANDOMLY_NAMED and diff == {"columns": ["name"]})
        }

    def ticket_outcomes(self) -> dict:
        return dict(
            frappe.db.sql(f"SELECT outcome, count(*) FROM `{ledger.TABLE}` GROUP BY outcome")  # nosemgrep
        )


class TestPullAndMigrate(LiveTestCase):
    def test_a_run_writes_what_pulling_first_writes(self):
        started = live.start()
        done = runs.view(frappe.get_doc(jobs.RUN, started["name"]))
        self.assertIn(done["status"], ("Succeeded", "Partial"), done.get("error"))
        self.assertEqual(self.compare_with_baseline(), {})
        self.assertEqual(self.ticket_outcomes().get(ledger.FAILED, 0), 0)
        self.assertEqual(conf.settings().staging_file, done["staging_file"])  # The pull file was sealed.
        seal = next(row for row in frappe.get_doc(jobs.RUN, started["name"]).steps if row.step == pull.SEAL)
        self.assertEqual((seal.status, seal.target), ("Succeeded", done["staging_file"]))
        self.assertGreater(seal.ok, 0)
        self.assertIn(done["staging_file"], [file["file"] for file in pull.files()])  # So it can be deleted.


class WorkerDied(BaseException):
    """Stands in for a worker killed in the middle of a batch: nothing settles the run, as nothing would."""


class TestPullAndMigrateFailures(LiveTestCase):
    """Each run is disturbed on purpose and must still end as an undisturbed run ends."""

    def finish_by_watchdog(self, name: str) -> dict:
        """Let the watchdog take a run whose job died, as the scheduler would once the heartbeat is old."""
        frappe.db.set_value(
            jobs.RUN, name, "heartbeat", frappe.utils.add_to_date(frappe.utils.now_datetime(), minutes=-5)
        )
        frappe.db.commit()
        return self.until_done(name)

    def assert_like_baseline(self, done: dict):
        self.assertIn(done["status"], ("Succeeded", "Partial"), done.get("error"))
        self.assertEqual(self.compare_with_baseline(), {})
        self.assertEqual(self.ticket_outcomes().get(ledger.FAILED, 0), 0)

    def test_a_worker_killed_in_the_middle_of_a_batch_writes_nothing_twice(self):
        original = live_tickets.LiveTicketMigration.write_once
        calls = {"n": 0}

        def dies_on_the_third_batch(migration, names, built):
            calls["n"] += 1
            if calls["n"] != 3:
                return original(migration, names, built)

            def die():
                frappe.db.rollback()  # What the database does with the open transaction of a connection that dies.
                raise WorkerDied

            # The batch's rows and ledger rows are written, and the worker dies where it would commit them.
            with patch.object(type(frappe.local.db), "commit", lambda db: die()):
                return original(migration, names, built)

        with patch.object(live_tickets.LiveTicketMigration, "write_once", dies_on_the_third_batch):
            with self.assertRaises(WorkerDied):
                live.start()
        name = frappe.get_all(live.RUN, {"run_type": live.LIVE}, pluck="name", order_by="creation desc", limit=1)[0]
        self.assert_like_baseline(self.finish_by_watchdog(name))

    def test_deadlocks_are_retried(self):
        original = live_tickets.insert_ignore
        calls = {"n": 0}

        def deadlocks_twice(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] in (5, 6):
                raise frappe.QueryDeadlockError("Deadlock found when trying to get lock")
            return original(*args, **kwargs)

        with patch.object(live_tickets, "insert_ignore", deadlocks_twice), patch.object(live_tickets.time, "sleep"):
            started = live.start()
        self.assert_like_baseline(runs.view(frappe.get_doc(jobs.RUN, started["name"])))

    def test_a_ticket_the_database_refuses_fails_alone_and_a_retry_writes_it(self):
        refused = {}

        def refuse_one(migration, rows):
            ticket = rows["HD Ticket"][0]["name"]
            refused.setdefault("id", ticket)
            return "refused for the test" if ticket == refused["id"] else None

        with patch.object(live_tickets.LiveTicketMigration, "check_rows", refuse_one):
            started = live.start()
        done = runs.view(frappe.get_doc(jobs.RUN, started["name"]))
        self.assertEqual(done["status"], "Partial", done.get("error"))
        self.assertEqual(done["live"]["counts"][ledger.FAILED], 1)
        self.assertEqual(done["live"]["failed"][0]["reason"], "refused for the test")
        self.assertFalse(frappe.db.exists("HD Ticket", str(refused["id"])))
        again = live.retry_failed(started["name"])
        self.assert_like_baseline(self.until_done(again["name"]))
        self.assertTrue(frappe.db.exists("HD Ticket", str(refused["id"])))

    def test_zendesk_failing_only_delays_the_pull(self):
        original = live.Conductor.master

        def zendesk_falters(conductor):
            self.fake.broken = 6  # Six 500 answers once the run is under way.
            self.fake.limited = 3  # And three rate limits.
            original(conductor)

        with (
            patch.object(live.Conductor, "master", zendesk_falters),
            patch.object(live.Conductor, "hold", lambda conductor, key, seconds, reason: None),
        ):
            started = live.start()
        self.assertEqual(self.fake.broken, 0)
        self.assert_like_baseline(runs.view(frappe.get_doc(jobs.RUN, started["name"])))

    def test_a_pause_between_batches_and_a_resume_end_as_one_run(self):
        original = live.Conductor.between_batches
        paused = {}

        def pause_once(conductor):
            if not paused:
                paused["at"] = True
                # What jobs.pause does for a run whose job is in the queue; this job runs in place.
                frappe.db.set_value(jobs.RUN, conductor.run.name, "pause_requested", 1)
                frappe.db.commit()
            original(conductor)

        with patch.object(live.Conductor, "between_batches", pause_once):
            started = live.start()
        self.assertEqual(frappe.db.get_value(jobs.RUN, started["name"], "status"), "Paused")
        jobs.resume(started["name"])
        self.assert_like_baseline(self.until_done(started["name"]))

    def test_a_migrated_ticket_that_differs_from_zendesk_stops_the_run(self):
        def one_differs(planner, size):
            (ticket,) = frappe.db.sql(  # nosemgrep
                f"SELECT zendesk_id FROM `{ledger.TABLE}` WHERE outcome = %s LIMIT 1", ledger.MIGRATED
            )[0]
            return {"checked": size, "mismatches": [{"ticket": ticket, "differs": {"status": ["Open", "Closed"]}}]}

        with patch("zendesk_to_frappe_helpdesk.zendesk_migration.reconcile.sample_tickets", one_differs):
            started = live.start()
        run = frappe.get_doc(jobs.RUN, started["name"])
        self.assertEqual(run.status, "Needs attention")
        self.assertIn("differs from Zendesk", run.error)


class TestZendeskSourceTables(UnitTestCase):
    """A mapping decided from the fields pull must read the data from the standard tables the pull writes later."""

    def test_tables_the_fields_pull_lacked_read_as_the_standard_ones(self):
        with (
            patch.object(conf, "settings", return_value=frappe._dict(source=conf.ZENDESK)),
            patch.object(
                conf, "mapped_tables", return_value={"tickets": "", "comments": "", "groups": "zendesk_groups"}
            ),
            patch.object(mapping, "section_rows", return_value={}),
        ):
            self.assertEqual(mapping.source_mapping()["tables"], {})

    def test_an_export_keeps_the_tables_it_has(self):
        with (
            patch.object(conf, "settings", return_value=frappe._dict(source=conf.POSTGRES)),
            patch.object(conf, "mapped_tables", return_value={"tickets": "client_tickets", "comments": ""}),
            patch.object(mapping, "section_rows", return_value={}),
        ):
            self.assertEqual(mapping.source_mapping()["tables"], {"tickets": "client_tickets", "comments": ""})


class TestStreamOrder(UnitTestCase):
    """Which stream sends the next request."""

    def conductor(self, last_pulled=None):
        conductor = live.Conductor.__new__(live.Conductor)
        conductor.passes = {"tickets": [None, 1.0], "comments": [None, 1.0], "metrics": [None, 1.0]}
        conductor.caught = {"scores": 5.0}
        conductor.last_pulled = last_pulled
        conductor.rows = {
            "tickets": frappe._dict(through="2095-12-13 05:30:00"),  # one ticket dated far ahead
            "comments": frappe._dict(through="2020-12-08 17:05:05"),
            "metrics": frappe._dict(through="2020-12-01 06:13:43"),
            "scores": frappe._dict(through="2026-04-26 18:16:28"),
        }
        return conductor

    def order(self, conductor):
        names = ("tickets", "comments", "metrics", "scores")
        return [s.entity for s in sorted((streams.by_entity(n) for n in names), key=conductor.priority)]

    def test_tickets_take_every_other_request_whatever_their_dates(self):
        self.assertEqual(self.order(self.conductor(last_pulled="comments"))[0], "tickets")
        self.assertEqual(
            self.order(self.conductor(last_pulled="tickets")), ["metrics", "comments", "tickets", "scores"]
        )

    def test_a_stream_that_caught_up_comes_after_those_in_a_pass(self):
        self.assertEqual(self.order(self.conductor(last_pulled="tickets"))[-1], "scores")


class TestRulesWaitForTheTickets(UnitTestCase):
    """Triggers and automations are written off and turned on only once every step has run."""

    def run_plan(self, rules_active: bool, activate: bool = True):
        from zendesk_to_frappe_helpdesk.zendesk_migration import plan

        order = []
        fake = type("Step", (), {"__init__": lambda self, **kw: order.append(("init", kw)), "run": lambda self: None})
        plan_doc = {
            "steps": ["triggers", "automations", "tickets"],
            "options": {
                "rules_active": rules_active,
                "on_collision": "skip",
                "unknown_assignee": "unassigned",
                "ticket_file_copies": False,
            },
        }
        with (
            patch("zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate.TriggerMigration", fake),
            patch("zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate.AutomationMigration", fake),
            patch("zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate.TicketMigration", fake),
            patch.object(plan, "activate_rules", lambda steps: order.append(("activate", steps))),
            patch.object(frappe.db, "commit", lambda: None),
        ):
            plan.run_steps(plan_doc, on_step=lambda step, event: order.append((event, step)), activate=activate)
        return order

    def test_rules_are_written_off_and_turned_on_after_the_last_step(self):
        order = self.run_plan(rules_active=True)
        inits = [kw for kind, kw in order if kind == "init" and "keep_active" in kw]
        self.assertEqual([kw["keep_active"] for kw in inits], [False, False])
        self.assertEqual(order[-1][0], "activate")
        self.assertLess(order.index(("end", "tickets")), len(order) - 1)

    def test_rules_stay_off_when_the_plan_does_not_keep_them(self):
        self.assertNotIn("activate", [kind for kind, _ in self.run_plan(rules_active=False)])

    def test_a_pull_and_migrate_run_turns_them_on_itself(self):
        self.assertNotIn("activate", [kind for kind, _ in self.run_plan(rules_active=True, activate=False)])

    def test_rules_cannot_be_turned_on_during_a_run(self):
        with patch.object(jobs, "busy", return_value=True), patch.object(runs.targets, "extended", return_value=True):
            with self.assertRaises(conf.ConnectorError):
                runs.turn_on_rules()


class TestRetryFailedRefusals(UnitTestCase):
    """Retrying failed tickets is refused, with its reason, before anything is written."""

    def refusal(self, run, busy=False, failed=("5",)):
        with (
            patch.object(jobs, "claim"),
            patch.object(frappe, "get_doc", return_value=run),
            patch.object(jobs, "busy", return_value=busy),
            patch.object(ledger, "ids_with", return_value=list(failed)),
            patch.object(ledger, "record") as record,
            patch.object(jobs, "launch") as launch,
            self.assertRaises(conf.ConnectorError) as raised,
        ):
            live.retry_failed("RUN-1")
        record.assert_not_called()
        launch.assert_not_called()
        return str(raised.exception)

    def test_only_a_run_that_is_not_live_and_has_failed_tickets_is_retried(self):
        finished = {"run_type": "Pull and migrate", "status": "Partial"}
        self.assertIn("Only a pull and migrate run", self.refusal(frappe._dict({**finished, "run_type": "Migration"})))
        for status in jobs.LIVE:
            with self.subTest(status):
                self.assertIn("Pause the run first", self.refusal(frappe._dict({**finished, "status": status})))
        self.assertIn("Another run or a reset is in progress", self.refusal(frappe._dict(finished), busy=True))
        self.assertIn("No ticket failed", self.refusal(frappe._dict(finished), failed=()))
