"""What a pull and migrate run decided about each Zendesk ticket, kept in the site database.

The ledger has one row per ticket: Migrated, Parked (waiting for data or for a person), Failed (with its error)
or Left out. A batch writes its rows in the same transaction as the tickets it inserts, so after any crash the
ledger agrees with what was committed. The run's outcome counts and reasons are read from it.

A row also keeps the ticket's `updated_at` as it was migrated. When Zendesk sends a newer copy of a migrated
ticket, `changed_at` records it: the newer copy is reported, not applied.

The ledger holds one Zendesk account's tickets: it is keyed by Zendesk id, and two accounts use the same ids. The
account is recorded beside it (claim), and a pull or run for another account is refused until a reset clears it.
"""

import frappe
from frappe import _

TABLE = "__zendesk_migration_ledger"
TICKET = "ticket"  # The entity column's one value: the ledger holds tickets only.
EXAMPLES = 5  # Ticket ids shown with each reason
REASON_LENGTH = 2000  # Characters of a reason kept
MIGRATED, PARKED, FAILED, LEFT_OUT = "Migrated", "Parked", "Failed", "Left out"
OUTCOMES = (MIGRATED, PARKED, FAILED, LEFT_OUT)
CHUNK = 5000
ACCOUNT_JOB = "ledger|account"  # The state table's row that names the account the ledger holds.


def ensure_table():
    """Create the ledger on first use. The DDL commits the open transaction, so it runs before any batch."""
    if frappe.db.sql("SHOW TABLES LIKE %s", TABLE):
        return
    frappe.db.sql_ddl(
        f"""CREATE TABLE IF NOT EXISTS `{TABLE}` (
            `entity` VARCHAR(40) NOT NULL,
            `zendesk_id` BIGINT NOT NULL,
            `run` VARCHAR(140) NOT NULL,
            `outcome` VARCHAR(20) NOT NULL,
            `reason` TEXT NULL,
            `attempts` INT NOT NULL DEFAULT 1,
            `source_updated` DATETIME(6) NULL,
            `changed_at` DATETIME(6) NULL,
            `modified` DATETIME(6) NOT NULL,
            PRIMARY KEY (`entity`, `zendesk_id`),
            KEY `run_outcome` (`run`, `outcome`)
        )"""
    )


def record(run: str, rows: list[tuple]):
    """Write (zendesk_id, outcome, reason, source_updated) rows for *run*, replacing what each id had.

    It does not commit: the caller commits it with the work it describes. A ticket that fails again counts one
    more attempt."""
    for start in range(0, len(rows), CHUNK):
        chunk = rows[start : start + CHUNK]
        frappe.db.sql(  # nosemgrep
            f"""INSERT INTO `{TABLE}` (entity, zendesk_id, run, outcome, reason, source_updated, modified)
            VALUES {", ".join(["(%s, %s, %s, %s, %s, %s, NOW(6))"] * len(chunk))}
            ON DUPLICATE KEY UPDATE
                attempts = IF(outcome = VALUES(outcome) AND outcome = '{FAILED}', attempts + 1, 1),
                run = VALUES(run), outcome = VALUES(outcome), reason = VALUES(reason),
                source_updated = COALESCE(VALUES(source_updated), source_updated), modified = NOW(6)""",
            [
                value
                for zendesk_id, outcome, reason, updated in chunk
                for value in (TICKET, int(zendesk_id), run, outcome, (reason or "")[:REASON_LENGTH] or None, updated)
            ],
        )


def outcomes(ids) -> dict[int, str]:
    """Zendesk id -> its outcome, for the ids the ledger has."""
    ids = [int(zendesk_id) for zendesk_id in ids]
    found = {}
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start : start + CHUNK]
        found.update(
            frappe.db.sql(  # nosemgrep
                f"SELECT zendesk_id, outcome FROM `{TABLE}` WHERE entity = %s AND zendesk_id IN %s",
                (TICKET, tuple(chunk)),
            )
        )
    return found


def source_times(ids) -> dict[int, object]:
    """Zendesk id -> the updated_at of the copy that was migrated, for the ids the ledger has one for."""
    ids = [int(zendesk_id) for zendesk_id in ids]
    found = {}
    for start in range(0, len(ids), CHUNK):
        chunk = ids[start : start + CHUNK]
        found.update(
            frappe.db.sql(  # nosemgrep
                f"""SELECT zendesk_id, source_updated FROM `{TABLE}`
                WHERE entity = %s AND zendesk_id IN %s AND source_updated IS NOT NULL""",
                (TICKET, tuple(chunk)),
            )
        )
    return found


def decided():
    """Yield chunks of (zendesk_id, outcome) for the tickets that are decided: migrated, failed or left out."""
    last = -1
    while True:
        chunk = frappe.db.sql(  # nosemgrep
            f"""SELECT zendesk_id, outcome FROM `{TABLE}`
            WHERE entity = %s AND outcome IN %s AND zendesk_id > %s ORDER BY zendesk_id LIMIT {CHUNK}""",
            (TICKET, (MIGRATED, FAILED, LEFT_OUT), last),
        )
        if not chunk:
            return
        yield chunk
        last = chunk[-1][0]


