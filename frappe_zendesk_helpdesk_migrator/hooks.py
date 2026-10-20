app_name = "frappe_zendesk_helpdesk_migrator"
app_title = "Frappe Zendesk Helpdesk Migrator"
app_publisher = "rtCamp"
app_description = "Zendesk to Frappe Helpdesk migration tooling"
app_email = "frappe@rtcamp.com"
app_license = "agpl-3.0"

# The migration page, on the desk's app switcher for those who can open it.
add_to_apps_screen = [
    {
        "name": "frappe_zendesk_helpdesk_migrator",
        "logo": "/assets/frappe_zendesk_helpdesk_migrator/logo.svg",
        "title": "Zendesk Migration",
        "route": "/zendesk_migration",
        "has_permission": "frappe_zendesk_helpdesk_migrator.api.has_app_permission",
    }
]

# Apps
# ------------------

# The migration writes stock Helpdesk doctypes. When the optional helpdesk_extended app is installed it
# also imports rules, macros, view restrictions and AI triage (see zendesk_migration/targets.py).
required_apps = ["helpdesk"]

# Restarts runs whose job stopped: a handover, a wait that is over, a restarted worker (connector/jobs.py).
scheduler_events = {"cron": {"* * * * *": ["frappe_zendesk_helpdesk_migrator.connector.jobs.watchdog"]}}

# Bench CLI
# ------------------
# Exposes `bench zendesk-helpdesk-migrator <macros|tag|trigger-category|ticket|user|trigger|automation|views>`
commands = ["frappe_zendesk_helpdesk_migrator.commands"]
