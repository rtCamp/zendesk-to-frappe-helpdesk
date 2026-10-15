"""Phase 5: `discover` counts the export, `init` builds a profile from it and asks what it cannot decide.

The gate: on the dummy export, `init` reproduces the dummy test profile except for exactly the
questions that profile answers (fixtures/dummy_answers.yaml)."""

import copy
import os
import tempfile

import yaml
from frappe.tests import UnitTestCase

from frappe_zendesk_helpdesk_migrator.zendesk_migration.discover import Discovery
from frappe_zendesk_helpdesk_migrator.zendesk_migration.init_profile import (
    apply_answers,
    build_suggestions,
    render,
    site_schema,
)
from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import load_profile

from .utils import StepTestCase

SITE = {
    "apps": ["frappe", "helpdesk"],
    "customer_columns": ["name", "customer_name", "domain", "acme_account_number"],
    "ticket_columns": ["name", "status", "agent_group"],
}


def field(fid, title, ftype="tagger", key=None, options=(), custom_statuses=(), active=True):
    return {
        "id": fid,
        "type": ftype,
        "key": key,
        "title": title,
        "active": active,
        "options": list(options),
        "custom_statuses": list(custom_statuses),
    }


def inventory(**over):
    base = {
        "brands": [],
        "ticket_fields": [],
        "field_usage": {},
        "users": {"roles": {}, "user_fields": {}},
        "attachments": {"total": 0, "bytes": 0, "content_types": {}, "without_extension": []},
        "rules": {"condition_fields": {}, "placeholders": {}, "custom_status_ids": {}, "view_columns": {}},
    }
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = {**base[key], **value}
        else:
            base[key] = value
    return base


def questions(out) -> set[str]:
    return {q.key for q in out.questions}


