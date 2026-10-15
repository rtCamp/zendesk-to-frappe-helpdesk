from .zendesk_migration import migrate_zendesk

# `bench zendesk-helpdesk-migrator ...`: a name no other app registers, so bench always reaches this app.
commands = [migrate_zendesk]
