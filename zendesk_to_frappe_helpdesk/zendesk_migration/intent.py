import frappe
from frappe import db, session
from frappe.utils import get_datetime
from rich.progress import Progress

from . import targets
from .base import ZendeskMigrationBase
from .profile import active_profile


def intent_title(key: str) -> str:
    """Title of an intent key: "intent__software__sync_issue" -> "Software / Sync Issue"."""
    parts = [part.replace("_", " ").strip() for part in key.removeprefix("intent__").split("__")]
    return " / ".join(part.title() for part in parts if part) or key


def intent_records(keys, taken=()) -> list[dict]:
    """Intent records named by their Zendesk key.

    Titles must be unique. A title already in `taken`, or used earlier in `keys`, gets the key appended.
    """
    records, seen = [], set(taken)
    for key in keys:
        title = intent_title(key)
        if title in seen:
            title = f"{title} ({key})"
        seen.add(title)
        records.append({"name": key, targets.TITLE_FIELD: title})
    return records


def ensure_intents(keys, dry_run: bool = False):
    """Create the intents named by *keys* that the site lacks, so a macro or rule that sets one links to it."""
    keys = {key for key in keys if key}
    if not keys or dry_run:
        return
    new = sorted(keys - set(frappe.get_all(targets.INTENT, {"name": ["in", list(keys)]}, pluck="name")))
    if not new:
        return
    titles = [intent_title(key) for key in new]
    taken = frappe.get_all(targets.INTENT, {targets.TITLE_FIELD: ["in", titles]}, pluck=targets.TITLE_FIELD)
    for record in intent_records(new, taken):
        frappe.get_doc({"doctype": targets.INTENT, **record}).insert(ignore_permissions=True, set_name=record["name"])


class IntentMigration(ZendeskMigrationBase):
    """Create frappe_helpdesk_essentials's intents, sub-intents and sentiments. Does nothing without the app."""

    def __init__(self, **kwargs):
        # The records come from the profile, so no export table is read.
        kwargs.setdefault("collection_name", "test")
        super().__init__(targets.INTENT, **kwargs)

    def migrate(self):
        if not targets.extended():
            self._logger.info("Intents, sub-intents and sentiments skipped: %s.", targets.SKIP_REASON)
            return
        self.migrate_intent()
        self.migrate_sentiment()
        self.migrate_sub_intent()
        db.commit()  # nosemgrep

    def _existing_keys(self, doctype: str) -> set[str]:
        """Names and titles already on the site, so a record is never inserted twice."""
        title = targets.TITLE_FIELD
        fields = ["name"] + ([title] if frappe.get_meta(doctype).has_field(title) else [])
        keys = set()
        for row in frappe.get_all(doctype, fields=fields):
            keys.update(value for value in row.values() if value)
        return keys

    def _insert_missing(self, doctype: str, records: list[dict]):
        existing = self._existing_keys(doctype)
        with Progress() as progress:
            task = progress.add_task(f"[cyan]Migrating {doctype}...", total=len(records))
            for record in records:
                if record["name"] not in existing and record.get(targets.TITLE_FIELD) not in existing:
                    self._insert_record(
                        {
                            **record,
                            "creation": get_datetime(),
                            "modified": get_datetime(),
                            "modified_by": session.user,
                            "owner": session.user,
                        },
                        doctype=doctype,
                    )
                progress.advance(task)
        self._logger.info("Migration of %s completed.", doctype)

    def migrate_sub_intent(self):
        # Sub-intents are named by their Zendesk key, like intents, so triage rows can link to them by key.
        self._insert_missing(
            targets.SUB_INTENT,
            [{"name": key, targets.TITLE_FIELD: label} for key, label in active_profile().sub_intents.items()],
        )

    def migrate_intent(self):
        self._insert_missing(targets.INTENT, intent_records(active_profile().intents))

    def migrate_sentiment(self):
        self._insert_missing(
            targets.SENTIMENT,
            [{"name": name, targets.ICON_FIELD: emoji, "docstatus": 0} for name, emoji in SENTIMENT_MAP.values()],
        )


SENTIMENT_MAP: dict[str, tuple[str, str]] = {
    "sentiment__very_positive": ("Very Positive", "😄"),
    "sentiment__neutral": ("Neutral", "😐"),
    "sentiment__positive": ("Positive", "🙂"),
    "sentiment__negative": ("Negative", "☹️"),
    "sentiment__very_negative": ("Very Negative", "😡"),
}
