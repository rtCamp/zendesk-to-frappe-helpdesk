import copy

from .zendesk_migration import migrate_zendesk

# Another app may register a `migrate-zendesk` command too, and bench keeps the one of the app listed
# last in apps.txt. `bench zendesk-migrator ...` always reaches this app.
zendesk_migrator = copy.copy(migrate_zendesk)
zendesk_migrator.name = "zendesk-migrator"

commands = [migrate_zendesk, zendesk_migrator]
