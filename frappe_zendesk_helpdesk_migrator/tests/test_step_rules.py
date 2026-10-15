"""Step tests: trigger categories, triggers, automations, macros and views, against the dummy export."""

import json
import logging
import re
from collections import defaultdict

import frappe

from frappe_zendesk_helpdesk_migrator.zendesk_migration import targets
from frappe_zendesk_helpdesk_migrator.zendesk_migration.automation.migrate import AutomationMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.macros.migrate import MacrosMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import active_profile
from frappe_zendesk_helpdesk_migrator.zendesk_migration.ticket.migrate import RATING_MAP
from frappe_zendesk_helpdesk_migrator.zendesk_migration.trigger_category.migrate import TriggerCategoryMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.triggers.migrate import TriggerMigration
from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import ticket_type_title
from frappe_zendesk_helpdesk_migrator.zendesk_migration.views.migrate import ViewsMigration

from .utils import StepTestCase, delete_in, ensure_people, extended_or_skip, mismatches

STATUS_AGE_FIELDS = {"NEW", "OPEN", "PENDING", "HOLD", "SOLVED", "CLOSED"}
STANDARD_FIELDS = {"name", "owner", "creation", "modified", "modified_by", "docstatus", "idx"}
STANDARD_FIELDS |= {"_assign", "_user_tags", "_liked_by", "_comments", "_seen"}


class LogCapture(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.INFO)
        self.messages = []

    def emit(self, record):
        self.messages.append(record.getMessage())


def compare_records(case, source_rows, doctype, field_map, left_out=None):
    """Each source row (by Zendesk id) has a record named by that id whose fields match *field_map*, or,
    when *left_out* is given, is listed there (a rule Helpdesk cannot hold as it is)."""
    names = [str(r["id"]) for r in source_rows]
    fields = ["name", *field_map]
    target = {r.name: r for r in frappe.get_all(doctype, {"name": ["in", names]}, fields)}
    if left_out is None:
        case.assertEqual(set(target), set(names), f"{doctype} records")
    else:
        reported = {n for n in names if any(f" {n} " in item for item in left_out)}
        case.assertEqual(set(names) - set(target) - reported, set(), f"{doctype} neither created nor reported")
        case.assertEqual(set(target) & reported, set(), f"{doctype} both created and reported")
        case.assertTrue(target, f"no {doctype} created")
    expected = {str(r["id"]): {f: fn(r) for f, fn in field_map.items()} for r in source_rows if str(r["id"]) in target}
    case.assertEqual(mismatches(expected, target), {})


def drop_unused_ticket_types():
    """Ticket types no ticket uses, beyond a fresh site's, so a step must create the ones it sets."""
    from .fingerprint import FRESH_TICKET_TYPES

    used = set(frappe.get_all("HD Ticket", pluck="ticket_type", distinct=True))
    frappe.db.delete("HD Ticket Type", {"name": ["not in", list(FRESH_TICKET_TYPES | used - {None})]})


def check_against_helpdesk_extended(case, doctype, context, names):
    """The rules follow the contract, pass the app's own validation, and its evaluator reads them."""
    from .contract import rule_problems

    case.assertEqual(rule_problems(doctype, context, names), {})
    ticket = frappe.get_doc("HD Ticket", frappe.get_all("HD Ticket", limit=1, pluck="name")[0])
    for name in names:
        doc = frappe.get_doc(doctype, name)
        doc.run_method("validate")
        if context == "trigger":
            from helpdesk_extended.rules.triggers import _trigger_matches

            for event in ("created", "updated"):
                _trigger_matches(ticket, doc, event=event, before_doc=ticket)
        else:
            from helpdesk_extended.rules.automation import _build_condition, _eval_leaf

            Ticket = frappe.qb.DocType("HD Ticket")
            for key in ("meet_all", "meet_any"):
                for leaf in frappe.parse_json(doc.get(key) or "[]"):
                    _build_condition(leaf, Ticket)
                    _eval_leaf(ticket, leaf)


