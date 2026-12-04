app_name = "zendesk_to_frappe_helpdesk"
app_title = "Zendesk to Frappe Helpdesk by rtCamp"
app_publisher = "rtCamp"
app_description = "Zendesk to Frappe Helpdesk migration tooling"
app_email = "frappe@rtcamp.com"
app_license = "agpl-3.0"

# Shows the migration page on the desk's app switcher to users who can open it.
add_to_apps_screen = [
    {
        "name": "zendesk_to_frappe_helpdesk",
        "logo": "/assets/zendesk_to_frappe_helpdesk/logo.svg",
        "title": "Zendesk Migration",
        "route": "/zendesk_migration",
        "has_permission": "zendesk_to_frappe_helpdesk.api.has_app_permission",
    }
]

# Apps
# ------------------

# The migration writes stock Helpdesk doctypes. When the optional frappe_helpdesk_essentials app is installed it
# also imports rules, macros, view restrictions and AI triage (see zendesk_migration/targets.py).
required_apps = ["helpdesk"]

# Restarts runs whose job stopped after a handover, a finished wait or a worker restart (see connector/jobs.py).
scheduler_events = {"cron": {"* * * * *": ["zendesk_to_frappe_helpdesk.connector.jobs.watchdog"]}}

# Bench CLI
# ------------------
# Exposes the `bench zendesk-to-frappe-helpdesk` command group.
commands = ["zendesk_to_frappe_helpdesk.commands"]
