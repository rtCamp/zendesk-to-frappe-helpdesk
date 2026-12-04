"""Step tests: trigger categories, triggers, automations, macros and views, against the dummy export."""

import json
import logging
import re
from collections import defaultdict

import frappe

from zendesk_to_frappe_helpdesk.zendesk_migration import targets
from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import AutomationMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import MacrosMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.ticket.migrate import RATING_MAP
from zendesk_to_frappe_helpdesk.zendesk_migration.trigger_category.migrate import TriggerCategoryMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import TriggerMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.utils import ticket_type_title
from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import ViewsMigration

from .utils import StepTestCase, delete_in, ensure_people, extended_or_skip, mismatches

# Hours since a status. NEW is left out: it counts the hours since the ticket was created, which every site has.
STATUS_AGE_FIELDS = {"OPEN", "PENDING", "HOLD", "SOLVED", "CLOSED"}
STANDARD_FIELDS = {"name", "owner", "creation", "modified", "modified_by", "docstatus", "idx"}
STANDARD_FIELDS |= {"_assign", "_user_tags", "_liked_by", "_comments", "_seen"}


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def compare_records(case, source_rows, doctype, field_map, left_out=None):
    """Each source row has a record named by its Zendesk id whose fields match *field_map*.

    When *left_out* is given, a row may instead be listed there, for a rule Helpdesk cannot hold as it is.
    """
    names = [str(source_row["id"]) for source_row in source_rows]
    fields = ["name", *field_map]
    target = {record.name: record for record in frappe.get_all(doctype, {"name": ["in", names]}, fields)}
    if left_out is None:
        case.assertEqual(set(target), set(names), f"{doctype} records")
    else:
        reported = {name for name in names if any(f" {name} " in item for item in left_out)}
        case.assertEqual(set(names) - set(target) - reported, set(), f"{doctype} neither created nor reported")
        case.assertEqual(set(target) & reported, set(), f"{doctype} both created and reported")
        case.assertTrue(target, f"no {doctype} created")
    expected = {
        str(source_row["id"]): {field: value_of(source_row) for field, value_of in field_map.items()}
        for source_row in source_rows
        if str(source_row["id"]) in target
    }
    case.assertEqual(mismatches(expected, target), {})


def drop_unused_ticket_types():
    """Delete the ticket types that no ticket uses, beyond a fresh site's, so a step must create the ones it sets."""
    from .fingerprint import FRESH_TICKET_TYPES

    used = set(frappe.get_all("HD Ticket", pluck="ticket_type", distinct=True))
    frappe.db.delete("HD Ticket Type", {"name": ["not in", list(FRESH_TICKET_TYPES | used - {None})]})


def check_against_helpdesk_essentials(case, doctype, context, names):
    """The rules follow the contract, pass the app's own validation, and its evaluator reads them."""
    from .contract import rule_problems

    case.assertEqual(rule_problems(doctype, context, names), {})
    ticket = frappe.get_doc("HD Ticket", frappe.get_all("HD Ticket", limit=1, pluck="name")[0])
    for name in names:
        doc = frappe.get_doc(doctype, name)
        doc.run_method("validate")
        if context == "trigger":
            from frappe_helpdesk_essentials.rules.triggers import _trigger_matches

            for event in ("created", "updated"):
                _trigger_matches(ticket, doc, event=event, before_doc=ticket)
        else:
            from frappe_helpdesk_essentials.rules.automation import _build_condition, _eval_leaf

            ticket_table = frappe.qb.DocType("HD Ticket")
            for key in ("meet_all", "meet_any"):
                for leaf in frappe.parse_json(doc.get(key) or "[]"):
                    _build_condition(leaf, ticket_table)
                    _eval_leaf(ticket, leaf)


class TestRulesWithoutExtended(StepTestCase):
    """On stock Helpdesk the rule and macro steps write nothing, log no error, and say why."""

    def test_rule_steps_skip(self):
        targets.reset()
        if targets.extended():
            self.skipTest("frappe_helpdesk_essentials is installed on this site")
        capture = LogCapture()
        logger = logging.getLogger("zendesk_to_frappe_helpdesk")
        logger.addHandler(capture)
        try:
            for step in (TriggerCategoryMigration, TriggerMigration, AutomationMigration, MacrosMigration):
                self.assertEqual(self.run_step(step), 0, step.__name__)
        finally:
            logger.removeHandler(capture)
        self.assertEqual(sum(targets.SKIP_REASON in message for message in capture.messages), 4)

    def test_activate_says_there_is_nothing_to_turn_on(self):
        """The README's post-cutover step reports on stock Helpdesk instead of failing."""
        import inspect
        from unittest.mock import patch

        from zendesk_to_frappe_helpdesk.zendesk_migration.automation import activate as activate_automations
        from zendesk_to_frappe_helpdesk.zendesk_migration.triggers import activate as activate_triggers

        targets.reset()
        if targets.extended():
            self.skipTest("frappe_helpdesk_essentials is installed on this site")
        for command in (activate_triggers, activate_automations):
            with patch("click.echo") as echo:
                inspect.unwrap(command.callback)(None)
            self.assertIn(targets.SKIP_REASON, echo.call_args.args[0])