class TestRulesWithoutExtended(StepTestCase):
    """Stock Helpdesk: the rule and macro steps write nothing, log no error, and say why."""

    def test_rule_steps_skip(self):
        targets.reset()
        if targets.extended():
            self.skipTest("helpdesk_extended is installed on this site")
        capture = LogCapture()
        logger = logging.getLogger("frappe_zendesk_helpdesk_migrator")
        logger.addHandler(capture)
        try:
            for step in (TriggerCategoryMigration, TriggerMigration, AutomationMigration, MacrosMigration):
                self.assertEqual(self.run_step(step), 0, step.__name__)
        finally:
            logger.removeHandler(capture)
        self.assertEqual(sum(targets.SKIP_REASON in m for m in capture.messages), 4)

    def test_activate_says_there_is_nothing_to_turn_on(self):
        """The README's post-cutover step: on stock Helpdesk it reports, not fails."""
        import inspect
        from unittest.mock import patch

        from frappe_zendesk_helpdesk_migrator.zendesk_migration.automation import activate as activate_automations
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.triggers import activate as activate_triggers

        targets.reset()
        if targets.extended():
            self.skipTest("helpdesk_extended is installed on this site")
        for command in (activate_triggers, activate_automations):
            with patch("click.echo") as echo:
                inspect.unwrap(command.callback)(None)
            self.assertIn(targets.SKIP_REASON, echo.call_args.args[0])


class TestTriggerCategoryStep(StepTestCase):
    def setUp(self):
        extended_or_skip()
        self.rows = self.src.rows("SELECT * FROM {trigger_categories}")
        delete_in(targets.TRIGGER_CATEGORY, "name", [str(r["id"]) for r in self.rows])
        frappe.db.commit()

    def test_every_category_is_migrated_with_name_and_position(self):
        self.assertEqual(self.run_step(TriggerCategoryMigration), 0)
        compare_records(
            self,
            self.rows,
            targets.TRIGGER_CATEGORY,
            {
                targets.TRIGGER_CATEGORY_FIELDS["name"]: lambda r: r["name"],
                targets.TRIGGER_CATEGORY_FIELDS["order"]: lambda r: r["position"],
            },
        )


class TestTriggerStep(StepTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        extended_or_skip()
        ensure_people(cls.src)
        cls.rows = cls.src.rows("SELECT * FROM {triggers}")
        ids = [str(r["id"]) for r in cls.rows]
        delete_in(targets.TRIGGER_ACTION, "parent", ids)
        delete_in(targets.TRIGGER, "name", ids)
        drop_unused_ticket_types()
        frappe.db.commit()
        cls.subcategory_values = set()
        profile = active_profile()
        unmapped = [
            str(r["id"])
            for r in cls.src.rows("SELECT id, title FROM {ticket_fields} WHERE title LIKE '%%Subcategory'")
            if profile.ticket_field_target(r["id"]) is None
        ]
        for field_id in unmapped:
            options = cls.src.value("SELECT custom_field_options FROM {ticket_fields} WHERE id = %s", (int(field_id),))
            cls.subcategory_values |= {ticket_type_title(o["value"]) for o in options or []}

        # --keep-active: each trigger keeps Zendesk's state (the default, all disabled, is in test_plan).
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
                rule["trigger_name"]: lambda r: r["title"],
                rule["disabled"]: lambda r: 0 if r["active"] else 1,
                rule["category"]: lambda r: str(r["category_id"]),
                rule["order"]: lambda r: r["position"],
            },
            left_out=self.migration.left_out_items,
        )

    def test_triggers_follow_the_helpdesk_extended_contract(self):
        names = frappe.get_all(targets.TRIGGER, {"name": ["in", [str(r["id"]) for r in self.rows]]}, pluck="name")
        check_against_helpdesk_extended(self, targets.TRIGGER, "trigger", names)

    def test_subcategory_conditions_need_a_mapped_field(self):
        """No ticket types or subtypes are made from subcategories; with no field mapped, conditions on
        them are left out and reported."""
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
        ids = [str(r["id"]) for r in self.rows]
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
            {rule["automation_name"]: lambda r: r["title"], rule["disabled"]: lambda r: 0 if r["active"] else 1},
            left_out=migration.left_out_items,
        )
        names = frappe.get_all(targets.AUTOMATION, {"name": ["in", [str(r["id"]) for r in self.rows]]}, pluck="name")
        check_against_helpdesk_extended(self, targets.AUTOMATION, "automation", names)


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
        m_fields = targets.MACRO_FIELDS
        self.assertEqual(self.run_step(MacrosMigration), 0)
        target = defaultdict(list)
        for r in frappe.get_all(
            targets.MACRO, fields=["name", m_fields["title"], m_fields["enabled"], m_fields["description"]]
        ):
            m = re.search(r"\[Zendesk ID: (\d+)\]", r[m_fields["description"]] or "")
            if m:
                target[int(m.group(1))].append(r)
        teams = defaultdict(set)
        for r in frappe.get_all(targets.MACRO_TEAM, fields=["parent", targets.MACRO_TEAM_FIELD]):
            teams[r.parent].add(r[targets.MACRO_TEAM_FIELD])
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
                expected_teams = {self.src.groups[i] for i in ids if i in self.src.groups}
            row = rows[0]
            if row[m_fields["title"]] != macro["title"] or bool(row[m_fields["enabled"]]) != bool(macro["active"]):
                problems[macro["id"]] = "title or state differs"
            elif teams.get(row.name, set()) != expected_teams:
                problems[macro["id"]] = "teams differ"
        self.assertEqual(problems, {})
        # helpdesk_extended's own checks: one action per field, known fields and values.
        for rows in target.values():
            frappe.get_doc(targets.MACRO, rows[0].name).run_method("validate")


