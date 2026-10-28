from contextlib import nullcontext

from frappe import _dict, db, session
from frappe.utils import convert_utc_to_system_timezone, get_datetime
from rich.progress import Progress

from .. import custom_fields
from ..base import ZendeskMigrationBase
from ..profile import active_profile
from ..utils import email_ok, name_parts
from .constant import CUSTOMER, DIRECT_FIELD_MAP


def latest_row(alias: str) -> str:
    """SQL condition that *alias* is its user's current row in the incremental users export.

    The current row is the last updated one, with load order (ctid) breaking ties. The query uses the index on id.
    """
    return f"""NOT EXISTS (
        SELECT 1 FROM {{table}} m WHERE m.id = {alias}.id
        AND (coalesce(m.updated_at, '-infinity'), m.ctid) > (coalesce({alias}.updated_at, '-infinity'), {alias}.ctid)
    )"""


def latest_end_user() -> str:
    """SQL condition that *u* is the user an email becomes a customer for.

    That user has the highest id among the users whose current row has the email and a role mapped to Customer.
    An address a user no longer has makes no customer. The query can be paged by (id, email) with the indexes
    on id and (email, id).
    """
    profile = active_profile()
    return f"""{profile.role_in((CUSTOMER,), "u.role")} AND {email_ok("u.email")} AND {latest_row("u")} AND NOT EXISTS (
    SELECT 1 FROM {{table}} n
    WHERE n.email = u.email AND {profile.role_in((CUSTOMER,), "n.role")} AND n.id > u.id AND {latest_row("n")}
)"""


def unmapped_roles(cursor, table: str, profile) -> str:
    """The roles in the users *table* that the profile maps to nothing, as a message, or "" when there are none.

    No user becomes an agent or a customer by guess.
    """
    from psycopg2 import sql

    cursor.execute(sql.SQL("SELECT DISTINCT coalesce(role, '') FROM {}").format(sql.Identifier(table)))
    missing = sorted(role or "(no role)" for (role,) in cursor.fetchall() if role not in profile.role_map)
    return f"Users have roles that are not mapped: {', '.join(missing)}. Map them in values.role." if missing else ""


CUSTOMER_ROLE = "HD Customer"


class CustomerMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_incremental_users")
        kwargs.setdefault("migrate_unsubscribe", False)

        super().__init__("User", **kwargs)
        self._hash_pool_size = 50000

    def get_data(self, start: int | None = None, limit: int | None = None):
        yield from self._get_data_postgres(
            self.start if start is None else start, self.limit if limit is None else limit
        )

    def _get_data_postgres(self, start: int = 0, limit: int | None = 1000):
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        table = sql.Identifier(self.collection_name)
        select = sql.SQL("SELECT u.* FROM {} u").format(table)
        condition = sql.SQL(latest_end_user()).format(table=table)
        rows = self._pg_page(
            "customers",
            select,
            start,
            limit,
            keys=("id", "email"),
            conditions=[condition],
            cursor_factory=RealDictCursor,
        )
        for user in rows:
            yield {
                **user,
                "username": user.get("email"),
                "send_welcome_email": 0,
                "user_type": "Website User",
            }

    def _duplicate_customer_names(self) -> set[str]:
        """Customer names that another migrated or existing customer also has, as HD Customer's unique index
        compares them.

        MariaDB compares them in a temporary table whose column is HD Customer.customer_name's own. Its
        collation treats more names as equal than lower-casing would: accents, trailing spaces and every emoji
        compare equal. So only the index's own comparison finds every name two people share. The query uses
        UNION ALL because UNION would compare the same way and keep only one name of each such group.
        """
        from psycopg2 import sql

        table = sql.Identifier(self.collection_name)
        query = sql.SQL("SELECT left(coalesce(u.name, ''), 140) FROM {} u WHERE " + latest_end_user()).format(
            table, table=table
        )
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(query)
            names = [row[0] for row in cursor.fetchall()]
        # A temporary table belongs to the session. It is emptied for each use and dropped when the session
        # ends. Frappe refuses a DROP once the transaction has written, because the statement may commit.
        # Frappe also refuses a CREATE in a transaction with writes, so commit first.
        db.commit()
        db.sql(
            "CREATE TEMPORARY TABLE IF NOT EXISTS zdm_names (INDEX (name)) "
            "SELECT customer_name AS name FROM `tabHD Customer` LIMIT 0"
        )
        db.sql("DELETE FROM zdm_names")
        for offset in range(0, len(names), 1000):
            chunk = names[offset : offset + 1000]
            db.sql(f"INSERT INTO zdm_names (name) VALUES {', '.join(['(%s)'] * len(chunk))}", chunk)  # nosemgrep
        shared = db.sql(
            """SELECT z.name FROM zdm_names z
            JOIN (SELECT name FROM zdm_names GROUP BY name HAVING count(*) > 1) d ON d.name = z.name
            UNION ALL SELECT z.name FROM zdm_names z JOIN `tabHD Customer` c ON c.customer_name = z.name"""
        )
        # The rows are throwaway, but left uncommitted they would block the step's index DDL.
        db.commit()
        return {row[0] for row in shared}

    @staticmethod
    def user_fields(user: dict, targets: dict) -> dict:
        """The user's field values for *targets* (user field key -> fieldname), as text."""
        values = user.get("user_fields") if isinstance(user.get("user_fields"), dict) else {}
        return {fieldname: custom_fields.user_value(values.get(key)) for key, fieldname in targets.items()}

    @staticmethod
    def customer_name(name: str, email: str, duplicates: set[str]) -> str:
        """Customer name, with the profile's customers.duplicate_name_suffix (" ({email})" by default)
        appended when the plain name is not unique. A user without a name gets a customer named by the email."""
        name = (name or "")[:140]
        if not name.strip():
            return email[:140]
        if name not in duplicates:
            return name
        suffix = active_profile().duplicate_name_suffix.replace("{email}", email)
        return f"{name[: 140 - len(suffix)]}{suffix}".strip()

    def migrate(self):
        page_size = self.limit or 1000
        current_start = self.start
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            unmapped = unmapped_roles(cursor, self.collection_name, active_profile())
            if unmapped:
                self._logger.error("%s Nothing was migrated.", unmapped)
                return
            customer = active_profile().role_in((CUSTOMER,))
            cursor.execute(
                sql.SQL(f"SELECT COUNT(DISTINCT email) FROM {{}} WHERE {customer} AND {email_ok('email')};").format(
                    sql.Identifier(self.collection_name)
                )
            )
            collection_total = cursor.fetchone()[0]
        total = max(0, collection_total - self.start)
        if self.dry_run:
            self._logger.info("Performing a dry run. No changes will be made to the database.")

        self._logger.info("Starting migration of customers. Count {0}".format(total))

        # Records already on the site are skipped, so a second run adds no copies. MariaDB compares names
        # without regard to case, so the emails are compared lower-cased.
        existing_users: set[str] = {name.lower() for name in db.get_all("User", pluck="name")}
        # Each end user is a Contact named by their email that links to their HD Customer.
        existing_contacts: set[str] = {name.lower() for name in db.get_all("Contact", pluck="name")}
        existing_customers: set[str] = {email.lower() for email in customer_emails() if email}
        duplicate_names = self._duplicate_customer_names()
        # Helpdesk's portal role (Portal Settings' default role), which lets a customer see their tickets.
        customer_role = CUSTOMER_ROLE if db.exists("Role", CUSTOMER_ROLE) else None
        existing_unsubscribes: set[str] = (
            {
                email.lower()
                for email in db.get_all("Email Unsubscribe", filters={"global_unsubscribe": 1}, pluck="email")
                if email
            }
            if self.migrate_unsubscribe
            else set()
        )

        # A dry run writes nothing, so it leaves the indexes alone.
        indexes = (
            nullcontext() if self.dry_run else self.managed_indexes("User", "HD Customer", "Notification Settings")
        )
        with indexes:
            with Progress() as progress:
                task = progress.add_task("[cyan]Migrating customers...", total=total)

                while True:
                    user_batch: list[dict] = []
                    customer_batch: list[dict] = []
                    contact_batch: list[dict] = []
                    contact_email_batch: list[dict] = []
                    member_batch: list[dict] = []
                    notification_settings_batch: list[dict] = []
                    role_batch: list[dict] = []
                    unsubscribe_batch: list[dict] = []
                    processed = 0
                    for doc in self.get_data(start=current_start, limit=page_size):
                        processed += 1
                        email = doc.get("email")
                        key = email.lower()
                        enabled = doc.get("active", False)
                        suspended = doc.get("suspended", False)
                        name = (doc.get("name") or "")[0:140]
                        frappe_doc = {
                            **{
                                frappe_field: doc.get(zendesk_field)
                                for zendesk_field, frappe_field in DIRECT_FIELD_MAP.items()
                            },
                            "creation": convert_utc_to_system_timezone(get_datetime(created))
                            if (created := doc.get("created_at"))
                            else None,
                            "modified": convert_utc_to_system_timezone(get_datetime(modified))
                            if (modified := doc.get("updated_at"))
                            else None,
                            "last_login": convert_utc_to_system_timezone(get_datetime(last_login))
                            if (last_login := doc.get("last_login_at"))
                            else None,
                            "doctype": self.doctype,
                            "user_type": "Website User",
                            "enabled": False if suspended else enabled,
                            "modified_by": session.user,
                            "owner": session.user,
                            "docstatus": 0,
                            "name": email,
                            "full_name": name,
                            "first_name": name_parts(name)[0],
                            "last_name": name_parts(name)[1],
                        }
                        frappe_doc = _dict(frappe_doc)

                        if key not in existing_users:
                            user_batch.append(frappe_doc)
                            notification_settings_batch.append(
                                self._prepare_notification_setting_for_user(frappe_doc.name)
                            )
                            if customer_role:
                                role_batch.append(self._customer_role(email, customer_role))

                        if key not in existing_customers:
                            customer_name = self.customer_name(name, email, duplicate_names)
                            stamps = {
                                "modified_by": session.user,
                                "owner": session.user,
                                "docstatus": 0,
                                "creation": frappe_doc.creation,
                                "modified": frappe_doc.modified,
                            }
                            customer_batch.append(
                                {
                                    "doctype": "HD Customer",
                                    # Helpdesk names a customer by its customer_name.
                                    "name": customer_name,
                                    "customer_name": customer_name,
                                    "email_id": email,
                                    "primary_contact": email,
                                    **self.user_fields(doc, active_profile().customer_fields),
                                    **stamps,
                                }
                            )
                            if key not in existing_contacts:
                                contact_batch.append(
                                    {
                                        "doctype": "Contact",
                                        "name": email,
                                        "first_name": frappe_doc.first_name or email,
                                        "last_name": frappe_doc.last_name,
                                        "full_name": name or email,
                                        "email_id": email,
                                        "user": email,
                                        "status": "Passive",
                                        **self.user_fields(doc, active_profile().contact_fields),
                                        **stamps,
                                    }
                                )
                                contact_email_batch.append(
                                    {
                                        "doctype": "Contact Email",
                                        "name": self.deterministic_name("contact-email", email),
                                        "parent": email,
                                        "parenttype": "Contact",
                                        "parentfield": "email_ids",
                                        "idx": 1,
                                        "email_id": email,
                                        "is_primary": 1,
                                        **stamps,
                                    }
                                )
                            # Helpdesk links a contact to its customer as a member of the customer.
                            member_batch.append(
                                {
                                    "doctype": "HD Customer Member",
                                    "name": self.deterministic_name("customer-member", email),
                                    "parent": customer_name,
                                    "parenttype": "HD Customer",
                                    "parentfield": "contacts",
                                    "idx": 1,
                                    "contact_name": email,
                                    "is_manager": 0,
                                    **stamps,
                                }
                            )

                        if self.migrate_unsubscribe and doc.get("email_opt_out") and key not in existing_unsubscribes:
                            unsubscribe_batch.append(
                                {
                                    "doctype": "Email Unsubscribe",
                                    "name": self._get_hash(),
                                    "email": email,
                                    "global_unsubscribe": 1,
                                }
                            )

                    if not processed:
                        break

                    if user_batch:
                        self.bulk_insert(user_batch)
                        existing_users.update(u["name"].lower() for u in user_batch)
                    if role_batch:
                        self.bulk_insert(role_batch, doctype="Has Role")
                    if customer_batch:
                        self.bulk_insert(customer_batch, doctype="HD Customer")
                        existing_customers.update(c["email_id"].lower() for c in customer_batch)
                    if contact_batch:
                        self.bulk_insert(contact_batch, doctype="Contact")
                        self.bulk_insert(contact_email_batch, doctype="Contact Email")
                        existing_contacts.update(c["name"].lower() for c in contact_batch)
                    if member_batch:
                        self.bulk_insert(member_batch, doctype="HD Customer Member")
                    if notification_settings_batch:
                        self.bulk_insert(notification_settings_batch, doctype="Notification Settings")
                    if unsubscribe_batch:
                        self.bulk_insert(unsubscribe_batch, doctype="Email Unsubscribe")
                        existing_unsubscribes.update(u["email"].lower() for u in unsubscribe_batch)
                    db.commit()  # nosemgrep

                    progress.update(task, advance=processed)
                    current_start += page_size

            self._logger.info("Customer migration completed.")

    def _customer_role(self, email: str, role: str) -> dict:
        return {
            "doctype": "Has Role",
            "name": self.deterministic_name("customer-role", email),
            "parent": email,
            "parentfield": "roles",
            "parenttype": "User",
            "role": role,
            "owner": session.user,
            "modified_by": session.user,
        }

    def _prepare_notification_setting_for_user(self, user_id):
        return {
            "doctype": "Notification Settings",
            "name": user_id,
            "enabled": 1,
            "user": user_id,
            "enable_email_notifications": 1,
            "enable_email_mention": 1,
            "enable_email_assignment": 1,
            "enable_email_threads_on_assigned_document": 1,
            "enable_email_share": 1,
            "enable_email_event_reminders": 1,
        }


def customer_emails() -> set[str]:
    """Emails of the end users that already have their HD Customer: their Contact is one of its members."""
    rows = db.sql(  # nosemgrep
        "SELECT contact_name FROM `tabHD Customer Member` WHERE parenttype = 'HD Customer'"
    )
    return {row[0] for row in rows}
