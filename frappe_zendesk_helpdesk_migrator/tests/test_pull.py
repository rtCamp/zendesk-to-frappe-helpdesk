"""Pulls (connector/pull.py) from a Zendesk API served from the dummy export (tests/zendesk_fake.py), and
the job lifecycle they share with migrations (connector/jobs.py): handovers, waits, pauses, newer
attempts, failures and resumes. The proof that a pull is right: the migration of a pulled file writes
exactly what the migration of the export writes (the baseline)."""

import json
import os
from unittest.mock import patch

import duckdb
import frappe

from frappe_zendesk_helpdesk_migrator.connector import jobs, pull, runs
from frappe_zendesk_helpdesk_migrator.connector import settings as conf
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import use_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.source import staging, zendesk_api

from .fingerprint import baseline_path, differences, migrate_and_fingerprint
from .utils import DUMMY_PROFILE, StepTestCase
from .zendesk_fake import EMAIL, TOKEN, FakeZendesk

PULL_FILE = "pull-test.duckdb"  # never the site's own pull file


def run_inline(method, **kwargs):
    """frappe.enqueue for tests: a run's job runs in place."""
    if method == jobs.METHODS["Pull"][0]:
        pull.pull_job(kwargs["name"], kwargs["attempt"])


class PullTestCase(StepTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.fake = FakeZendesk(cls.src)
        cls.saved = frappe.get_single(conf.SETTINGS).as_dict()
        cls.runs_before = set(frappe.get_all(jobs.RUN, pluck="name"))

    @classmethod
    def tearDownClass(cls):
        cls.fake.stop()
        settings = frappe.get_single(conf.SETTINGS)
        for field in (
            "source",
            "zendesk_url",
            "zendesk_email",
            "zendesk_token",
            "staging_file",
            "pull_metric_events",
            "pull_email_notifications",
        ):
            settings.set(field, cls.saved.get(field))
        settings.save()
        frappe.db.commit()
        super().tearDownClass()

    def setUp(self):
        self.patches = [
            patch.object(staging, "PULL_FILE", PULL_FILE),
            patch.object(frappe, "enqueue", side_effect=run_inline),
            patch.object(zendesk_api.time, "sleep", lambda seconds: None),
        ]
        for p in self.patches:
            p.start()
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
        for p in self.patches:
            p.stop()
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
            return [r[0] for r in db.execute(f'SELECT id FROM "{table}" ORDER BY id').fetchall()]

    def exported(self, table: str) -> list:
        return [r["id"] for r in self.src.rows(f"SELECT DISTINCT id FROM {table} ORDER BY id")]


class TestPull(PullTestCase):
    def test_a_pull_stages_every_record_once_and_the_file_becomes_the_export(self):
        self.fake.limited = 2  # two 429s, waited out
        run = pull.start()
        done = runs.view(frappe.get_doc(jobs.RUN, run["name"]))
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertEqual({s["status"] for s in done["steps"]}, {"Succeeded"})
        for table in ("zendesk_incremental_tickets", "zendesk_incremental_users", "zendesk_ticket_comments"):
            self.assertEqual(self.staged(table), self.exported(table), table)
        tickets = next(s for s in done["steps"] if s["step"] == "tickets")
        self.assertEqual(tickets["planned"], len(self.exported("zendesk_incremental_tickets")))
        self.assertEqual(conf.settings().staging_file, done["staging_file"])
        # Read from disk, not stored: a file past 2 GB overflowed the field it once was.
        self.assertEqual(done["file_size"], os.path.getsize(staging.path_of(done["staging_file"])))
        self.assertTrue(any("Sealed" in n["content"] for n in done["timeline"]))

    def test_the_migration_of_a_pull_writes_what_the_migration_of_the_export_writes(self):
        path = baseline_path()
        if not os.path.exists(path):
            self.skipTest(f"no baseline for this target yet: {os.path.basename(path)}")
        with open(path) as f:
            baseline = json.load(f)
        pull.start()
        use_profile(DUMMY_PROFILE)
        errors, actual = migrate_and_fingerprint(self.src, baseline["volatile"])
        self.assertEqual(differences(baseline["doctypes"], actual, baseline["unordered"]), {})
        self.assertEqual(errors, baseline["errors"])

    def test_a_second_pull_fetches_only_what_changed(self):
        pull.start()
        again = pull.start()
        steps = {s["step"]: s for s in runs.view(frappe.get_doc(jobs.RUN, again["name"]))["steps"]}
        self.assertEqual(steps["tickets"]["ok"], 0)
        self.assertEqual(steps["users"]["ok"], 0)
        self.assertGreater(steps["groups"]["ok"], 0)  # lists are read whole every time
        self.assertEqual(self.staged("zendesk_groups"), self.exported("zendesk_groups"))


class TestRunsOutliveTheirJobs(PullTestCase):
    def test_handovers_continue_from_the_saved_cursor(self):
        with patch.object(jobs.Lease, "due", lambda lease: True):  # hand over after every page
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
        jobs.watchdog()  # not yet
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
        jobs.watchdog()  # leaves it alone
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Needs attention")
        settings.reload()
        settings.zendesk_token = TOKEN
        settings.save()
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")

    def test_a_failure_partway_resumes_without_losing_or_repeating_records(self):
        real, pages = staging.Writer.write, []

        def fail_on_the_third_comment_page(writer, table, columns, rows):
            if table == "zendesk_ticket_comments":
                pages.append(len(rows))
                if len(pages) == 3:
                    raise RuntimeError("worker lost")
            return real(writer, table, columns, rows)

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
        with patch.object(frappe, "enqueue"):  # queued, not run
            name = pull.start()["name"]
        old = jobs.Lease(name, 1)
        run = frappe.get_doc(jobs.RUN, name)
        with patch.object(frappe, "enqueue"):
            jobs.launch(run, "test")
        with self.assertRaises(jobs.Superseded):
            old.check()

    def test_transient_errors_wait_and_then_need_attention(self):
        self.fake.broken = 10**6  # Zendesk keeps failing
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
        frappe.db.set_value(jobs.RUN, name, "pause_requested", 1)  # the job had already stopped to wait
        jobs.watchdog()
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Paused")
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")

    def test_the_queues_time_limit_hands_over(self):
        from rq.timeouts import JobTimeoutException

        real, cut = pull.pull_stream, []

        def cut_once(*args):
            if not cut:
                cut.append(1)
                raise JobTimeoutException("limit")
            return real(*args)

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
        with patch.object(frappe, "enqueue"):  # queued, not run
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
        jobs.watchdog()  # a paused run is the person's to resume
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Paused")
        jobs.resume(name)
        self.assertEqual(frappe.db.get_value(jobs.RUN, name, "status"), "Succeeded")

    def test_files_are_deleted_only_on_request_and_never_while_read(self):
        first = frappe.get_doc(jobs.RUN, pull.start()["name"]).staging_file
        second = frappe.get_doc(jobs.RUN, pull.start()["name"]).staging_file
        self.assertTrue(os.path.exists(staging.path_of(first)))  # the newer pull kept it
        pull.delete_files([first])
        self.assertFalse(os.path.exists(staging.path_of(first)))
        self.assertTrue(frappe.db.get_value(jobs.RUN, {"staging_file": first}, "file_deleted_by"))
        with patch.object(jobs, "busy", return_value=True):
            for name in (second, PULL_FILE):  # the active file and the pull file, while a run may read them
                with self.assertRaises(conf.ConnectorError):
                    pull.delete_files([name])
        with self.assertRaises(conf.ConnectorError):  # all or none: an unknown name deletes nothing
            pull.delete_files([second, "export-nothing.duckdb"])
        self.assertTrue(os.path.exists(staging.path_of(second)))
        pull.delete_files([second])
        self.assertEqual(conf.settings().staging_file, "")

    def test_a_pull_after_its_file_was_deleted_pulls_everything_again(self):
        pull.start()
        pull.delete_files([PULL_FILE])
        again = runs.view(frappe.get_doc(jobs.RUN, pull.start()["name"]))
        tickets = next(s for s in again["steps"] if s["step"] == "tickets")
        self.assertEqual(tickets["ok"], len(self.exported("zendesk_incremental_tickets")))
        self.assertTrue(any("starts again" in n["content"] for n in again["timeline"]))
        self.assertEqual(self.staged("zendesk_ticket_comments"), self.exported("zendesk_ticket_comments"))

    def test_a_pull_file_of_another_account_needs_attention(self):
        pull.start()
        settings = frappe.get_single(conf.SETTINGS)
        settings.zendesk_url = self.fake.url.replace("127.0.0.1", "localhost")  # the same fake, another name
        settings.save()
        name = pull.start()["name"]
        run = frappe.get_doc(jobs.RUN, name)
        self.assertEqual(run.status, "Needs attention")
        self.assertIn("holds", run.error)

    def test_a_connection_spills_to_its_own_folder_and_removes_it(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.source import duck

        pull.start()
        conn = duck.connect(staging.path_of(conf.settings().staging_file))
        self.assertTrue(os.path.isdir(conn.spill))  # DuckDB would not create it, and a spill would fail
        conn.close()
        self.assertFalse(os.path.exists(os.path.dirname(conn.spill)))

    def test_rows_without_an_id_are_kept_once(self):
        path = staging.path_of(PULL_FILE)
        columns = {"ticket_id": "BIGINT", "email_id": "VARCHAR"}
        rows = [{"ticket_id": 1, "email_id": "a"}, {"ticket_id": 2, "email_id": "b"}]
        with staging.Writer(path) as writer:
            writer.write("notifications", columns, rows)
            writer.write("notifications", columns, rows[:1])  # a page written again
        target = staging.path_of("export-test-keyless.duckdb")
        try:
            self.assertEqual(staging.seal(path, target), {"notifications": 2})
        finally:
            staging.delete("export-test-keyless.duckdb")
