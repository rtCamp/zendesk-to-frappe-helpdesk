app_name = "zendesk_migrator"
app_title = "Zendesk Migrator"
app_publisher = "rtCamp"
app_description = "Zendesk to Frappe Helpdesk migration tooling"
app_email = "frappe@rtcamp.com"
app_license = "agpl-3.0"

# Apps
# ------------------

# The migration writes stock Helpdesk doctypes. When the optional helpdesk_extended app is installed it
# also imports rules, macros, view restrictions and AI triage (see zendesk_migration/targets.py).
required_apps = ["helpdesk"]

# Bench CLI
# ------------------
# Exposes `bench migrate-zendesk <macros|tag|trigger-category|ticket|user|trigger|automation|views>`
commands = ["zendesk_migrator.commands"]
