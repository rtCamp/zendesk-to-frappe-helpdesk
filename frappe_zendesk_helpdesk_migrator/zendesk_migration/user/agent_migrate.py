from frappe import _dict, db, get_doc, session
from frappe.model.naming import append_number_if_name_exists
from frappe.utils import convert_utc_to_system_timezone, get_datetime
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import name_parts, team_names, valid_email

from ..base import ZendeskMigrationBase
from ..profile import active_profile
from .constant import AGENT_KINDS, AGENT_ROLES, DIRECT_FIELD_MAP
from .customer_migrate import unmapped_roles


def agent_active(user: dict) -> int:
    """1 for a Zendesk agent who can work, else 0.

    A suspended or deactivated agent can neither sign in nor be assigned.
    """
    return 1 if user.get("active", 0) and not user.get("suspended") else 0


class AgentMigration(ZendeskMigrationBase):
    def __init__(self, **kwargs):
        kwargs.setdefault("collection_name", "zendesk_incremental_users")
        kwargs.setdefault("group_name", "zendesk_groups")
        kwargs.setdefault("group_membership_name", "zendesk_group_memberships")
        kwargs.setdefault("zendesk_group_map", {})
        kwargs.setdefault("zendesk_users_role_map", {})
        kwargs.setdefault("zendesk_user_email_map", {})

        super().__init__("User", **kwargs)
        self._hash_pool_size = 50000

    def get_data(self, start: int | None = None, limit: int | None = None):
        yield from self._get_data_postgres(
            self.start if start is None else start, self.limit if limit is None else limit
        )

    def _get_data_postgres(self, start: int = 0, limit: int | None = 2000):
        # Read the latest row per user id, because Airbyte append syncs can hold older versions of a user.
        # A user is an agent when the role of their latest row is mapped to one.
        select = sql.SQL(
            "SELECT * FROM (SELECT DISTINCT ON (id) * FROM {} ORDER BY id, updated_at DESC NULLS LAST, ctid DESC) agents"
        ).format(sql.Identifier(self.collection_name))
        is_agent = sql.SQL(active_profile().role_in(AGENT_KINDS))
        rows = self._pg_page("agents", select, start, limit, conditions=[is_agent], cursor_factory=RealDictCursor)
        self._page_rows = len(rows)
        for user in rows:
            if not valid_email(user.get("email")):
                reason = f"invalid email {user['email']!r}" if user.get("email") else "missing email"
                self._logger.warning(f"Skipping user with ID {user.get('id')} due to {reason}")
                continue
            yield user

    def migrate(self):
        page_size = self.limit or 1000
        current_start = self.start

        with self.postgres_conn.cursor() as cursor:
            unmapped = unmapped_roles(cursor, self.collection_name, active_profile())
            if unmapped:
                self._logger.error("%s Nothing was migrated.", unmapped)
                return
            cursor.execute(
                sql.SQL("SELECT COUNT(*) FROM {} WHERE " + active_profile().role_in(AGENT_KINDS)).format(
                    sql.Identifier(self.collection_name)
                )
            )
            collection_total = cursor.fetchone()[0]

        # Teams first, so the memberships can map each group to its team.
        self.migrate_group()
        total = max(0, collection_total - self.start)
        if self.dry_run:
            self._logger.info("Performing a dry run. No changes will be made to the database.")

        self._logger.info("Starting migration of agents. Count {0}".format(total))

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating agents...", total=total)

            while True:
                user_batch: list[dict] = []
                notification_settings_batch: list[dict] = []
                agent_batch: list[dict] = []
                for doc in self.get_data(start=current_start, limit=page_size):
                    name = (doc.get("name") or "")[0:140]
                    active = agent_active(doc)
                    frappe_doc = {
                        **{
                            frappe_field: doc.get(zendesk_field)
                            for zendesk_field, frappe_field in DIRECT_FIELD_MAP.items()
                        },
                        "enabled": active,
                        "send_welcome_email": 0,
                        "user_type": "System User",
                        "creation": convert_utc_to_system_timezone(get_datetime(created))
                        if (created := doc.get("created_at"))
                        else None,
                        "last_login": convert_utc_to_system_timezone(get_datetime(last_login))
                        if (last_login := doc.get("last_login_at"))
                        else None,
                        "modified": convert_utc_to_system_timezone(get_datetime(modified))
                        if (modified := doc.get("updated_at"))
                        else None,
                        "doctype": self.doctype,
                        "modified_by": session.user,
                        "owner": session.user,
                        "docstatus": 0,
                        "follow_liked_documents": 1,
                        "document_follow_notify": 1,
                        "document_follow_frequency": "Daily",
                        "time_zone": doc.get("iana_time_zone"),
                        "name": doc.get("email"),
                        "username": doc.get("email"),
                        "full_name": name,
                        "first_name": name_parts(name)[0],
                        "last_name": name_parts(name)[1],
                    }
                    frappe_doc = _dict(frappe_doc)

                    agent_doc = {
                        "doctype": "HD Agent",
                        "name": doc.get("email"),
                        "user": doc.get("email"),
                        # HD Agent requires a name, and an export can hold an agent without one.
                        "agent_name": doc.get("name") or doc.get("email"),
                        "is_active": active,
                        "creation": convert_utc_to_system_timezone(get_datetime(created))
                        if (created := doc.get("created_at"))
                        else None,
                        "modified": convert_utc_to_system_timezone(get_datetime(modified))
                        if (modified := doc.get("updated_at"))
                        else None,
                        "modified_by": session.user,
                        "owner": session.user,
                    }

                    # Zendesk user id -> email, for the team memberships.
                    self.zendesk_user_email_map[doc.get("id")] = doc.get("email")

                    role = doc.get("role")
                    self.zendesk_users_role_map[frappe_doc.name] = AGENT_ROLES[active_profile().role_map[role]]

                    user_batch.append(frappe_doc)
                    notification_settings_batch.append(self._prepare_notification_setting_for_user(frappe_doc.name))
                    agent_batch.append(agent_doc)

                # Paging counts the rows fetched, not the agents kept, because agents without a valid email are
                # skipped.
                if not self._page_rows:
                    break

                if user_batch:
                    self.bulk_insert(user_batch)
                    self.bulk_insert(notification_settings_batch, doctype="Notification Settings")
                    self.bulk_insert(agent_batch, doctype="HD Agent")
                    db.commit()  # nosemgrep

                if self._page_rows < page_size:
                    break
                current_start += page_size
                progress.update(task, advance=len(user_batch))

        self.migrate_user_roles()
        self.migrate_group_membership()
        self.migrate_assignment_rule()
        self._logger.info("Agent migration completed.")

    def migrate_group(self):
        self._logger.info("Migrating HD Teams...")
        doctype = "HD Team"

        groups = self._fetch_groups_postgres()
        teams = team_names((group.get("id"), group.get("name")) for group in groups)

        batches = []
        for group in groups:
            group_name = teams[str(group.get("id"))]
            if db.exists(doctype, group_name):
                self._logger.info(f"Group '{group_name}' already exists. Skipping.")
                self.zendesk_group_map[group.get("id")] = group_name  # an existing team still maps its group
                continue
            doc = {
                "doctype": doctype,
                "name": group_name,
                "team_name": group_name,
                "ignore_restrictions": group.get("is_public"),
                "creation": convert_utc_to_system_timezone(get_datetime(created))
                if (created := group.get("created_at"))
                else None,
                "modified": convert_utc_to_system_timezone(get_datetime(modified))
                if (modified := group.get("updated_at"))
                else None,
            }
            self.zendesk_group_map[group.get("id")] = group_name
            batches.append(doc)
        self.bulk_insert(batches, doctype=doctype)
        db.commit()  # nosemgrep

    def _fetch_groups_postgres(self) -> list[dict]:
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.group_name)))
            columns = [desc[0] for desc in cursor.description]
            return [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]

    def migrate_group_membership(self):
        self._logger.info("Migrating HD Team Memberships...")
        doctype = "HD Team Member"
        # A team member already on the site, from a second run or added by hand, is not added again. Rows
        # take their names from the doctype's id sequence, as Helpdesk's own inserts do.
        present = {tuple(row) for row in db.sql("SELECT parent, user FROM `tabHD Team Member`")}  # nosemgrep

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating team memberships...", total=len(self.zendesk_user_email_map))

            for user_id, email in self.zendesk_user_email_map.items():
                memberships = self._fetch_group_memberships_postgres(int(user_id))

                batches = []
                # The agent's own User is named by the email. Without one, use the site's user with that email.
                frappe_user = email if db.exists("User", email) else db.get_value("User", {"email": email}, "name")
                if frappe_user == "Guest":  # an agent with the Guest user's email is never a team member
                    self._logger.warning(f"Skipping the team memberships of user {user_id}: {email} is Guest's email")
                    continue
                for membership in memberships:
                    group_id = membership.get("group_id")
                    frappe_group = self.zendesk_group_map.get(group_id)
                    if not frappe_group:
                        self._logger.warning(
                            f"Skipping group membership for user {user_id} due to missing group mapping for Zendesk group ID {group_id}"
                        )
                        continue
                    if (frappe_group, frappe_user) in present:
                        continue
                    present.add((frappe_group, frappe_user))

                    team_doc = get_doc(
                        {
                            "doctype": doctype,
                            "name": db.get_next_sequence_val(doctype),
                            "parent": frappe_group,
                            "parentfield": "users",
                            "parenttype": "HD Team",
                            "user": frappe_user,
                        }
                    )
                    batches.append(team_doc.as_dict())
                self.bulk_insert(batches, doctype=doctype)
                db.commit()  # nosemgrep
                progress.advance(task)

    def _fetch_group_memberships_postgres(self, user_id: int) -> list[dict]:
        with self.postgres_conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT * FROM {} WHERE user_id = %s").format(sql.Identifier(self.group_membership_name)),
                [user_id],
            )
            columns = [desc[0] for desc in cursor.description]
            return [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]

    def migrate_user_roles(self):
        """Give each agent's User the site roles of the agent's kind.

        A role the User already has is not added again, so a second run adds no copies. An email that no User
        is named by gets no roles, so no role row points at a missing User. MariaDB compares names without
        regard to case, so these lookups do too.
        """
        if self.dry_run:
            return
        emails = list(self.zendesk_users_role_map)
        users: dict[str, str] = {}
        present: set[tuple[str, str]] = set()
        for offset in range(0, len(emails), 1000):
            chunk = emails[offset : offset + 1000]
            users.update(
                (user.lower(), user) for user in db.get_all("User", filters={"name": ["in", chunk]}, pluck="name")
            )
            present.update(
                (row.parent.lower(), row.role)
                for row in db.get_all(
                    "Has Role", filters={"parenttype": "User", "parent": ["in", chunk]}, fields=["parent", "role"]
                )
            )

        batch = []
        for email, roles in self.zendesk_users_role_map.items():
            name = users.get(email.lower())
            if not name:
                self._logger.warning(f"Skipping the roles of agent {email}: no User is named by the email")
                continue
            for role in roles:
                if (name.lower(), role) in present:
                    continue
                present.add((name.lower(), role))
                doc = {
                    "doctype": "Has Role",
                    "name": self._get_hash(),
                    "parent": name,
                    "parentfield": "roles",
                    "role": role,
                    "parenttype": "User",
                    "owner": session.user,
                    "modified_by": session.user,
                }
                batch.append(doc)
        if batch:
            self.bulk_insert(batch, doctype="Has Role")

    def migrate_assignment_rule(self):
        self._logger.info("Migrating Assignment Rules for HD Teams...")

        rule_batches = []
        day_batches = []
        user_batches = []
        team_rule_map = {}

        for team_name in self.zendesk_group_map.values():
            existing_rule = db.get_value("HD Team", team_name, "assignment_rule")
            if existing_rule:
                # Keep the team's own rule, but add the migrated members to its rotation. Bulk-inserted team
                # members never reach the rule through HD Team's own hooks.
                members = db.get_all("HD Team Member", filters={"parent": team_name}, pluck="user")
                in_rule = set(db.get_all("Assignment Rule User", filters={"parent": existing_rule}, pluck="user"))
                next_idx = len(in_rule) + 1
                added = 0
                for user in members:
                    if user in in_rule:
                        continue
                    user_batches.append(
                        {
                            "doctype": "Assignment Rule User",
                            "name": self.deterministic_name("rule-user", existing_rule, user),
                            "parent": existing_rule,
                            "parentfield": "users",
                            "parenttype": "Assignment Rule",
                            "idx": next_idx,
                            "user": user,
                            "owner": session.user,
                            "modified_by": session.user,
                        }
                    )
                    next_idx += 1
                    added += 1
                self._logger.info(
                    f"Team '{team_name}' already has assignment rule '{existing_rule}'; added {added} member(s) to it."
                )
                continue

            # The profile's teams.assignment_rule sets the rule's name, condition, days and priority.
            shape = active_profile().assignment_rule(team_name)
            rule_name = append_number_if_name_exists("Assignment Rule", shape["name"])
            users = db.get_all("HD Team Member", filters={"parent": team_name}, pluck="user")
            disabled = 1 if shape["disable_without_members"] and not users else 0

            rule_batches.append(
                {
                    "doctype": "Assignment Rule",
                    "name": rule_name,
                    "document_type": "HD Ticket",
                    "assign_condition": shape["condition"],
                    "assign_condition_json": shape["condition_json"],
                    "priority": shape["priority"],
                    "disabled": disabled,
                    "owner": session.user,
                    "modified_by": session.user,
                }
            )
            team_rule_map[team_name] = rule_name

            for idx, day in enumerate(shape["days"], start=1):
                day_batches.append(
                    {
                        "doctype": "Assignment Rule Day",
                        "name": self._get_hash(),
                        "parent": rule_name,
                        "parentfield": "assignment_days",
                        "parenttype": "Assignment Rule",
                        "idx": idx,
                        "day": day,
                        "owner": session.user,
                        "modified_by": session.user,
                    }
                )

            for idx, user in enumerate(users, start=1):
                user_batches.append(
                    {
                        "doctype": "Assignment Rule User",
                        "name": self._get_hash(),
                        "parent": rule_name,
                        "parentfield": "users",
                        "parenttype": "Assignment Rule",
                        "idx": idx,
                        "user": user,
                        "owner": session.user,
                        "modified_by": session.user,
                    }
                )

        if rule_batches:
            self.bulk_insert(rule_batches, doctype="Assignment Rule")
        if day_batches:
            self.bulk_insert(day_batches, doctype="Assignment Rule Day")
        if user_batches:
            self.bulk_insert(user_batches, doctype="Assignment Rule User")

        if not self.dry_run:
            for team_name, rule_name in team_rule_map.items():
                db.set_value("HD Team", team_name, "assignment_rule", rule_name, update_modified=False)

        db.commit()  # nosemgrep
        self._logger.info("Assignment Rule migration completed.")

    def _prepare_notification_setting_for_user(self, user_id):
        return {
            "doctype": "Notification Settings",
            "name": user_id,
            "user": user_id,
            "enabled": 1,
            "enable_email_notifications": 1,
            "enable_email_mention": 1,
            "enable_email_assignment": 1,
            "enable_email_threads_on_assigned_document": 1,
            "enable_email_share": 1,
            "enable_email_event_reminders": 1,
        }
