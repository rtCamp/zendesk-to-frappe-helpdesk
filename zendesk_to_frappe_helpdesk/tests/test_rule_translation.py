"""Golden tests for rule translation: given these Zendesk trigger and automation rules, expect this output.

None as the expected output means the condition or action has no exact Helpdesk equivalent, so the whole rule
is left out and reported."""

from unittest.mock import MagicMock, call, patch

from frappe.tests import UnitTestCase

from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields, targets
from zendesk_to_frappe_helpdesk.zendesk_migration.automation.migrate import AutomationMigration
from zendesk_to_frappe_helpdesk.zendesk_migration.profile import use_profile
from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import (
    AUTOMATION,
    TRIGGER,
    RuleTranslator,
    Untranslatable,
)
from zendesk_to_frappe_helpdesk.zendesk_migration.triggers.migrate import TriggerMigration

from .test_logic import DUMMY, bare

TRIAGE = targets.TRIAGE_FIELDS

FIELDS = {
    "26440216690203": {"key": None, "title": "Category"},
    "26440354760475": {"key": None, "title": "Payout Subcategory"},
    "500": {"key": "ml_triage_sentiment", "title": "Sentiment"},
    "501": {"key": "ml_triage_intent_confidence", "title": "Intent confidence"},
}
USERS = {"7": "agent@example.test", "8": "jane@example.test"}


def setUpModule():
    use_profile(DUMMY)


def translator(context):
    return RuleTranslator(
        context,
        DUMMY,
        group_id_map={"10": "Support"},
        ticket_field_id_map=FIELDS,
        user_email=lambda user_id: USERS.get(user_id, ""),
        ticket_columns={"name", "subject", "ticket_type"},
    )


def condition(context, zendesk_condition):
    try:
        return translator(context).conditions([zendesk_condition])
    except Untranslatable:
        return None


def action(context, zendesk_action):
    try:
        return translator(context).action(zendesk_action)
    except Untranslatable:
        return None


def row(sub_category, value="", category="Ticket", subject="", message=""):
    return {"category": category, "sub_category": sub_category, "value": value, "subject": subject, "message": message}


# Conditions both contexts translate the same way.
SHARED_CONDITIONS = [
    [{"field": "status", "operator": "is", "value": "pending"}, [["Ticket", "status", "==", "Pending"]]],
    # A list in Zendesk's order, because Helpdesk compares statuses by its own order, which differs per site.
    [
        {"field": "status", "operator": "less_than", "value": "solved"},
        [["Ticket", "status", "in", "New,Open,Pending,Hold"]],
    ],
    [
        {"field": "custom_status_id", "operator": "greater_than", "value": "pending"},
        [["Ticket", "status", "in", "Hold,Solved,Closed"]],
    ],
    [{"field": "group_id", "operator": "is", "value": "10"}, [["Ticket", "agent_group", "==", "Support"]]],
    [{"field": "group_id", "operator": "is", "value": "99"}, None],
    [{"field": "group_id", "operator": "is", "value": "current_groups"}, None],
    [{"field": "priority", "operator": "is", "value": "normal"}, [["Ticket", "priority", "==", "Medium"]]],
    [
        {"field": "priority", "operator": "greater_than", "value": "normal"},
        [["Ticket", "priority", "in", "High,Urgent"]],
    ],
    [{"field": "priority", "operator": "greater_than", "value": "urgent"}, None],
    [{"field": "type", "operator": "is", "value": "incident"}, [["Ticket", "ticket_type", "==", "Incident"]]],
    [{"field": "assignee_id", "operator": "is", "value": ""}, [["Ticket", "_assignee", "is", "not set"]]],
    [{"field": "assignee_id", "operator": "is_not", "value": ""}, [["Ticket", "_assignee", "is", "set"]]],
    [
        {"field": "assignee_id", "operator": "is_not", "value": "7"},
        [["Ticket", "_assignee", "!=", "agent@example.test"]],
    ],
    [{"field": "assignee_id", "operator": "is", "value": "404"}, None],
    [{"field": "requester_id", "operator": "is", "value": "8"}, [["Ticket", "raised_by", "==", "jane@example.test"]]],
    [
        {"field": "current_tags", "operator": "includes", "value": "vip urgent"},
        [["Ticket", "_tags", "in", "vip,urgent"]],
    ],
    [
        {"field": "current_tags", "operator": "not_includes", "value": "no_close"},
        [["Ticket", "_tags", "not in", "no_close"]],
    ],
    [{"field": "ticket_is_public", "operator": "is", "value": "private"}, None],
    [{"field": "satisfaction_score", "operator": "is", "value": "good"}, [["Ticket", "feedback_rating", "==", 0.8]]],
    [
        {"field": "satisfaction_score", "operator": "is", "value": "offered"},
        [["Ticket", targets.SATISFACTION_OFFERED, "==", "Yes"]],
    ],
    [
        {"field": "custom_fields_501", "operator": "is", "value": "intent_confidence__high"},
        [["Ticket", TRIAGE["confidence_intent"], "==", 0.9]],
    ],
    [
        {"field": "custom_fields_500", "operator": "is", "value": "sentiment__negative"},
        [["Ticket", TRIAGE["sentiment"], "==", "Negative"]],
    ],
    [
        {"field": "custom_fields_26440216690203", "operator": "is", "value": "payout"},
        [["Ticket", "ticket_type", "==", "Payout"]],
    ],
    # No ticket field mapped for the subcategory.
    [{"field": "custom_fields_26440354760475", "operator": "is", "value": "payout_delay"}, None],
    [
        {"field": "subject_includes_word", "operator": "includes", "value": "refund chargeback"},
        [[["Ticket", "subject", "like", "refund"], "or", ["Ticket", "subject", "like", "chargeback"]]],
    ],
    [{"field": "current_via_id", "operator": "is", "value": "4"}, None],
]

