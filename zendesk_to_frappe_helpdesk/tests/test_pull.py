"""Pulls (connector/pull.py) from a Zendesk API served from the dummy export (tests/zendesk_fake.py).

Also covers the job lifecycle that pulls share with migrations (connector/jobs.py): handovers, waits,
pauses, newer attempts, failures and resumes. A pull is right when the migration of the pulled file
writes exactly what the migration of the export writes, which is the baseline.
"""

import json
import os
from unittest.mock import patch

import duckdb
import frappe
from frappe.tests import UnitTestCase
from frappe.utils.password import get_decrypted_password

from zendesk_to_frappe_helpdesk.connector import jobs, pull, runs
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.source import staging, streams, zendesk_api

from .fingerprint import baseline_path, differences, migrate_and_fingerprint
from .utils import DUMMY_PROFILE, StepTestCase
from .zendesk_fake import EMAIL, TOKEN, FakeZendesk

PULL_FILE = "pull-test.duckdb"  # Never the site's own pull file.
# setUp patches require_mapping out so the tests can pull data without a locked mapping. One test checks
# the real guard.
REQUIRE_MAPPING = pull.require_mapping


def run_inline(method, **kwargs):
    """Stand-in for frappe.enqueue that runs a pull's job in place."""
    if method == jobs.METHODS["Pull"][0]:
        pull.pull_job(kwargs["name"], kwargs["attempt"])


