"""The connector page's backend, kept in doctypes.

Settings (Zendesk Migration Settings) hold the export's connection, its tables and the run options;
the mapping (Zendesk Migration Mapping, one record per section) holds every decision about columns,
fields and values; a run (Zendesk Migration Run) holds its plan, the profile it ran with, its steps and
its reconciliation. `mapping.build_profile` turns the settings and the mapping into the profile the
migration steps read, so the steps themselves know nothing of the page.
"""
