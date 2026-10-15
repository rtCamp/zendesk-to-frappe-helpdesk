"""What the target site can hold: stock Helpdesk, with or without the helpdesk_extended app.

Every doctype and field name helpdesk_extended provides lives in this module, and nowhere else in the
migrator. The app is detected once per process. Without it, rules, macros, view team restrictions, AI
triage and the extended ticket timestamps are skipped, and `plan` lists each with SKIP_REASON.
The migrator never creates these doctypes or fields, and never writes the app's settings.
"""

import frappe

APP = "helpdesk_extended"
SKIP_REASON = f"{APP} not installed"

# Rules ------------------------------------------------------------------------

TRIGGER_CATEGORY = "HDX Trigger Category"
TRIGGER_CATEGORY_FIELDS = {"name": "category_name", "order": "category_order"}

TRIGGER = "HDX Trigger"
AUTOMATION = "HDX Automation"
RULE_FIELDS = {
    "trigger_name": "trigger_name",
    "automation_name": "automation_name",
    "description": "description",
    "category": "trigger_category",
    "order": "trigger_order",
    "meet_all": "meet_all",
    "meet_any": "meet_any",
    "actions": "actions",
    "disabled": "disabled",
}
TRIGGER_ACTION = "HDX Trigger Action"
AUTOMATION_ACTION = "HDX Automation Action"
# Fields of a rule's action row, by role.
ACTION_FIELDS = {
    "category": "category",
    "sub_category": "sub_category",
    "value": "value",
    "subject": "subject",
    "message": "message",
}

MACRO = "HDX Macro"
MACRO_FIELDS = {
    "title": "title",
    "description": "description",
    "available_for": "available_for",
    "teams": "teams",
    "actions": "actions",
    "has_response": "has_response",
    "response_type": "response_type",
    "response": "response",
    "enabled": "enabled",
}
MACRO_ACTION = "HDX Macro Action"
MACRO_ACTION_FIELDS = {"field": "field", "value": "value"}
MACRO_TEAM = "HDX Macro Team"
MACRO_TEAM_FIELD = "team"

# Ticket fields the rules read and write --------------------------------------

# helpdesk_extended's own fields on HD Ticket; the migrator never offers them as targets.
FIELD_PREFIX = "hdx_"
STATUS_CHANGED_ON = "hdx_status_changed_on"
SOLVED_ON = "hdx_solved_on"
DIRECT_CLOSED_ON = "hdx_direct_closed_on"
SATISFACTION_OFFERED = "hdx_satisfaction_offered"
TICKET_TIMESTAMPS = (STATUS_CHANGED_ON, SOLVED_ON, DIRECT_CLOSED_ON, SATISFACTION_OFFERED)

# Views ------------------------------------------------------------------------

VIEW_TEAM_RESTRICTED = "hdx_team_restricted"
VIEW_TEAMS = "hdx_teams"
VIEW_DISABLED = "hdx_disabled"
VIEW_TEAM = "HDX View Team"
VIEW_TEAM_FIELD = "team"

# AI triage --------------------------------------------------------------------

TRIAGE = "HDX Ticket Triage"
TRIAGE_FIELDS = {
    "ticket": "ticket",
    "status": "status",
    "intent": "intent",
    "sub_intent": "sub_intent",
    "sentiment": "sentiment",
    "language": "language",
    "priority": "priority",
    "summary": "summary",
    "confidence_intent": "confidence_intent",
    "confidence_sentiment": "confidence_sentiment",
    "confidence_language": "confidence_language",
}
# Zendesk intelligent-triage field key -> triage row field.
TRIAGE_SOURCE_FIELDS = {
    "ml_triage_sentiment": TRIAGE_FIELDS["sentiment"],
    "ml_triage_intent": TRIAGE_FIELDS["intent"],
    "ml_triage_intent_confidence": TRIAGE_FIELDS["confidence_intent"],
    "ml_triage_language_confidence": TRIAGE_FIELDS["confidence_language"],
    "ml_triage_sentiment_confidence": TRIAGE_FIELDS["confidence_sentiment"],
    "ml_triage_language": TRIAGE_FIELDS["language"],
}
INTENT = "HDX Triage Intent"
SUB_INTENT = "HDX Triage Sub Intent"
SENTIMENT = "HDX Triage Sentiment"
TITLE_FIELD = "title"
ICON_FIELD = "icon"

# Every doctype the app provides that the migrator writes.
DOCTYPES = (
    TRIGGER_CATEGORY,
    TRIGGER,
    TRIGGER_ACTION,
    AUTOMATION,
    AUTOMATION_ACTION,
    MACRO,
    MACRO_ACTION,
    MACRO_TEAM,
    VIEW_TEAM,
    TRIAGE,
    INTENT,
    SUB_INTENT,
    SENTIMENT,
)

# What is skipped without the app, for the reconciliation report.
FEATURES = (
    "trigger categories",
    "triggers",
    "automations",
    "macros",
    "view team restrictions and disabling",
    "intents, sub-intents, sentiments and ticket triage rows",
    "extended ticket timestamps",
)

_installed: bool | None = None


def extended() -> bool:
    """Is helpdesk_extended installed on this site? Checked once per process."""
    global _installed
    if _installed is None:
        _installed = APP in frappe.get_installed_apps()
    return _installed


def reset():
    """Forget the cached check (tests switch it, and a new site may differ)."""
    global _installed
    _installed = None


def skipped_features() -> list[str]:
    """The features this site cannot take, each with its reason; empty with the app installed."""
    return [] if extended() else [f"{feature}: {SKIP_REASON}" for feature in FEATURES]
