"""Client profiles and the target.

Covers the profile loader and schema, code free of client data and of any client's name, frappe_helpdesk_essentials
detection, and the baseline. A full migration with the dummy profile must write what it wrote when the
baseline was recorded.
"""

import json
import os
import re
import tempfile
from unittest.mock import patch

import frappe
import yaml
from frappe.tests import UnitTestCase

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import (
    PROFILES_DIR,
    ProfileError,
    active_profile,
    load_profile,
    profile_from_data,
    use_profile,
)

from .fingerprint import baseline_path, differences, migrate_and_fingerprint
from .utils import DUMMY_PROFILE, StepTestCase

FILE_URL = "/private/files/zendesk/{id}/{file_name}"
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPO_DIR = os.path.dirname(APP_DIR)
FIXTURES_DIR = os.path.join(APP_DIR, "tests", "fixtures")
DUMMY = load_profile(DUMMY_PROFILE)


def write_profile(data) -> str:
    handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
    with handle:
        yaml.safe_dump(data, handle)
    return handle.name


def app_files(include_tests=True):
    """Every text file the app ships: code, profiles, README and tests.

    The fixtures generated from the dummy export are left out.
    """
    yield from (os.path.join(REPO_DIR, name) for name in ("README.md", "pyproject.toml", "config.toml.sample"))
    for folder, dirs, files in os.walk(APP_DIR):
        dirs[:] = [
            subfolder
            for subfolder in dirs
            if subfolder != "__pycache__" and os.path.join(folder, subfolder) != FIXTURES_DIR
        ]
        if not include_tests and os.path.basename(folder) == "tests":
            continue
        for name in files:
            if name.endswith((".py", ".yaml", ".json", ".md", ".txt", ".toml")):
                yield os.path.join(folder, name)


# Zendesk's statuses as default.yaml maps them, with the category each belongs to.
STATUS_MAP = {
    "new": ("New", "Open"),
    "open": ("Open", "Open"),
    "pending": ("Pending", "Paused"),
    "hold": ("Hold", "Paused"),
    "solved": ("Solved", "Resolved"),
    "closed": ("Closed", "Resolved"),
}


class TestProfileLoading(UnitTestCase):
    def tearDown(self):
        use_profile(DUMMY)

    def test_only_the_defaults_ship_and_a_profile_is_laid_over_them(self):
        self.assertEqual(sorted(name for name in os.listdir(PROFILES_DIR) if name.endswith(".yaml")), ["default.yaml"])
        default = load_profile("default")
        self.assertEqual((default.name, DUMMY.name), ("default", "dummy"))
        # A mapping the profile does not set comes from the defaults. One it sets is merged key by key.
        self.assertEqual(DUMMY.get("users", "unknown_author"), "Administrator")
        self.assertEqual(DUMMY.get("teams", "assignment_rule"), default.get("teams", "assignment_rule"))
        self.assertEqual(DUMMY.get("attachments", "file_url"), FILE_URL)
        # A list replaces the default's.
        self.assertEqual(DUMMY.skip_conditions[0], "current_via_id")
        self.assertGreater(len(DUMMY.skip_conditions), 1)

    def test_a_profile_is_found_by_name_or_path(self):
        path = write_profile({"name": "acme", "users": {"unknown_author": "support@acme.test"}})
        try:
            acme = load_profile(path)
        finally:
            os.remove(path)
        self.assertEqual((acme.name, acme.path, acme.unknown_author), ("acme", path, "support@acme.test"))
        self.assertEqual(load_profile("default").path, os.path.join(PROFILES_DIR, "default.yaml"))
        with self.assertRaisesRegex(ProfileError, "Profiles in the app: default"):
            load_profile("nobody")

    def test_the_configured_profile_is_used_when_none_is_given(self):
        target = "zendesk_to_frappe_helpdesk.zendesk_migration.utils.read_config"
        with patch(target, return_value={"migration": {"profile": DUMMY_PROFILE}}):
            self.assertEqual(load_profile().name, "dummy")
        with patch(target, return_value={}):
            self.assertEqual(load_profile().name, "default")

    def test_schema_mistakes_are_reported_with_their_path(self):
        cases = {
            "colour: blue": "colour: unknown key",
            "tickets: {on_collision: overwrite}": "tickets.on_collision: 'overwrite' is not one of",
            "statuses: {custom: {'12': closedish}}": "statuses.custom.12: 'closedish' is not one of",
            "statuses: {custom: {abc: open}}": "statuses.custom.abc (key): 'abc' does not match",
            "ai: {intents: intent__one}": "ai.intents: expected array",
            "teams: {assignment_rule: {priority: -1}}": "teams.assignment_rule.priority: -1 is below 0",
            "teams: {assignment_rule: {days: [Funday]}}": "teams.assignment_rule.days[0]: 'Funday' is not one of",
            "create_fields: [{doctype: HD Ticket, fieldname: zendesk_x, fieldtype: Data}]": (
                "create_fields[0]: label is required"
            ),
        }
        for text, expected in cases.items():
            with self.subTest(text):
                handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False)
                with handle:
                    handle.write(text)
                try:
                    with self.assertRaises(ProfileError) as raised:
                        load_profile(handle.name)
                finally:
                    os.remove(handle.name)
                self.assertIn(expected, str(raised.exception))

    def test_unquoted_id_keys_read_as_strings(self):
        path = write_profile({"statuses": {"custom": {12531289: "pending"}}, "ticket_fields": {"category": 777}})
        try:
            profile = load_profile(path)
        finally:
            os.remove(path)
        self.assertEqual(profile.status_map["12531289"], STATUS_MAP["pending"])
        self.assertEqual(profile.category_field, "777")