class TestInitDerivations(UnitTestCase):
    def test_hosts_come_from_active_brands(self):
        brands = [
            {"subdomain": "acme", "host_mapping": "help.acme.test", "active": True, "deleted": False},
            {"subdomain": "acme-old", "host_mapping": None, "active": True, "deleted": True},
            {"subdomain": "acme", "host_mapping": None, "active": True, "deleted": False},
        ]
        out = build_suggestions(inventory(brands=brands), SITE, "acme")
        self.assertEqual(out.profile["zendesk"]["hosts"], ["acme.zendesk.com", "help.acme.test"])
        self.assertNotIn("zendesk.hosts", questions(out))
        self.assertIn("zendesk.hosts", questions(build_suggestions(inventory(), SITE, "acme")))

    def test_custom_statuses_from_the_status_field_and_unknown_ids_asked(self):
        statuses = [{"id": "11", "category": "pending"}, {"id": "12", "category": "solved"}]
        inv = inventory(
            ticket_fields=[field("1", "Ticket status", "custom_status", custom_statuses=statuses)],
            rules={"custom_status_ids": {"11": 1, "99": 2}},
        )
        out = build_suggestions(inv, SITE, "acme")
        self.assertEqual(out.profile["statuses"]["custom"], {"11": "pending", "12": "solved"})
        (asked,) = [q for q in out.questions if q.key == "statuses.custom"]
        self.assertEqual(asked.details, ["99"])

    def test_category_is_the_used_parent_of_the_subcategory_fields(self):
        fields = [
            field("10", "Category", options=["billing", "other"]),
            field("11", "Category (old)", options=["billing", "other"]),
            field("20", "Billing Subcategory", options=["refund"]),
            field("21", "Other sub-category", options=["misc"]),
            field("30", "Intent", key="ml_triage_intent", options=["intent__a"]),
        ]
        out = build_suggestions(
            inventory(ticket_fields=fields, field_usage={"10": {"tickets": 5, "values": {}}}), SITE, "acme"
        )
        self.assertEqual(out.profile["ticket_fields"], {"category": "10"})
        # Unused, the two candidates tie: a question, not a guess.
        tied = build_suggestions(inventory(ticket_fields=fields), SITE, "acme")
        self.assertNotIn("ticket_fields", tied.profile)
        self.assertIn("ticket_fields.category", questions(tied))

    def test_without_subcategories_the_category_is_asked(self):
        out = build_suggestions(inventory(ticket_fields=[field("10", "Region", options=["eu"])]), SITE, "acme")
        self.assertIn("ticket_fields.category", questions(out))
        self.assertNotIn("ticket_fields", out.profile)

    def test_requester_fields_match_customer_columns_and_the_rest_are_skipped(self):
        inv = inventory(
            users={"user_fields": {"account_number": 10, "plan": 3}},
            rules={"condition_fields": {"requester.custom_fields.account_number": 1, "requester.custom_fields.ooo": 2}},
        )
        out = build_suggestions(inv, SITE, "acme")
        self.assertEqual(out.profile["rules"]["requester_fields"], {"account_number": "acme_account_number"})
        self.assertEqual(out.profile["rules"]["skip_conditions"], ["current_via_id", "requester.custom_fields.ooo"])
        (asked,) = [q for q in out.questions if q.key == "customers.fields"]
        self.assertEqual(asked.suggestion, {"account_number": "acme_account_number"})

    def test_placeholders_without_a_translation_are_asked(self):
        inv = inventory(rules={"placeholders": {"triggers": {"ticket.id": 3, "ticket.account": 1}, "automations": {}}})
        (asked,) = [q for q in build_suggestions(inv, SITE, "acme").questions if q.key == "rules.placeholders"]
        self.assertEqual(asked.details, ["ticket.account"])

    def test_intents_are_the_field_options_then_other_used_values(self):
        fields = [field("30", "Intent", key="ml_triage_intent", options=["intent__b", "intent__a"])]
        usage = {"30": {"tickets": 4, "values": {"intent__a": 1, "intent__z": 3}}}
        out = build_suggestions(inventory(ticket_fields=fields, field_usage=usage), SITE, "acme")
        self.assertEqual(out.profile["ai"]["intents"], ["intent__b", "intent__a", "intent__z"])
        self.assertIn("ai.sub_intents", questions(out))

    def test_names_without_an_extension_get_one_from_their_content_type(self):
        broken = [
            {"id": "5", "file_name": "image", "content_type": "image/jpeg"},
            {"id": "6", "file_name": "", "content_type": "application/pdf; charset=binary"},
            {"id": "7", "file_name": "blob", "content_type": "application/x-unheard-of"},
        ]
        out = build_suggestions(inventory(attachments={"without_extension": broken}), SITE, "acme")
        self.assertEqual(out.profile["attachments"]["file_names"], {"5": "5.jpg", "6": "6.pdf"})
        self.assertIn("1 attachment(s) without an extension and of unknown type keep their name", out.notes)

    def test_placed_files_are_asked_and_never_guessed(self):
        """Unanswered, attachments are copied into the site's storage, whichever storage app it has."""
        azure = {**SITE, "apps": [*SITE["apps"], "frappe_azure_blob_storage"]}
        for site in (SITE, azure):
            (asked,) = [
                q for q in build_suggestions(inventory(), site, "acme").questions if q.key == "attachments.file_url"
            ]
            self.assertIsNone(asked.suggestion)

    def test_team_rules_keep_helpdesks_own_shape(self):
        self.assertNotIn("teams", build_suggestions(inventory(), SITE, "acme").profile)

    def test_where_used_ticket_fields_go_is_asked(self):
        fields = [
            field("10", "Category", options=["billing"]),
            field("20", "Billing Subcategory", options=["refund"]),
            field("40", "Order number", ftype="text"),
            field("41", "Never used", ftype="text"),
        ]
        usage = {
            "10": {"tickets": 1, "values": {}},
            "20": {"tickets": 2, "values": {}},
            "40": {"tickets": 3, "values": {}},
        }
        (asked,) = [
            q
            for q in build_suggestions(inventory(ticket_fields=fields, field_usage=usage), SITE, "acme").questions
            if q.key == "ticket_fields.fields"
        ]
        self.assertEqual(asked.details, {"20": "Billing Subcategory", "40": "Order number"})

    def test_answers_close_questions_and_the_profile_loads(self):
        out = build_suggestions(inventory(), SITE, "acme")
        remaining = apply_answers(out, {"attachments.file_url": "/files/{file_name}", "ai.sub_intents": {"x": "X"}})
        self.assertNotIn("attachments.file_url", {q.key for q in remaining})
        text = render(out, remaining)
        self.assertIn("# Open questions", text)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
            handle.write(text)
        try:
            profile = load_profile(handle.name)
        finally:
            os.remove(handle.name)
        self.assertEqual((profile.name, profile.get("attachments", "file_url")), ("acme", "/files/{file_name}"))
        self.assertEqual(profile.sub_intents, {"x": "X"})


