"""Build a client profile from an export's inventory (`discover`) and the target site.

Each setting is derived from what the data already says, or becomes a question when nothing in the
data or the site decides it. A question's setting stays at its default in the profile written; its
suggestion, if any, comes with the question.
"""

import mimetypes
import os
import re
from dataclasses import dataclass, field
from typing import Any

import yaml

from zendesk_to_frappe_helpdesk.zendesk_migration import custom_fields
from zendesk_to_frappe_helpdesk.zendesk_migration.discover import DROPDOWN_TYPES

STATUS_CATEGORIES = ("new", "open", "pending", "hold", "solved")
SUBCATEGORY_TITLE = re.compile(r"^(?P<parent>.+?)[\s_-]*sub[\s_-]?categor(?:y|ies)\b", re.IGNORECASE)
EXTENSIONS = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/heic": ".heic",
    "image/webp": ".webp",
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "application/pdf": ".pdf",
    "application/zip": ".zip",
    "text/plain": ".txt",
    "text/csv": ".csv",
}
SECTION_ORDER = (
    "name",
    "zendesk",
    "statuses",
    "ticket_fields",
    "views",
    "rules",
    "customers",
    "ai",
    "attachments",
    "users",
    "tickets",
    "teams",
)


@dataclass
class Question:
    path: tuple[str, ...]
    ask: str
    suggestion: Any = None
    details: Any = None

    @property
    def key(self) -> str:
        return ".".join(self.path)


@dataclass
class Suggestions:
    profile: dict = field(default_factory=dict)
    questions: list[Question] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def set(self, path: tuple[str, ...], value):
        node = self.profile
        for key in path[:-1]:
            node = node.setdefault(key, {})
        node[path[-1]] = value

    def ask(self, path, ask, suggestion=None, details=None):
        self.questions.append(Question(tuple(path), ask, suggestion, details))


