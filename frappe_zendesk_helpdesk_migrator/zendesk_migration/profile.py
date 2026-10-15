"""Client profiles: what differs between one Zendesk account and the next, kept out of the code.

A profile is a YAML file laid over `profiles/default.yaml` and checked against
`profiles/profile.schema.json`. The migration reads the active profile, which is, in order:
the `--profile` option, `profile` under `[migration]` in config.toml, or the defaults alone.
A profile is named by a file in `profiles/` (`default`) or given as a path to a YAML file; a client's
profile comes from `discover` and `init` and lives in the site or bench folder.
"""

import copy
import functools
import json
import os
import re
from dataclasses import dataclass, field
from functools import cached_property

import yaml

PROFILES_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "profiles")
SCHEMA_PATH = os.path.join(PROFILES_DIR, "profile.schema.json")
DEFAULT = "default"

# Zendesk's standard statuses, in its own order ("less than" and "greater than" compare it), each with the
# Helpdesk status category it belongs to. Which Helpdesk status each becomes is data: default.yaml's values.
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
# Schema check: the subset of JSON Schema that profile.schema.json uses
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
    if name in ("integer",) and isinstance(value, bool):
        return False
    return isinstance(value, _TYPES[name])


def schema_errors(value, schema: dict, path: str = "") -> list[str]:
    """Problems with *value* against *schema* (type, enum, pattern, minimum, properties,
    additionalProperties, propertyNames, items), as "path: problem" lines."""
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
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties", True)
        names = schema.get("propertyNames")
        for key, item in value.items():
            item_path = f"{path}.{key}" if path else str(key)
            if names:
                errors += [
                    e.replace(item_path + ":", item_path + " (key):", 1) for e in schema_errors(key, names, item_path)
                ]
            if key in properties:
                errors += schema_errors(item, properties[key], item_path)
            elif extra is False:
                errors.append(f"{item_path}: unknown key")
            elif isinstance(extra, dict):
                errors += schema_errors(item, extra, item_path)
    if isinstance(value, list) and "items" in schema:
        for i, item in enumerate(value):
            errors += schema_errors(item, schema["items"], f"{path}[{i}]")
    return errors


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