def setting_paths(data: dict) -> set[tuple]:
    """Each setting of a profile: a top-level value, or a key of a section."""
    return {
        (section, key) if isinstance(value, dict) else (section,)
        for section, value in data.items()
        for key in (value if isinstance(value, dict) else [None])
    }


def setting(data: dict, path: tuple):
    return data.get(path[0]) if len(path) == 1 else (data.get(path[0]) or {}).get(path[1])


class TestDiscover(StepTestCase):
    """The inventory against the dummy export, counted directly."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.inventory = Discovery(cls.src.conn).run()

    def test_counts(self):
        inv, src = self.inventory, self.src
        self.assertEqual(inv["tables"]["tickets"], src.value("SELECT count(*) FROM {tickets}"))
        self.assertEqual(inv["tables"]["comments"], src.value("SELECT count(*) FROM {comments}"))
        statuses = {r["status"]: r["n"] for r in src.rows("SELECT status, count(*) n FROM {tickets} GROUP BY 1")}
        self.assertEqual(inv["tickets"]["statuses"], statuses)
        self.assertEqual(inv["tickets"]["total"], sum(statuses.values()))
        self.assertEqual(sum(inv["tickets"]["custom_status_ids"].values()), sum(statuses.values()))
        self.assertEqual(
            inv["tickets"]["id_range"],
            [src.value("SELECT min(id) FROM {tickets}"), src.value("SELECT max(id) FROM {tickets}")],
        )

    def test_attachments_and_users(self):
        inv, src = self.inventory, self.src
        total = src.value(
            "SELECT count(*) FROM {comments}, jsonb_array_elements(attachments) a WHERE jsonb_typeof(attachments) = 'array'"
        )
        self.assertEqual(inv["attachments"]["total"], total)
        self.assertEqual(len(inv["attachments"]["without_extension"]), 171)
        self.assertEqual(set(inv["users"]["user_fields"]), {"amember_link", "account_number"})
        self.assertEqual(inv["brands"][0]["host_mapping"], src.value("SELECT host_mapping FROM zendesk_brands"))

    def test_triage_values_and_rules(self):
        inv, src = self.inventory, self.src
        intent_field = next(f for f in inv["ticket_fields"] if f["key"] == "ml_triage_intent")
        used = src.value(
            "SELECT count(*) FROM {tickets}, jsonb_array_elements(custom_fields) f "
            "WHERE f->>'id' = %s AND f->>'value' IS NOT NULL AND f->>'value' <> ''",
            (intent_field["id"],),
        )
        self.assertEqual(sum(inv["field_usage"][intent_field["id"]]["values"].values()), used)
        self.assertEqual(inv["rules"]["custom_status_ids"], {"12531289": 1, "12531329": 1})
        self.assertIn("requester.custom_fields.agent_ooo", inv["rules"]["condition_fields"])

    def test_every_section_is_timed(self):
        self.assertEqual(
            set(self.inventory["seconds"]),
            {"tables", "tickets", "ticket_fields", "field_usage", "users", "attachments", "brands", "rules"},
        )


class TestInitReproducesTheDummyProfile(StepTestCase):
    """The Phase 5 gate, on the dummy test profile."""

    def test_init_matches_the_profile_except_for_its_answers(self):
        from .utils import DUMMY_PROFILE

        with open(os.path.join(os.path.dirname(DUMMY_PROFILE), "dummy_answers.yaml")) as f:
            answers = yaml.safe_load(f)
        inv = Discovery(self.src.conn).run()
        out = build_suggestions(inv, site_schema(), "dummy")
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
            handle.write(render(out, out.questions))
        try:
            derived = load_profile(handle.name).data
        finally:
            os.remove(handle.name)
        dummy = load_profile(DUMMY_PROFILE).data
        differing = {
            ".".join(path)
            for path in setting_paths(dummy) | setting_paths(derived)
            if setting(dummy, path) != setting(derived, path)
        }
        self.assertEqual(differing, set(answers))
        self.assertLessEqual(set(answers), questions(out))
        # Answered as the fixture answers them, the profile is the dummy profile.
        answered = copy.deepcopy(out)
        apply_answers(answered, answers)
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as handle:
            handle.write(render(answered, []))
        try:
            self.assertEqual(load_profile(handle.name).data, dummy)
        finally:
            os.remove(handle.name)
