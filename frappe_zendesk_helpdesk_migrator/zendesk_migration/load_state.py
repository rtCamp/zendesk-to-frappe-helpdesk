"""State the ticket load keeps in the site database: per-batch checkpoints and dropped indexes.

The rows live in one small table, `__zendesk_helpdesk_migrator_state`, keyed by a job name. A checkpoint
is written in the same transaction as the batch it describes. After a crash it therefore never claims a
batch that was not committed, and a resumed run repeats at most the batch that was in flight.
"""

import json

import frappe

TABLE = "__zendesk_helpdesk_migrator_state"


def ensure_table():
    """Create the state table on first use. The DDL commits the open transaction."""
    if frappe.db.sql("SHOW TABLES LIKE %s", TABLE):
        return
    frappe.db.sql_ddl(
        f"""CREATE TABLE IF NOT EXISTS `{TABLE}` (
            `job` VARCHAR(255) NOT NULL PRIMARY KEY,
            `last_id` BIGINT NULL,
            `rows_done` BIGINT NOT NULL DEFAULT 0,
            `finished` TINYINT NOT NULL DEFAULT 0,
            `detail` LONGTEXT NULL,
            `modified` DATETIME(6) NOT NULL
        )"""
    )


class Checkpoint:
    """Progress of one load job: the last source id committed and how many rows that covers."""

    def __init__(self, job: str):
        self.job = job
        ensure_table()

    def load(self) -> dict | None:
        rows = frappe.db.sql(
            f"SELECT last_id, rows_done, finished FROM `{TABLE}` WHERE job = %s", self.job, as_dict=True
        )
        return rows[0] if rows else None

    def save(self, last_id, rows_done):
        """Record progress. The caller commits it together with the batch."""
        frappe.db.sql(
            f"""INSERT INTO `{TABLE}` (job, last_id, rows_done, finished, modified) VALUES (%s, %s, %s, 0, NOW(6))
            ON DUPLICATE KEY UPDATE last_id = VALUES(last_id), rows_done = VALUES(rows_done), finished = 0,
            modified = VALUES(modified)""",
            (self.job, last_id, rows_done),
        )

    def finish(self):
        frappe.db.sql(f"UPDATE `{TABLE}` SET finished = 1, modified = NOW(6) WHERE job = %s", self.job)

    def reset(self):
        frappe.db.sql(f"DELETE FROM `{TABLE}` WHERE job = %s", self.job)


def checkpoints(prefix: str) -> list[dict]:
    """Every checkpoint whose job starts with *prefix*, for progress across parallel ranges."""
    ensure_table()
    return frappe.db.sql(
        f"SELECT job, last_id, rows_done, finished FROM `{TABLE}` WHERE job LIKE %s ORDER BY job",
        f"{prefix}%",
        as_dict=True,
    )


class IndexGuard:
    """Drops the non-unique indexes of tables during a bulk load and restores them afterwards.

    The definitions are stored before any index is dropped. A run that is killed outright therefore
    leaves a record that the next run, or `ticket restore-indexes`, restores from. Unique indexes stay,
    because they protect the data while it loads.
    """

    def __init__(self, migration, doctypes):
        self.migration = migration
        self.doctypes = list(doctypes)
        ensure_table()

    @staticmethod
    def job(doctype):
        return f"indexes:{doctype}"

    def pending(self, doctype) -> list[dict]:
        rows = frappe.db.sql(f"SELECT detail FROM `{TABLE}` WHERE job = %s", self.job(doctype))
        return json.loads(rows[0][0]) if rows else []

    def drop(self):
        for doctype in self.doctypes:
            present = [index for index in self.migration._get_table_indexes(doctype) if index["non_unique"]]
            recorded = {index["key_name"]: index for index in self.pending(doctype)}
            recorded.update({index["key_name"]: index for index in present})
            frappe.db.sql(
                f"""INSERT INTO `{TABLE}` (job, detail, modified) VALUES (%s, %s, NOW(6))
                ON DUPLICATE KEY UPDATE detail = VALUES(detail), modified = VALUES(modified)""",
                (self.job(doctype), json.dumps(list(recorded.values()))),
            )
            frappe.db.commit()  # nosemgrep
            table = f"tab{doctype}"
            for index in present:
                frappe.db.sql_ddl(f"DROP INDEX `{index['key_name']}` ON `{table}`")
                self.migration._logger.info("Dropped index '%s' on `%s` for the load", index["key_name"], table)

    def restore(self):
        """Recreate every recorded index that is missing. Raises if one cannot be recreated."""
        for doctype in self.doctypes:
            recorded = self.pending(doctype)
            if recorded:
                present = {index["key_name"] for index in self.migration._get_table_indexes(doctype)}
                missing = [index for index in recorded if index["key_name"] not in present]
                for index in missing:
                    index["columns"] = [tuple(column) for column in index["columns"]]
                self.migration._restore_doctype_indexes(doctype, missing)
            # The record is deleted even when it is empty, as for a table that had no secondary index to drop.
            frappe.db.sql(f"DELETE FROM `{TABLE}` WHERE job = %s", self.job(doctype))
            frappe.db.commit()  # nosemgrep


def pending_index_doctypes() -> list[str]:
    """The doctypes whose dropped indexes are recorded and not yet restored."""
    ensure_table()
    return [row[0].split(":", 1)[1] for row in frappe.db.sql(f"SELECT job FROM `{TABLE}` WHERE job LIKE 'indexes:%%'")]