class TestProfileSettings(UnitTestCase):
    def test_custom_statuses_map_like_their_standard_status(self):
        default = load_profile("default")
        self.assertEqual(default.status_map, STATUS_MAP)
        for status_id, standard in DUMMY.get("statuses", "custom").items():
            self.assertEqual(DUMMY.status_map[status_id], STATUS_MAP[standard])
        solved = next(
            status_id for status_id, standard in DUMMY.get("statuses", "custom").items() if standard == "solved"
        )
        # The range follows Zendesk's order, not the site's, because Helpdesk ranks its stock Closed before Solved.
        self.assertEqual(DUMMY.status_range("less_than", solved), ["New", "Open", "Pending", "Hold"])
        self.assertEqual(DUMMY.status_range("greater_than_equal", "solved"), ["Solved", "Closed"])
        self.assertEqual(DUMMY.status_range("less_than", "new"), [])

    def test_default_assignment_rule_is_the_one_helpdesk_makes_for_a_team(self):
        from helpdesk.helpdesk.doctype.hd_team.hd_team import HDTeam

        rule = load_profile("default").assignment_rule("Sales")
        condition, condition_json = HDTeam.assign_condition(None, "Sales")
        self.assertEqual((rule["condition"], rule["condition_json"]), (condition, condition_json))
        self.assertEqual(rule["name"], "Sales - Support Rotation")
        long_rule = load_profile("default").assignment_rule("T" * 140)
        self.assertEqual((len(long_rule["name"]), long_rule["name"][-20:]), (140, "TT - Support Rotation"[-20:]))
        self.assertIn("T" * 140, long_rule["condition"])

    def test_attachment_settings(self):
        default = load_profile("default")
        self.assertEqual(default.attachment_url_prefixes, ())
        hosts = DUMMY.get("zendesk", "hosts")
        self.assertEqual(DUMMY.attachment_url_prefixes, tuple(f"https://{host}/attachments/" for host in hosts))
        self.assertEqual(DUMMY.attachment_url(42, "a.png"), "/private/files/zendesk/42/a.png")
        self.assertEqual(len(DUMMY.attachment_file_names), 171)
        self.assertEqual(default.attachment_file_names, {})

    def test_ticket_field_targets(self):
        category = DUMMY.category_field
        self.assertEqual(DUMMY.ticket_field_target(category), "ticket_type")
        self.assertIsNone(DUMMY.ticket_field_target("1"))  # Field 1 is not migrated.
        self.assertIsNone(load_profile("default").ticket_field_target(category))
        mapped = profile_from_data({"name": "t", "ticket_fields": {"fields": {"20": "custom_region"}}}, "test")
        self.assertEqual(mapped.ticket_field_target(20), "custom_region")