TRIGGER_CONDITIONS = [
    [{"field": "update_type", "operator": "is", "value": "Create"}, [["Ticket", "_ticket_event", "is", "created"]]],
    [{"field": "status", "operator": "changed", "value": None}, [["Ticket", "status", "changed", ""]]],
    [
        {"field": "assignee_id", "operator": "is", "value": "current_user"},
        [["Ticket", "_assignee", "==", "(current-user)"]],
    ],
    [{"field": "role", "operator": "is", "value": "end_user"}, [["Current User", "", "==", "(end-user)"]]],
    [{"field": "comment_is_public", "operator": "is", "value": "true"}, [["Ticket", "_communication", "is", "added"]]],
    [
        {"field": "comment_includes_word", "operator": "includes", "value": "refund"},
        [[["Ticket", "_communication_text", "like", "refund"], "or", ["Ticket", "_comment_text", "like", "refund"]]],
    ],
    # Always true in Helpdesk, so it is left out of the leaves without changing what matches.
    [{"field": "ticket_is_public", "operator": "is", "value": "public"}, []],
    [{"field": "SOLVED", "operator": "greater_than", "value": "24"}, None],
    [{"field": "updated_at", "operator": "greater_than", "value": "48"}, None],
    [{"field": "NEW", "operator": "greater_than", "value": "2"}, None],
]

AUTOMATION_CONDITIONS = [
    [
        {"field": "SOLVED", "operator": "greater_than", "value": "24"},
        [["Ticket", "_hours_since_status_Solved", ">", "24"]],
    ],
    # Zendesk's NEW is the hours since the ticket was created, not since its status became New.
    [{"field": "NEW", "operator": "greater_than", "value": "2"}, [["Ticket", "_hours_since_created", ">", "2"]]],
    [
        {"field": "updated_at", "operator": "greater_than", "value": "48"},
        [["Ticket", "_hours_since_update", ">", "48"]],
    ],
    [
        {"field": "requester_updated_at", "operator": "greater_than", "value": "24"},
        [["Ticket", "_hours_since_requester_update", ">", "24"]],
    ],
    [
        {"field": "assignee_updated_at", "operator": "is", "value": "12"},
        [["Ticket", "_hours_since_assignee_update", "==", "12"]],
    ],
    [{"field": "updated_at", "operator": "greater_than_business_hours", "value": "8"}, None],
    # Helpdesk tickets have no due date, so nothing counts the hours to or since one.
    [{"field": "until_due_date", "operator": "less_than", "value": "24"}, None],
    [{"field": "due_date", "operator": "greater_than", "value": "24"}, None],
    [{"field": "assigned_at", "operator": "greater_than", "value": "24"}, None],
    [{"field": "update_type", "operator": "is", "value": "Create"}, None],
    [{"field": "status", "operator": "changed", "value": None}, None],
    [{"field": "assignee_id", "operator": "is", "value": "current_user"}, None],
    [{"field": "role", "operator": "is", "value": "end_user"}, None],
    [{"field": "comment_is_public", "operator": "is", "value": "true"}, None],
]

SHARED_ACTIONS = [
    [{"field": "status", "value": "pending"}, row("status", "Pending")],
    [{"field": "priority", "value": "normal"}, row("priority", "Medium")],
    [{"field": "type", "value": "task"}, row("ticket_type", "Task")],
    [{"field": "group_id", "value": "10"}, row("agent_group", "Support")],
    [{"field": "group_id", "value": "99"}, None],
    [{"field": "assignee_id", "value": "7"}, row("_assignee", "agent@example.test")],
    [{"field": "assignee_id", "value": ""}, row("_assignee", "-")],
    [{"field": "current_tags", "value": "vip escalated"}, row("_add_tags", "vip,escalated")],
    [{"field": "remove_tags", "value": "vip"}, row("_remove_tags", "vip")],
    [{"field": "satisfaction_score", "value": "offered"}, row(targets.SATISFACTION_OFFERED, "1")],
    [
        {"field": "comment_value__internal_note", "value": ["channel:web", "Escalated {{ticket.id}}"]},
        row("_add_comment", message="Escalated {{ ticket.name }}"),
    ],
    [{"field": "reply_public", "value": "We are on it"}, row("_autoreply", message="We are on it")],
    [
        {
            "field": "notification_user",
            "value": ["requester_id", "Re: {{ticket.title}}", "Hello {{ticket.requester.first_name}}\nThanks"],
        },
        row(
            "user_email",
            "Requester",
            category="Notify By",
            subject="Re: {{ ticket.subject }}",
            message="Hello {{ requester.first_name }}<br>Thanks",
        ),
    ],
    [
        {"field": "notification_group", "value": ["group_id", "New ticket", "See it"]},
        row("team_email", "_assigned_team", category="Notify By", subject="New ticket", message="See it"),
    ],
    [{"field": "notification_webhook", "value": ["1", "{}"]}, None],
]

TRIGGER_ACTIONS = [[{"field": "assignee_id", "value": "current_user"}, row("_assignee", "(current_user)")]]
AUTOMATION_ACTIONS = [[{"field": "assignee_id", "value": "current_user"}, None]]


class TestTriggerTranslation(UnitTestCase):
    def test_conditions(self):
        with patch.object(targets, "extended", return_value=True):
            for zendesk_condition, expected in SHARED_CONDITIONS + TRIGGER_CONDITIONS:
                self.assertEqual(condition(TRIGGER, zendesk_condition), expected, zendesk_condition)

    def test_actions(self):
        with patch.object(targets, "extended", return_value=True):
            for zendesk_action, expected in SHARED_ACTIONS + TRIGGER_ACTIONS:
                self.assertEqual(action(TRIGGER, zendesk_action), expected, zendesk_action)


