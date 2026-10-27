import json

import frappe
from frappe.model.document import Document


def _data(value) -> dict:
    """A JSON field's value as a dict or list. An empty value gives an empty dict."""
    return json.loads(value) if isinstance(value, str) and value else (value or {})


class ZendeskMigrationRun(Document):
    """A migration run from its plan to its reconciliation, a pull, or a reset.

    See connector/runs.py, connector/pull.py and connector/reset.py.
    """

    def before_save(self):
        for field in ("plan", "profile", "reconciliation"):
            if isinstance(self.get(field), dict | list):
                self.set(field, frappe.as_json(self.get(field), indent=None))

    def get_plan(self) -> dict:
        return _data(self.plan)

    def get_reconciliation(self) -> dict:
        return _data(self.reconciliation)

    def get_profile(self):
        """The profile the run was planned with, as the migration reads it."""
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.profile import profile_from_data

        return profile_from_data(_data(self.profile), self.name or "the connector")