class TestCodeHoldsNoClientData(UnitTestCase):
    """Every client value comes from the client's profile, never from the code."""

    def client_values(self) -> set[str]:
        with open(DUMMY_PROFILE) as profile_file:
            dummy = yaml.safe_load(profile_file)
        values = set()

        def walk(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    values.add(str(key))
                    walk(value)
            elif isinstance(node, list):
                for item in node:
                    walk(item)
            elif node is not None:
                values.add(str(node))

        for section in ("zendesk", "statuses", "ticket_fields", "views", "ai"):
            walk(dummy.get(section) or {})
        walk(dummy["attachments"]["file_names"])
        values.update(set(dummy["rules"]["skip_conditions"]) - {"current_via_id"})
        generic = {"custom", "hosts", "category", "subcategories", "custom_columns", "intents", "sub_intents"}
        generic |= {"file_names", "ticket_type", "open", "pending", "solved", "payout", "other"}
        return {value for value in values - generic if len(value) > 3}

    def test_no_client_value_appears_in_the_code(self):
        values = self.client_values()
        self.assertGreater(len(values), 450)
        pattern = re.compile("|".join(re.escape(value) for value in sorted(values, key=len, reverse=True)))
        found = {}
        for path in app_files(include_tests=False):
            with open(path) as app_file:
                hits = set(pattern.findall(app_file.read()))
            if hits:
                found[os.path.relpath(path, REPO_DIR)] = sorted(hits)[:10]
        self.assertEqual(found, {})

    def test_no_client_is_named_anywhere(self):
        """The migrator is general purpose, so no client's name appears in its code, profiles, README or tests."""
        name = "".join(("a", "p", "e", "x"))  # Spelled out, so this file does not match itself.
        found = {}
        for path in app_files():
            with open(path) as app_file:
                lines = [number for number, line in enumerate(app_file, start=1) if name in line.lower()]
            if lines:
                found[os.path.relpath(path, REPO_DIR)] = lines[:10]
        self.assertEqual(found, {})


class TestTargets(UnitTestCase):
    """Target detection: stock Helpdesk, with or without frappe_helpdesk_essentials."""

    def tearDown(self):
        targets.reset()

    def test_detection_with_and_without_the_app(self):
        for apps, extended in ((["frappe", "helpdesk"], False), (["frappe", "helpdesk", targets.APP], True)):
            targets.reset()
            with patch.object(frappe, "get_installed_apps", return_value=apps):
                self.assertEqual(targets.extended(), extended)
                skipped = targets.skipped_features()
            self.assertEqual(bool(skipped), not extended)
            self.assertTrue(all(item.endswith(targets.SKIP_REASON) for item in skipped))

    def test_each_site_is_checked_on_its_own(self):
        # One web or worker process serves many sites: the first site's answer must not stand for the next's.
        site = frappe.local.site
        try:
            for name, apps, extended in (("stock.test", ["helpdesk"], False), ("hdx.test", [targets.APP], True)):
                frappe.local.site = name
                with patch.object(frappe, "get_installed_apps", return_value=apps):
                    self.assertEqual(targets.extended(), extended, name)
            frappe.local.site = "stock.test"
            self.assertFalse(targets.extended())
        finally:
            frappe.local.site = site

    def test_the_apps_names_live_only_in_targets(self):
        pattern = re.compile(r'"HDX |\bhdx_')
        found = {}
        for path in app_files():
            if path.endswith(("targets.py", ".md")) or os.path.abspath(path) == os.path.abspath(__file__):
                continue
            with open(path) as app_file:
                hits = pattern.findall(app_file.read())
            if hits:
                found[os.path.relpath(path, REPO_DIR)] = hits[:5]
        self.assertEqual(found, {})

    def test_the_migrator_requires_only_helpdesk(self):
        from zendesk_to_frappe_helpdesk import hooks

        self.assertEqual(hooks.required_apps, ["helpdesk"])


class TestProfileReachesEveryProcess(UnitTestCase):
    def tearDown(self):
        use_profile(DUMMY)

    def test_a_range_job_uses_the_coordinating_runs_profile(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket import parallel

        seen = []

        class FakeMigration:
            def __init__(self, **kwargs):
                seen.append((active_profile().name, "profile" in kwargs))

            def run(self):
                pass

        use_profile("default")
        with patch("zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate.TicketMigration", FakeMigration):
            parallel.run_range(profile=DUMMY_PROFILE, id_from=1, id_to=2)
        self.assertEqual(seen, [("dummy", False)])

    def test_cli_takes_a_profile_and_shows_it(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.cli import migrate_zendesk

        self.assertIn("--profile", [opt for param in migrate_zendesk.params for opt in param.opts])
        self.assertIn("profile", migrate_zendesk.commands)


class TestTicketStepReadsTheProfile(UnitTestCase):
    def test_cli_options_win_over_the_profile(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import TicketMigration

        path = write_profile({"tickets": {"on_collision": "skip"}, "users": {"unknown_assignee": "administrator"}})
        try:
            acme = load_profile(path)
        finally:
            os.remove(path)
        self.assertEqual(TicketMigration.resolve_policies(acme, None, None), ("skip", "administrator"))
        self.assertEqual(TicketMigration.resolve_policies(acme, "stop", "unassigned"), ("stop", "unassigned"))

    def test_without_a_file_url_tickets_leave_attachments_to_the_copy_step(self):
        """Without attachments.file_url the ticket step writes no File rows, and the attachments step copies them."""
        from .test_logic import ticket_migration

        comment = {
            "id": 301,
            "public": True,
            "author_id": 2,
            "created_at": "2026-01-01T09:00:00Z",
            "attachments": [{"id": 9001, "file_name": "a.pdf", "size": 10}],
        }
        copied, _ = ticket_migration(profile=load_profile("default")).build_communications([comment], 7, "S", [])
        linked, _ = ticket_migration().build_communications([comment], 7, "S", [])
        self.assertEqual((len(copied["File"]), len(linked["File"])), (0, 1))

    def test_range_jobs_are_given_the_profile(self):
        from .test_logic import ticket_migration

        migration = ticket_migration(collection_name="t", limit=100, restart=False)
        for name in (
            "ticket_fields_collection_name user_collection_name ticket_comment_collection_name "
            "ticket_matrix_collection_name group_collection_name ticket_score_collection_name "
            "ticket_notification_collection_name"
        ).split():
            setattr(migration, name, name)
        self.assertEqual(migration.range_kwargs(1, 9)["profile"], DUMMY.path)

    def test_inline_images_come_only_from_the_accounts_hosts(self):
        from .test_logic import ticket_migration

        primary, custom = DUMMY.attachment_url_prefixes
        uploaded = []
        migration = ticket_migration(save_files_from_url=True)
        migration.upload_attachment_from_url = lambda url, **kwargs: uploaded.append(url)
        urls = [
            f"{primary}token/a/?name=a.png",
            f"{custom}token/b/?name=b.png",
            "https://elsewhere.test/attachments/token/c/?name=c.png",
        ]
        with patch("zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate.db"):
            migration.save_url_attachments({"9": ("1", urls)})
        self.assertEqual(uploaded, [urls[0], primary + "token/b/?name=b.png"])


class TestOtherStepsReadTheProfile(UnitTestCase):
    """Settings the dummy export does not reach.

    No migrated view shows the custom column, and every author is in the users export.
    """

    def tearDown(self):
        use_profile(DUMMY)

    def test_view_custom_column(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import ViewsMigration

        from .test_logic import bare

        column_id, field = next(iter(DUMMY.view_custom_columns.items()))
        column = {"id": int(column_id), "title": "Category"}
        use_profile(DUMMY)
        self.assertEqual(bare(ViewsMigration)._map_column(column)["key"], field)
        use_profile("default")
        self.assertIsNone(bare(ViewsMigration)._map_column(column))

    def test_unknown_author(self):
        from .test_logic import ticket_migration

        path = write_profile({"users": {"unknown_author": "support@acme.test"}})
        try:
            acme = load_profile(path)
        finally:
            os.remove(path)
        self.assertEqual(ticket_migration().get_assignee_name("999"), "Administrator")
        self.assertEqual(ticket_migration(profile=acme).get_assignee_name("999"), "support@acme.test")


class TestDummyProfileBaseline(StepTestCase):
    """Every step on the dummy export with the dummy profile, compared with this target's baseline.

    The baseline is fixtures/dummy_baseline_stock.json, or fixtures/dummy_baseline_extended.json with
    frappe_helpdesk_essentials.
    """

    def test_full_migration_matches_the_baseline(self):
        path = baseline_path()
        if not os.path.exists(path):
            self.skipTest(f"no baseline for this target yet: record {os.path.basename(path)} (tests/fingerprint.py)")
        with open(path) as baseline_file:
            baseline = json.load(baseline_file)
        use_profile(DUMMY_PROFILE)
        errors, actual = migrate_and_fingerprint(self.src, baseline["volatile"])
        self.assertEqual(errors, baseline["errors"])
        self.assertEqual(differences(baseline["doctypes"], actual), {})


class TestProfilePath(UnitTestCase):
    def test_a_relative_path_is_found_from_the_bench_too(self):
        """config.toml gives a path such as "sites/<site>/acme.yaml", while bench runs in the sites folder."""
        import frappe.utils

        from zendesk_to_frappe_helpdesk.zendesk_migration.profile import profile_path

        bench = frappe.utils.get_bench_path()
        relative_path = os.path.join("sites", "apps.txt")
        self.assertEqual(profile_path(relative_path), os.path.join(bench, relative_path))
        self.assertEqual(profile_path("/abs/acme.yaml"), "/abs/acme.yaml")


class TestDefaultProfile(StepTestCase):
    """The same export with only the defaults and a file URL.

    No client mappings or repairs apply, and team rules take Helpdesk's own shape.
    """

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        path = write_profile({"name": "defaults", "attachments": {"file_url": FILE_URL}})
        try:
            use_profile(path)
        finally:
            os.remove(path)
        cls.errors, cls.fingerprint = migrate_and_fingerprint(cls.src)

    @classmethod
    def tearDownClass(cls):
        use_profile(DUMMY_PROFILE)
        super().tearDownClass()

    def test_no_errors_logged(self):
        self.assertEqual(self.errors, 0)

    def test_new_team_rules_take_helpdesks_shape(self):
        rule = frappe.db.get_value(
            "Assignment Rule", "Sales - Support Rotation", ["assign_condition", "assign_condition_json"], as_dict=True
        )
        self.assertEqual(rule.assign_condition, "status == 'Open' and agent_group == 'Sales'")

    def test_no_category_types_or_intents(self):
        self.assertFalse(frappe.db.exists("HD Ticket Type", "Payout"))
        if targets.extended():
            # The profile has no intent list, so only the intents that tickets link to are created.
            used = set(frappe.get_all("HD Ticket", pluck=targets.TRIAGE_FIELDS["intent"], distinct=True)) - {
                None,
                "",
            }
            self.assertEqual(set(frappe.get_all(targets.INTENT, pluck="name")), used)

    def test_attachment_names_are_kept_as_exported(self):
        self.assertTrue(
            frappe.db.exists("File", {"file_name": "image", "file_url": ["like", "%/14747700814107/image"]})
        )