class TestAutomationTranslation(UnitTestCase):
    def test_conditions(self):
        with patch.object(targets, "extended", return_value=True):
            for zendesk_condition, expected in SHARED_CONDITIONS + AUTOMATION_CONDITIONS:
                self.assertEqual(condition(AUTOMATION, zendesk_condition), expected, zendesk_condition)

    def test_actions(self):
        with patch.object(targets, "extended", return_value=True):
            for zendesk_action, expected in SHARED_ACTIONS + AUTOMATION_ACTIONS:
                self.assertEqual(action(AUTOMATION, zendesk_action), expected, zendesk_action)


class TestSetTags(UnitTestCase):
    """Set tags replaces every tag on the ticket. It migrates when the site's app can do the same in a rule."""

    def test_set_tags_becomes_the_apps_set_tags_action(self):
        with patch.object(targets, "rules_set_tags", return_value=True):
            for context in (TRIGGER, AUTOMATION):
                with self.subTest(context):
                    self.assertEqual(
                        action(context, {"field": "set_tags", "value": "vip escalated"}),
                        row(targets.RULE_SET_TAGS, "vip,escalated"),
                    )

    def test_set_tags_to_none_removes_every_tag(self):
        with patch.object(targets, "rules_set_tags", return_value=True):
            for value in ("", "   "):
                self.assertEqual(action(TRIGGER, {"field": "set_tags", "value": value}), row(targets.RULE_SET_TAGS, ""))

    def test_an_app_that_only_adds_and_removes_tags_leaves_the_rule_out(self):
        with patch.object(targets, "rules_set_tags", return_value=False):
            with self.assertRaisesRegex(Untranslatable, "add and remove tags only"):
                translator(TRIGGER).action({"field": "set_tags", "value": "vip"})

    def test_the_app_is_asked_whether_its_rules_can_set_tags(self):
        import sys
        from types import SimpleNamespace

        with patch.object(targets, "extended", return_value=False):
            self.assertFalse(targets.rules_set_tags())
        for actions, expected in ((("_add_tags", "_set_tags"), True), (("_add_tags", "_remove_tags"), False)):
            validation = SimpleNamespace(SPECIAL_TICKET_ACTIONS=actions)
            with (
                patch.object(targets, "extended", return_value=True),
                patch.dict(sys.modules, {"frappe_helpdesk_essentials.rules.validation": validation}),
            ):
                self.assertEqual(targets.rules_set_tags(), expected)


class TestStockTarget(UnitTestCase):
    """A value that only frappe_helpdesk_essentials stores has no condition or action without it."""

    def test_extended_only(self):
        with patch.object(targets, "extended", return_value=False):
            for zendesk_condition in (
                {"field": "satisfaction_score", "operator": "is", "value": "offered"},
                {"field": "custom_fields_500", "operator": "is", "value": "sentiment__negative"},
            ):
                self.assertIsNone(condition(TRIGGER, zendesk_condition), zendesk_condition)
            self.assertIsNone(action(TRIGGER, {"field": "satisfaction_score", "value": "offered"}))


class TestWholeRules(UnitTestCase):
    """A rule is translated whole or left out whole, never with a condition dropped."""

    def migration(self, cls):
        migration = bare(
            cls,
            doctype=targets.TRIGGER if cls is TriggerMigration else targets.AUTOMATION,
            dry_run=True,
            left_out_items=[],
            _ticket_columns={"name", "subject", "ticket_type"},
            group_id_map={"10": "Support"},
            ticket_field_id_map=FIELDS,
        )
        migration.get_assignee_name = lambda user_id: USERS.get(user_id, "")
        return migration

    def test_translated(self):
        migration = self.migration(TriggerMigration)
        rule = {
            "id": 1,
            "title": "Tag VIP",
            "conditions": {
                "all": [{"field": "update_type", "operator": "is", "value": "Create"}],
                "any": [{"field": "group_id", "operator": "is", "value": "10"}],
            },
            "actions": [{"field": "current_tags", "value": "vip"}],
        }
        meet_all, meet_any, actions = migration.translate_rule(rule)
        self.assertEqual(meet_all, [["Ticket", "_ticket_event", "is", "created"]])
        self.assertEqual(meet_any, [["Ticket", "agent_group", "==", "Support"]])
        rows = migration.action_rows("Tag VIP", actions)
        self.assertEqual(
            [{key: action_row[key] for key in ("parent", "parenttype", "idx")} for action_row in rows],
            [{"parent": "Tag VIP", "parenttype": targets.TRIGGER, "idx": 1}],
        )
        self.assertEqual(rows[0][targets.ACTION_FIELDS["sub_category"]], "_add_tags")
        self.assertEqual(migration.left_out_items, [])

    def test_one_untranslatable_condition_leaves_the_rule_out(self):
        migration = self.migration(TriggerMigration)
        rule = {
            "id": 2,
            "title": "Web only",
            "conditions": {
                "all": [
                    {"field": "update_type", "operator": "is", "value": "Create"},
                    {"field": "current_via_id", "operator": "is", "value": "4"},
                ]
            },
            "actions": [{"field": "status", "value": "open"}],
        }
        self.assertIsNone(migration.translate_rule(rule))
        self.assertEqual(len(migration.left_out_items), 1)
        self.assertIn("'Web only'", migration.left_out_items[0])

    def test_no_condition_left_leaves_the_rule_out(self):
        migration = self.migration(AutomationMigration)
        rule = {
            "id": 3,
            "title": "Public",
            "conditions": {"all": [{"field": "ticket_is_public", "operator": "is", "value": "public"}]},
            "actions": [{"field": "status", "value": "open"}],
        }
        self.assertIsNone(migration.translate_rule(rule))
        self.assertIn("no condition left", migration.left_out_items[0])

    def test_ticket_types_a_rule_uses_are_created_with_it(self):
        migration = self.migration(TriggerMigration)
        created = []
        migration.create_ticket_type = lambda title: created.append(title) or title
        rule = {
            "id": 4,
            "title": "Tasks",
            "conditions": {"all": [{"field": "type", "operator": "is", "value": "problem"}]},
            "actions": [{"field": "type", "value": "task"}],
        }
        self.assertIsNotNone(migration.translate_rule(rule))
        self.assertEqual(sorted(created), ["Problem", "Task"])
        # A rule left out creates nothing.
        created.clear()
        rule["conditions"]["all"].append({"field": "current_via_id", "operator": "is", "value": "4"})
        self.assertIsNone(migration.translate_rule(rule))
        self.assertEqual(created, [])


