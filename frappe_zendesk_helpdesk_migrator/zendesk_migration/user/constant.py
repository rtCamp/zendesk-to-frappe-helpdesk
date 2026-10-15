DIRECT_FIELD_MAP: dict[str, str] = {
    "created_at": "creation",
    "updated_at": "modified",
    "active": "enabled",
    "email": "email",
    "last_login_at": "last_login",
}


# What a user of each role becomes. A role of the users export is mapped to one of these in the profile's
# values.role (Zendesk's own roles in default.yaml); a role mapped to nothing stops the user steps, so no
# user becomes an agent by guess.
CUSTOMER, AGENT, AGENT_MANAGER, NOT_MIGRATED = "Customer", "Agent", "Agent Manager", "Not migrated"
AGENT_KINDS = (AGENT, AGENT_MANAGER)
# The site roles of each kind of agent.
AGENT_ROLES = {AGENT: ["Agent"], AGENT_MANAGER: ["Agent", "Agent Manager"]}
