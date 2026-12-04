"""Rename the ticket load's state table to `__zendesk_migration_state`, the app's `__zendesk_migration_` prefix.

The table was named after the app's first name. Its rows are checkpoints and dropped indexes, which a resumed
load reads, so they move with it.
"""

import frappe

from zendesk_to_frappe_helpdesk.zendesk_migration import load_state

OLD = "__zendesk_helpdesk_migrator_state"


def execute():
    if not frappe.db.sql("SHOW TABLES LIKE %s", OLD):
        return
    if not frappe.db.sql("SHOW TABLES LIKE %s", load_state.TABLE):
        frappe.db.sql_ddl(f"RENAME TABLE `{OLD}` TO `{load_state.TABLE}`")
        return
    # Both exist when the new name was in use before the site migrated: keep what each holds.
    frappe.db.sql(f"INSERT IGNORE INTO `{load_state.TABLE}` SELECT * FROM `{OLD}`")  # nosemgrep
    frappe.db.sql_ddl(f"DROP TABLE `{OLD}`")