class TestFlatAutomations(UnitTestCase):
    """frappe_helpdesk_essentials checks automation conditions as flat lists.

    An OR group is moved into meet_any when that keeps its meaning, and the rule is left out when it does not.
    """

    def rule(self, all_=(), any_=()):
        try:
            return translator(AUTOMATION).rule({"all": list(all_), "any": list(any_)})
        except Untranslatable:
            return None

    def test_one_or_group_becomes_meet_any(self):
        pending = {"field": "status", "operator": "is", "value": "pending"}
        words = {"field": "subject_includes_word", "operator": "includes", "value": "refund chargeback"}
        self.assertEqual(
            self.rule([pending, words]),
            (
                [["Ticket", "status", "==", "Pending"]],
                [["Ticket", "subject", "like", "refund"], ["Ticket", "subject", "like", "chargeback"]],
            ),
        )
        self.assertEqual(
            self.rule([pending], [words, {"field": "priority", "operator": "is", "value": "high"}]),
            (
                [["Ticket", "status", "==", "Pending"]],
                [
                    ["Ticket", "subject", "like", "refund"],
                    ["Ticket", "subject", "like", "chargeback"],
                    ["Ticket", "priority", "==", "High"],
                ],
            ),
        )

    def test_an_assignee_or_requester_that_is_no_user_id_is_left_out(self):
        def users_export(user_id):
            int(user_id)  # The export's ids are numbers, so its query fails on anything else.
            return USERS.get(user_id, "")

        for context, zendesk_condition in (
            (TRIGGER, {"field": "assignee_id", "operator": "value", "value": ""}),  # Changed to no assignee.
            (AUTOMATION, {"field": "assignee_id", "operator": "is", "value": "x"}),
            (TRIGGER, {"field": "requester_id", "operator": "is", "value": "{{ticket.requester.id}}"}),
        ):
            rule_translator = translator(context)
            rule_translator.user_email = users_export
            with self.subTest(zendesk_condition), self.assertRaises(Untranslatable):
                rule_translator.conditions([zendesk_condition])

    def test_an_or_group_beside_meet_any_is_left_out(self):
        words = {"field": "subject_includes_word", "operator": "includes", "value": "refund chargeback"}
        self.assertIsNone(self.rule([words], [{"field": "priority", "operator": "is", "value": "high"}]))
        self.assertIsNone(self.rule([words, {**words, "value": "late slow"}]))


class TestMacroTicketTypes(UnitTestCase):
    """A macro that sets a type creates it, or Helpdesk's validation refuses the macro."""

    @patch.object(targets, "set_tags_to_none", return_value=False)  # An app that refuses it.
    def test_type_a_macro_sets_is_created(self, _set_tags_to_none):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macros

        migration = bare(
            macros.MacrosMigration,
            doctype=targets.MACRO,
            dry_run=False,
            ticket_field_keys={},
            ticket_fields={},
            group_id_map={},
            user_id_map={},
            left_out_items=[],
        )
        migration._logger = MagicMock()
        with patch.object(macros, "ensure_ticket_type") as ensure:
            self.assertEqual(migration.macro_action("type", "task"), ("ticket_type", "Task"))
            migration.transform_macro({"id": 1, "title": "Task", "actions": [{"field": "type", "value": "task"}]})
            ensure.assert_called_once_with("Task", False)
            ensure.reset_mock()
            # A macro Helpdesk would refuse is left out whole, so it creates no type either.
            refused = [{"field": "type", "value": "task"}, {"field": "set_tags", "value": ""}]
            migration.transform_macro({"id": 2, "title": "Clear", "actions": refused})
            ensure.assert_not_called()


