"""Client profiles: what differs between one Zendesk account and the next, kept out of the code.

A profile is a YAML file laid over `profiles/default.yaml` and checked against
`profiles/profile.schema.json`. The migration reads the active profile. That is the `--profile` option,
else `profile` under `[migration]` in config.toml, else the defaults alone.
A profile is named by a file in `profiles/` (such as `default`) or given as a path to a YAML file. A
client's profile comes from `discover` and `init`, and lives in the site or bench folder.
"""

import copy
import functools
import json
import os
import re
from dataclasses import dataclass, field
from functools import cached_property

import frappe
import yaml

PROFILES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "profiles")
SCHEMA_PATH = os.path.join(PROFILES_DIR, "profile.schema.json")
DEFAULT = "default"

# Zendesk's standard statuses in Zendesk's own order, which its "less than" and "greater than" conditions
# compare by. Each maps to the Helpdesk status category it belongs to. The Helpdesk status each one becomes
# is set under `values.status` in default.yaml.
ZENDESK_STATUS_CATEGORY = {
    "new": "Open",
    "open": "Open",
    "pending": "Paused",
    "hold": "Paused",
    "solved": "Resolved",
    "closed": "Resolved",
}
ZENDESK_STATUS_ORDER = list(ZENDESK_STATUS_CATEGORY)


class ProfileError(ValueError):
    pass


# ---------------------------------------------------------------------------
# Schema check for the subset of JSON Schema that profile.schema.json uses
# ---------------------------------------------------------------------------

_TYPES = {
    "object": dict,
    "array": list,
    "string": str,
    "integer": int,
    "boolean": bool,
    "null": type(None),
}


def _is_type(value, name) -> bool:
    # bool is a subclass of int in Python, but JSON Schema does not count true or false as an integer.
    if name == "integer" and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[name])


