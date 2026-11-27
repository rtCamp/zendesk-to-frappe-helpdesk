"""Plan and apply, a second run that changes nothing, rules imported disabled, guarded clean commands, and
the reconciliation report.

A second run must be a no-op, and the plan's counts must match what apply writes.
"""

import datetime
import json
from unittest.mock import MagicMock, patch

import click
import frappe
from frappe.tests import UnitTestCase

from zendesk_to_frappe_helpdesk.zendesk_migration import plan as plan_module
from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.base import NOTE
from zendesk_to_frappe_helpdesk.zendesk_migration.plan import (
    PlanError,
    Planner,
    apply,
    approve,
    body_hash,
    build_plan,
    check_applicable,
    counted,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.reconcile import reconcile
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import guard_destructive

from .fingerprint import clean_all, deterministic_names, differences, fingerprint
from .test_step_tickets import reset_ticket_sequence
from .utils import DUMMY_PROFILE, StepTestCase, extended_or_skip


def fake_plan(**overrides):
    plan = {
        "version": plan_module.PLAN_VERSION,
        "site": frappe.local.site,
        "profile": {"name": "dummy", "path": "", "hash": plan_module.profile_hash(plan_module.active_profile())},
        "steps": ["tag"],
        "options": {},
        "source_counts": {"tags": 3},
        "site_counts": {"Tag": 5},
        "doctypes": {"Tag": {"create": 1, "skip": 2}},
        "collisions": [],
        "left_out": {},
    }
    plan.update(overrides)
    return plan


class TestPlanFile(UnitTestCase):
    """An approved plan runs only as approved, for the site, profile, export and data it was made from."""

    def setUp(self):
        use_profile(DUMMY_PROFILE)
        self.site_counts = patch.object(plan_module, "site_counts", return_value={"Tag": 5})
        self.source = patch.object(plan_module, "source_counts", return_value={"tags": 3})
        self.connect = patch.object(plan_module, "connect_source")
        for patcher in (self.site_counts, self.source, self.connect):
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_an_approved_plan_passes(self):
        self.assertIsNone(check_applicable(approve(fake_plan(), "reviewer")))  # A plan that does not fit raises.

    def test_refusals(self):
        approved = approve(fake_plan(), "reviewer")
        edited = {**approved, "doctypes": {"Tag": {"create": 9, "skip": 2}}}
        cases = {
            "not approved": (fake_plan(), "not approved"),
            "edited after approval": (edited, "changed after it was approved"),
            "another site": (approve(fake_plan(site="other.localhost")), "made for other.localhost"),
            "another profile": (
                approve(fake_plan(profile={"name": "x", "path": "x.yaml", "hash": "0"})),
                "profile changed",
            ),
            "site changed": (approve(fake_plan(site_counts={"Tag": 4})), "changed since the plan was made"),
            "export changed": (approve(fake_plan(source_counts={"tags": 2})), "changed since the plan was made"),
        }
        for label, (plan, message) in cases.items():
            with self.subTest(label), self.assertRaisesRegex(PlanError, message):
                check_applicable(plan)

    def test_the_approval_covers_the_whole_plan(self):
        plan = approve(fake_plan(), "reviewer")
        self.assertEqual(plan["approval"]["hash"], body_hash(fake_plan()))
        self.assertNotEqual(body_hash(fake_plan(options={"rules_active": True})), plan["approval"]["hash"])


class TestPlannerCounting(UnitTestCase):
    def test_a_record_two_steps_want_is_created_once(self):
        planner = Planner(conn=None)
        planner.count("User", {"a@x.test", "b@x.test"}, set())  # Agents.
        planner.count("User", {"b@x.test", "c@x.test"}, {"c@x.test"})  # Customers. b is counted already, c exists.
        # Each record is counted once. Skipped means the site already has it.
        self.assertEqual((planner.create["User"], planner.skip["User"]), (2, 1))

    def test_collisions_under_stop_plan_no_ticket_rows(self):
        import datetime

        created = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
        site_tickets = [(7, datetime.datetime(2000, 1, 1))]  # Ticket 7 on the site is a different ticket.
        for on_collision, tickets in (("stop", 0), ("skip", 1)):
            pages = iter([[(7, created), (8, created)], []])
            planner = Planner(conn=None, options={"on_collision": on_collision})
            answers = {"pages": pages}

            def rows(query, params=None, answers=answers):
                if "ORDER BY id LIMIT" in query:
                    return next(answers["pages"])
                if "FILTER (WHERE public)" in query:
                    return [(2, 1, 0, 0)]
                return []

            with (
                patch.object(planner, "rows", rows),
                patch.object(planner, "site_ticket_creations", return_value=dict(site_tickets)),
                patch.object(plan_module, "existing", return_value=set()),
            ):
                planner.plan_tickets()
            with self.subTest(on_collision):
                self.assertEqual(planner.collisions, [7])
                self.assertEqual(planner.create["HD Ticket"], tickets)
                self.assertEqual(planner.create["Communication"], 2 * tickets)

    def test_a_name_the_site_has_in_other_case_is_found(self):
        frappe.get_doc({"doctype": "Tag", "__newname": "Zdtest Café"}).insert(ignore_permissions=True)
        try:
            self.assertEqual(plan_module.existing("Tag", ["ZDTEST CAFE", "zdtest other"]), {"ZDTEST CAFE"})
        finally:
            frappe.db.delete("Tag", "Zdtest Café")

    def test_tags_only_tickets_carry_are_planned(self):
        import datetime

        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import collation_keys

        created = datetime.datetime(2026, 1, 2, tzinfo=datetime.UTC)
        pages = iter([[(9, created)], []])

        def rows(query, params=None):
            if "ORDER BY id LIMIT" in query:
                return next(pages)
            if "FILTER (WHERE public)" in query:
                return [(1, 0, 0, 0)]
            if "jsonb_array_elements_text" in query:
                return [("vip",), ("refund",)]
            return []

        planner = Planner(conn=None, options={"on_collision": "stop"})
        planner.seen["Tag"] = set(collation_keys(["Refund"]).values())  # The tag step counted it in another case.
        with (
            patch.object(planner, "rows", rows),
            patch.object(planner, "site_ticket_creations", return_value={}),
            patch.object(plan_module, "existing", return_value=set()),
        ):
            planner.plan_tickets()
        self.assertEqual((planner.create["Tag"], planner.skip["Tag"]), (1, 0))


class TestDestructiveGuard(UnitTestCase):
    def test_clean_commands_run_only_on_listed_sites(self):
        target = "zendesk_to_frappe_helpdesk.zendesk_migration.utils.read_config"
        with patch(target, return_value={"migration": {"clean_sites": [frappe.local.site]}}):
            guard_destructive()
        for config in ({}, {"migration": {"clean_sites": ["other.localhost"]}}):
            with patch(target, return_value=config), self.assertRaisesRegex(click.UsageError, "clean_sites"):
                guard_destructive()

    def test_every_clean_command_is_guarded_and_asks_for_yes(self):
        import inspect

        from zendesk_to_frappe_helpdesk.zendesk_migration.cli import migrate_zendesk

        cleans = [
            (group, command)
            for group in migrate_zendesk.commands.values()
            if isinstance(group, click.Group)
            for name, command in group.commands.items()
            if name.startswith("clean")
        ]
        self.assertEqual(len(cleans), 9)
        for group, command in cleans:
            with self.subTest(f"{group.name} {command.name}"):
                self.assertIn("--yes", [opt for param in command.params for opt in param.opts])
                self.assertIn("guard_destructive()", inspect.getsource(command.callback.__wrapped__))


class TestPlanApply(StepTestCase):
    """Plan, approve and apply on a clean site, then plan and apply again."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        clean_all(cls.src)
        reset_ticket_sequence()
        cls.plan = build_plan()
        with deterministic_names():
            cls.result = apply(approve(cls.plan, "test"))
        cls.after_first = fingerprint(cls.src)
        cls.second_plan = build_plan()
        with deterministic_names():
            cls.second_result = apply(approve(cls.second_plan, "test"))
        cls.after_second = fingerprint(cls.src)

    def test_apply_writes_what_the_plan_counted(self):
        self.assertEqual(self.result["errors"], 0)
        self.assertEqual(self.result["differences"], {})
        self.assertEqual(self.plan["doctypes"]["HD Ticket"]["create"], self.src.value("SELECT count(*) FROM {tickets}"))
        self.assertGreater(self.plan["doctypes"]["File"]["create"], 1000)

    def test_the_plan_lists_what_it_leaves_out(self):
        left_out = self.plan["left_out"]
        self.assertEqual(len(left_out["agents without an email"]), 2)
        # Views on "my teams", on a specific organization, and on hours since solved without frappe_helpdesk_essentials.
        self.assertEqual(len(left_out["views for manual review"]), 2 if targets.extended() else 3)
        self.assertEqual(len(left_out["end users without an email"]), 3)

    def test_second_plan_creates_nothing(self):
        creates = {
            doctype: counts["create"] for doctype, counts in self.second_plan["doctypes"].items() if counts["create"]
        }
        self.assertEqual(creates, {})

    def test_second_run_is_a_no_op(self):
        self.assertEqual(self.second_result["errors"], 0)
        self.assertEqual(
            {doctype: row_count for doctype, row_count in self.second_result["written"].items() if row_count}, {}
        )
        self.assertEqual(differences(self.after_first, self.after_second), {})

    def test_macros_are_named_after_their_zendesk_id(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import macro_name

        extended_or_skip()
        ids = [str(macro["id"]) for macro in self.src.rows("SELECT id FROM {macros}")]
        self.assertEqual(
            frappe.db.count(targets.MACRO, {"name": ["in", [macro_name(zendesk_id) for zendesk_id in ids]]}), len(ids)
        )

    def test_rules_are_imported_disabled(self):
        extended_or_skip()
        disabled = targets.RULE_FIELDS["disabled"]
        self.assertEqual(frappe.db.count(targets.TRIGGER, {disabled: 0}), 0)
        self.assertEqual(frappe.db.count(targets.AUTOMATION, {disabled: 0}), 0)

    def test_features_without_helpdesk_essentials_are_listed(self):
        targets.reset()
        if targets.extended():
            self.skipTest("frappe_helpdesk_essentials is installed on this site")
        skipped = self.plan["left_out"][f"skipped without {targets.TITLE}"]
        for feature in ("trigger categories", "triggers", "automations", "macros", "AI triage fields"):
            self.assertTrue(any(feature in item for item in skipped), feature)
        self.assertTrue(all(targets.SKIP_REASON in item for item in skipped))
        restricted = [
            section
            for section in self.plan["left_out"]
            if section.startswith("views imported without their team restriction")
        ]
        self.assertTrue(restricted)
        self.assertEqual(reconcile(sample=1)["skipped_features"], targets.skipped_features())

    def test_reconciliation_finds_everything(self):
        report = reconcile(sample=40)
        self.assertEqual(report["missing"], {})
        self.assertEqual(report["samples"]["tickets"]["mismatches"], [])
        self.assertEqual(report["samples"]["customers"]["mismatches"], [])
        self.assertTrue(report["ok"])
        self.assertEqual(report["samples"]["tickets"]["checked"], 40)

    def test_an_old_plan_is_refused(self):
        with self.assertRaisesRegex(PlanError, "changed since the plan was made"):
            check_applicable(approve(self.plan, "test"))

    def test_counted_doctypes_cover_the_plan(self):
        self.assertLessEqual(set(self.plan["doctypes"]), set(counted()))
        json.dumps(self.plan, default=str)  # The plan file is plain JSON.


class TestActivateRules(StepTestCase):
    def test_activate_turns_on_what_zendesk_has_active(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import (
            AutomationMigration,
            activate_automations,
        )
        from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import (
            TriggerMigration,
            activate_triggers,
        )

        extended_or_skip()
        disabled = targets.RULE_FIELDS["disabled"]
        for doctype, migration, activate, table in (
            (targets.TRIGGER, TriggerMigration, activate_triggers, "{triggers}"),
            (targets.AUTOMATION, AutomationMigration, activate_automations, "{automations}"),
        ):
            if not frappe.db.count(doctype):
                self.run_step(migration)
            frappe.db.sql(f"UPDATE `tab{doctype}` SET `{disabled}` = 1")  # nosemgrep
            names = activate(migration())
            active = {str(rule["id"]) for rule in self.src.rows(f"SELECT id FROM {table} WHERE active")}
            self.assertEqual(set(names), active & set(frappe.get_all(doctype, pluck="name")))
            enabled = set(frappe.get_all(doctype, {disabled: 0}, pluck="name"))
            self.assertEqual(enabled, set(names))


class TestReconcileFindsGaps(StepTestCase):
    def test_a_missing_ticket_is_reported(self):
        from .fingerprint import run_full_migration

        if frappe.db.count("HD Ticket") < self.src.value("SELECT count(*) FROM {tickets}"):
            clean_all(self.src)
            reset_ticket_sequence()
            run_full_migration()
        last = self.src.value("SELECT max(id) FROM {tickets}")
        frappe.db.delete("HD Ticket", last)
        frappe.db.commit()
        report = reconcile(sample=5)
        # The replies, notes and files a plan would write again for the ticket are reported as well.
        self.assertEqual(report["missing"]["HD Ticket"], 1)
        self.assertFalse(report["ok"])


class TestMacrosMigratedBefore(StepTestCase):
    """A macro whose name is not its stable name is found by the Zendesk id in its description."""

    def test_not_added_again(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import MacrosMigration, macro_name

        extended_or_skip()
        if not frappe.db.count(targets.MACRO):
            self.run_step(MacrosMigration)
        zendesk_id = str(self.src.value("SELECT min(id) FROM {macros}"))
        legacy = "legacy-random-name"
        frappe.db.delete(targets.MACRO, legacy)
        frappe.db.sql(f"UPDATE `tab{targets.MACRO}` SET name = %s WHERE name = %s", (legacy, macro_name(zendesk_id)))
        frappe.db.commit()
        try:
            before = frappe.db.count(targets.MACRO)
            planner = Planner(self.src.conn)
            planner.plan_macros()
            self.assertEqual(planner.create[targets.MACRO], 0)
            self.assertEqual(self.run_step(MacrosMigration), 0)
            self.assertEqual(frappe.db.count(targets.MACRO), before)
        finally:
            frappe.db.delete(targets.MACRO, macro_name(zendesk_id))
            frappe.db.sql(
                f"UPDATE `tab{targets.MACRO}` SET name = %s WHERE name = %s", (macro_name(zendesk_id), legacy)
            )
            frappe.db.commit()


class TestPlannerRuleUsers(UnitTestCase):
    """The rule and view steps plan with the users the agents and customers steps create, as apply runs them,
    and close their export connections."""

    def planner(self):
        planner = Planner(conn=None)
        planner.seen["User"] = {"agent@example.test", "not an email"}
        return planner

    def test_rule_steps_see_the_planned_users(self):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.automation import migrate as automation_step
        from zendesk_to_frappe_helpdesk.zendesk_migration.triggers import migrate as trigger_step

        for module, name, plan_step in (
            (trigger_step, "TriggerMigration", "plan_triggers"),
            (automation_step, "AutomationMigration", "plan_automations"),
        ):
            step = MagicMock()
            step.return_value.translatable_ids.return_value = set()
            step.return_value.left_out_items = []
            with (
                self.subTest(name),
                patch.object(targets, "extended", return_value=True),
                patch.object(module, name, step),
            ):
                getattr(self.planner(), plan_step)()
                step.assert_called_once_with(dry_run=True, planned_users={"agent@example.test"})
                step.return_value.postgres_conn.close.assert_called_once()

    def test_the_views_step_sees_the_planned_users(self):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.views import migrate as views_step

        step = MagicMock()
        step.return_value.iter_views.return_value = []
        with patch.object(targets, "extended", return_value=True), patch.object(views_step, "ViewsMigration", step):
            self.planner().plan_views()
        step.assert_called_once_with(dry_run=True, planned_users={"agent@example.test"})
        step.return_value.postgres_conn.close.assert_called_once()


class TestPlanMacros(UnitTestCase):
    """The macros step plans with the users the plan creates, counts what Helpdesk accepts and lists the rest."""

    def planner(self):
        planner = Planner(conn=None)
        planner.seen["User"] = {"agent@example.test", "not an email"}
        return planner

    def test_accepted_macros_are_counted_refused_ones_listed_and_the_connection_closed(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macro_step

        step = MagicMock()
        step.return_value.migratable_ids.return_value = {"1", "2", "3"}
        step.return_value.left_out_items = ["macro 9 'B': it has no action", "macro 8 'A': it removes every tag"]
        planner = self.planner()
        with (
            patch.object(targets, "extended", return_value=True),
            patch.object(macro_step, "MacrosMigration", step),
            patch.object(macro_step, "migrated_macro_ids", return_value={"1"}) as migrated,
        ):
            planner.plan_macros()
        step.assert_called_once_with(dry_run=True, planned_users={"agent@example.test"})
        migrated.assert_called_once_with({"1", "2", "3"})  # The refused macros are not looked for on the site.
        step.return_value.postgres_conn.close.assert_called_once()
        self.assertEqual((planner.create[targets.MACRO], planner.skip[targets.MACRO]), (2, 1))
        self.assertEqual(
            planner.left_out,
            {"macros left out (Helpdesk would refuse them)": sorted(step.return_value.left_out_items)},
        )

        step.reset_mock()
        step.return_value.migratable_ids.side_effect = RuntimeError("export gone")
        with (
            patch.object(targets, "extended", return_value=True),
            patch.object(macro_step, "MacrosMigration", step),
            self.assertRaises(RuntimeError),
        ):
            self.planner().plan_macros()
        step.return_value.postgres_conn.close.assert_called_once()

        skipped = self.planner()
        with (
            patch.object(targets, "extended", return_value=False),
            patch.object(macro_step, "MacrosMigration") as unused,
        ):
            skipped.plan_macros()
        unused.assert_not_called()
        self.assertEqual(skipped.left_out, {f"skipped without {targets.TITLE}": [f"macros: {targets.SKIP_REASON}"]})
        self.assertEqual(skipped.create[targets.MACRO], 0)


class TestPlanInternalNotes(UnitTestCase):
    def test_internal_comments_are_planned_as_core_comments_with_their_files(self):
        created = datetime.datetime(2026, 1, 2, 3, 4, 5, tzinfo=datetime.UTC)
        # 4 public files and 5 internal ones: only a public reply's file gets a copy on its ticket.
        for copies, files in ((False, 9), (True, 13)):
            pages = iter([[(8, created)], []])
            planner = Planner(conn=None, options={"ticket_file_copies": copies})

            def rows(query, params=None, pages=pages):
                if "ORDER BY id LIMIT" in query:
                    return next(pages)
                if "FILTER (WHERE public)" in query:
                    return [(2, 3, 4, 5)]  # Public, internal, public files, internal files.
                return []

            with (
                patch.object(planner, "rows", rows),
                patch.object(planner, "site_ticket_creations", return_value={}),
                patch.object(plan_module, "existing", return_value=set()),
            ):
                planner.plan_tickets()
            with self.subTest(copies=copies):
                self.assertEqual(planner.create[NOTE], 3)
                self.assertEqual(planner.create["Communication"], 2)
                self.assertEqual(planner.create["File"], files)
                self.assertNotIn("HD Ticket Comment", planner.create)