def _string_keys(value):
    """Mapping keys as strings, as in JSON: YAML reads an unquoted id key as a number."""
    if isinstance(value, dict):
        return {str(k): _string_keys(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_string_keys(v) for v in value]
    return value


def merge(base: dict, override: dict) -> dict:
    """*override* laid over *base*: mappings merge key by key, anything else replaces."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def profile_path(ref: str) -> str:
    """Path of a profile given by name (a file in profiles/) or by path."""
    if os.sep in ref or "/" in ref or ref.endswith((".yaml", ".yml")):
        if os.path.isabs(ref):
            return ref
        # Relative to where bench runs (the sites folder), else to the bench, as in "sites/<site>/acme.yaml".
        candidates = [os.path.abspath(ref), os.path.join(_bench_path(), ref)]
        return next((c for c in candidates if os.path.exists(c)), candidates[0])
    return os.path.join(PROFILES_DIR, f"{ref}.yaml")


def _bench_path() -> str:
    import frappe.utils

    return frappe.utils.get_bench_path()


def read_profile_file(path: str) -> dict:
    if not os.path.exists(path):
        available = sorted(f[:-5] for f in os.listdir(PROFILES_DIR) if f.endswith(".yaml"))
        raise ProfileError(f"No profile at {path}. Profiles in the app: {', '.join(available)}")
    with open(path) as f:  # nosemgrep
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ProfileError(f"{path}: a profile is a mapping of settings, got {type(data).__name__}")
    return checked(data, path)


def checked(data: dict, where: str) -> dict:
    """*data* with string keys, once it matches profile.schema.json."""
    data = _string_keys(data)
    with open(SCHEMA_PATH) as f:  # nosemgrep
        errors = schema_errors(data, json.load(f))
    if errors:
        raise ProfileError(f"{where} does not match profile.schema.json:\n  " + "\n  ".join(errors))
    return data


def load_profile(ref: str | None = None) -> "Profile":
    """The profile *ref* (a name or a path) over the defaults; the configured one when *ref* is None."""
    ref = ref or configured_profile() or DEFAULT
    path = profile_path(ref)
    defaults = read_profile_file(profile_path(DEFAULT))
    data = defaults if path == profile_path(DEFAULT) else merge(defaults, read_profile_file(path))
    return Profile(name=str(data.get("name") or ref), path=path, data=data)


@functools.cache
def defaults() -> "Profile":
    """The defaults alone (default.yaml): Zendesk's own values and what each becomes."""
    return load_profile(DEFAULT)


def profile_from_data(data: dict, where: str) -> "Profile":
    """A profile made of *data* (as a profile file holds it) over the defaults; *where* names its origin."""
    data = merge(read_profile_file(profile_path(DEFAULT)), checked(data, where))
    return Profile(name=str(data.get("name") or where), path=where, data=data)


def configured_profile() -> str | None:
    from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import read_config

    try:
        return (read_config().get("migration") or {}).get("profile")
    except Exception:
        return None  # no site context or no config.toml: the defaults


# ---------------------------------------------------------------------------
# The active profile
# ---------------------------------------------------------------------------

_active: "Profile | None" = None


def use_profile(ref: "str | Profile | None") -> "Profile":
    """Make *ref* the profile the migration reads (None: the configured one)."""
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
        """Ticket status value -> (HD Ticket Status, category). Zendesk's statuses and custom status ids take
        the category of their Zendesk status; values.status may name another HD Ticket Status. Any other
        value in values.status (an export's own vocabulary) takes the category of the status it names:
        one the site has, or one the ticket step creates."""
        import frappe

        custom = self.get("statuses", "custom", default={})
        names = self.get("values", "status", default={})
        standard = {**{s: s for s in ZENDESK_STATUS_CATEGORY}, **custom}
        out = {
            value: (names.get(value) or names.get(std), ZENDESK_STATUS_CATEGORY[std]) for value, std in standard.items()
        }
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
        """Users export role -> Customer, Agent, Agent Manager or Not migrated (user/constant.py)."""
        return dict(self.get("values", "role", default={}))

    def role_in(self, kinds, column: str = "role") -> str:
        """SQL condition: *column* holds a role mapped to one of *kinds*. Each role is written as hex, so any
        text an export uses is safe in every query (no quotes, braces or percent signs to escape)."""
        roles = [role for role, kind in self.role_map.items() if kind in kinds]
        literals = ", ".join(f"convert_from(decode('{r.encode().hex()}', 'hex'), 'UTF8')" for r in roles)
        return f"{column} IN ({literals})" if roles else "false"

    @cached_property
    def type_map(self) -> dict[str, str | None]:
        """Zendesk's own ticket type (question, incident, problem, task, or an export's own) -> HD Ticket Type,
        None for no type: the built-in map, then values.type. A mapped category field wins over it."""
        return dict(self.get("values", "type", default={}))

    @cached_property
    def priority_map(self) -> dict[str, str]:
        """Zendesk priority -> HD Ticket Priority."""
        return dict(self.get("values", "priority", default={}))

    def ticket_type(self, value):
        """The HD Ticket Type for a category field value: values.ticket_type, else its title."""
        from frappe_zendesk_helpdesk_migrator.zendesk_migration.utils import ticket_type_title

        return self.get("values", "ticket_type", default={}).get(value) or ticket_type_title(value)

    def status_range(self, operator: str, value) -> list[str]:
        """The HD statuses a Zendesk status comparison matches ("less_than", "greater_than", or with
        "_equal"), in Zendesk's order. Helpdesk's own status order differs from site to site, so a
        comparison is written as this list, never as a "<" on the status."""
        value = str(value or "").lower()
        standard = self.get("statuses", "custom", default={}).get(value, value)
        if standard == "on-hold":
            standard = "hold"
        if standard not in ZENDESK_STATUS_ORDER:
            return []
        i = ZENDESK_STATUS_ORDER.index(standard)
        chosen = {
            "less_than": ZENDESK_STATUS_ORDER[:i],
            "less_than_equal": ZENDESK_STATUS_ORDER[: i + 1],
            "greater_than": ZENDESK_STATUS_ORDER[i + 1 :],
            "greater_than_equal": ZENDESK_STATUS_ORDER[i:],
        }.get(operator, [])
        return list(dict.fromkeys(self.status_map[s][0] for s in chosen))

    # Ticket fields -----------------------------------------------------------

    @cached_property
    def category_field(self) -> str | None:
        value = self.get("ticket_fields", "category")
        return None if value is None else str(value)

    @cached_property
    def ticket_field_targets(self) -> dict[str, str]:
        """Ticket custom field id -> the HD Ticket field its values are written to."""
        return {str(k): v for k, v in self.get("ticket_fields", "fields", default={}).items()}

    def ticket_field_target(self, field_id) -> str | None:
        """ "ticket_type" for the category field, else the HD Ticket field the field is written to, else None
        (not migrated)."""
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
        return any(field_name == f or field_name.startswith(f) for f in self.skip_conditions)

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
        """The assignment rule shape for *team*, with {team} filled in."""
        rule = dict(self.get("teams", "assignment_rule", default={}))
        for key in ("name", "condition", "condition_json"):
            rule[key] = rule[key].replace("{team}", team)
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
        return {int(k): v for k, v in self.get("attachments", "file_names", default={}).items()}

    def attachment_url(self, attachment_id, file_name: str) -> str:
        return self.get("attachments", "file_url").replace("{id}", str(attachment_id)).replace("{file_name}", file_name)

    @cached_property
    def attachment_url_prefixes(self) -> tuple[str, ...]:
        """URL prefixes of the account's attachments, for downloading inline images."""
        return tuple(f"https://{host}/attachments/" for host in self.get("zendesk", "hosts", default=[]))

    def attachment_download_url(self, url: str) -> str | None:
        """*url* on the account's first host when it is an attachment of the account, else None."""
        prefix = next((p for p in self.attachment_url_prefixes if url.startswith(p)), None)
        return self.attachment_url_prefixes[0] + url[len(prefix) :] if prefix else None

    def summary(self) -> str:
        return yaml.safe_dump(self.data, sort_keys=False, allow_unicode=True)