def normalise(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", (text or "").lower()).strip("_")


def site_schema() -> dict:
    import frappe

    return {"customer_columns": sorted(frappe.db.get_table_columns("HD Customer"))}


# ---------------------------------------------------------------------------
# One function per setting
# ---------------------------------------------------------------------------


def suggest_hosts(inv: dict, out: Suggestions):
    hosts = []
    for brand in inv.get("brands") or []:
        if brand["deleted"] or not brand["active"]:
            continue
        for host in (f"{brand['subdomain']}.zendesk.com" if brand["subdomain"] else None, brand["host_mapping"]):
            if host and host not in hosts:
                hosts.append(host)
    if hosts:
        out.set(("zendesk", "hosts"), hosts)
    else:
        out.ask(
            ("zendesk", "hosts"),
            "The export has no brands: which host names serve the account's attachments "
            "(its zendesk.com subdomain and any custom domain)?",
        )


def suggest_statuses(inv: dict, out: Suggestions):
    custom = {}
    for ticket_field in inv["ticket_fields"]:
        for status in ticket_field["custom_statuses"]:
            if status["category"] in STATUS_CATEGORIES:
                custom[status["id"]] = status["category"]
    if custom:
        out.set(("statuses", "custom"), custom)
    unknown = sorted(set(inv["rules"]["custom_status_ids"]) - set(custom))
    if unknown:
        out.ask(
            ("statuses", "custom"),
            "Rules use custom status ids the export does not list: which standard status does each stand for?",
            details=unknown,
        )


def suggest_category_fields(inv: dict, out: Suggestions):
    """Suggest the category field: the drop-down whose values other drop-downs refine.

    A drop-down titled "<value> Subcategory" refines the category field that has <value> as an option."""
    usage = inv.get("field_usage") or {}
    rule_fields = inv["rules"]["condition_fields"]
    dropdowns = [
        dropdown
        for dropdown in inv["ticket_fields"]
        if dropdown["type"] in DROPDOWN_TYPES and not dropdown["key"] and dropdown["active"]
    ]
    subcategories = {}
    for dropdown in dropdowns:
        match = SUBCATEGORY_TITLE.match(dropdown["title"] or "")
        if match:
            subcategories[dropdown["id"]] = normalise(match.group("parent"))
    if not subcategories:
        if dropdowns:
            out.ask(
                ("ticket_fields", "category"),
                "Which drop-down field, if any, holds the ticket's type (its values become HD Ticket Types)?",
                details={dropdown["id"]: dropdown["title"] for dropdown in dropdowns},
            )
        return
    candidates = []
    for dropdown in dropdowns:
        if dropdown["id"] in subcategories:
            continue
        options = {normalise(option) for option in dropdown["options"]}
        parents = sum(1 for value in subcategories.values() if value in options)
        if parents:
            used = (usage.get(dropdown["id"]) or {}).get("tickets", 0) + rule_fields.get(
                f"custom_fields_{dropdown['id']}", 0
            )
            candidates.append((parents, used, dropdown))
    candidates.sort(key=lambda candidate: (candidate[0], candidate[1]), reverse=True)
    if not candidates or (len(candidates) > 1 and candidates[0][:2] == candidates[1][:2]):
        out.ask(
            ("ticket_fields", "category"),
            "Which drop-down field holds the ticket's type? Several fields could be the parent of the subcategory fields.",
            details={candidate[2]["id"]: candidate[2]["title"] for candidate in candidates},
        )
        return
    category = candidates[0][2]
    out.set(("ticket_fields", "category"), category["id"])
    out.notes.append(
        f"Category field: {category['title']} ({category['id']}), most used of {len(candidates)} candidate(s)"
    )


def suggest_ticket_fields(inv: dict, out: Suggestions):
    """Ask where each other field that tickets use should go. The target is never guessed."""
    usage = inv.get("field_usage") or {}
    category = (out.profile.get("ticket_fields") or {}).get("category")
    used = {
        ticket_field["id"]: ticket_field["title"]
        for ticket_field in inv["ticket_fields"]
        if custom_fields.is_custom(ticket_field)
        and ticket_field["id"] != category
        and (usage.get(ticket_field["id"]) or {}).get("tickets")
    }
    if used:
        out.ask(
            ("ticket_fields", "fields"),
            "Which HD Ticket field should each ticket field's values go to? A field with none is not migrated, "
            "and the plan lists it.",
            details=used,
        )


def suggest_view_columns(inv: dict, out: Suggestions):
    fields = {ticket_field["id"]: ticket_field for ticket_field in inv["ticket_fields"]}
    columns = {field_id: fields[field_id]["title"] for field_id in inv["rules"]["view_columns"] if field_id in fields}
    if not columns:
        return
    category = out.profile.get("ticket_fields", {}).get("category")
    category_options = set(fields[category]["options"]) if category in fields else None
    suggestion = {
        field_id: "ticket_type"
        for field_id in columns
        if category_options and set(fields[field_id]["options"]) == category_options
    }
    out.ask(
        ("views", "custom_columns"),
        "Views show these custom fields as columns: which HD Ticket field should each show instead?",
        suggestion=suggestion or None,
        details=columns,
    )


def suggest_requester_fields(inv: dict, site: dict, out: Suggestions):
    """Match user fields to HD Customer columns by name. Rule conditions on unmatched fields are skipped."""
    referenced = {
        name.removeprefix("requester.custom_fields.")
        for name in inv["rules"]["condition_fields"]
        if name.startswith("requester.custom_fields.")
    }
    keys = sorted(set(inv["users"]["user_fields"]) | referenced)
    matched, unmatched = {}, []
    for key in keys:
        columns = [column for column in site["customer_columns"] if column == key or column.endswith(f"_{key}")]
        if len(columns) == 1:
            matched[key] = columns[0]
        else:
            unmatched.append(key)
    if matched:
        out.set(("rules", "requester_fields"), matched)
    skipped = ["current_via_id", *(f"requester.custom_fields.{k}" for k in sorted(referenced) if k not in matched)]
    out.set(("rules", "skip_conditions"), skipped)
    if matched:
        out.ask(
            ("customers", "fields"),
            "Which user fields should be copied onto each customer when it is created?",
            suggestion=matched,
        )
    if unmatched:
        out.notes.append(f"User fields with no HD Customer field: {', '.join(unmatched)}")


def suggest_placeholders(inv: dict, out: Suggestions):
    from zendesk_to_frappe_helpdesk.zendesk_migration.rule_translation import PLACEHOLDERS

    known = set(PLACEHOLDERS)
    used = {**inv["rules"]["placeholders"].get("automations", {}), **inv["rules"]["placeholders"].get("triggers", {})}
    unknown = sorted(placeholder for placeholder in used if placeholder not in known)
    if unknown:
        out.ask(
            ("rules", "placeholders"),
            "Triggers and automations use placeholders with no Helpdesk equivalent: which template variable, if "
            "any, should replace each? Unanswered ones stay in the template and render empty.",
            details=unknown,
        )


def suggest_intents(inv: dict, out: Suggestions):
    usage = inv.get("field_usage") or {}
    intents = []
    for ticket_field in inv["ticket_fields"]:
        if ticket_field["key"] == "ml_triage_intent":
            used = (usage.get(ticket_field["id"]) or {}).get("values", {})
            intents = [
                *ticket_field["options"],
                *sorted(value for value in used if value not in ticket_field["options"]),
            ]
    if intents:
        out.set(("ai", "intents"), intents)
    out.ask(
        ("ai", "sub_intents"),
        "Sub-intents to create (key: title)? The export holds no sub-intent list.",
    )


def suggest_attachments(inv: dict, out: Suggestions):
    names, unknown = {}, []
    for attachment in inv["attachments"]["without_extension"]:
        content_type = (attachment["content_type"] or "").split(";")[0].strip().lower()
        extension = EXTENSIONS.get(content_type) or mimetypes.guess_extension(content_type or "")
        if extension:
            names[attachment["id"]] = f"{attachment['id']}{extension}"
        else:
            unknown.append(attachment["id"])
    if names:
        out.set(("attachments", "file_names"), names)
    if unknown:
        out.notes.append(f"{len(unknown)} attachment(s) without an extension and of unknown type keep their name")
    out.ask(
        ("attachments", "file_url"),
        "Are the attachment files already placed somewhere? Unanswered, the run copies each file into this "
        "site's storage; answer with the file URL of a placed attachment, with {id} and {file_name}, to link "
        "to them instead.",
    )


def build_suggestions(inventory: dict, site: dict, name: str) -> Suggestions:
    out = Suggestions()
    out.set(("name",), name)
    suggest_hosts(inventory, out)
    suggest_statuses(inventory, out)
    suggest_category_fields(inventory, out)
    suggest_ticket_fields(inventory, out)
    suggest_view_columns(inventory, out)
    suggest_requester_fields(inventory, site, out)
    suggest_placeholders(inventory, out)
    suggest_intents(inventory, out)
    suggest_attachments(inventory, out)
    return out


# ---------------------------------------------------------------------------
# Answers and output
# ---------------------------------------------------------------------------


def apply_answers(out: Suggestions, answers: dict) -> list[Question]:
    """Set each answered question's value, and return the questions still open. An answer to no question is
    reported, since it is most likely a misspelt key."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.utils import get_logger

    unknown = sorted(set(answers) - {question.key for question in out.questions})
    if unknown:
        get_logger().warning("Answers that match no question, ignored: %s", ", ".join(unknown))
    open_questions = []
    for question in out.questions:
        if question.key in answers:
            out.set(question.path, answers[question.key])
        else:
            open_questions.append(question)
    return open_questions


def render(out: Suggestions, open_questions: list[Question]) -> str:
    """The profile as YAML, with the open questions in a comment block at the top."""
    lines = [
        f"# Client profile for {out.profile.get('name')}, built by `zendesk-to-frappe-helpdesk init`.",
        "# Laid over default.yaml; every key is described in profile.schema.json.",
    ]
    if out.notes:
        lines += ["#", "# Derived:"] + [f"#   - {note}" for note in out.notes]
    if open_questions:
        lines += ["#", f"# Open questions ({len(open_questions)}): their settings keep the default until answered."]
        for question in open_questions:
            lines.append(f"#   {question.key}: {question.ask}")
            if question.details:
                lines.append(
                    f"#     found: {yaml.safe_dump(question.details, default_flow_style=True, width=10**6).strip()}"
                )
            if question.suggestion is not None:
                lines.append(
                    f"#     suggestion: {yaml.safe_dump(question.suggestion, default_flow_style=True, width=10**6).strip()}"
                )
    ordered = {key: out.profile[key] for key in SECTION_ORDER if key in out.profile}
    return "\n".join(lines) + "\n\n" + yaml.safe_dump(ordered, sort_keys=False, allow_unicode=True, width=120)


def write_profile(found: Suggestions, answers: dict, path: str) -> list:
    """Answer the questions, write the profile and check it. Returns the open questions."""
    from zendesk_to_frappe_helpdesk.zendesk_migration.profile import load_profile

    open_questions = apply_answers(found, answers)
    # Checked before it replaces anything: a profile that does not match the schema raises ProfileError and is not
    # left behind.
    draft = f"{os.path.abspath(path)}.part.yaml"
    with open(draft, "w") as f:  # nosemgrep
        f.write(render(found, open_questions))
    try:
        load_profile(draft)
    except Exception:
        os.remove(draft)
        raise
    os.replace(draft, path)
    return open_questions
