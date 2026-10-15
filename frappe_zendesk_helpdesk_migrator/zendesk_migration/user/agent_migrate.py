from frappe import _dict, db, get_doc, session
from frappe.model.naming import append_number_if_name_exists
from frappe.utils import convert_utc_to_system_timezone, get_datetime
from psycopg2 import sql
from psycopg2.extras import RealDictCursor
from rich.progress import Progress

from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import sanitize_group_name, valid_email

from ..base import ZendeskMigrationBase
from ..profile import active_profile
from .constant import AGENT_KINDS, AGENT_ROLES, DIRECT_FIELD_MAP
from .customer_migrate import unmapped_roles


def agent_active(user: dict) -> int:
    """1 for a Zendesk agent who can work: a suspended or deactivated one can neither sign in nor be assigned."""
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
        _start = start if start is not None else self.start
        _limit = limit if limit is not None else self.limit

        yield from self._get_data_postgres(_start, _limit)

    def _get_data_postgres(self, start: int = 0, limit: int | None = 2000):
        # Latest row per user id: Airbyte append syncs can hold older versions of the same user.
        # A user is an agent when the role of their latest row is mapped to one.
        select = sql.SQL(
            "SELECT * FROM (SELECT DISTINCT ON (id) * FROM {} ORDER BY id, updated_at DESC NULLS LAST, ctid DESC) agents"
        ).format(sql.Identifier(self.collection_name))
        agent = sql.SQL(active_profile().role_in(AGENT_KINDS))
        rows = self._pg_page("agents", select, start, limit, conditions=[agent], cursor_factory=RealDictCursor)
        self._page_rows = len(rows)
        for user in rows:
            if not valid_email(user.get("email")):
                reason = f"invalid email {user['email']!r}" if user.get("email") else "missing email"
                self._logger.warning(f"Skipping user with ID {user.get('id')} due to {reason}")
                continue
            yield user

    def migrate(self):
        self.migrate_group()  # Migrate groups first to ensure group mappings are in place for memberships

        page_size = self.limit or 1000
        current_start = self.start
        from psycopg2 import sql as _sql

        with self.postgres_conn.cursor() as _cur:
            unmapped = unmapped_roles(_cur, self.collection_name, active_profile())
            if unmapped:
                self._logger.error("%s Nothing was migrated.", unmapped)
                return
            _cur.execute(
                _sql.SQL("SELECT COUNT(*) FROM {} WHERE " + active_profile().role_in(AGENT_KINDS)).format(
                    _sql.Identifier(self.collection_name)
                )
            )
            collection_total = _cur.fetchone()[0]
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
                data = self.get_data(start=current_start, limit=page_size)

                for doc in data:
                    name = doc.get("name", "")[0:140]
                    active = agent_active(doc)
                    frappe_doc = {
                        **{
                            frappe_field: doc.get(zendesk_field)
                            for zendesk_field, frappe_field in DIRECT_FIELD_MAP.items()
                        },
                        "enabled": active,
                        "send_welcome_email": 0,  # Don't send welcome emails during migration
                        "user_type": "System User",
                        "creation": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("created_at"))
                        else None,
                        "last_login": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("last_login_at"))
                        else None,
                        "modified": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("updated_at"))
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
                        "first_name": name.split()[0] if name else "",
                        "last_name": " ".join(name.split()[1:]) if name and len(name.split()) >= 2 else "",
                    }
                    frappe_doc = _dict(frappe_doc)

                    agent_doc = {
                        "doctype": "HD Agent",
                        "name": doc.get("email"),
                        "user": doc.get("email"),
                        "agent_name": doc.get("name"),
                        "is_active": active,
                        "creation": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("created_at"))
                        else None,
                        "modified": convert_utc_to_system_timezone(get_datetime(_v))
                        if (_v := doc.get("updated_at"))
                        else None,
                        "modified_by": session.user,
                        "owner": session.user,
                    }

                    self.zendesk_user_email_map[doc.get("id")] = doc.get(
                        "email"
                    )  # Store Zendesk user ID to email mapping for later use

                    role = doc.get("role")
                    self.zendesk_users_role_map[frappe_doc.name] = AGENT_ROLES[active_profile().role_map[role]]

                    user_batch.append(frappe_doc)
                    notification_settings_batch.append(self._prepare_notification_setting_for_user(frappe_doc.name))
                    agent_batch.append(agent_doc)

                # Pages end on rows fetched, not agents kept: agents without an email are skipped.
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

        self.migrate_user_roles()  # Migrate user roles after users have been created
        # After migrating users, migrate group memberships to link users to their respective teams
        self.migrate_group_membership()
        self.migrate_assignment_rule()
        self._logger.info("Agent migration completed.")

    def migrate_group(self):
        self._logger.info("Migrating HD Teams...")
        doctype = "HD Team"

        groups = self._fetch_groups_postgres()

        batches = []
        for group in groups:
            group_name = sanitize_group_name(group.get("name", ""))
            if db.exists(doctype, group_name):
                self._logger.info(f"Group '{group_name}' already exists. Skipping.")
                self.zendesk_group_map[group.get("id")] = group_name  # Still store mapping for existing groups
                continue
            doc = {
                "doctype": doctype,
                "name": group_name,
                "team_name": group_name,
                "ignore_restrictions": group.get("is_public"),
                "creation": convert_utc_to_system_timezone(get_datetime(_v))
                if (_v := group.get("created_at"))
                else None,
                "modified": convert_utc_to_system_timezone(get_datetime(_v))
                if (_v := group.get("updated_at"))
                else None,
            }
            self.zendesk_group_map[group.get("id")] = group_name  # Store Zendesk group ID to name mapping for later use
            batches.append(doc)
        self.bulk_insert(batches, doctype=doctype)
        db.commit()  # nosemgrep

    def _fetch_groups_postgres(self) -> list[dict]:
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier(self.group_name)))
            columns = [desc[0] for desc in cursor.description]
            return [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]

    def migrate_group_membership(self):
        self._logger.info("Migrating HD Team Memberships...")
        doctype = "HD Team Member"
        # A team member already on the site (a second run, or added by hand) is not added again. Rows take
        # their names from the doctype's id sequence, as Helpdesk's own inserts do.
        present = {tuple(r) for r in db.sql("SELECT parent, user FROM `tabHD Team Member`")}  # nosemgrep

        with Progress() as progress:
            task = progress.add_task("[cyan]Migrating team memberships...", total=len(self.zendesk_user_email_map))

            for user_id, email in self.zendesk_user_email_map.items():
                memberships = self._fetch_group_memberships_postgres(int(user_id))

                batches = []
                frappe_user = db.get_value("User", {"email": email}, "name", cache=True)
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
        from psycopg2 import sql

        with self.postgres_conn.cursor() as cursor:
            cursor.execute(
                sql.SQL("SELECT * FROM {} WHERE user_id = %s").format(sql.Identifier(self.group_membership_name)),
                [user_id],
            )
            columns = [desc[0] for desc in cursor.description]
            return [dict(zip(columns, row, strict=False)) for row in cursor.fetchall()]

    def migrate_user_roles(self):
        batch = []
        for name, roles in self.zendesk_users_role_map.items():
            for role in roles:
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
                # Keep the team's own rule, but put the migrated members in its rotation: bulk-inserted
                # team members never reach the rule through HD Team's own hooks.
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

            # The rule's shape (name, condition, days, priority) is the profile's teams.assignment_rule.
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

        for team_name, rule_name in team_rule_map.items():
            db.set_value("HD Team", team_name, "assignment_rule", rule_name, update_modified=False)

        db.commit()  # nosemgrep
        self._logger.info("Assignment Rule migration completed.")

    def _prepare_notification_setting_for_user(self, user_id):
        payload = {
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
        return payload
