"""The connector (connector/, behind zendesk_to_frappe_helpdesk.api), whose state is kept in doctypes.

Covers the settings, the tables, the mapping and the profile it builds, the plan and its approval, the run
in a background job, and the reset. A run through the connector must write exactly what the command line
writes, which is the baseline.
"""

import inspect
import json
import os
from unittest.mock import MagicMock, call, patch

import frappe
import yaml
from frappe.tests import UnitTestCase

from zendesk_to_frappe_helpdesk.connector import mapping, reset, runs
from zendesk_to_frappe_helpdesk.connector import settings as conf
from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import load_profile, use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import read_config

from .fingerprint import baseline_path, clean_all, deterministic_names, differences, fingerprint
from .test_step_tickets import reset_ticket_sequence
from .utils import DUMMY_PROFILE, StepTestCase

ANSWERS_FILE = os.path.join(os.path.dirname(DUMMY_PROFILE), "dummy_answers.yaml")
# Choices the dummy profile makes that the export does not decide: the category field, and the legacy
# field that views show as a column. Where attachments are and the AI sub-intents come from ANSWERS_FILE.
CATEGORY_FIELD = "26440216690203"
LEGACY_COLUMN = "47391813694107"
# Profile settings the migration reads, compared between the connector's profile and the dummy one.
COMPARED_SETTINGS = (
    "category_field",
    "ticket_field_targets",
    "view_custom_columns",
    "status_map",
    "priority_map",
    "intents",
    "sub_intents",
    "requester_fields",
    "customer_fields",
    "contact_fields",
    "placeholders",
    "on_collision",
    "unknown_assignee",
    "duplicate_name_suffix",
    "attachment_file_names",
    "attachment_url_prefixes",
    "source",
)


def run_inline(method, **kwargs):
    """Stand-in for frappe.enqueue that runs the connector's jobs in place. The post-load job is not run."""
    if method == "zendesk_to_frappe_helpdesk.connector.runs.run_job":
        runs.run_job(kwargs["name"], kwargs["attempt"])
    elif method == "zendesk_to_frappe_helpdesk.connector.reset.reset_job":
        reset.reset_job(kwargs["name"], kwargs["attempt"])