class TestRuleConditionMeaning(UnitTestCase):
    """Each Zendesk condition keeps its meaning, or the rule is left out."""

    def rule(self, context, all_=(), any_=()):
        try:
            return translator(context).rule({"all": list(all_), "any": list(any_)})
        except Untranslatable:
            return None

    def test_an_always_true_any_condition_makes_the_any_list_true(self):
        public = {"field": "ticket_is_public", "operator": "is", "value": "public"}
        vip = {"field": "current_tags", "operator": "includes", "value": "vip"}
        pending = {"field": "status", "operator": "is", "value": "pending"}
        pending_leaf = [["Ticket", "status", "==", "Pending"]]
        # Zendesk runs these on every pending ticket, tagged vip or not.
        self.assertEqual(self.rule(TRIGGER, [pending], [public, vip]), (pending_leaf, []))
        self.assertEqual(self.rule(AUTOMATION, [pending], [public, vip]), (pending_leaf, []))
        self.assertEqual(self.rule(TRIGGER, [pending], [public]), (pending_leaf, []))
        # Without other conditions the rule runs on every ticket, which Helpdesk cannot express.
        self.assertIsNone(self.rule(TRIGGER, [], [public, vip]))

    def test_update_type_follows_its_operator_and_value(self):
        def update_type(operator, value):
            return condition(TRIGGER, {"field": "update_type", "operator": operator, "value": value})

        self.assertEqual(update_type(None, "Change"), [["Ticket", "_ticket_event", "is", "updated"]])
        self.assertEqual(update_type("is_not", "Create"), [["Ticket", "_ticket_event", "is", "updated"]])
        self.assertEqual(update_type("is_not", "Change"), [["Ticket", "_ticket_event", "is", "created"]])
        self.assertIsNone(update_type("is", "Merge"))

    def test_is_and_is_not_match_the_whole_text(self):
        def words(field, operator, value="refund request"):
            return condition(TRIGGER, {"field": field, "operator": operator, "value": value})

        self.assertEqual(words("subject_includes_word", "is"), [["Ticket", "subject", "like", "refund request"]])
        self.assertEqual(
            words("subject_includes_word", "is_not"), [["Ticket", "subject", "not like", "refund request"]]
        )
        self.assertEqual(
            words("comment_includes_word", "is"),
            [
                [
                    ["Ticket", "_communication_text", "like", "refund request"],
                    "or",
                    ["Ticket", "_comment_text", "like", "refund request"],
                ]
            ],
        )

    def test_a_drop_down_condition_compares_the_label_the_ticket_holds(self):
        options = [
            {"name": "Payout Delay", "value": "payout_delay"},
            {"name": "Payout Denied", "value": "payout_denied"},
        ]

        class Cursor:
            def execute(self, query):
                pass

            def fetchall(self):
                return [(26440354760475, None, "Payout Subcategory", "tagger", options)]

        # What the trigger and automation steps read of each ticket field.
        fields = custom_fields.rule_fields(Cursor())
        rules = RuleTranslator(
            TRIGGER,
            DUMMY,
            group_id_map={},
            ticket_field_id_map=fields,
            user_email=USERS.get,
            ticket_columns={"zendesk_payout_subcategory"},
        )
        with patch.object(type(DUMMY), "ticket_field_target", return_value="zendesk_payout_subcategory"):
            translated = rules.conditions(
                [{"field": "custom_fields_26440354760475", "operator": "is", "value": "payout_delay"}]
            )
        self.assertEqual(translated, [["Ticket", "zendesk_payout_subcategory", "==", "Payout Delay"]])

    def test_actions_never_look_up_a_user_that_is_no_id(self):
        def users_export(user_id):
            int(user_id)  # The export's ids are numbers, so its query fails on anything else.
            return USERS.get(user_id, "")

        for zendesk_action in (
            {"field": "assignee_id", "value": "x"},
            {"field": "notification_user", "value": ["{{ticket.assignee.id}}", "Subject", "Body"]},
        ):
            rule_translator = translator(TRIGGER)
            rule_translator.user_email = users_export
            with self.subTest(zendesk_action), self.assertRaises(Untranslatable):
                rule_translator.action(zendesk_action)
        rule_translator = translator(TRIGGER)
        rule_translator.user_email = users_export
        notify = rule_translator.action({"field": "notification_user", "value": ["7", "Subject", "Body"]})
        self.assertEqual(notify["value"], "agent@example.test")


def users_export_file(folder, rows):
    """A pulled-export file in *folder* with a users table of *rows* (id, email, updated_at, ctid), in that order."""
    import os

    import duckdb

    from zendesk_to_frappe_helpdesk.zendesk_migration.source import duck

    path = os.path.join(folder, "export.duckdb")
    db = duckdb.connect(path)
    db.execute("CREATE TABLE zendesk_incremental_users (id BIGINT, email VARCHAR, updated_at TIMESTAMP, ctid BIGINT)")
    db.executemany("INSERT INTO zendesk_incremental_users VALUES (?, ?, ?, ?)", rows)
    db.close()
    return duck.connect(path)


def two_rows_of_user_7(latest_first: bool):
    from datetime import datetime

    old = (7, "old@example.test", datetime(2026, 1, 1), 1)
    new = (7, "new@example.test", datetime(2026, 2, 1), 2)
    return [new, old] if latest_first else [old, new]


