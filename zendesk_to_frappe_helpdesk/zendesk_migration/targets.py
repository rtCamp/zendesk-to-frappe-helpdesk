"""What the target site can hold: stock Helpdesk, with or without the frappe_helpdesk_essentials app.

Every doctype and field name frappe_helpdesk_essentials provides lives in this module, and nowhere else in the
migrator. The app is detected once per site and process. Without it, rules, macros, view team restrictions, AI
triage and the extended ticket timestamps are skipped, and `plan` lists each with SKIP_REASON.
The migrator never creates these doctypes or fields, and never writes the app's settings.
"""

import frappe

APP = "frappe_helpdesk_essentials"
TITLE = "Frappe Helpdesk Essentials"  # The app's name as people see it.
SKIP_REASON = f"{TITLE} is not installed"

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

# A rule action that replaces every tag on the ticket. Older versions of the app only add and remove tags.
RULE_SET_TAGS = "_set_tags"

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

# frappe_helpdesk_essentials's own fields on HD Ticket. The migrator never offers them as targets.
FIELD_PREFIX = "hdx_"
STATUS_CHANGED_ON = "hdx_status_changed_on"
SOLVED_ON = "hdx_solved_on"
DIRECT_CLOSED_ON = "hdx_direct_closed_on"
SATISFACTION_OFFERED = "hdx_satisfaction_offered"
TICKET_TIMESTAMPS = (STATUS_CHANGED_ON, SOLVED_ON, DIRECT_CLOSED_ON, SATISFACTION_OFFERED)
CREATED_PASS_PENDING = "hdx_created_pass_pending"  # The app's own bookkeeping: no rule action may set it.

# Views ------------------------------------------------------------------------

VIEW_TEAM_RESTRICTED = "hdx_team_restricted"
VIEW_TEAMS = "hdx_teams"
VIEW_DISABLED = "hdx_disabled"
VIEW_TEAM = "HDX View Team"
VIEW_TEAM_FIELD = "team"

# AI triage --------------------------------------------------------------------

# A ticket's triage result is held in fields on HD Ticket itself, at permission level 1 (agents only).
TRIAGE_FIELDS = {
    "status": "hdx_triage_status",
    "intent": "hdx_intent",
    "sub_intent": "hdx_sub_intent",
    "sentiment": "hdx_sentiment",
    "language": "hdx_language",
    "priority": "hdx_ai_priority",
    "summary": "hdx_ai_summary",
    "confidence_intent": "hdx_intent_confidence",
    "confidence_sentiment": "hdx_sentiment_confidence",
    "confidence_language": "hdx_language_confidence",
}
TRIAGE_DONE = "Completed"
# The app's history of triage runs, one row per run. The migrator writes none. Deleting a ticket by SQL
# skips the app's own on_trash, so the migrator deletes the ticket's rows itself.
TRIAGE_LOG = "HDX Triage Log"
TRIAGE_LOG_TICKET = "ticket"
# Ticket fields a macro may set. Rules and macros cannot set the triage status or the confidences.
TRIAGE_SETTABLE = tuple(
    TRIAGE_FIELDS[key] for key in ("intent", "sub_intent", "sentiment", "language", "priority", "summary")
)
# Zendesk intelligent-triage field key -> ticket field.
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

# With both settings on, the app triages every new ticket through its AI provider. Migrated tickets would
# then be sent to the provider, at a cost, and their imported triage overwritten.
SETTINGS = "HDX Settings"
AUTO_TRIAGE = ("ai_enabled", "auto_triage_on_create")

# What is skipped without the app, for the reconciliation report.
FEATURES = (
    "trigger categories",
    "triggers",
    "automations",
    "macros",
    "view team restrictions and disabling",
    "intents, sub-intents, sentiments and the tickets' AI triage fields",
    "extended ticket timestamps",
)

_installed: dict[str, bool] = {}


def extended() -> bool:
    """Return whether frappe_helpdesk_essentials is installed on this site. The check runs once per site and
    process: one web or worker process serves many sites, so one site's answer must never stand for another's."""
    site = getattr(frappe.local, "site", None)
    if site not in _installed:
        _installed[site] = APP in frappe.get_installed_apps()
    return _installed[site]


def rules_set_tags() -> bool:
    """Return whether the app's triggers and automations can set a ticket's tags, replacing the ones it has."""
    if not extended():
        return False
    try:
        from frappe_helpdesk_essentials.rules.validation import SPECIAL_TICKET_ACTIONS
    except ImportError:
        return False
    return RULE_SET_TAGS in SPECIAL_TICKET_ACTIONS


def set_tags_to_none() -> bool:
    """Return whether the app's rules and macros may set tags to none, removing every tag from the ticket.

    The app allows it from the version whose rules can set tags. Older versions refuse a macro that does it.
    """
    return rules_set_tags()


def reset():
    """Forget the cached checks. Tests switch them."""
    _installed.clear()


def auto_triage_problem() -> str:
    """Return why tickets cannot be migrated while the app triages new tickets itself, or "" when it does not."""
    if not extended() or not all(frappe.db.get_single_value(SETTINGS, setting) for setting in AUTO_TRIAGE):
        return ""
    return (
        f"{SETTINGS} triages every new ticket with AI: migrated tickets would be sent to the AI provider and "
        "their Zendesk triage overwritten. Switch off auto triage on create for the migration."
    )


def skipped_features() -> list[str]:
    """Return the features this site cannot take, each with its reason. The list is empty with the app installed."""
    return [] if extended() else [f"{feature}: {SKIP_REASON}" for feature in FEATURES]
