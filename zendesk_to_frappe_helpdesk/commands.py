from .zendesk_migration import migrate_zendesk

# No other app registers the `zendesk-helpdesk-migrator` group name, so bench always reaches this app.
commands = [migrate_zendesk]