class TestRuleUserLookup(UnitTestCase):
    """The rule steps name the site user of a Zendesk user id as apply will find it."""

    def lookup(self, conn, cls=TriggerMigration, **attrs):
        return bare(cls, postgres_conn=conn, user_collection_name="zendesk_incremental_users", **attrs)

    def test_the_latest_row_of_a_user_gives_the_email(self):
        import tempfile

        import frappe

        with tempfile.TemporaryDirectory() as folder:
            conn = users_export_file(folder, two_rows_of_user_7(latest_first=False))
            try:
                for cls in (TriggerMigration, AutomationMigration):
                    migration = self.lookup(conn, cls, planned_users=set())
                    with patch.object(
                        frappe.db, "get_value", side_effect=lambda doctype, filters, field: filters["email"]
                    ):
                        self.assertEqual(migration.get_assignee_name("7"), "new@example.test", cls)
            finally:
                conn.close()

    def test_a_user_the_plan_creates_counts_as_on_the_site(self):
        import tempfile

        import frappe

        with tempfile.TemporaryDirectory() as folder:
            conn = users_export_file(folder, two_rows_of_user_7(latest_first=True))
            try:
                migration = self.lookup(conn, planned_users={"new@example.test"})
                with patch.object(frappe.db, "get_value", return_value=None):
                    self.assertEqual(migration.get_assignee_name("7"), "new@example.test")
                migration = self.lookup(conn, planned_users=set())
                with patch.object(frappe.db, "get_value", return_value=None):
                    self.assertEqual(migration.get_assignee_name("7"), "")
            finally:
                conn.close()

    def test_a_later_migration_looks_the_site_up_again(self):
        """Two migration objects may hash alike, as when a forked worker reuses an address. Neither sees the
        other's answers."""
        import tempfile

        import frappe

        class SameHash(TriggerMigration):
            def __hash__(self):
                return 0

        with tempfile.TemporaryDirectory() as folder:
            conn = users_export_file(folder, [(7, "agent@example.test", None, 1)])
            try:
                with patch.object(frappe.db, "get_value", return_value=None):
                    self.assertEqual(self.lookup(conn, SameHash, planned_users=set()).get_assignee_name("7"), "")
                with patch.object(frappe.db, "get_value", return_value="agent@example.test"):
                    self.assertEqual(
                        self.lookup(conn, SameHash, planned_users=set()).get_assignee_name("7"), "agent@example.test"
                    )
            finally:
                conn.close()

    def test_a_trigger_without_a_category_links_to_none(self):
        from unittest.mock import MagicMock

        import frappe

        migration = bare(
            TriggerMigration,
            doctype=targets.TRIGGER,
            collection_name="zendesk_triggers",
            dry_run=True,
            start=0,
            limit=1000,
            keep_active=False,
            with_intent=False,
        )
        migration.postgres_conn = MagicMock()
        migration.postgres_conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (1,)
        migration.get_data = MagicMock(side_effect=[[{"id": 1, "title": "No category", "category_id": None}], []])
        migration.translate_rule = lambda doc: ([["Ticket", "status", "==", "Open"]], [], [])
        migration.action_rows = lambda rule_name, actions: []
        inserted = []
        migration.bulk_insert = lambda batch, doctype=None: inserted.extend(batch)
        with patch.object(targets, "extended", return_value=True), patch.object(frappe.db, "commit"):
            migration.migrate()
        self.assertIsNone(inserted[0][targets.RULE_FIELDS["category"]])


class TestMacroReporting(UnitTestCase):
    """A macro is imported without the actions and placeholders Helpdesk cannot hold, and each one is reported."""

    def test_every_placeholder_without_a_helpdesk_variable_is_found(self):
        from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import convert_jinja_variables

        html, replaced, unmapped, tokens = convert_jinja_variables(
            "{{ticket.title}} #{{ ticket.id }}: {{ticket.description}} {{ ticket.url }} {{ticket.link}}"
        )
        self.assertEqual(
            html,
            "{{ ticket.subject }} #{{ ticket.name }}: {{ ticket.description }} "
            "<!-- UNMAPPED: {{ ticket.url }} --> <!-- UNMAPPED: {{ticket.link}} -->",
        )
        self.assertEqual((replaced, unmapped, tokens), (3, 2, ["{{ ticket.url }}", "{{ticket.link}}"]))

    def test_the_latest_row_of_a_user_gives_the_email(self):
        import tempfile

        from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import MacrosMigration
        from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import ViewsMigration

        with tempfile.TemporaryDirectory() as folder:
            conn = users_export_file(folder, two_rows_of_user_7(latest_first=True))
            try:
                for cls in (MacrosMigration, ViewsMigration):
                    migration = bare(cls, postgres_conn=conn, user_collection_name="zendesk_incremental_users")
                    migration._prefetch_users()
                    self.assertEqual(migration.user_id_map, {"7": "new@example.test"}, cls)
            finally:
                conn.close()

    def test_a_partly_migrated_macro_is_reported_and_owned(self):
        from unittest.mock import MagicMock

        import frappe

        from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macros

        migration = bare(
            macros.MacrosMigration,
            doctype=targets.MACRO,
            collection_name="zendesk_macros",
            dry_run=True,
            start=0,
            limit=1000,
            user_id_map={"5": None},  # The owner's email is invalid.
            group_id_map={},
            ticket_field_keys={},
            ticket_fields={},
        )
        migration._logger = MagicMock()
        migration.postgres_conn = MagicMock()
        migration.postgres_conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (1,)
        macro = {
            "id": 900,
            "title": "Refund",
            "restriction": {"type": "User", "id": 5},
            "actions": [
                {"field": "comment_value", "value": "See {{ ticket.url }}"},
                {"field": "custom_status_id", "value": "123"},
            ],
        }
        migration.get_data = MagicMock(side_effect=[[macro], []])
        inserted = []
        migration.bulk_insert = lambda batch, doctype=None: inserted.append((doctype, batch))
        with (
            patch.object(targets, "extended", return_value=True),
            patch.object(macros, "migrated_macro_ids", return_value=set()),
        ):
            migration.migrate()
        self.assertEqual(inserted[0][1][0]["owner"], frappe.session.user)
        warnings = str(migration._logger.warning.call_args_list)
        self.assertIn("custom_status_id", warnings)
        self.assertIn("{{ ticket.url }}", warnings)


