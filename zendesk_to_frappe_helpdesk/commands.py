from .zendesk_migration import migrate_zendesk

# No other app registers the `zendesk-to-frappe-helpdesk` group name, so bench always reaches this app.
commands = [migrate_zendesk]
