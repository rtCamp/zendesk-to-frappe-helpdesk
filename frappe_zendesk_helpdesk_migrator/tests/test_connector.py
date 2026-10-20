"""The connector (connector/, behind frappe_zendesk_helpdesk_migrator.api), kept in doctypes: settings,
tables, the mapping and the profile it builds, plan, approval, the run in a background job, and the reset.

The gate: a run through the connector writes exactly what the command line writes (the baseline)."""

import json
import os
from unittest.mock import patch

import frappe
import yaml
from frappe.tests import UnitTestCase

from frappe_zendesk_helpdesk_migrator.connector import mapping, reset, runs
from frappe_zendesk_helpdesk_migrator.connector import settings as conf
from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import load_profile, use_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import read_config

from .fingerprint import baseline_path, clean_all, deterministic_names, differences, fingerprint
from .test_step_tickets import reset_ticket_sequence
from .utils import DUMMY_PROFILE, StepTestCase

ANSWERS_FILE = os.path.join(os.path.dirname(DUMMY_PROFILE), "dummy_answers.yaml")
# What the dummy profile decides that the export does not: the category field, the legacy field views
# show as a column, where attachments are, and the AI sub-intents.
CATEGORY_FIELD = "26440216690203"
LEGACY_COLUMN = "47391813694107"
# Profile settings the migration reads, compared between the connector's profile and the dummy one.
READ = (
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


def enqueue(method, **kwargs):
    """frappe.enqueue for tests: the connector's jobs run in place; the post-load job is not run."""
    if method == "frappe_zendesk_helpdesk_migrator.connector.runs.run_job":
        runs.run_job(kwargs["name"], kwargs["attempt"])
    elif method == "frappe_zendesk_helpdesk_migrator.connector.reset.reset_job":
        reset.reset_job(kwargs["name"], kwargs["attempt"])


class TestConnector(StepTestCase):
    """The whole connector once on the test site; the settings, mapping and runs it found are put back."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.saved_settings = frappe.get_single(conf.SETTINGS).as_dict()
        cls.saved_mapping = [
            frappe.get_doc(mapping.MAPPING, n).as_dict() for n in frappe.get_all(mapping.MAPPING, pluck="name")
        ]
        cls.runs_before = set(frappe.get_all(runs.RUN, pluck="name"))
        if conf.settings().mapping_locked:  # the tests change tables; tearDownClass puts the lock back
            mapping.unlock()
        # From an empty mapping: a row someone set on this site would be kept by every refresh.
        frappe.db.delete(mapping.MAPPING)
        frappe.db.delete("Zendesk Migration Mapping Row")
        with open(ANSWERS_FILE) as f:
            cls.answers = yaml.safe_load(f)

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
        settings.update({f: cls.saved_settings.get(f) for f in conf.EDITABLE if f not in conf.SECRETS})
        settings.update(
            {f: cls.saved_settings.get(f) for f in ("mapping_locked", "mapping_locked_by", "mapping_locked_on")}
        )
        settings.tables = []
        for row in cls.saved_settings.get("tables") or []:
            settings.append("tables", {f: row.get(f) for f in ("entity", "source_table", "row_count", "status")})
        settings.save()
        frappe.db.commit()
        use_profile(DUMMY_PROFILE)
        super().tearDownClass()

    def map_as_the_dummy_profile(self):
        """Tables detected, every section suggested, and the dummy profile's own decisions made."""
        if conf.settings().mapping_locked:
            mapping.unlock()
        conf.detect_tables()
        mapping.refresh()
        # The category is the ticket type; the dummy profile migrates no other ticket or user field.
        fields = {r.source: mapping.SKIP for r in mapping.section_rows()["custom_fields"] if r.required}
        mapping.save_section("custom_fields", {**fields, CATEGORY_FIELD: "ticket_type"})
        mapping.save_section("user_fields", {r.source: mapping.SKIP for r in mapping.section_rows()["user_fields"]})
        mapping.save_section("view_columns", {LEGACY_COLUMN: "ticket_type"})
        conf.save(
            {
                "attachment_file_url": self.answers["attachments.file_url"],
                "sub_intents": "\n".join(f"{k}: {v}" for k, v in self.answers["ai.sub_intents"].items()),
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
        tables = {t["entity"]: t for t in conf.detect_tables()}
        self.assertEqual({t["status"] for t in tables.values() if t["needed"]}, {"Detected"})
        self.assertEqual(tables["tickets"]["rows"], len(self.src.rows("SELECT id FROM {tickets}")))
        saved = {e: t["table"] for e, t in tables.items()}
        tables = {t["entity"]: t for t in conf.set_tables({**saved, "groups": "no_such_table", "brands": ""})}
        self.assertEqual((tables["groups"]["status"], tables["brands"]["status"]), ("Not found", "Not mapped"))
        self.assertIn("Groups: no table", mapping.blockers())
        # Data with no table has nothing to map, so it never blocks the lock.
        mapping.refresh()
        self.assertEqual(mapping.section_rows()["brands"], [])
        self.assertFalse([b for b in mapping.blockers() if b.startswith("Brands")])
        # Detect keeps a chosen table only while the export has it (here: after a change of schema).
        tables = {t["entity"]: t for t in conf.detect_tables()}
        self.assertEqual((tables["groups"]["table"], tables["brands"]["table"]), ("zendesk_groups", "zendesk_brands"))
        conf.set_tables(saved)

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
        self.assertEqual({a: getattr(built, a) for a in READ}, {a: getattr(dummy, a) for a in READ})
        self.assertEqual(built.get("attachments", "file_url"), dummy.get("attachments", "file_url"))

    def test_3a_zendesks_own_types_are_known_and_can_be_changed(self):
        self.map_as_the_dummy_profile()
        rows = {r["source"]: (r["value"], r["status"]) for r in mapping.section("zendesk_type")["rows"]}
        self.assertEqual(rows["incident"], ("Incident", "Auto"))
        mapping.save_section("zendesk_type", {"incident": "Problem", "task": mapping.SKIP})
        profile = mapping.build_profile()
        self.assertEqual((profile.type_map["incident"], profile.type_map["task"]), ("Problem", None))
        mapping.save_section("zendesk_type", {"incident": "Incident", "task": "Task"})

    def test_3b_fields_with_values_are_decided_and_new_ones_created_where_chosen(self):
        self.map_as_the_dummy_profile()
        rows = {r["source"]: r for r in mapping.section("custom_fields")["rows"]}
        subcategory = rows["26440354760475"]
        # Another field tickets use (the legacy category has no values in this export: nothing to decide).
        other = next(
            r for r in rows.values() if r["required"] and r["source"] not in (subcategory["source"], CATEGORY_FIELD)
        )
        self.assertFalse(rows[LEGACY_COLUMN]["required"])
        # Every field tickets use must be decided; only fitting custom fields are offered, never Helpdesk's own.
        self.assertTrue(subcategory["required"])
        offered = {c["name"] for c in subcategory["choices"]}
        self.assertTrue({"ticket_type", "new:HD Ticket", "skip"} <= offered)
        self.assertNotIn("subject", offered)
        mapping.save_section("custom_fields", {subcategory["source"]: "new:HD Ticket", other["source"]: ""})
        self.assertIn("Ticket custom fields: 1 unresolved", mapping.blockers())
        mapping.save_section("custom_fields", {other["source"]: "skip"})
        mapping.save_section("user_fields", {"amember_link": "new:Contact"})
        profile = mapping.build_profile()
        self.assertEqual(profile.ticket_field_target(subcategory["source"]), "zendesk_payout_subcategory")
        self.assertEqual(profile.contact_fields, {"amember_link": "zendesk_amember_link"})
        created = {f["fieldname"]: f for f in profile.get("create_fields")}
        self.assertEqual(created["zendesk_payout_subcategory"]["fieldtype"], "Select")
        self.assertIn("Payout Delay", created["zendesk_payout_subcategory"]["options"].split("\n"))
        self.assertEqual(created["zendesk_amember_link"]["doctype"], "Contact")

    def test_4_a_changed_row_is_the_users_and_unresolved_rows_block_the_lock(self):
        self.map_as_the_dummy_profile()
        tickets = {r["source"]: r for r in mapping.section("tickets")["rows"]}
        self.assertEqual(tickets["subject"]["status"], "Auto")
        # A required column mapped to nothing is unresolved, and the mapping cannot be locked.
        mapping.save_section("tickets", {"requester_id": ""})
        self.assertIn("Tickets: 1 unresolved", mapping.blockers())
        with self.assertRaises(conf.ConnectorError):
            mapping.lock()
        # A row the user maps keeps their value through a refresh.
        mapping.save_section("tickets", {"requester_id": "submitter_id"})
        mapping.refresh()
        row = next(r for r in mapping.section("tickets")["rows"] if r["source"] == "requester_id")
        self.assertEqual((row["value"], row["status"]), ("submitter_id", "Mapped"))
        mapping.save_section("tickets", {"requester_id": "requester_id"})
        with self.assertRaisesRegex(conf.ConnectorError, "Only one drop-down"):
            mapping.save_section("custom_fields", {"26440354760475": "ticket_type"})
        # Locked, nothing changes until unlocked.
        mapping.lock()
        with self.assertRaises(conf.ConnectorError):
            mapping.save_section("tickets", {"subject": ""})
        mapping.unlock()

    def baseline(self):
        path = baseline_path()
        if not os.path.exists(path):
            self.skipTest("no baseline for this target")
        with open(path) as f:
            return json.load(f)

    def run_through_the_connector(self, baseline=None) -> dict:
        """Plan, approve and run as the page does, the job run in place; with a baseline, the site must
        match it."""
        self.map_as_the_dummy_profile()
        mapping.lock()
        reset_ticket_sequence()
        jobs = []
        with patch.object(frappe, "enqueue", side_effect=lambda method, **kw: jobs.append((method, kw))):
            run = runs.make_plan()
            self.assertFalse(run["plan"]["collisions"])
            with self.assertRaisesRegex(conf.ConnectorError, "Approve the plan first"):
                runs.start(run["name"])
            runs.approve(run["name"])
            runs.start(run["name"])
        # Only the job's own writes take the deterministic names the baseline was recorded with.
        with deterministic_names():
            for method, kw in jobs:
                enqueue(method, **kw)
        if baseline:
            actual = fingerprint(self.src, baseline["volatile"])
            self.assertEqual(differences(baseline["doctypes"], actual, baseline["unordered"]), {})
        done = runs.view(frappe.get_doc(runs.RUN, run["name"]))
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertTrue(done["reconciliation"]["ok"])
        self.assertEqual({s["status"] for s in done["steps"]}, {"Succeeded"})
        tickets = next(s for s in done["steps"] if s["step"] == "tickets")
        self.assertEqual(tickets["ok"], tickets["planned"])
        self.assertIn("Reconciliation: clean", runs.report(run["name"]))
        return done

    def test_4b_a_mapped_column_the_table_no_longer_has_is_dropped(self):
        self.map_as_the_dummy_profile()
        doc = frappe.get_doc(mapping.MAPPING, "tickets")
        next(r for r in doc.rows if r.source == "subject").update({"value": "title", "status": "Mapped"})
        doc.save()  # mapped for an export whose table had "title"
        mapping.refresh()
        row = next(r for r in mapping.section_rows()["tickets"] if r.source == "subject")
        self.assertEqual((row.value, row.status), ("subject", "Auto"))

    def test_5_a_run_through_the_connector_writes_what_the_command_line_writes(self):
        baseline = self.baseline()
        clean_all(self.src)
        self.run_through_the_connector(baseline)
        # A second plan after the run creates nothing.
        plan = runs.make_plan()["plan"]
        self.assertEqual({d: c["create"] for d, c in plan["doctypes"].items() if c["create"]}, {})
        mapping.unlock()

    def test_6_reset_removes_what_the_run_wrote_and_the_site_migrates_again(self):
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.load_state import checkpoints

        if not frappe.db.count("HD Ticket"):
            self.skipTest("the run did not happen")
        # Helpdesk's own teams (Billing shares its name with a Zendesk group) stay.
        own_teams = frappe.get_all("HD Team", {"name": ["in", ["Billing", "Product Experts"]]}, pluck="name")
        # An export agent who is a System Manager on the site is kept; one outside those teams, so they empty.
        in_own = set(frappe.get_all("HD Team Member", {"parent": ["in", own_teams or [""]]}, pluck="user"))
        manager = next(u for u in sorted(self.src.agent_users) if u not in in_own)
        frappe.get_doc("User", manager).add_roles("System Manager")
        frappe.db.commit()
        with self.assertRaisesRegex(conf.ConnectorError, "Type the site's name"):
            reset.start("not-this-site")
        with patch.object(frappe, "enqueue", side_effect=enqueue):
            reset.start(frappe.local.site)
        done = runs.view(runs.latest("Reset"))
        self.assertEqual(done["status"], "Succeeded", done.get("error"))
        self.assertEqual(done["error"], f"Kept: {manager}")
        self.assertTrue(frappe.db.exists("User", manager))
        self.assertTrue(any(s["target"] == "HD Ticket" and s["ok"] for s in done["steps"]))

        ticket_ids = [str(r["id"]) for r in self.src.rows("SELECT id FROM {tickets}")]
        left = {
            "HD Ticket": frappe.db.count("HD Ticket", {"name": ["in", ticket_ids]}),
            "Communication": frappe.db.count(
                "Communication", {"reference_doctype": "HD Ticket", "reference_name": ["in", ticket_ids]}
            ),
            "HD Customer": frappe.db.count("HD Customer", {"email_id": ["in", list(self.src.customer_users)]}),
            "HD Agent": frappe.db.count("HD Agent", {"user": ["in", sorted(set(self.src.agent_users) - {manager})]}),
            "HD View": frappe.db.count(
                "HD View", {"name": ["in", [str(r["id"]) for r in self.src.rows("SELECT id FROM {views}")]]}
            ),
        }
        self.assertEqual({d: n for d, n in left.items() if n}, {})
        self.assertEqual(
            sorted(frappe.get_all("HD Team", {"name": ["in", own_teams or [""]]}, pluck="name")), sorted(own_teams)
        )
        self.assertEqual(checkpoints("tickets|"), [])

        # The kept manager is the test's to remove; then the site migrates again, cleanly.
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
        from frappe_zendesk_helpdesk_migrator import api

        frappe.set_user("Guest")
        try:
            for method in ("get_state", "test_connection", "detect_tables", "make_plan", "turn_on_rules"):
                with self.assertRaises(frappe.PermissionError, msg=method):
                    getattr(api, method)()
        finally:
            frappe.set_user("Administrator")

    def test_rules_cannot_be_turned_on_without_helpdesk_extended(self):
        with patch.object(targets, "extended", return_value=False), self.assertRaises(conf.ConnectorError):
            runs.turn_on_rules()

    def test_sub_intents_are_read_from_key_title_lines(self):
        self.assertEqual(
            mapping.sub_intents("a: Alpha\n\nb:Beta: two\nno colon\n : empty key"), {"a": "Alpha", "b": "Beta: two"}
        )
