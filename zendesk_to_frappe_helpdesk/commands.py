import click


class MigrationCommands(click.Group):
    """The `zendesk-to-frappe-helpdesk` group, loaded only when bench runs one of its commands.

    Frappe loads every app's commands for every bench command, `bench build` included. The real group brings in
    the whole migration, and with it in memory `bench build` on Python 3.14 aborted as it exited ("Fatal Python
    error: gilstate_tss_set"), after the assets were built."""

    def make_context(self, info_name, args, parent=None, **extra):
        from .zendesk_migration.cli import migrate_zendesk

        return migrate_zendesk.make_context(info_name, args, parent=parent, **extra)


# No other app registers the `zendesk-to-frappe-helpdesk` group name, so bench always reaches this app.
commands = [
    MigrationCommands("zendesk-to-frappe-helpdesk", help="Migrate a Zendesk export or account into Frappe Helpdesk.")
]