class TestMacrosHelpdeskRefuses(UnitTestCase):
    """A macro holds what Zendesk does with it, or is left out whole when Helpdesk would refuse it."""

    def migration(self):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macros

        migration = bare(
            macros.MacrosMigration,
            doctype=targets.MACRO,
            dry_run=True,
            user_id_map={},
            group_id_map={"10": "Support"},
            ticket_field_keys={},
            ticket_fields={},
            left_out_items=[],
        )
        migration._logger = MagicMock()
        return migration

    def build(self, actions, restriction=None):
        parent, rows, stats = self.migration().transform_macro(
            {"id": 900, "title": "Refund", "restriction": restriction, "actions": actions}
        )
        fields = targets.MACRO_ACTION_FIELDS
        return parent, [(row[fields["field"]], row[fields["value"]]) for row in rows], stats

    def test_repeated_actions_end_as_zendesk_leaves_the_ticket(self):
        _parent, rows, stats = self.build(
            [
                {"field": "current_tags", "value": "vip refund"},
                {"field": "priority", "value": "low"},
                {"field": "current_tags", "value": "refund billing"},
                {"field": "priority", "value": "urgent"},
            ]
        )
        from zendesk_to_frappe_helpdesk.zendesk_migration.profile import active_profile

        priority = active_profile().priority_map["urgent"]
        self.assertEqual(rows, [("_add_tags", "vip,refund,billing"), ("priority", priority)])
        self.assertIsNone(stats["refusal"])

    def test_a_tag_action_with_no_tags_is_dropped_and_reported(self):
        _parent, rows, stats = self.build(
            [{"field": "remove_tags", "value": "  "}, {"field": "comment_value", "value": "<p>Thanks</p>"}]
        )
        self.assertEqual(rows, [])
        self.assertEqual([skipped["field"] for skipped in stats["skipped_actions"]], ["_remove_tags"])
        self.assertIsNone(stats["refusal"])

    def test_a_response_with_no_text_is_no_response(self):
        parent, rows, stats = self.build(
            [{"field": "comment_value_html", "value": "<p> </p>"}, {"field": "status", "value": "solved"}]
        )
        self.assertEqual((parent[targets.MACRO_FIELDS["has_response"]], len(rows)), (0, 1))
        self.assertIsNone(stats["refusal"])

    @patch.object(targets, "set_tags_to_none", return_value=False)  # An app that refuses it.
    def test_what_helpdesk_would_refuse_is_named(self, _set_tags_to_none):
        cases = {
            "removes every tag": [{"field": "set_tags", "value": ""}],
            "no action or response": [{"field": "comment_value_html", "value": "<br>"}],
            "cannot read": [{"field": "comment_value", "value": "{% unless ticket.status %}Hi{% endunless %}"}],
        }
        for expected, actions in cases.items():
            self.assertIn(expected, self.build(actions)[2]["refusal"])
        unmapped_team = self.build([{"field": "status", "value": "open"}], {"type": "Group", "id": 99})
        self.assertIn("not migrated as teams", unmapped_team[2]["refusal"])
        mapped_team = self.build([{"field": "status", "value": "open"}], {"type": "Group", "id": 10})
        self.assertIsNone(mapped_team[2]["refusal"])

    @patch.object(targets, "set_tags_to_none", return_value=False)  # An app that refuses it.
    def test_a_refused_macro_is_left_out_of_the_plan_and_the_run(self, _set_tags_to_none):
        from unittest.mock import MagicMock

        from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macros

        refused = {"id": 901, "title": "Clear", "actions": [{"field": "set_tags", "value": ""}]}
        kept = {"id": 902, "title": "Solve", "actions": [{"field": "status", "value": "solved"}]}
        planner = self.migration()
        planner.get_data = MagicMock(return_value=[refused, kept])
        self.assertEqual(planner.migratable_ids(), {"902"})
        self.assertEqual(len(planner.left_out_items), 1)
        self.assertIn("macro 901 'Clear'", planner.left_out_items[0])

        runner = self.migration()
        runner.collection_name, runner.start, runner.limit = "zendesk_macros", 0, 1000
        runner.postgres_conn = MagicMock()
        runner.postgres_conn.cursor.return_value.__enter__.return_value.fetchone.return_value = (2,)
        runner.get_data = MagicMock(side_effect=[[refused, kept], []])
        inserted = []
        runner.bulk_insert = lambda batch, doctype=None: inserted.extend(batch if doctype is None else [])
        with (
            patch.object(targets, "extended", return_value=True),
            patch.object(macros, "migrated_macro_ids", return_value=set()),
        ):
            runner.migrate()
        self.assertEqual([row["name"] for row in inserted], [macros.macro_name(902)])
        self.assertEqual(runner.left_out_items, planner.left_out_items)


class TestViewMeaning(UnitTestCase):
    """A view filter keeps the Zendesk view's meaning, or the view goes to manual review."""

    def migration(self, **attrs):
        from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import ViewsMigration

        return bare(
            ViewsMigration,
            group_id_map={"10": "Support"},
            user_id_map={"7": "agent@example.test"},
            unmapped_group_ids=set(),
            ticket_field_keys={},
            ticket_fields={},
            _hd_status_order=[(1, "Open"), (2, "Pending"), (3, "Solved"), (4, "Closed")],
            **attrs,
        )

    def filters(self, *conditions):
        return self.migration().build_filters({"conditions": {"all": list(conditions), "any": []}})

    def test_hours_since_an_update_or_a_status_greater_than_need_manual_review(self):
        """Every Frappe timespan is a closed range, so none holds the tickets older than some hours."""
        for field in ("updated_at", "PENDING", "SOLVED"):
            with self.subTest(field), patch.object(targets, "extended", return_value=True):
                self.assertIsNone(self.filters({"field": field, "operator": "greater_than", "value": "48"})[0])

    def test_hours_since_created_filter_on_creation_even_without_the_app(self):
        """Zendesk's NEW counts the hours since the ticket was created, which every site records."""
        with patch.object(targets, "extended", return_value=False):
            filters, _reasons = self.filters({"field": "NEW", "operator": "less_than", "value": "24"})
            self.assertEqual(list(filters["creation"]), ["timespan", "today"])
            self.assertNotIn("status", filters)
            self.assertIsNone(self.filters({"field": "NEW", "operator": "greater_than", "value": "24"})[0])

    def test_hours_since_an_update_less_than_reach_up_to_now_with_a_warning(self):
        from frappe.utils import get_timespan_date_range, getdate

        for hours in ("24", "48", "168", "720", "8760"):
            with self.subTest(hours):
                filters, reasons = self.filters({"field": "updated_at", "operator": "less_than", "value": hours})
                operator, timespan = filters["modified"]
                self.assertEqual(operator, "timespan")
                self.assertEqual(getdate(get_timespan_date_range(timespan)[1]), getdate())
                self.assertTrue(reasons)

    def test_an_assignee_filter_finds_its_user(self):
        import frappe

        migration = self.migration()
        filters = migration.build_filters(
            {"conditions": {"all": [{"field": "assignee_id", "operator": "is", "value": "7"}], "any": []}}
        )[0]
        self.assertEqual(filters, {"_assign": ["like", "%agent@example.test%"]})
        on_site = {"agent@example.test"}
        with patch.object(frappe.db, "exists", side_effect=lambda doctype, name=None, *args, **kwargs: name in on_site):
            self.assertEqual(migration.validate_filters(filters), [])
            self.assertEqual(
                migration.validate_filters({"_assign": ["not like", "%gone@example.test%"]}),
                ["user 'gone@example.test' not found"],
            )

    def test_a_personal_view_of_a_user_the_plan_creates_is_migrated(self):
        import frappe

        from zendesk_to_frappe_helpdesk.zendesk_migration.views.migrate import (
            Untranslatable as ViewUntranslatable,
        )

        view = {"restriction": {"type": "User", "id": 7}}
        with (
            patch.object(targets, "extended", return_value=False),
            patch.object(frappe.db, "exists", return_value=False),
        ):
            access = self.migration(planned_users={"agent@example.test"})._build_access(view, [])
            self.assertEqual(access, {"public": 0, "user": "agent@example.test"})
            with self.assertRaises(ViewUntranslatable):
                self.migration(planned_users=set())._build_access(view, [])