class TestTriggerCategoryStep(StepTestCase):
    def setUp(self):
        extended_or_skip()
        self.rows = self.src.rows("SELECT * FROM {trigger_categories}")
        delete_in(targets.TRIGGER_CATEGORY, "name", [str(category["id"]) for category in self.rows])
        frappe.db.commit()

    def test_every_category_is_migrated_with_name_and_position(self):
        self.assertEqual(self.run_step(TriggerCategoryMigration), 0)
        compare_records(
            self,
            self.rows,
            targets.TRIGGER_CATEGORY,
            {
                targets.TRIGGER_CATEGORY_FIELDS["name"]: lambda category: category["name"],
                targets.TRIGGER_CATEGORY_FIELDS["order"]: lambda category: category["position"],
            },
        )


class TestTriggerStep(StepTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        extended_or_skip()
        ensure_people(cls.src)
        cls.rows = cls.src.rows("SELECT * FROM {triggers}")
        ids = [str(trigger["id"]) for trigger in cls.rows]
        delete_in(targets.TRIGGER_ACTION, "parent", ids)
        delete_in(targets.TRIGGER, "name", ids)
        drop_unused_ticket_types()
        frappe.db.commit()
        cls.subcategory_values = set()
        profile = active_profile()
        unmapped = [
            str(field["id"])
            for field in cls.src.rows("SELECT id, title FROM {ticket_fields} WHERE title LIKE '%%Subcategory'")
            if profile.ticket_field_target(field["id"]) is None
        ]
        for field_id in unmapped:
            options = cls.src.value("SELECT custom_field_options FROM {ticket_fields} WHERE id = %s", (int(field_id),))
            cls.subcategory_values |= {ticket_type_title(option["value"]) for option in options or []}

        # With --keep-active each trigger keeps Zendesk's state. test_plan covers the default, all disabled.
        cls.migration = TriggerMigration(keep_active=True)
        cls.errors = cls.run_step(lambda: cls.migration)

    def test_no_errors_logged(self):
        self.assertEqual(self.errors, 0)

    def test_every_trigger_is_migrated(self):
        rule = targets.RULE_FIELDS
        compare_records(
            self,
            self.rows,
            targets.TRIGGER,
            {
                rule["trigger_name"]: lambda trigger: trigger["title"],
                rule["disabled"]: lambda trigger: 0 if trigger["active"] else 1,
                rule["category"]: lambda trigger: str(trigger["category_id"]),
                rule["order"]: lambda trigger: trigger["position"],
            },
            left_out=self.migration.left_out_items,
        )

    def test_triggers_follow_the_helpdesk_essentials_contract(self):
        names = frappe.get_all(
            targets.TRIGGER, {"name": ["in", [str(trigger["id"]) for trigger in self.rows]]}, pluck="name"
        )
        check_against_helpdesk_essentials(self, targets.TRIGGER, "trigger", names)

    def test_subcategory_conditions_need_a_mapped_field(self):
        """No ticket types or subtypes are made from subcategories.

        With no field mapped, conditions on them are left out and reported.
        """
        self.assertEqual(
            set(frappe.get_all("HD Ticket Type", pluck="name")) & self.subcategory_values,
            set(),
        )
        reported = [item for item in self.migration.left_out_items if "not migrated" in item]
        self.assertTrue(reported)


class TestAutomationStep(StepTestCase):
    def setUp(self):
        extended_or_skip()
        ensure_people(self.src)
        self.rows = self.src.rows("SELECT * FROM {automations}")
        ids = [str(automation["id"]) for automation in self.rows]
        delete_in(targets.AUTOMATION_ACTION, "parent", ids)
        delete_in(targets.AUTOMATION, "name", ids)
        frappe.db.commit()

    def test_every_automation_is_migrated(self):
        rule = targets.RULE_FIELDS
        migration = AutomationMigration(keep_active=True)
        self.assertEqual(self.run_step(lambda: migration), 0)
        compare_records(
            self,
            self.rows,
            targets.AUTOMATION,
            {
                rule["automation_name"]: lambda automation: automation["title"],
                rule["disabled"]: lambda automation: 0 if automation["active"] else 1,
            },
            left_out=migration.left_out_items,
        )
        names = frappe.get_all(
            targets.AUTOMATION, {"name": ["in", [str(automation["id"]) for automation in self.rows]]}, pluck="name"
        )
        check_against_helpdesk_essentials(self, targets.AUTOMATION, "automation", names)


class TestMacroStep(StepTestCase):
    def setUp(self):
        extended_or_skip()
        ensure_people(self.src)
        description = targets.MACRO_FIELDS["description"]
        names = frappe.get_all(targets.MACRO, {description: ["like", "%[Zendesk ID: %"]}, pluck="name")
        delete_in(targets.MACRO_ACTION, "parent", names)
        delete_in(targets.MACRO_TEAM, "parent", names)
        delete_in(targets.MACRO, "name", names)
        drop_unused_ticket_types()
        frappe.db.commit()

    def test_every_macro_is_migrated_once_with_title_state_and_teams(self):
        macro_fields = targets.MACRO_FIELDS
        self.assertEqual(self.run_step(MacrosMigration), 0)
        target = defaultdict(list)
        for record in frappe.get_all(
            targets.MACRO,
            fields=["name", macro_fields["title"], macro_fields["enabled"], macro_fields["description"]],
        ):
            zendesk_id = re.search(r"\[Zendesk ID: (\d+)\]", record[macro_fields["description"]] or "")
            if zendesk_id:
                target[int(zendesk_id.group(1))].append(record)
        teams = defaultdict(set)
        for team_row in frappe.get_all(targets.MACRO_TEAM, fields=["parent", targets.MACRO_TEAM_FIELD]):
            teams[team_row.parent].add(team_row[targets.MACRO_TEAM_FIELD])
        problems = {}
        for macro in self.src.rows("SELECT id, title, active, restriction FROM {macros}"):
            rows = target.get(macro["id"], [])
            if len(rows) != 1:
                problems[macro["id"]] = f"{len(rows)} records"
                continue
            restriction = macro["restriction"] or {}
            expected_teams = set()
            if restriction.get("type") == "Group":
                ids = restriction.get("ids") or [restriction.get("id")]
                expected_teams = {self.src.groups[group_id] for group_id in ids if group_id in self.src.groups}
            row = rows[0]
            title, enabled = row[macro_fields["title"]], row[macro_fields["enabled"]]
            if title != macro["title"] or bool(enabled) != bool(macro["active"]):
                problems[macro["id"]] = "title or state differs"
            elif teams.get(row.name, set()) != expected_teams:
                problems[macro["id"]] = "teams differ"
        self.assertEqual(problems, {})
        # frappe_helpdesk_essentials's own validation checks one action per field and known fields and values.
        for rows in target.values():
            frappe.get_doc(targets.MACRO, rows[0].name).run_method("validate")


NO_FILTER_FIELDS = {"organization_id", "due_at"}


def always_true(condition):
    """Every Helpdesk ticket is handled by a person, because Helpdesk has no AI agents."""
    operator_and_value = (condition.get("operator"), str(condition.get("value")))
    return condition.get("field") == "support_type" and operator_and_value in (
        ("is", "human"),
        ("is_not", "ai_agent"),
        ("is", "0"),
        ("is_not", "1"),
    )


def needs_manual_review(conditions, extended):
    """Whether any condition cannot become a Helpdesk view filter without changing which tickets the view shows.

    Hours since a status need frappe_helpdesk_essentials's status timestamps.
    """
    for condition in (conditions or {}).get("all", []) + (conditions or {}).get("any", []):
        field, value = condition.get("field"), condition.get("value")
        if always_true(condition):
            continue
        if field in NO_FILTER_FIELDS or field == "support_type":
            return True
        if field in STATUS_AGE_FIELDS and not extended:
            return True
        if field == "current_tags" and len(str(value).split()) != 1:
            return True
        if field == "group_id" and str(value) == "current_groups":
            return True
        if field == "satisfaction_score" and value not in RATING_MAP:
            return True
    return False


class TestViewStep(StepTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ensure_people(cls.src)
        cls.views = cls.src.rows("SELECT id, title, active, restriction, conditions FROM {views} ORDER BY id")
        ids = [str(view["id"]) for view in cls.views]
        targets.reset()
        cls.extended = targets.extended()
        if cls.extended:
            delete_in(targets.VIEW_TEAM, "parent", ids)
        delete_in("HD View", "name", ids)
        frappe.db.commit()

        capture = LogCapture()
        logger = logging.getLogger("zendesk_to_frappe_helpdesk")
        logger.addHandler(capture)
        cls.migration = ViewsMigration()
        try:
            cls.errors = cls.run_step(lambda: cls.migration)
        finally:
            logger.removeHandler(capture)
        cls.log = "\n".join(capture.messages)

    def test_no_errors_logged(self):
        self.assertEqual(self.errors, 0)

    def test_every_view_is_migrated_or_listed_for_manual_review(self):
        """A view whose meaning would change is not created, and is reported.

        Team restrictions and disabling need frappe_helpdesk_essentials. Without it, each one is reported.
        """
        fields = ["name", "label", "dt", *([targets.VIEW_DISABLED] if self.extended else [])]
        target = {
            record.name: record
            for record in frappe.get_all("HD View", {"name": ["in", [str(view["id"]) for view in self.views]]}, fields)
        }
        teams = defaultdict(set)
        if self.extended:
            for team_row in frappe.get_all(
                targets.VIEW_TEAM, {"parenttype": "HD View"}, ["parent", targets.VIEW_TEAM_FIELD]
            ):
                teams[team_row.parent].add(team_row[targets.VIEW_TEAM_FIELD])
        reported_loss = " ".join(self.migration.left_out_items)
        reported = set(re.findall(r"\[manual\] \((\d+)\)", self.log))
        problems = {}
        manual = []
        for view in self.views:
            view_id = str(view["id"])
            row = target.get(view_id)
            if needs_manual_review(view["conditions"], self.extended):
                manual.append(view_id)
                if row or view_id not in reported:
                    problems[view_id] = "needs manual review: must not be created and must be reported"
                continue
            restriction = view["restriction"] or {}
            expected_teams = set()
            if restriction.get("type") == "Group":
                ids = restriction.get("ids") or [restriction.get("id")]
                expected_teams = {self.src.groups[group_id] for group_id in ids if group_id in self.src.groups}
            if not row:
                problems[view_id] = "missing"
            elif row.label != view["title"] or row.dt != "HD Ticket":
                problems[view_id] = "label or doctype differs"
            elif self.extended and bool(row[targets.VIEW_DISABLED]) != (not view["active"]):
                problems[view_id] = "state differs"
            elif self.extended and teams.get(view_id, set()) != expected_teams:
                problems[view_id] = "teams differ"
            elif (
                not self.extended and (expected_teams or not view["active"]) and f"view {view_id}:" not in reported_loss
            ):
                problems[view_id] = "team restriction or disabled state lost without a report"
        self.assertEqual(problems, {})
        self.assertTrue(manual, "the dummy export should contain views that need manual review")

    def test_filters_keep_their_meaning_and_use_real_ticket_fields(self):
        valid = {field.fieldname for field in frappe.get_meta("HD Ticket").fields} | STANDARD_FIELDS
        team_rows = (
            set(frappe.get_all(targets.VIEW_TEAM, {"parenttype": "HD View"}, pluck="parent"))
            if self.extended
            else set()
        )
        problems = defaultdict(list)
        for view in self.views:
            name = str(view["id"])
            filters = frappe.db.get_value("HD View", name, "filters")
            if filters is None:
                continue
            keys = set(json.loads(filters or "{}"))
            conditions = (view["conditions"] or {}).get("all", []) + (view["conditions"] or {}).get("any", [])
            fields = {condition.get("field") for condition in conditions}
            for key in sorted(keys - valid):
                problems[view["title"]].append(f"filter on unknown field {key}")
            # No condition is dropped, so each Zendesk field needs a filter. A group may be a team restriction.
            restricted = (view["restriction"] or {}).get("type") == "Group"
            expected = {condition.get("field") for condition in conditions if not always_true(condition)}
            if len(keys) < len(expected) - ("group_id" in expected and (restricted or name in team_rows)):
                problems[view["title"]].append(f"{len(expected)} condition fields but filters {sorted(keys)}")
            if "group_id" in fields and "agent_group" not in keys and name not in team_rows and not restricted:
                problems[view["title"]].append("group condition dropped")
            if "satisfaction_score" in fields and targets.SATISFACTION_OFFERED in keys:
                problems[view["title"]].append("satisfaction score mapped to the offered flag")
        self.assertEqual(dict(problems), {})