class PullTestCase(StepTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fake = FakeZendesk(cls.src)
        cls.saved_settings = frappe.get_single(conf.SETTINGS).as_dict()
        # A Password field reads back masked, and saving the mask keeps whatever token is stored. The tests store
        # the fake's token, so the site's own token is read decrypted here and saved back afterwards.
        cls.saved_token = get_decrypted_password(conf.SETTINGS, conf.SETTINGS, "zendesk_token", raise_exception=False)
        cls.runs_before = set(frappe.get_all(jobs.RUN, pluck="name"))

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()
        settings = frappe.get_single(conf.SETTINGS)
        for field in (
            "source",
            "zendesk_url",
            "zendesk_email",
            "staging_file",
            "pull_metric_events",
            "pull_email_notifications",
        ):
            settings.set(field, cls.saved_settings.get(field))
        settings.set("zendesk_token", cls.saved_token)
        settings.save()
        frappe.db.commit()
        super().tearDownClass()

    def setUp(self):
        self.patches = [
            patch.object(staging, "PULL_FILE", PULL_FILE),
            patch.object(frappe, "enqueue", side_effect=run_inline),
            patch.object(zendesk_api.time, "sleep", lambda seconds: None),
            patch.object(pull, "require_mapping", lambda: None),
        ]
        for active_patch in self.patches:
            active_patch.start()
        settings = frappe.get_single(conf.SETTINGS)
        settings.update(
            {
                "source": conf.ZENDESK,
                "zendesk_url": self.fake.url,
                "zendesk_email": EMAIL,
                "zendesk_token": TOKEN,
                "staging_file": "",
                "pull_metric_events": 1,
                "pull_email_notifications": 1,
            }
        )
        settings.save()
        frappe.db.commit()
        self.fake.limited, self.fake.retry_after, self.fake.broken = 0, 1, 0

    def tearDown(self):
        for active_patch in self.patches:
            active_patch.stop()
        made = set(frappe.get_all(jobs.RUN, pluck="name")) - self.runs_before
        for name in made:
            run = frappe.get_doc(jobs.RUN, name)
            if run.staging_file and not run.file_deleted_on:
                staging.delete(run.staging_file)
            frappe.delete_doc(jobs.RUN, name, force=True)
        staging.delete(PULL_FILE)
        frappe.db.commit()
        use_profile(DUMMY_PROFILE)

    def until_done(self, name: str, rounds: int = 5000) -> dict:
        """Run the watchdog until the run settles, as the scheduler would."""
        for _ in range(rounds):
            run = frappe.get_doc(jobs.RUN, name)
            if run.status not in jobs.LIVE:
                return runs.view(run)
            if run.resume_at:
                run.db_set("resume_at", frappe.utils.now(), update_modified=False)
            jobs.watchdog()
        self.fail(f"{name} did not finish")

    def staged(self, table: str) -> list:
        with duckdb.connect(staging.path_of(conf.settings().staging_file), read_only=True) as db:
            return [row[0] for row in db.execute(f'SELECT id FROM "{table}" ORDER BY id').fetchall()]

    def exported(self, table: str) -> list:
        return [row["id"] for row in self.src.rows(f"SELECT DISTINCT id FROM {table} ORDER BY id")]


class TestPull(PullTestCase):
    def test_a_pull_stages_every_record_once_and_the_file_becomes_the_export(self):
        self.fake.limited = 2  # Two 429 responses, waited out.
        run = pull.start()
        done = runs.view(frappe.get_doc(jobs.RUN, run["name"]))
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertEqual({step["status"] for step in done["steps"]}, {"Succeeded"})
        for table in ("zendesk_incremental_tickets", "zendesk_incremental_users", "zendesk_ticket_comments"):
            self.assertEqual(self.staged(table), self.exported(table), table)
        tickets = next(step for step in done["steps"] if step["step"] == "tickets")
        self.assertEqual(tickets["planned"], len(self.exported("zendesk_incremental_tickets")))
        self.assertEqual(conf.settings().staging_file, done["staging_file"])
        # The size is read from disk rather than stored in a field, which would overflow past 2 GB.
        self.assertEqual(done["file_size"], os.path.getsize(staging.path_of(done["staging_file"])))
        self.assertTrue(any("ready to migrate" in note["content"] for note in done["timeline"]))

    def test_the_migration_of_a_pull_writes_what_the_migration_of_the_export_writes(self):
        path = baseline_path()
        if not os.path.exists(path):
            self.skipTest(f"no baseline for this target yet: {os.path.basename(path)}")
        with open(path) as baseline_file:
            baseline = json.load(baseline_file)
        pull.start()
        use_profile(DUMMY_PROFILE)
        errors, actual = migrate_and_fingerprint(self.src, baseline["volatile"])
        self.assertEqual(differences(baseline["doctypes"], actual), {})
        self.assertEqual(errors, baseline["errors"])

    def test_a_second_pull_fetches_only_what_changed(self):
        pull.start()
        again = pull.start()
        steps = {step["step"]: step for step in runs.view(frappe.get_doc(jobs.RUN, again["name"]))["steps"]}
        self.assertEqual(steps["tickets"]["ok"], 0)
        self.assertEqual(steps["users"]["ok"], 0)
        self.assertGreater(steps["groups"]["ok"], 0)  # Lists are read whole every time.
        self.assertEqual(self.staged("zendesk_groups"), self.exported("zendesk_groups"))

    def test_email_notifications_are_read_per_ticket_and_only_for_changed_tickets(self):
        tickets = len(set(self.exported("zendesk_incremental_tickets")))
        self.fake.requests.clear()
        pull.start()
        self.assertGreaterEqual(self.fake.requests.count("email_notifications"), tickets)
        with duckdb.connect(staging.path_of(conf.settings().staging_file), read_only=True) as db:
            staged = db.execute("SELECT count(*) FROM zendesk_email_notifications").fetchone()[0]
        exported = self.src.rows("SELECT count(*) AS n FROM zendesk_email_notifications")[0]["n"]
        self.assertEqual(staged, exported)
        self.fake.requests.clear()
        pull.start()  # No ticket changed, so no ticket's notifications are read again.
        self.assertNotIn("email_notifications", self.fake.requests)

    def test_a_later_pull_reads_the_comments_of_a_ticket_imported_with_past_dates(self):
        """Zendesk files an imported ticket's comments under their own, past, times, before where the last pull
        left the comments export. The pull reads them from the ticket instead."""
        tickets, comments = self.fake.tables["zendesk_incremental_tickets"], self.fake.tables["zendesk_ticket_comments"]
        saved = list(tickets), list(comments)
        try:
            pull.start()
            self.fake.requests.clear()
            imported = max(row["id"] for row in tickets) + 1000
            past, later = "2001-02-03T04:05:06Z", "2099-01-01T00:00:00Z"
            tickets.append({**tickets[0], "id": imported, "created_at": past, "updated_at": later})
            # Two comments filed before where the last pull left the export, and one after, which the export brings.
            ids = [max(row["id"] for row in comments) + n for n in (1, 2, 3)]
            for comment_id, at in zip(ids, (past, past, later), strict=True):
                comments.append({**comments[0], "id": comment_id, "ticket_id": imported, "created_at": at})
            pull.start()
            with duckdb.connect(staging.path_of(conf.settings().staging_file), read_only=True) as db:
                staged = db.execute(
                    "SELECT id FROM zendesk_ticket_comments WHERE ticket_id = ? ORDER BY id", [imported]
                ).fetchall()
            self.assertEqual([row[0] for row in staged], ids)
            asked = [path for path in self.fake.requests if path.endswith("/comments.json")]
            self.assertEqual(asked, [f"tickets/{imported}/comments.json"])  # Only the ticket that needed it.
            self.fake.requests.clear()
            pull.start()  # Looked up once: the next pull does not ask again.
            self.assertFalse([path for path in self.fake.requests if path.endswith("/comments.json")])
        finally:
            tickets[:], comments[:] = saved


class TestFieldsThenData(PullTestCase):
    """A Zendesk account is pulled in two parts: its fields first, for the mapping, then its data."""

    def test_a_fields_pull_reads_no_data_and_the_data_waits_for_the_mapping(self):
        done = runs.view(frappe.get_doc(jobs.RUN, pull.start(pull.FIELDS)["name"]))
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertEqual(
            [step["step"] for step in done["steps"]],
            [stream.entity for stream in pull.streams.STREAMS if stream.entity in pull.streams.FIELDS] + [pull.SEAL],
        )
        self.assertFalse(any(path.startswith("incremental/") for path in self.fake.requests))
        self.assertFalse(pull.data_pulled())
        keys = {
            key for user in self.fake.tables["zendesk_incremental_users"] for key in (user.get("user_fields") or {})
        }
        with duckdb.connect(staging.path_of(conf.settings().staging_file), read_only=True) as db:
            self.assertEqual({row[0] for row in db.execute("SELECT key FROM zendesk_user_fields").fetchall()}, keys)
        with (
            patch.object(conf, "settings", return_value=frappe._dict(mapping_locked=0)),
            self.assertRaisesRegex(conf.ConnectorError, "Lock the mapping"),
        ):
            REQUIRE_MAPPING()

    def test_each_stream_continues_from_the_last_pull_that_read_it(self):
        pull.start(pull.FIELDS)
        pull.start(pull.DATA)
        self.assertTrue(pull.data_pulled())
        tickets = pull.saved_cursors()["tickets"]
        pull.start(pull.FIELDS)  # Reads no tickets, so the data's cursors stay.
        self.assertEqual(pull.saved_cursors()["tickets"], tickets)
        steps = {step.step: step for step in frappe.get_doc(jobs.RUN, pull.start(pull.DATA)["name"]).steps}
        self.assertEqual((steps["tickets"].ok, steps["users"].ok), (0, 0))

    def test_the_mapping_is_decided_from_the_fields_alone(self):
        from zendesk_to_frappe_helpdesk.connector import mapping

        pull.start(pull.FIELDS)
        saved = [
            frappe.get_doc(mapping.MAPPING, name).as_dict() for name in frappe.get_all(mapping.MAPPING, pluck="name")
        ]
        locked = conf.settings().mapping_locked
        tables = [
            {field: row.get(field) for field in ("entity", "source_table", "row_count", "status")}
            for row in conf.settings().tables
        ]
        frappe.db.set_single_value(conf.SETTINGS, "mapping_locked", 0)
        frappe.db.delete(mapping.MAPPING)
        frappe.db.delete("Zendesk Migration Mapping Row")
        try:
            conf.detect_tables()
            mapping.refresh()
            rows = {
                section: {row.source: row for row in section_rows}
                for section, section_rows in mapping.section_rows().items()
            }
            # Zendesk's own values and the account's custom statuses are offered before any ticket or user is pulled.
            self.assertTrue({"new", "open", "pending", "hold", "solved", "closed"} <= set(rows["status"]))
            self.assertEqual(set(rows["priority"]), {"low", "normal", "high", "urgent"})
            self.assertTrue({"end-user", "agent", "admin"} <= set(rows["role"]))
            # Every active field waits for a decision. User fields come from their definitions.
            active = {
                str(ticket_field["id"])
                for ticket_field in self.fake.tables["zendesk_ticket_fields"]
                if ticket_field.get("active")
            }
            decided = [row for source, row in rows["custom_fields"].items() if source in active]
            self.assertTrue(decided and all(row.required for row in decided))
            self.assertTrue(rows["user_fields"] and all(row.required for row in rows["user_fields"].values()))
        finally:
            frappe.db.delete(mapping.MAPPING)
            frappe.db.delete("Zendesk Migration Mapping Row")
            for doc in saved:
                frappe.get_doc(doc).db_insert()
                for row in doc.get("rows") or []:
                    frappe.get_doc(row).db_insert()
            settings = conf.settings()
            settings.tables = []
            for row in tables:
                settings.append("tables", row)
            settings.mapping_locked = locked
            settings.save()
            frappe.db.commit()

    def test_the_disk_a_data_pull_needs(self):
        storage = pull.storage()
        tickets = len(set(self.exported("zendesk_incremental_tickets")))
        users = len(set(self.exported("zendesk_incremental_users")))
        self.assertEqual((storage["tickets"], storage["users"]), (tickets, users))
        self.assertEqual(
            storage["needed"], 2 * (pull.FILE_BYTES + tickets * pull.TICKET_BYTES + users * pull.USER_BYTES)
        )
        self.assertGreater(storage["free"], 0)


class TestMappingCheckedAfterTheData(UnitTestCase):
    """After a data pull the mapping is suggested again from the data, and locked again when nothing new waits."""

    def check(self, problems):
        from zendesk_to_frappe_helpdesk.connector import mapping

        run = frappe._dict(name="RUN-1")
        with (
            patch.object(conf, "settings", return_value=frappe._dict(mapping_locked=1)),
            patch.object(mapping, "unlock") as unlock,
            patch.object(conf, "detect_tables"),
            patch.object(mapping, "refresh") as refresh,
            patch.object(mapping, "blockers", return_value=problems),
            patch.object(mapping, "lock") as lock,
            patch.object(jobs, "note") as note,
            patch.object(frappe.db, "commit"),
        ):
            pull.check_mapping(run)
        unlock.assert_called_once()
        refresh.assert_called_once()
        return lock, note

    def test_nothing_new_locks_it_again(self):
        lock, note = self.check([])
        lock.assert_called_once()
        note.assert_not_called()

    def test_new_values_leave_it_unlocked_and_say_so(self):
        lock, note = self.check(["Status: 1 unresolved"])
        lock.assert_not_called()
        self.assertIn("Status: 1 unresolved", note.call_args.args[1])


class TestRunsOutliveTheirJobs(PullTestCase):
    def test_handovers_continue_from_the_saved_cursor(self):
        with patch.object(jobs.Lease, "due", lambda lease: True):  # Hand over after every page.
            name = pull.start()["name"]
            done = self.until_done(name)
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertGreater(done["attempt"], 5)
        self.assertEqual(self.staged("zendesk_ticket_comments"), self.exported("zendesk_ticket_comments"))

    def test_a_long_rate_limit_ends_the_job_and_the_watchdog_resumes_after_it(self):
        self.fake.limited, self.fake.retry_after = 1, 600
        name = pull.start()["name"]
        run = frappe.get_doc(jobs.RUN, name)
        self.assertEqual(run.status, "Running")
        self.assertTrue(run.resume_at and run.wait_reason)
        jobs.watchdog()  # The wait is not over yet.
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "attempt"), 1)
        self.assertEqual(self.until_done(name)["status"], "Succeeded")

    def test_a_refused_sign_in_needs_attention_and_resumes_once_fixed(self):
        settings = frappe.get_single(conf.SETTINGS)
        settings.zendesk_token = "wrong"
        settings.save()
        name = pull.start()["name"]
        run = frappe.get_doc(jobs.RUN, name)
        self.assertEqual(run.status, "Needs attention")
        self.assertIn("refused the sign-in", run.error)
        jobs.watchdog()  # Leaves it alone.
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Needs attention")
        settings.reload()
        settings.zendesk_token = TOKEN
        settings.save()
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")

    def test_a_failure_partway_resumes_without_losing_or_repeating_records(self):
        original_write, pages = staging.Writer.write, []

        def fail_on_the_third_comment_page(writer, table, columns, rows):
            if table == "zendesk_ticket_comments":
                pages.append(len(rows))
                if len(pages) == 3:
                    raise RuntimeError("worker lost")
            return original_write(writer, table, columns, rows)

        with patch.object(staging.Writer, "write", fail_on_the_third_comment_page), self.assertRaises(RuntimeError):
            pull.start()
        name = frappe.get_all(jobs.RUN, {"run_type": "Pull"}, pluck="name", order_by="creation desc")[0]
        comments = frappe.get_all(jobs.RUN + " Step", {"parent": name, "step": "comments"}, ["status", "ok"])[0]
        self.assertEqual((comments.status, comments.ok), ("Failed", sum(pages[:2])))
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Failed")
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")
        self.assertEqual(self.staged("zendesk_ticket_comments"), self.exported("zendesk_ticket_comments"))

    def test_a_newer_attempt_stops_the_older_one_before_it_writes(self):
        with patch.object(frappe, "enqueue"):  # Queued, not run.
            name = pull.start()["name"]
        old = jobs.Lease(name, 1)
        run = frappe.get_doc(jobs.RUN, name)
        with patch.object(frappe, "enqueue"):
            jobs.launch(run, "test")
        with self.assertRaises(jobs.Superseded):
            old.check()

    def test_transient_errors_wait_and_then_need_attention(self):
        self.fake.broken = 10**6  # Zendesk keeps failing.
        name = pull.start()["name"]
        for failures in range(1, jobs.MAX_FAILURES):
            run = frappe.get_doc(jobs.RUN, name)
            self.assertEqual((run.status, run.failures), ("Running", failures))
            self.assertEqual(run.wait_reason, "Retrying after an error")
            run.db_set("resume_at", frappe.utils.now(), update_modified=False)
            jobs.watchdog()
        run = frappe.get_doc(jobs.RUN, name)
        self.assertEqual(run.status, "Needs attention")
        self.fake.broken = 0
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")

    def test_a_pause_asked_for_during_a_wait_is_kept(self):
        self.fake.limited, self.fake.retry_after = 1, 600
        name = pull.start()["name"]
        frappe.db.set_value(jobs.RUN, name, "pause_requested", 1)  # The job had already stopped to wait.
        jobs.watchdog()
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Paused")
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")

    def test_the_queues_time_limit_hands_over(self):
        from rq.timeouts import JobTimeoutException

        original_pull_stream, timed_out = pull.pull_stream, []

        def cut_once(*args):
            if not timed_out:
                timed_out.append(1)
                raise JobTimeoutException("limit")
            return original_pull_stream(*args)

        with patch.object(pull, "pull_stream", cut_once):
            name = pull.start()["name"]
            self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Running")
            self.assertEqual(self.until_done(name)["status"], "Succeeded")

    def test_one_run_at_a_time_even_when_resuming(self):
        settings = frappe.get_single(conf.SETTINGS)
        settings.zendesk_token = "wrong"
        settings.save()
        stuck = pull.start()["name"]
        settings.reload()
        settings.zendesk_token = TOKEN
        settings.save()
        with patch.object(frappe, "enqueue"):  # Queued, not run.
            pull.start()
        with self.assertRaises(frappe.ValidationError):
            jobs.resume(stuck)

    def test_a_paused_pull_stops_and_resumes(self):
        with patch.object(frappe, "enqueue"):
            name = pull.start()["name"]
        frappe.db.set_value(jobs.RUN, name, "pause_requested", 1)
        frappe.db.commit()
        pull.pull_job(name, 1)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Paused")
        jobs.watchdog()  # Only a person resumes a paused run.
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Paused")
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")

    def test_files_are_deleted_only_on_request_and_never_while_read(self):
        first = frappe.get_doc(jobs.RUN, pull.start()["name"]).staging_file
        second = frappe.get_doc(jobs.RUN, pull.start()["name"]).staging_file
        self.assertTrue(os.path.exists(staging.path_of(first)))  # The newer pull kept it.
        pull.delete_files([first])
        self.assertFalse(os.path.exists(staging.path_of(first)))
        self.assertTrue(frappe.db.get_value(jobs.RUN, {"staging_file": first}, "file_deleted_by"))
        with patch.object(jobs, "busy", return_value=True):
            # The active file and the pull file, while a run may read them.
            for name in (second, PULL_FILE):
                with self.assertRaises(conf.ConnectorError):
                    pull.delete_files([name])
        with self.assertRaises(conf.ConnectorError):  # All or none, so an unknown name deletes nothing.
            pull.delete_files([second, "export-nothing.duckdb"])
        self.assertTrue(os.path.exists(staging.path_of(second)))
        pull.delete_files([second])
        self.assertEqual(conf.settings().staging_file, "")

    def test_a_pull_after_its_file_was_deleted_pulls_everything_again(self):
        pull.start()
        pull.delete_files([PULL_FILE])
        again = runs.view(frappe.get_doc(jobs.RUN, pull.start()["name"]))
        tickets = next(step for step in again["steps"] if step["step"] == "tickets")
        self.assertEqual(tickets["ok"], len(self.exported("zendesk_incremental_tickets")))
        self.assertTrue(any("starts again" in note["content"] for note in again["timeline"]))
        self.assertEqual(self.staged("zendesk_ticket_comments"), self.exported("zendesk_ticket_comments"))

    def test_a_pull_file_of_another_account_needs_attention(self):
        pull.start()
        settings = frappe.get_single(conf.SETTINGS)
        settings.zendesk_url = self.fake.url.replace("127.0.0.1", "localhost")  # The same fake, another name.
        settings.save()
        name = pull.start()["name"]
        run = frappe.get_doc(jobs.RUN, name)
        self.assertEqual(run.status, "Needs attention")
        self.assertIn("holds", run.error)

    def test_a_connection_spills_to_its_own_folder_and_removes_it(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.source import duck

        pull.start()
        conn = duck.connect(staging.path_of(conf.settings().staging_file))
        self.assertTrue(os.path.isdir(conn.spill))  # DuckDB does not create it, so a spill would fail.
        conn.close()
        self.assertFalse(os.path.exists(os.path.dirname(conn.spill)))

    def test_rows_without_an_id_are_kept_once(self):
        path = staging.path_of(PULL_FILE)
        columns = {"ticket_id": "BIGINT", "email_id": "VARCHAR"}
        rows = [{"ticket_id": 1, "email_id": "a"}, {"ticket_id": 2, "email_id": "b"}]
        with staging.Writer(path) as writer:
            writer.write("notifications", columns, rows)
            writer.write("notifications", columns, rows[:1])  # A page written again.
        target = staging.path_of("export-test-keyless.duckdb")
        try:
            self.assertEqual(staging.seal(path, target), {"notifications": 2})
        finally:
            staging.delete("export-test-keyless.duckdb")


class TestRetry(UnitTestCase):
    """A retried request asks for a smaller first page, whichever way the stream pages."""

    def test_both_page_sizes_halve_down_to_the_minimum(self):
        client = zendesk_api.Client("https://acme.zendesk.test", EMAIL, TOKEN, sleep=lambda seconds: None)
        params = {"per_page": 1000, "page[size]": 150}
        client.retry(0, "HTTP 503", params)
        self.assertEqual(params, {"per_page": 500, "page[size]": zendesk_api.MIN_PAGE})


class TestTicketStreams(UnitTestCase):
    """Zendesk lists email notifications one ticket at a time."""

    def test_a_ticket_zendesk_no_longer_has_is_skipped_and_the_place_is_kept(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.source import streams

        asked = []

        class Api:
            def get(self, path, params=None):
                ticket = params["filter[ticket_id]"]
                asked.append(ticket)
                if ticket == 2:
                    raise zendesk_api.Refused("Bad request; 2", 400)
                return {"email_notifications": [{"ticket_id": ticket}], "after_url": None}

        listed = [(10, 1), (20, 2), (20, 3)]

        def tickets(since, ticket, limit):
            return [row for row in listed if row > (since, ticket)][:limit]

        stream = streams.by_entity("notifications")
        with patch.object(streams, "TICKETS_PER_PAGE", 2):
            pages = list(streams.pages(Api(), stream, {}, tickets))
            self.assertEqual(asked, [1, 2, 3])
            self.assertEqual([[row["ticket_id"] for row in rows] for rows, _state, _done in pages], [[1], [3]])
            self.assertEqual(pages[-1][1:], ({"since": 20, "ticket": 3}, True))
            asked.clear()
            self.assertEqual(list(streams.pages(Api(), stream, pages[-1][1], tickets)), [([], pages[-1][1], True)])
            self.assertEqual(asked, [])

    def test_other_refusals_still_stop_the_stream(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.source import streams

        class Api:
            def get(self, path, params=None):
                raise zendesk_api.Refused("Zendesk refused the sign-in (HTTP 403)", 403)

        with self.assertRaises(zendesk_api.Refused):
            streams.ticket_records(Api(), streams.by_entity("notifications"), 1)


class TestCommentBackfill(UnitTestCase):
    """The comments of tickets the comments export passed by, read one ticket at a time."""

    def test_after_the_export_the_tickets_without_comments_are_read_and_the_place_is_kept(self):
        stream = streams.by_entity("comments")
        asked, calls = [], []

        class Api:
            def get(self, url, params=None):
                if url == stream.path:
                    return {"ticket_events": [], "end_time": 500, "end_of_stream": True}
                asked.append(url)
                if url == "tickets/8/comments.json":
                    raise zendesk_api.Refused("gone", status=404)
                return {"comments": [{"id": 1, "body": "hi", "via": "web"}], "meta": {"has_more": False}}

        def uncommented(after, upto, limit):
            calls.append((after, upto))
            return [(3, 7), (5, 8)], 9

        pages = list(streams.pages(Api(), stream, {"start_time": 400, "checked": 2}, uncommented=uncommented))
        self.assertEqual(pages[0], ([], {"start_time": 500, "checked": 2, "looking": True}, False))
        rows, state, done = pages[-1]
        self.assertEqual((state, done), ({"start_time": 500, "checked": 9}, True))
        self.assertEqual(rows, [{"id": 1, "body": "hi", "via": None, "ticket_id": 7}])
        self.assertEqual(asked, ["tickets/7/comments.json", "tickets/8/comments.json"])
        self.assertEqual(calls, [(2, None)])

    def test_a_resumed_pull_carries_on_with_the_lookups(self):
        stream = streams.by_entity("comments")
        asked = []

        class Api:
            def get(self, url, params=None):
                asked.append(url)
                return {"comments": [], "meta": {"has_more": False}}

        state = {"start_time": 500, "checked": 2, "looking": True}
        pages = list(streams.pages(Api(), stream, state, uncommented=lambda after, upto, limit: ([(4, 7)], 9)))
        self.assertEqual(pages, [([], {"start_time": 500, "checked": 9}, True)])
        self.assertEqual(asked, ["tickets/7/comments.json"])  # Not the export again.

    def test_without_a_lookup_the_export_alone_is_read(self):
        stream = streams.by_entity("comments")

        class Api:
            def get(self, url, params=None):
                return {"ticket_events": [], "end_time": 500, "end_of_stream": True}

        self.assertEqual(list(streams.pages(Api(), stream, {})), [([], {"start_time": 500}, True)])

    def test_the_pull_file_names_the_tickets_without_comments(self):
        import tempfile

        tickets, comments = streams.by_entity("tickets"), streams.by_entity("comments")
        with tempfile.TemporaryDirectory() as folder, staging.Writer(os.path.join(folder, "pull.duckdb")) as writer:
            writer.write(
                tickets.table,
                tickets.columns,
                [
                    {"id": 1, "status": "open", "created_at": "2024-01-01T00:00:00Z"},  # has its first comment
                    {"id": 2, "status": "open", "updated_at": "2024-01-01T00:00:00Z"},  # imported: none
                    {"id": 3, "status": "open", "updated_at": "2024-06-01T00:00:00Z"},  # none either
                    {"id": 4, "status": "deleted", "updated_at": "2024-01-01T00:00:00Z"},
                    {"id": 2, "status": "solved", "updated_at": "2024-01-02T00:00:00Z"},  # a second copy
                    {"id": 5, "status": "open", "created_at": "2024-01-01T00:00:00Z"},  # only a later comment
                ],
            )
            writer.write(
                comments.table,
                comments.columns,
                [
                    {"id": 10, "ticket_id": 1, "created_at": "2024-01-01T00:00:00Z"},
                    {"id": 11, "ticket_id": 5, "created_at": "2024-02-01T00:00:00Z"},
                ],
            )
            found = writer.uncommented_tickets(tickets.table, comments.table, 0, None, 50)
            self.assertEqual(found, ([(2, 2), (3, 3), (6, 5)], 6))
            self.assertEqual(writer.uncommented_tickets(tickets.table, comments.table, 2, None, 1), ([(3, 3)], 6))
            # Ticket 2 was looked at with its first copy, so its second copy is not looked at again.
            self.assertEqual(writer.uncommented_tickets(tickets.table, comments.table, 3, 6, 50), ([(6, 5)], 6))


class TestConnectionTestFailsFast(UnitTestCase):
    """The connection test reports an account it cannot reach at once, without the pull's retries."""

    def test_an_unreachable_account_is_reported_after_one_try(self):
        from types import SimpleNamespace

        import requests

        timeouts, sleeps = [], []

        def refuse(url, **kwargs):
            timeouts.append(kwargs["timeout"])
            raise requests.ConnectionError("Connection refused")

        def client(on_wait=None, **options):
            session = SimpleNamespace(get=refuse)
            return zendesk_api.Client(
                "http://127.0.0.1:9", EMAIL, TOKEN, session=session, sleep=sleeps.append, **options
            )

        with (
            patch.object(conf, "settings", return_value=frappe._dict(source=conf.ZENDESK)),
            patch.object(pull, "client", client),
        ):
            result = conf.test_connection()
        self.assertFalse(result["ok"])
        self.assertIn("Connection refused", result["error"])
        self.assertEqual(timeouts, [conf.TEST_TIMEOUT])
        self.assertEqual(sleeps, [])


class TestSealedPaths(UnitTestCase):
    def test_a_pull_file_whose_path_has_a_quote_is_sealed(self):
        import tempfile

        # A throwaway folder, so the seal and the cleanup touch nothing of the site's.
        with tempfile.TemporaryDirectory(suffix="o'brien") as folder:
            source = os.path.join(folder, "pull.duckdb")
            with staging.Writer(source) as writer:
                writer.write("zendesk_groups", {"id": "BIGINT", "name": "VARCHAR"}, [{"id": 1, "name": "Billing"}])
            target = os.path.join(folder, "export.duckdb")
            self.assertEqual(staging.seal(source, target), {"zendesk_groups": 1})
            self.assertTrue(os.path.exists(target))

    def test_a_reset_reads_every_copy_of_each_user(self):
        import tempfile
        from types import SimpleNamespace

        import duckdb

        from zendesk_to_frappe_helpdesk.connector import reset

        with tempfile.TemporaryDirectory() as folder:  # A throwaway folder: nothing of the site's is touched.
            source = os.path.join(folder, "pull.duckdb")
            columns = {"id": "BIGINT", "email": "VARCHAR", "updated_at": "VARCHAR"}
            with staging.Writer(source) as writer:
                writer.write(
                    "zendesk_incremental_users",
                    columns,
                    [{"id": 1, "email": "old@example.test", "updated_at": "2026-01-01T00:00:00Z"}],
                )
                writer.write(
                    "zendesk_incremental_users",
                    columns,
                    [{"id": 1, "email": "new@example.test", "updated_at": "2026-02-01T00:00:00Z"}],
                )
            target = os.path.join(folder, "reset-source.duckdb")
            settings = SimpleNamespace(source=conf.ZENDESK)
            with (
                patch.object(conf, "settings", return_value=settings),
                patch.object(pull, "pull_path", return_value=source),
                patch.object(staging, "path_of", return_value=target),
            ):
                self.assertEqual(reset.pulled_everything(), target)
            latest = staging.seal(source, os.path.join(folder, "latest.duckdb"))
            self.assertEqual(latest, {"zendesk_incremental_users": 1})  # A pull's seal keeps the latest copy only.
            with duckdb.connect(target, read_only=True) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM zendesk_incremental_users").fetchone()[0], 2)


class FakeRun:
    """A run as end_attempt reads and updates it."""

    def __init__(self, **values):
        self.name, self.attempt, self.failures, self.pause_requested = "RUN-1", 1, 0, 0
        self.status, self.resume_at, self.wait_reason, self.error, self.saved = "Running", None, None, None, 0
        self.__dict__.update(values)

    def update(self, values):
        self.__dict__.update(values)

    def save(self, **kwargs):
        self.saved += 1


class TestEndAttempt(UnitTestCase):
    """A retried error waits, until too many in a row need a person. An attempt that lost its run changes nothing."""

    def end(self, run, error):
        with (
            patch.object(jobs, "frappe") as frappe_module,
            patch.object(jobs, "note") as note,
            patch.object(jobs, "notify") as notify,
        ):
            frappe_module.get_doc.return_value = run
            jobs.end_attempt("RUN-1", 1, error)
        return note, notify

    def test_failures_in_a_row_wait_and_the_last_one_needs_attention(self):
        boom = jobs.Retry(ValueError("boom"))

        waiting = FakeRun(failures=jobs.MAX_FAILURES - 2)
        _note, notify = self.end(waiting, boom)
        self.assertEqual((waiting.failures, waiting.status), (jobs.MAX_FAILURES - 1, "Running"))
        self.assertIsNotNone(waiting.resume_at)
        self.assertEqual(waiting.wait_reason, "Retrying after an error")
        notify.assert_not_called()

        last = FakeRun(failures=jobs.MAX_FAILURES - 1)
        _note, notify = self.end(last, boom)
        self.assertEqual(last.status, "Needs attention")
        self.assertIn(f"{jobs.MAX_FAILURES} failures in a row", last.error)
        self.assertIn("ValueError: boom", last.error)
        self.assertIsNone(last.resume_at)
        notify.assert_called_once()

        stale = FakeRun(attempt=2, failures=3)  # Attempt 2 owns the run now.
        self.end(stale, boom)
        self.assertEqual((stale.failures, stale.status, stale.saved), (3, "Running", 0))