def macros_step():
    from zendesk_to_frappe_helpdesk.zendesk_migration.macros import migrate as macros

    migration = bare(
        macros.MacrosMigration,
        doctype=targets.MACRO,
        dry_run=True,
        user_id_map={},
        group_id_map={"10": "Support"},
        ticket_field_keys={},
        ticket_fields={},
        left_out_items=[],
    )
    migration._logger = MagicMock()
    return migration


class TestMacroRefusalReasons(UnitTestCase):
    """What refusal and template_error say about a macro, apart from transform_macro."""

    @patch.object(targets, "set_tags_to_none", return_value=False)  # An app that refuses it.
    def test_a_macro_is_refused_for_one_reason_in_a_fixed_order_and_only_an_unreadable_template_is_an_error(
        self, _set_tags_to_none
    ):
        field, value = targets.MACRO_ACTION_FIELDS["field"], targets.MACRO_ACTION_FIELDS["value"]
        status = {field: "status", value: "open"}
        clear_tags = {field: "_set_tags", value: ""}
        migration = macros_step()
        # Clearing the tags is named first, even when the macro is also for a group that is not a team.
        self.assertIn("removes every tag", migration.refusal("Team", ["99"], [clear_tags], None))
        self.assertIn("no action or response", migration.refusal("Global", False, [], None))
        self.assertIn("not migrated as teams", migration.refusal("Team", ["99"], [status], None))
        self.assertIsNone(migration.refusal("Global", False, [], "<p>Hi</p>"))
        # One group the export has is enough, whatever else the restriction lists.
        self.assertIsNone(migration.refusal("Team", ["99", "10"], [status], None))
        self.assertIn("line 1", migration.refusal("Global", False, [status], "<p>{% if ticket.status %}</p>"))

        from zendesk_to_frappe_helpdesk.zendesk_migration.macros.migrate import convert_jinja_variables, template_error

        self.assertIsNone(template_error("<p>Hello {{ requester.first_name }}</p>"))
        self.assertTrue(template_error("<p>{% if ticket.status %}</p>").startswith("line 1:"))
        # A placeholder with no Helpdesk variable is kept inside an HTML comment, and still reads as a template.
        html, *_rest = convert_jinja_variables("<p>{{ ticket.requester.custom_fields.vip }}</p>")
        self.assertIn("UNMAPPED", html)
        self.assertIsNone(template_error(html))


class TestMacroSetTagsToNone(UnitTestCase):
    def test_a_macro_that_removes_every_tag_migrates_where_the_app_allows_it(self):
        field, value = targets.MACRO_ACTION_FIELDS["field"], targets.MACRO_ACTION_FIELDS["value"]
        clear_tags = {field: "_set_tags", value: ""}
        with patch.object(targets, "set_tags_to_none", return_value=True):
            self.assertIsNone(macros_step().refusal("Global", False, [clear_tags], None))
        with patch.object(targets, "set_tags_to_none", return_value=False):
            self.assertIn("update the app", macros_step().refusal("Global", False, [clear_tags], None))


class TestMigratableIds(UnitTestCase):
    """The plan reads the macros a page at a time and lists each refused one once."""

    @patch.object(targets, "set_tags_to_none", return_value=False)  # An app that refuses it.
    def test_every_page_is_read_and_a_refused_macro_is_listed_once_however_often_it_is_asked(self, _set_tags_to_none):
        kept = {"id": 1, "title": "Solve", "actions": [{"field": "status", "value": "solved"}]}
        refused = {"id": 2, "title": "Clear", "actions": [{"field": "set_tags", "value": ""}]}
        later = {"id": 3, "title": "Open", "actions": [{"field": "status", "value": "open"}]}
        migration = macros_step()
        migration.get_data = MagicMock(side_effect=[[kept, refused], [later], [kept, refused], [later]])
        self.assertEqual(migration.migratable_ids(page=2), {"1", "3"})
        self.assertEqual(migration.get_data.call_args_list, [call(start=0, limit=2), call(start=2, limit=2)])
        self.assertEqual(migration.migratable_ids(page=2), {"1", "3"})
        self.assertEqual(len(migration.left_out_items), 1)
        self.assertIn("macro 2 'Clear'", migration.left_out_items[0])
        migration._logger.warning.assert_called_once()
