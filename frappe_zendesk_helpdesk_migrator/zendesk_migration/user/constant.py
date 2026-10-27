DIRECT_FIELD_MAP: dict[str, str] = {
    "created_at": "creation",
    "updated_at": "modified",
    "active": "enabled",
    "email": "email",
    "last_login_at": "last_login",
}


# What a user of each role becomes. The profile's values.role maps each role in the users export to one of
# these, and default.yaml maps Zendesk's own roles. A role mapped to nothing stops the user steps, so no user
# becomes an agent by guess.
CUSTOMER, AGENT, AGENT_MANAGER, NOT_MIGRATED = "Customer", "Agent", "Agent Manager", "Not migrated"
AGENT_KINDS = (AGENT, AGENT_MANAGER)
# The site roles of each kind of agent.
AGENT_ROLES = {AGENT: ["Agent"], AGENT_MANAGER: ["Agent", "Agent Manager"]}