class TestConnector(StepTestCase):
    """The whole connector on the test site. The settings, mapping and runs it found are restored after."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.saved_settings = frappe.get_single(conf.SETTINGS).as_dict()
        cls.saved_mapping = [
            frappe.get_doc(mapping.MAPPING, name).as_dict() for name in frappe.get_all(mapping.MAPPING, pluck="name")
        ]
        cls.runs_before = set(frappe.get_all(runs.RUN, pluck="name"))
        # The tests change tables, so unlock here. tearDownClass restores the lock.
        if conf.settings().mapping_locked:
            mapping.unlock()
        # Start from an empty mapping, because every refresh keeps a row someone set on this site.
        frappe.db.delete(mapping.MAPPING)
        frappe.db.delete("Zendesk Migration Mapping Row")
        with open(ANSWERS_FILE) as answers_file:
            cls.answers = yaml.safe_load(answers_file)

    @classmethod
    def tearDownClass(cls):
        for name in set(frappe.get_all(runs.RUN, pluck="name")) - cls.runs_before:
            frappe.delete_doc(runs.RUN, name, force=True)
        frappe.db.delete(mapping.MAPPING)
        frappe.db.delete("Zendesk Migration Mapping Row")
        for doc in cls.saved_mapping:
            frappe.get_doc(doc).db_insert()
            for row in doc.get("rows") or []:
                frappe.get_doc(row).db_insert()
        settings = frappe.get_single(conf.SETTINGS)
        settings.update({field: cls.saved_settings.get(field) for field in conf.EDITABLE if field not in conf.SECRETS})
        settings.update(
            {
                field: cls.saved_settings.get(field)
                for field in ("mapping_locked", "mapping_locked_by", "mapping_locked_on")
            }
        )
        settings.tables = []
        for row in cls.saved_settings.get("tables") or []:
            settings.append(
                "tables", {field: row.get(field) for field in ("entity", "source_table", "row_count", "status")}
            )
        settings.save()
        frappe.db.commit()
        use_profile(DUMMY_PROFILE)
        super().tearDownClass()

    def map_as_the_dummy_profile(self):
        """Detect tables, suggest every section, and make the dummy profile's own decisions."""
        if conf.settings().mapping_locked:
            mapping.unlock()
        conf.detect_tables()
        mapping.refresh()
        # The category is the ticket type. The dummy profile migrates no other ticket or user field.
        fields = {row.source: mapping.SKIP for row in mapping.section_rows()["custom_fields"] if row.required}
        mapping.save_section("custom_fields", {**fields, CATEGORY_FIELD: "ticket_type"})
        mapping.save_section("user_fields", {row.source: mapping.SKIP for row in mapping.section_rows()["user_fields"]})
        mapping.save_section("view_columns", {LEGACY_COLUMN: "ticket_type"})
        conf.save(
            {
                "attachment_file_url": self.answers["attachments.file_url"],
                "sub_intents": "\n".join(f"{key}: {title}" for key, title in self.answers["ai.sub_intents"].items()),
            }
        )

    def test_1_settings_keep_secrets_and_lie_over_config_toml(self):
        conf.save({"password": "", "port": 5433})
        shown = conf.read()
        # The page sees the connection in effect, never a secret.
        self.assertNotIn("password", shown)
        self.assertTrue(shown["password_set"])
        self.assertEqual((shown["host"], shown["port"]), (read_config()["postgres"]["host"], 5433))
        self.assertTrue(conf.test_connection()["ok"])

    def test_2_tables_are_detected_and_a_missing_one_blocks_the_lock(self):
        tables = {table["entity"]: table for table in conf.detect_tables()}
        self.assertEqual({table["status"] for table in tables.values() if table["needed"]}, {"Detected"})
        self.assertEqual(tables["tickets"]["rows"], len(self.src.rows("SELECT id FROM {tickets}")))
        saved = {entity: table["table"] for entity, table in tables.items()}
        self.addCleanup(conf.set_tables, saved)  # Restored even when an assertion fails.
        tables = {
            table["entity"]: table for table in conf.set_tables({**saved, "groups": "no_such_table", "brands": ""})
        }
        self.assertEqual((tables["groups"]["status"], tables["brands"]["status"]), ("Not found", "Not mapped"))
        self.assertIn("Groups: no table", mapping.blockers())
        # Data with no table has nothing to map, so it never blocks the lock.
        mapping.refresh()
        self.assertEqual(mapping.section_rows()["brands"], [])
        self.assertFalse([blocker for blocker in mapping.blockers() if blocker.startswith("Brands")])
        # Detect keeps a chosen table only while the export has it, as after a change of schema. Otherwise
        # it picks the export's own table again.
        tables = {table["entity"]: table for table in conf.detect_tables()}
        self.assertEqual((tables["groups"]["table"], tables["brands"]["table"]), ("zendesk_groups", "zendesk_brands"))

    def test_2b_a_running_reset_can_be_viewed(self):
        run = frappe.get_doc(
            {
                "doctype": runs.RUN,
                "run_type": "Reset",
                "status": "Running",
                "steps": [{"step": "delete", "target": "HD Ticket", "status": "Running", "ok": 5}],
            }
        ).insert()
        try:
            self.assertEqual(runs.view(run)["steps"][0]["ok"], 5)
        finally:
            frappe.delete_doc(runs.RUN, run.name, force=True)

    def test_3_the_mapping_builds_the_profile_init_builds(self):
        self.map_as_the_dummy_profile()
        built, dummy = mapping.build_profile(), load_profile(DUMMY_PROFILE)
        self.assertEqual(
            {setting: getattr(built, setting) for setting in COMPARED_SETTINGS},
            {setting: getattr(dummy, setting) for setting in COMPARED_SETTINGS},
        )
        self.assertEqual(built.get("attachments", "file_url"), dummy.get("attachments", "file_url"))

    def test_3a_zendesks_own_types_are_known_and_can_be_changed(self):
        self.map_as_the_dummy_profile()
        rows = {row["source"]: (row["value"], row["status"]) for row in mapping.section("zendesk_type")["rows"]}
        self.assertEqual(rows["incident"], ("Incident", "Auto"))
        mapping.save_section("zendesk_type", {"incident": "Problem", "task": mapping.SKIP})
        profile = mapping.build_profile()
        self.assertEqual((profile.type_map["incident"], profile.type_map["task"]), ("Problem", None))
        mapping.save_section("zendesk_type", {"incident": "Incident", "task": "Task"})

    def test_3b_fields_with_values_are_decided_and_new_ones_created_where_chosen(self):
        self.map_as_the_dummy_profile()
        rows = {row["source"]: row for row in mapping.section("custom_fields")["rows"]}
        subcategory = rows["26440354760475"]
        # Another field tickets use. The legacy category has no values in this export, so it needs no decision.
        other = next(
            row
            for row in rows.values()
            if row["required"] and row["source"] not in (subcategory["source"], CATEGORY_FIELD)
        )
        self.assertFalse(rows[LEGACY_COLUMN]["required"])
        # Every field tickets use must be decided. Only fitting custom fields are offered, never Helpdesk's own.
        self.assertTrue(subcategory["required"])
        offered = {choice["name"] for choice in subcategory["choices"]}
        self.assertTrue({"ticket_type", "new:HD Ticket", "skip"} <= offered)
        self.assertNotIn("subject", offered)
        mapping.save_section("custom_fields", {subcategory["source"]: "new:HD Ticket", other["source"]: ""})
        self.assertIn("Ticket custom fields: 1 unresolved", mapping.blockers())
        mapping.save_section("custom_fields", {other["source"]: "skip"})
        mapping.save_section("user_fields", {"amember_link": "new:Contact"})
        profile = mapping.build_profile()
        self.assertEqual(profile.ticket_field_target(subcategory["source"]), "zendesk_payout_subcategory")
        self.assertEqual(profile.contact_fields, {"amember_link": "zendesk_amember_link"})
        created = {field["fieldname"]: field for field in profile.get("create_fields")}
        self.assertEqual(created["zendesk_payout_subcategory"]["fieldtype"], "Select")
        options = created["zendesk_payout_subcategory"]["options"].split("\n")
        self.assertIn("Payout Delay", options)
        # Blank first, so a ticket raised in Helpdesk starts with no value instead of the first label.
        self.assertEqual(options[0], "")
        self.assertEqual(created["zendesk_amember_link"]["doctype"], "Contact")

    def test_4_a_changed_row_is_the_users_and_unresolved_rows_block_the_lock(self):
        self.map_as_the_dummy_profile()
        tickets = {row["source"]: row for row in mapping.section("tickets")["rows"]}
        self.assertEqual(tickets["subject"]["status"], "Auto")
        # A required column mapped to nothing is unresolved, and the mapping cannot be locked.
        mapping.save_section("tickets", {"requester_id": ""})
        self.assertIn("Tickets: 1 unresolved", mapping.blockers())
        with self.assertRaises(conf.ConnectorError):
            mapping.lock()
        # A row the user maps keeps their value through a refresh.
        mapping.save_section("tickets", {"requester_id": "submitter_id"})
        mapping.refresh()
        row = next(row for row in mapping.section("tickets")["rows"] if row["source"] == "requester_id")
        self.assertEqual((row["value"], row["status"]), ("submitter_id", "Mapped"))
        mapping.save_section("tickets", {"requester_id": "requester_id"})
        with self.assertRaisesRegex(conf.ConnectorError, "Only one drop-down"):
            mapping.save_section("custom_fields", {"26440354760475": "ticket_type"})
        # Once locked, nothing changes until it is unlocked.
        mapping.lock()
        with self.assertRaises(conf.ConnectorError):
            mapping.save_section("tickets", {"subject": ""})
        mapping.unlock()

    def baseline(self):
        path = baseline_path()
        if not os.path.exists(path):
            self.skipTest("no baseline for this target")
        with open(path) as baseline_file:
            return json.load(baseline_file)

    def run_through_the_connector(self, baseline=None) -> dict:
        """Plan, approve and run as the page does, with the job run in place.

        With a baseline, the site must match it.
        """
        self.map_as_the_dummy_profile()
        mapping.lock()
        reset_ticket_sequence()
        jobs = []
        with patch.object(
            frappe, "enqueue", side_effect=lambda method, **job_kwargs: jobs.append((method, job_kwargs))
        ):
            run = runs.make_plan()
            self.assertFalse(run["plan"]["collisions"])
            with self.assertRaisesRegex(conf.ConnectorError, "Approve the plan first"):
                runs.start(run["name"])
            runs.approve(run["name"])
            runs.start(run["name"])
        # Only the job's own writes take the deterministic names the baseline was recorded with.
        with deterministic_names():
            for method, job_kwargs in jobs:
                run_inline(method, **job_kwargs)
        if baseline:
            actual = fingerprint(self.src, baseline["volatile"])
            self.assertEqual(differences(baseline["doctypes"], actual), {})
        done = runs.view(frappe.get_doc(runs.RUN, run["name"]))
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertTrue(done["reconciliation"]["ok"])
        self.assertEqual({step["status"] for step in done["steps"]}, {"Succeeded"})
        tickets = next(step for step in done["steps"] if step["step"] == "tickets")
        self.assertEqual(tickets["ok"], tickets["planned"])
        self.assertIn("Reconciliation: clean", runs.report(run["name"]))
        return done

    def test_4b_a_mapped_column_the_table_no_longer_has_is_dropped(self):
        self.map_as_the_dummy_profile()
        doc = frappe.get_doc(mapping.MAPPING, "tickets")
        next(row for row in doc.rows if row.source == "subject").update({"value": "title", "status": "Mapped"})
        doc.save()  # Mapped for an export whose table had "title".
        mapping.refresh()
        row = next(row for row in mapping.section_rows()["tickets"] if row.source == "subject")
        self.assertEqual((row.value, row.status), ("subject", "Auto"))

    def test_5_a_run_through_the_connector_writes_what_the_command_line_writes(self):
        baseline = self.baseline()
        clean_all(self.src)
        self.run_through_the_connector(baseline)
        # A second plan after the run creates nothing.
        plan = runs.make_plan()["plan"]
        self.assertEqual(
            {doctype: counts["create"] for doctype, counts in plan["doctypes"].items() if counts["create"]}, {}
        )
        mapping.unlock()

    def test_6_reset_removes_what_the_run_wrote_and_the_site_migrates_again(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.load_state import checkpoints

        migrated = frappe.get_all(runs.RUN, {"run_type": "Migration", "status": "Succeeded"}, pluck="name")
        if not set(migrated) - self.runs_before:
            # No run of this class migrated the site, as when this test runs alone, so it migrates it first.
            clean_all(self.src)
            self.run_through_the_connector()
            mapping.unlock()
        # Helpdesk's own teams stay. Billing shares its name with a Zendesk group.
        own_teams = frappe.get_all("HD Team", {"name": ["in", ["Billing", "Product Experts"]]}, pluck="name")
        # An export agent who is a System Manager on the site is kept. Pick one outside those teams, so the
        # teams end up empty.
        in_own = set(frappe.get_all("HD Team Member", {"parent": ["in", own_teams or [""]]}, pluck="user"))
        manager = next(user for user in sorted(self.src.agent_users) if user not in in_own)
        frappe.get_doc("User", manager).add_roles("System Manager")
        frappe.db.commit()
        with self.assertRaisesRegex(conf.ConnectorError, "Type the site's name"):
            reset.start("not-this-site")
        with patch.object(frappe, "enqueue", side_effect=run_inline):
            reset.start(frappe.local.site)
        done = runs.view(runs.latest("Reset"))
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertFalse(done.get("error"))  # A reset that succeeded has no error; who was kept is in its timeline.
        self.assertIn(f"Kept: {manager}.", [entry["content"] for entry in done["timeline"]])
        self.assertTrue(frappe.db.exists("User", manager))
        self.assertTrue(any(step["target"] == "HD Ticket" and step["ok"] for step in done["steps"]))

        ticket_ids = [str(row["id"]) for row in self.src.rows("SELECT id FROM {tickets}")]
        left = {
            "HD Ticket": frappe.db.count("HD Ticket", {"name": ["in", ticket_ids]}),
            "Communication": frappe.db.count(
                "Communication", {"reference_doctype": "HD Ticket", "reference_name": ["in", ticket_ids]}
            ),
            "HD Customer": frappe.db.count("HD Customer", {"email_id": ["in", list(self.src.customer_users)]}),
            "HD Agent": frappe.db.count("HD Agent", {"user": ["in", sorted(set(self.src.agent_users) - {manager})]}),
            "HD View": frappe.db.count(
                "HD View", {"name": ["in", [str(row["id"]) for row in self.src.rows("SELECT id FROM {views}")]]}
            ),
        }
        self.assertEqual({doctype: rows for doctype, rows in left.items() if rows}, {})
        self.assertEqual(
            sorted(frappe.get_all("HD Team", {"name": ["in", own_teams or [""]]}, pluck="name")), sorted(own_teams)
        )
        self.assertEqual(checkpoints("tickets|"), [])

        # The test removes the kept manager itself. Then the site migrates again, cleanly.
        for doctype, field in (
            ("Has Role", "parent"),
            ("HD Agent", "user"),
            ("HD Team Member", "user"),
            ("Assignment Rule User", "user"),
            ("Notification Settings", "name"),
            ("User", "name"),
        ):
            frappe.db.delete(doctype, {field: manager})
        frappe.db.commit()
        self.run_through_the_connector()
        mapping.unlock()


class TestApi(UnitTestCase):
    def test_every_method_is_for_system_managers(self):
        from zendesk_to_frappe_helpdesk import api

        frappe.set_user("Guest")
        try:
            for method in ("get_state", "test_connection", "detect_tables", "make_plan", "turn_on_rules"):
                with self.assertRaises(frappe.PermissionError, msg=method):
                    getattr(api, method)()
        finally:
            frappe.set_user("Administrator")

    def test_rules_cannot_be_turned_on_without_helpdesk_essentials(self):
        with patch.object(targets, "extended", return_value=False), self.assertRaises(conf.ConnectorError):
            runs.turn_on_rules()

    def test_sub_intents_are_read_from_key_title_lines(self):
        self.assertEqual(
            mapping.sub_intents("a: Alpha\n\nb:Beta: two\nno colon\n : empty key"), {"a": "Alpha", "b": "Beta: two"}
        )


class TestRowChoices(UnitTestCase):
    def test_a_custom_field_row_without_a_type_has_choices(self):
        from zendesk_to_frappe_helpdesk.connector import mapping

        with patch.object(mapping, "existing_fields", return_value={}):
            choices = mapping.row_choices("custom_fields", frappe._dict(info=None))
        self.assertNotIn("ticket_type", [choice["name"] for choice in choices])


class TestPermissions(UnitTestCase):
    """The page and its API are for System Managers only, including for users who are signed in."""

    def test_every_whitelisted_method_refuses_a_user_who_is_not_a_system_manager(self):
        from zendesk_to_frappe_helpdesk import api

        methods = {
            name: method
            for name, method in vars(api).items()
            if callable(method) and getattr(method, "__module__", None) == api.__name__ and method in frappe.whitelisted
        }
        self.assertGreater(len(methods), 20)
        refused, reached = [], []
        # The connector's modules are replaced, so a method without the guard reaches a mock rather than the site.
        with (
            patch.object(api, "conf"),
            patch.object(api, "mapping"),
            patch.object(api, "runs"),
            patch.object(api, "jobs"),
            patch.object(api, "pull"),
            patch.object(api, "reset"),
            patch.object(frappe, "get_roles", return_value=["All", "Desk User", "Agent"]),
        ):
            frappe.set_user("agent-without-manager@example.com")
            try:
                for name, method in methods.items():
                    arguments = {
                        parameter.name: "x"
                        for parameter in inspect.signature(method).parameters.values()
                        if parameter.default is inspect.Parameter.empty
                    }
                    try:
                        method(**arguments)
                    except frappe.PermissionError:
                        refused.append(name)
                    except Exception:  # Got past the guard, then failed on the made-up arguments.
                        reached.append(name)
            finally:
                frappe.set_user("Administrator")
        self.assertEqual(reached, [])  # Every method refuses before it does anything.
        self.assertEqual(sorted(refused), sorted(methods))

    def test_the_app_is_listed_only_for_system_managers(self):
        from zendesk_to_frappe_helpdesk.api import has_app_permission

        with patch.object(frappe, "get_roles", return_value=["All", "Agent"]):
            self.assertFalse(has_app_permission())
        with patch.object(frappe, "get_roles", return_value=["All", "System Manager"]):
            self.assertTrue(has_app_permission())

    def test_the_page_sends_guests_to_the_login_and_refuses_other_users(self):
        from zendesk_to_frappe_helpdesk.www import zendesk_migration as page

        try:
            frappe.set_user("Guest")
            with self.assertRaises(frappe.Redirect):
                page.get_context(frappe._dict())
            self.assertEqual(frappe.local.flags.redirect_location, "/login?redirect-to=/zendesk_migration")

            frappe.set_user("agent-without-manager@example.com")
            with (
                patch.object(frappe, "get_roles", return_value=["All", "Agent"]),
                self.assertRaises(frappe.PermissionError),
            ):
                page.get_context(frappe._dict())

            frappe.set_user("manager@example.com")
            context = frappe._dict()
            with (
                patch.object(frappe, "get_roles", return_value=["All", "System Manager"]),
                patch("frappe.sessions.get_csrf_token", return_value="token"),
            ):
                page.get_context(context)
            self.assertEqual(context.boot, {"csrf_token": "token", "site_name": frappe.local.site})
        finally:
            frappe.local.flags.redirect_location = None
            frappe.set_user("Administrator")


class TestResetTickets(UnitTestCase):
    """A reset deletes a page of tickets with their notes, which are core Comments among Frappe's own."""

    def test_notes_go_first_by_their_type_and_their_files_follow_them(self):
        def get_all(doctype, filters=None, *args, **kwargs):
            if doctype == "Communication":
                return ["c1"]
            if doctype == "Comment":
                return ["n1"] if filters.get("comment_type") == "Comment" else []
            return []  # No File has a content hash.

        note = MagicMock()
        order = MagicMock()
        with (
            patch.object(reset, "frappe") as frappe_module,
            patch.object(reset, "delete_in") as delete_in,
            patch.object(targets, "extended", return_value=False),
        ):
            frappe_module.get_all.side_effect = get_all
            order.attach_mock(delete_in, "delete_in")
            order.attach_mock(frappe_module.db.delete, "db_delete")
            reset.delete_tickets(["9001"], note)
        notes_query = call(
            "Comment",
            {"reference_doctype": "HD Ticket", "comment_type": "Comment", "reference_name": ["in", ["9001"]]},
            pluck="name",
        )
        self.assertIn(notes_query, frappe_module.get_all.call_args_list)
        # The notes' Files go before the notes, so a reset paused in between still finds them, and the notes are
        # counted before Frappe's timeline entries on the ticket, which include them.
        steps = order.mock_calls
        note_files = steps.index(
            call.db_delete("File", {"attached_to_doctype": "Comment", "attached_to_name": ["in", ["n1"]]})
        )
        notes = steps.index(call.delete_in("Comment", "name", ["n1"], note))
        timeline = steps.index(
            call.db_delete("Comment", {"reference_doctype": "HD Ticket", "reference_name": ["in", ["9001"]]})
        )
        self.assertLess(note_files, notes)
        self.assertLess(notes, timeline)
        self.assertEqual(delete_in.call_args_list[-1], call("HD Ticket", "name", ["9001"], note))
        deleted = frappe_module.db.delete.call_args_list
        self.assertIn(call("File", {"attached_to_doctype": "Comment", "attached_to_name": ["in", ["n1"]]}), deleted)
        self.assertIn(call("Comment", {"reference_doctype": "HD Ticket", "reference_name": ["in", ["9001"]]}), deleted)
        self.assertNotIn("HD Ticket Comment", str(frappe_module.mock_calls) + str(delete_in.call_args_list))


class FakeSettings:
    """The Settings document as save reads it: values by name, and a count of saves."""

    def __init__(self, **values):
        self.values, self.saved = values, 0

    def set(self, field, value):
        self.values[field] = value

    def __getattr__(self, field):
        return self.values.get(field)

    def save(self):
        self.saved += 1


class TestSaveSettings(UnitTestCase):
    def save(self, doc, values):
        with patch.object(conf, "settings", return_value=doc), patch.object(conf, "read", return_value={"read": 1}):
            return conf.save(values)

    def test_the_batch_size_stays_within_its_limits_and_only_the_editable_fields_are_taken(self):
        for refused in (conf.MIN_BATCH - 1, conf.MAX_BATCH + 1, "24"):
            doc = FakeSettings()
            with self.subTest(refused), self.assertRaisesRegex(conf.ConnectorError, "between 25 and 2000"):
                self.save(doc, {"batch_size": refused})
            self.assertEqual(doc.saved, 0, refused)
        for accepted in (conf.MIN_BATCH, conf.MAX_BATCH):
            doc = FakeSettings()
            self.assertEqual(self.save(doc, {"batch_size": accepted}), {"read": 1})
            self.assertEqual((doc.values["batch_size"], doc.saved), (accepted, 1))

        doc = FakeSettings(password="stored", zendesk_token="stored-token")
        self.save(doc, {"password": "", "zendesk_token": "new", "host": "", "mapping_locked": 0, "name": "other"})
        self.assertEqual((doc.values["password"], doc.values["zendesk_token"]), ("stored", "new"))
        self.assertEqual(doc.values["host"], "")  # Only a secret is kept when left empty.
        self.assertNotIn("mapping_locked", doc.values)  # The page cannot unlock the mapping through this call.
        self.assertNotIn("name", doc.values)

    def test_saving_a_batch_size_that_is_not_a_number_is_refused_not_a_server_error(self):
        doc = FakeSettings()
        with self.assertRaises(conf.ConnectorError):
            self.save(doc, {"batch_size": "many"})
        self.assertEqual(doc.saved, 0)

    def test_the_source_and_mode_stay_while_a_run_is_in_progress(self):
        from zendesk_to_frappe_helpdesk.connector import jobs

        for busy, saved in ((True, 0), (False, 1)):
            doc = FakeSettings(source="Zendesk account", migration_mode="Pull first, then migrate")
            with self.subTest(busy=busy), patch.object(jobs, "busy", return_value=busy):
                if busy:
                    with self.assertRaisesRegex(conf.ConnectorError, "in progress"):
                        self.save(doc, {"migration_mode": "Pull and migrate together"})
                else:
                    self.save(doc, {"migration_mode": "Pull and migrate together"})
                self.assertEqual(doc.saved, saved)
        doc = FakeSettings(source="Zendesk account")
        with patch.object(jobs, "busy", return_value=True):
            self.save(doc, {"source": "Zendesk account", "batch_size": 200})  # Nothing switched: saved.
        self.assertEqual(doc.saved, 1)

    def test_the_schema_is_a_plain_name_as_it_goes_into_the_connections_options(self):
        for refused in ("public -c default_transaction_read_only=off", "a;b", "1abc"):
            doc = FakeSettings()
            with self.subTest(refused), self.assertRaisesRegex(conf.ConnectorError, "plain name"):
                self.save(doc, {"schema": refused})
            self.assertEqual(doc.saved, 0)
        doc = FakeSettings()
        self.save(doc, {"schema": "zendesk_export"})
        self.assertEqual(doc.saved, 1)