def mark_changed(rows: list[tuple]):
    """Record that Zendesk sent a newer copy of migrated tickets: (zendesk_id, its newer updated_at) rows."""
    for zendesk_id, updated in rows:
        frappe.db.sql(  # nosemgrep
            f"""UPDATE `{TABLE}` SET changed_at = %s, modified = NOW(6)
            WHERE entity = %s AND zendesk_id = %s AND outcome = %s
                AND (source_updated IS NULL OR source_updated < %s) AND (changed_at IS NULL OR changed_at < %s)""",
            (updated, TICKET, int(zendesk_id), MIGRATED, updated, updated),
        )


def counts(run: str) -> dict[str, int]:
    """Outcome -> number of tickets, plus "Changed after migration", for *run*."""
    found = dict.fromkeys(OUTCOMES, 0)
    found.update(
        frappe.db.sql(  # nosemgrep
            f"SELECT outcome, count(*) FROM `{TABLE}` WHERE run = %s AND entity = %s GROUP BY outcome",
            (run, TICKET),
        )
    )
    found["Changed after migration"] = frappe.db.sql(  # nosemgrep
        f"SELECT count(*) FROM `{TABLE}` WHERE run = %s AND entity = %s AND changed_at IS NOT NULL",
        (run, TICKET),
    )[0][0]
    return found


def reasons(run: str, outcome: str) -> list[dict]:
    """The reasons for *outcome* in *run*, most common first, each with its count and a few ticket ids."""
    rows = frappe.db.sql(  # nosemgrep
        f"""SELECT reason, count(*) AS count, SUBSTRING_INDEX(GROUP_CONCAT(zendesk_id ORDER BY zendesk_id), ',', %s)
        FROM `{TABLE}` WHERE run = %s AND entity = %s AND outcome = %s
        GROUP BY reason ORDER BY count(*) DESC LIMIT 50""",
        (EXAMPLES, run, TICKET, outcome),
    )
    return [{"reason": reason or "", "count": count, "ids": (ids or "").split(",")} for reason, count, ids in rows]


def ids_with(run: str, outcome: str) -> list[int]:
    return [
        row[0]
        for row in frappe.db.sql(  # nosemgrep
            f"SELECT zendesk_id FROM `{TABLE}` WHERE run = %s AND entity = %s AND outcome = %s",
            (run, TICKET, outcome),
        )
    ]


def ids_migrated() -> list[int]:
    """Every id any run migrated."""
    if not frappe.db.sql("SHOW TABLES LIKE %s", TABLE):
        return []
    return [
        row[0]
        for row in frappe.db.sql(  # nosemgrep
            f"SELECT zendesk_id FROM `{TABLE}` WHERE entity = %s AND outcome = %s", (TICKET, MIGRATED)
        )
    ]


def claim(account: str):
    """Record that the ledger holds *account*'s tickets, and commit it.

    Raises StagingError when it holds another account's: their ids would be taken for this account's tickets,
    which would then never be written, and a reset could no longer find the other account's people. A ledger
    with no account recorded is taken to hold *account*.
    """
    from zendesk_to_frappe_helpdesk.zendesk_migration import load_state
    from zendesk_to_frappe_helpdesk.zendesk_migration.source.staging import StagingError

    ensure_table()
    load_state.ensure_table()
    if problem := refusal(account):
        raise StagingError(problem)
    if held_account() == account:
        return
    frappe.db.sql(  # nosemgrep
        f"""INSERT INTO `{load_state.TABLE}` (job, detail, modified) VALUES (%s, %s, NOW(6))
        ON DUPLICATE KEY UPDATE detail = VALUES(detail), modified = VALUES(modified)""",
        (ACCOUNT_JOB, account),
    )
    frappe.db.commit()  # nosemgrep


def held_account() -> str | None:
    """The account the ledger's tickets came from, when one is recorded."""
    from zendesk_to_frappe_helpdesk.zendesk_migration import load_state

    if not frappe.db.sql("SHOW TABLES LIKE %s", load_state.TABLE):
        return None
    held = frappe.db.sql(f"SELECT detail FROM `{load_state.TABLE}` WHERE job = %s", ACCOUNT_JOB)  # nosemgrep
    return held[0][0] if held else None


def refusal(account: str) -> str:
    """Why *account* may not be pulled or migrated now, or "" when it may."""
    held = held_account()
    if not (account and held) or held == account or not frappe.db.sql("SHOW TABLES LIKE %s", TABLE):
        return ""
    if not frappe.db.sql(f"SELECT 1 FROM `{TABLE}` LIMIT 1"):  # nosemgrep
        return ""
    return _(
        "This site holds tickets migrated from {0}. Reset the site before migrating {1}: set the account back to "
        "{0}, pull its data again if its pull file was deleted, then reset."
    ).format(held, account)


def clear():
    """Forget every decision, and the account. A reset deletes what was migrated, so nothing in the ledger is true
    afterwards."""
    from zendesk_to_frappe_helpdesk.zendesk_migration import load_state

    if frappe.db.sql("SHOW TABLES LIKE %s", TABLE):
        frappe.db.sql(f"DELETE FROM `{TABLE}`")  # nosemgrep
    if frappe.db.sql("SHOW TABLES LIKE %s", load_state.TABLE):
        frappe.db.sql(f"DELETE FROM `{load_state.TABLE}` WHERE job = %s", ACCOUNT_JOB)  # nosemgrep