NO_FILTER_FIELDS = {"organization_id", "due_at"}


def always_true(c):
    """Every Helpdesk ticket is handled by a person: Helpdesk has no AI agents."""
    return c.get("field") == "support_type" and (c.get("operator"), c.get("value")) == ("is", "human")


def needs_manual_review(conditions, extended):
    """Conditions no HD view filter can express without changing which tickets the view shows. Hours since a
    status need helpdesk_extended's status timestamps."""
    for c in (conditions or {}).get("all", []) + (conditions or {}).get("any", []):
        field, value = c.get("field"), c.get("value")
        if always_true(c):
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
        ids = [str(v["id"]) for v in cls.views]
        targets.reset()
        cls.extended = targets.extended()
        if cls.extended:
            delete_in(targets.VIEW_TEAM, "parent", ids)
        delete_in("HD View", "name", ids)
        frappe.db.commit()

        capture = LogCapture()
        logger = logging.getLogger("frappe_zendesk_helpdesk_migrator")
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
        """Plan item 9: a view whose meaning would change is not created, and is reported. Team
        restrictions and disabling need helpdesk_extended; without it each one is reported."""
        fields = ["name", "label", "dt", *([targets.VIEW_DISABLED] if self.extended else [])]
        target = {
            r.name: r for r in frappe.get_all("HD View", {"name": ["in", [str(v["id"]) for v in self.views]]}, fields)
        }
        teams = defaultdict(set)
        if self.extended:
            for r in frappe.get_all(targets.VIEW_TEAM, {"parenttype": "HD View"}, ["parent", targets.VIEW_TEAM_FIELD]):
                teams[r.parent].add(r[targets.VIEW_TEAM_FIELD])
        reported_loss = " ".join(self.migration.left_out_items)
        reported = set(re.findall(r"\[manual\] \((\d+)\)", self.log))
        problems = {}
        manual = []
        for view in self.views:
            vid = str(view["id"])
            row = target.get(vid)
            if needs_manual_review(view["conditions"], self.extended):
                manual.append(vid)
                if row or vid not in reported:
                    problems[vid] = "needs manual review: must not be created and must be reported"
                continue
            restriction = view["restriction"] or {}
            expected_teams = set()
            if restriction.get("type") == "Group":
                ids = restriction.get("ids") or [restriction.get("id")]
                expected_teams = {self.src.groups[i] for i in ids if i in self.src.groups}
            if not row:
                problems[vid] = "missing"
            elif row.label != view["title"] or row.dt != "HD Ticket":
                problems[vid] = "label or doctype differs"
            elif self.extended and bool(row[targets.VIEW_DISABLED]) != (not view["active"]):
                problems[vid] = "state differs"
            elif self.extended and teams.get(vid, set()) != expected_teams:
                problems[vid] = "teams differ"
            elif not self.extended and (expected_teams or not view["active"]) and f"view {vid}:" not in reported_loss:
                problems[vid] = "team restriction or disabled state lost without a report"
        self.assertEqual(problems, {})
        self.assertTrue(manual, "the dummy export should contain views that need manual review")

    def test_filters_keep_their_meaning_and_use_real_ticket_fields(self):
        valid = {df.fieldname for df in frappe.get_meta("HD Ticket").fields} | STANDARD_FIELDS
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
            fields = {c.get("field") for c in conditions}
            for key in sorted(keys - valid):
                problems[view["title"]].append(f"filter on unknown field {key}")
            # No condition is dropped: each Zendesk field needs a filter (a group may be a team restriction).
            restricted = (view["restriction"] or {}).get("type") == "Group"
            expected = {c.get("field") for c in conditions if not always_true(c)}
            if len(keys) < len(expected) - ("group_id" in expected and (restricted or name in team_rows)):
                problems[view["title"]].append(f"{len(expected)} condition fields but filters {sorted(keys)}")
            restricted = (view["restriction"] or {}).get("type") == "Group"
            if "group_id" in fields and "agent_group" not in keys and name not in team_rows and not restricted:
                problems[view["title"]].append("group condition dropped")
            if "satisfaction_score" in fields and targets.SATISFACTION_OFFERED in keys:
                problems[view["title"]].append("satisfaction score mapped to the offered flag")
        self.assertEqual(dict(problems), {})