def schema_errors(value, schema: dict, path: str = "") -> list[str]:
    """Return the problems with *value* against *schema*, as "path: problem" lines.

    Checks type, enum, pattern, minimum, properties, required, additionalProperties, propertyNames and items."""
    where = path or "(top)"
    types = schema.get("type")
    if types is not None:
        types = types if isinstance(types, list) else [types]
        if not any(_is_type(value, t) for t in types):
            return [f"{where}: expected {' or '.join(types)}, got {type(value).__name__} {value!r}"]
    if "enum" in schema and value not in schema["enum"]:
        return [f"{where}: {value!r} is not one of {schema['enum']}"]
    errors = []
    if isinstance(value, str) and "pattern" in schema and not re.search(schema["pattern"], value):
        errors.append(f"{where}: {value!r} does not match {schema['pattern']}")
    if _is_type(value, "integer") and "minimum" in schema and value < schema["minimum"]:
        errors.append(f"{where}: {value} is below {schema['minimum']}")
    if isinstance(value, dict):
        errors += [f"{where}: {key} is required" for key in schema.get("required", []) if key not in value]
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        names = schema.get("propertyNames")
        for key, item in value.items():
            item_path = f"{path}.{key}" if path else str(key)
            if names:
                errors += [
                    error.replace(item_path + ":", item_path + " (key):", 1)
                    for error in schema_errors(key, names, item_path)
                ]
            if key in properties:
                errors += schema_errors(item, properties[key], item_path)
            elif extra is False:
                errors.append(f"{item_path}: unknown key")
            elif isinstance(extra, dict):
                errors += schema_errors(item, extra, item_path)
    if isinstance(value, list) and "items" in schema:
        for index, item in enumerate(value):
            errors += schema_errors(item, schema["items"], f"{path}[{index}]")
    return errors


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _string_keys(value):
    """Convert mapping keys to strings, as in JSON. YAML reads an unquoted numeric id key as a number."""
    if isinstance(value, dict):
        return {str(key): _string_keys(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_string_keys(item) for item in value]
    return value


def merge(base: dict, override: dict) -> dict:
    """Lay *override* over *base*. Mappings merge key by key, and any other value replaces."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def profile_path(ref: str) -> str:
    """Return the path of a profile given by name (a file in profiles/) or by path."""
    if os.sep in ref or "/" in ref or ref.endswith((".yaml", ".yml")):
        if os.path.isabs(ref):
            return ref
        # A relative path is looked up from where bench runs (the sites folder), then from the bench folder,
        # as in "sites/<site>/acme.yaml".
        candidates = [os.path.abspath(ref), os.path.join(_bench_path(), ref)]
        return next((candidate for candidate in candidates if os.path.exists(candidate)), candidates[0])
    return os.path.join(PROFILES_DIR, f"{ref}.yaml")


def _bench_path() -> str:
    import frappe.utils

    return frappe.utils.get_bench_path()


def read_profile_file(path: str) -> dict:
    if not os.path.exists(path):
        available = sorted(file_name[:-5] for file_name in os.listdir(PROFILES_DIR) if file_name.endswith(".yaml"))
        raise ProfileError(f"No profile at {path}. Profiles in the app: {', '.join(available)}")
    with open(path) as f:  # nosemgrep
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ProfileError(f"{path}: a profile is a mapping of settings, got {type(data).__name__}")
    return checked(data, path)


def checked(data: dict, where: str) -> dict:
    """Return *data* with string keys, or raise ProfileError when it does not match profile.schema.json."""
    data = _string_keys(data)
    with open(SCHEMA_PATH) as f:  # nosemgrep
        errors = schema_errors(data, json.load(f))
    if errors:
        raise ProfileError(f"{where} does not match profile.schema.json:\n  " + "\n  ".join(errors))
    return data


def load_profile(ref: str | None = None) -> "Profile":
    """Load the profile *ref*, a name or a path, laid over the defaults. None loads the configured profile."""
    ref = ref or configured_profile() or DEFAULT
    path = profile_path(ref)
    defaults = read_profile_file(profile_path(DEFAULT))
    data = defaults if path == profile_path(DEFAULT) else merge(defaults, read_profile_file(path))
    return Profile(name=str(data.get("name") or ref), path=path, data=data)


@functools.cache
def defaults() -> "Profile":
    """Return the profile made of default.yaml alone."""
    return load_profile(DEFAULT)


def profile_from_data(data: dict, where: str) -> "Profile":
    """Build a profile from *data*, shaped as a profile file, laid over the defaults. *where* names its origin."""
    data = merge(read_profile_file(profile_path(DEFAULT)), checked(data, where))
    return Profile(name=str(data.get("name") or where), path=where, data=data)


def configured_profile() -> str | None:
    from zendesk_to_frappe_helpdesk.zendesk_migration.utils import read_config

    if not getattr(frappe.local, "site", None):
        return None  # Outside a site the defaults apply. A broken config.toml raises, rather than being ignored.
    return ((read_config() or {}).get("migration") or {}).get("profile")


# ---------------------------------------------------------------------------
# The active profile
# ---------------------------------------------------------------------------

_active: "Profile | None" = None


def use_profile(ref: "str | Profile | None") -> "Profile":
    """Make *ref* the profile the migration reads. None selects the configured profile."""
    global _active
    _active = ref if isinstance(ref, Profile) else load_profile(ref)
    return _active


def active_profile() -> "Profile":
    return _active or use_profile(None)


@dataclass(frozen=True)
class Profile:
    name: str
    path: str
    data: dict = field(repr=False)

    def get(self, *keys, default=None):
        value = self.data
        for key in keys:
            if not isinstance(value, dict) or key not in value:
                return default
            value = value[key]
        return value

    # Source ------------------------------------------------------------------

    @property
    def source(self) -> dict:
        """The export's own table and column names (source/adapter.py)."""
        return self.get("source", default={})

    # Values ------------------------------------------------------------------

    @cached_property
    def status_map(self) -> dict[str, tuple[str, str]]:
        """Map each ticket status value to its (HD Ticket Status, category) pair.

        Zendesk's statuses and custom status ids, which values.status may map to another HD Ticket Status, take
        the category of the status they map to when the site has it, as Helpdesk fetches it on a ticket's save,
        and else the category of their Zendesk status, which the ticket step creates the status with. Any other
        value in values.status, from an export's own vocabulary, takes the category of the status it names. That
        status is one the site has, or one the ticket step creates."""
        import frappe

        custom = self.get("statuses", "custom", default={})
        names = self.get("values", "status", default={})
        standard = {**{status: status for status in ZENDESK_STATUS_CATEGORY}, **custom}
        out = {
            value: (names.get(value) or names.get(zendesk_status), ZENDESK_STATUS_CATEGORY[zendesk_status])
            for value, zendesk_status in standard.items()
        }
        on_site = dict(
            frappe.get_all(
                "HD Ticket Status",
                {"name": ["in", sorted({name for name, _category in out.values() if name})]},
                ["name", "category"],
                as_list=1,
            )
        )
        out = {value: (name, on_site.get(name) or category) for value, (name, category) in out.items()}
        other = {value: name for value, name in names.items() if value not in out}
        categories = {name: category for name, category in out.values()}
        if other:
            categories.update(
                frappe.get_all(
                    "HD Ticket Status", {"name": ["in", list(other.values())]}, ["name", "category"], as_list=1
                )
            )
        unknown = sorted(f"{value} -> {name}" for value, name in other.items() if name not in categories)
        if unknown:
            raise ProfileError(f"values.status names statuses this site does not have: {', '.join(unknown)}")
        return {**out, **{value: (name, categories[name]) for value, name in other.items()}}

    @cached_property
    def role_map(self) -> dict[str, str]:
        """Map each role in the users export to Customer, Agent, Agent Manager or Not migrated (user/constant.py)."""
        return dict(self.get("values", "role", default={}))

    def role_in(self, kinds, column: str = "role") -> str:
        """Return an SQL condition that *column* holds a role mapped to one of *kinds*.

        Each role is written as hex, so no quote, brace or percent sign in a role needs escaping in any query."""
        roles = [role for role, kind in self.role_map.items() if kind in kinds]
        literals = ", ".join(f"convert_from(decode('{role.encode().hex()}', 'hex'), 'UTF8')" for role in roles)
        return f"{column} IN ({literals})" if roles else "false"

    @cached_property
    def type_map(self) -> dict[str, str | None]:
        """Map each Zendesk ticket type to an HD Ticket Type, or to None for no type, from values.type.

        The types are question, incident, problem, task, or an export's own. A mapped category field takes
        precedence over this map. A type names its record, so it carries no markup (utils.plain)."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import plain

        return {
            value: plain(hd_type) if isinstance(hd_type, str) else hd_type
            for value, hd_type in self.get("values", "type", default={}).items()
        }

    @cached_property
    def priority_map(self) -> dict[str, str]:
        """Map each Zendesk priority to an HD Ticket Priority."""
        return dict(self.get("values", "priority", default={}))

    def ticket_type(self, value):
        """Return the HD Ticket Type for a category field value: from values.ticket_type, else its title. A type
        names its record, so it carries no markup (utils.plain)."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import plain, ticket_type_title

        hd_type = self.get("values", "ticket_type", default={}).get(value) or ticket_type_title(value)
        return plain(hd_type) if isinstance(hd_type, str) else hd_type

    def status_range(self, operator: str, value) -> list[str]:
        """Return the Helpdesk statuses a Zendesk status comparison matches, in Zendesk's order.

        *operator* is "less_than" or "greater_than", optionally with "_equal". Helpdesk's own status order
        differs from site to site, so a comparison becomes this list, never a "<" on the status."""
        value = str(value or "").lower()
        standard = self.get("statuses", "custom", default={}).get(value, value)
        if standard == "on-hold":
            standard = "hold"
        if standard not in ZENDESK_STATUS_ORDER:
            return []
        position = ZENDESK_STATUS_ORDER.index(standard)
        chosen = {
            "less_than": ZENDESK_STATUS_ORDER[:position],
            "less_than_equal": ZENDESK_STATUS_ORDER[: position + 1],
            "greater_than": ZENDESK_STATUS_ORDER[position + 1 :],
            "greater_than_equal": ZENDESK_STATUS_ORDER[position:],
        }.get(operator, [])
        return list(dict.fromkeys(self.status_map[status][0] for status in chosen))

    # Ticket fields -----------------------------------------------------------

    @cached_property
    def category_field(self) -> str | None:
        value = self.get("ticket_fields", "category")
        return None if value is None else str(value)

    @cached_property
    def ticket_field_targets(self) -> dict[str, str]:
        """Map each ticket custom field id to the HD Ticket field its values are written to."""
        return {str(field_id): target for field_id, target in self.get("ticket_fields", "fields", default={}).items()}

    def ticket_field_target(self, field_id) -> str | None:
        """Return the HD Ticket field a ticket field is written to, or None when it is not migrated.

        The category field is written to "ticket_type"."""
        field_id = str(field_id)
        return "ticket_type" if field_id == self.category_field else self.ticket_field_targets.get(field_id)

    @cached_property
    def view_custom_columns(self) -> dict[str, str]:
        return dict(self.get("views", "custom_columns", default={}))

    # Rules -------------------------------------------------------------------

    @cached_property
    def skip_conditions(self) -> list[str]:
        return list(self.get("rules", "skip_conditions", default=[]))

    def skips_condition(self, field_name: str) -> bool:
        return any(field_name == skipped or field_name.startswith(skipped) for skipped in self.skip_conditions)

    @cached_property
    def requester_fields(self) -> dict[str, str]:
        return dict(self.get("rules", "requester_fields", default={}))

    @cached_property
    def placeholders(self) -> dict[str, str]:
        return dict(self.get("rules", "placeholders", default={}))

    # People ------------------------------------------------------------------

    @cached_property
    def customer_fields(self) -> dict[str, str]:
        return dict(self.get("customers", "fields", default={}))

    @cached_property
    def contact_fields(self) -> dict[str, str]:
        return dict(self.get("contacts", "fields", default={}))

    @property
    def duplicate_name_suffix(self) -> str:
        return self.get("customers", "duplicate_name_suffix", default=" ({email})")

    @property
    def unknown_assignee(self) -> str:
        return self.get("users", "unknown_assignee", default="unassigned")

    @property
    def unknown_author(self) -> str:
        return self.get("users", "unknown_author", default="Administrator")

    @property
    def on_collision(self) -> str:
        return self.get("tickets", "on_collision", default="stop")

    def assignment_rule(self, team: str) -> dict:
        """Return the assignment rule settings for *team*, with {team} filled in.

        The rule's name takes only as much of the team's name as fits a 140-character document name."""
        from zendesk_to_frappe_helpdesk.zendesk_migration.utils import NAME_LENGTH

        rule = dict(self.get("teams", "assignment_rule", default={}))
        for key in ("condition", "condition_json", "unassign_condition", "unassign_condition_json"):
            rule[key] = rule[key].replace("{team}", team)
        room = NAME_LENGTH - len(rule["name"].replace("{team}", ""))
        rule["name"] = rule["name"].replace("{team}", team[: max(room, 1)])
        return rule

    # AI triage ---------------------------------------------------------------

    @cached_property
    def intents(self) -> list[str]:
        return list(self.get("ai", "intents", default=[]))

    @cached_property
    def sub_intents(self) -> dict[str, str]:
        return dict(self.get("ai", "sub_intents", default={}))

    # Attachments -------------------------------------------------------------

    @cached_property
    def attachment_file_names(self) -> dict[int, str]:
        return {
            int(attachment_id): file_name
            for attachment_id, file_name in self.get("attachments", "file_names", default={}).items()
        }

    def attachment_url(self, attachment_id, file_name: str) -> str:
        return self.get("attachments", "file_url").replace("{id}", str(attachment_id)).replace("{file_name}", file_name)

    @cached_property
    def attachment_url_prefixes(self) -> tuple[str, ...]:
        """URL prefixes of the account's attachments, for downloading inline images."""
        return tuple(f"https://{host}/attachments/" for host in self.get("zendesk", "hosts", default=[]))

    def attachment_download_url(self, url: str) -> str | None:
        """Return *url* on the account's first host when it is an attachment of the account, else None."""
        prefix = next((known for known in self.attachment_url_prefixes if url.startswith(known)), None)
        return self.attachment_url_prefixes[0] + url[len(prefix) :] if prefix else None

    def summary(self) -> str:
        return yaml.safe_dump(self.data, sort_keys=False, allow_unicode=True)
