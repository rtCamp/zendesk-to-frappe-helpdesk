# Zendesk to Frappe Helpdesk by rtCamp

A Frappe app that migrates a Zendesk account into Frappe Helpdesk. It reads either the account itself, through
the Zendesk API, or a Zendesk export already loaded into PostgreSQL (such as Airbyte's), and writes stock
Helpdesk's doctypes, plus Frappe Helpdesk Essentials' when the site has that app.

```
Zendesk account ──pull──► DuckDB file ─┐
                                       ├──► migration ──► tickets, comments, attachments, users, teams, tags,
Zendesk export (PostgreSQL) ───────────┘                  views; with Frappe Helpdesk Essentials also rules, macros, AI triage
```

Run it from the page at `/zendesk_migration` or from the command line. Both run the same code and write the same
records.

## Requirements

- Frappe 16 on Python 3.14, with Helpdesk 16.2 or a later 16.x. `frappe_helpdesk_essentials` is optional.
- A Zendesk admin email and API token, or the export in PostgreSQL.
- The site's scheduler on, and a worker on the `long` queue.
- A backup of the site: `bench --site $SITE backup --with-files`. Try it on a scratch site first.

## Install

```bash
bench get-app $URL_OF_THIS_REPO --branch main
bench --site $SITE install-app zendesk_to_frappe_helpdesk
bench build --app zendesk_to_frappe_helpdesk
bench --site $SITE enable-scheduler
bench restart
```

## Migrate from the page

System Managers open `/zendesk_migration`:

| Step | What happens |
|---|---|
| Connect | Choose the source: a Zendesk account (URL, admin email, API token) or a PostgreSQL export. Secrets never reach the page. For an account, this also pulls its fields. |
| Tables | Which table holds each kind of data. **Detect tables** picks the standard names. |
| Mapping | Columns, custom fields, and role, status, priority and type values. A value with no safe default must be decided. Lock it to go on. |
| Pull | Zendesk account only: check the disk estimate, then pull the data. Choose **Pull first, then migrate** or **Pull and migrate together**. |
| Review | The plan: what will be created, skipped and left out, and why. Approve it. |
| Run | Runs the plan in the background with live progress, then reconciles. **Enable rules** and **Set customer from contact** are here for going live. |

**Pull and migrate together** moves tickets while the account is still being pulled, so the migration ends soon
after the pull. There is no plan to approve. Each ticket is written once, as it was when pulled; a later change in
Zendesk is reported, not applied. Tickets waiting for a value the mapping lacks are parked until you map it.

Pulls, runs and resets are background jobs. They survive the page closing, worker restarts and Zendesk's rate
limits, and the scheduler resumes them. **Reset the site** (in the sidebar) deletes what a migration of the
connected source wrote, so the site can be migrated again. It keeps the System Managers, the tickets, users and teams
the site already had, the mapping and the run history.

## Migrate from the command line

Copy `config.toml.sample` to `sites/$SITE/config.toml` and fill in `[postgres]` (or `[zendesk]` and `[staging]`
for a pulled file). Settings saved on the page are laid over this file.

**Client profile.** What differs between accounts lives in a YAML profile, not in the code: custom statuses, where
each custom field goes, value maps, attachment hosts, and policies such as `tickets.on_collision`. A profile is
laid over [`profiles/default.yaml`](zendesk_to_frappe_helpdesk/profiles/default.yaml) and checked against
[`profiles/profile.schema.json`](zendesk_to_frappe_helpdesk/profiles/profile.schema.json), which documents every
key. Build one from the export:

```bash
bench --site $SITE zendesk-to-frappe-helpdesk discover            # inventory of the export
bench --site $SITE zendesk-to-frappe-helpdesk init --name acme    # writes sites/$SITE/acme.yaml, asks what it cannot decide
```

Use it with `--profile sites/$SITE/acme.yaml`, or set `profile` under `[migration]` in `config.toml`.

**Plan, approve, apply.** Nothing is written until an approved plan runs:

```bash
bench --site $SITE zendesk-to-frappe-helpdesk source index        # PostgreSQL only: indexes the migration needs
bench --site $SITE zendesk-to-frappe-helpdesk plan                 # sites/$SITE/zendesk_plan.json
bench --site $SITE zendesk-to-frappe-helpdesk approve sites/$SITE/zendesk_plan.json
bench --site $SITE zendesk-to-frappe-helpdesk apply sites/$SITE/zendesk_plan.json
bench --site $SITE zendesk-to-frappe-helpdesk reconcile            # compare the site with the source again
```

`apply` refuses a plan that was edited, or whose site or source changed since. It then checks it wrote what the plan
counted. The steps run in this order. Each one after the first can also be run on its own, with `--dry-run`:

1. The profile's `create_fields`, the custom fields the migration needs. This step has no command of its own.
2. `tag`
3. `user migrate-agents` (users, agents, teams)
4. `user migrate-customers`
5. `trigger-category run`, `trigger run`, `automation run`, `macros run` (Frappe Helpdesk Essentials)
6. `ticket run` (tickets, comments, tags, followers, assignments)
7. `ticket attachments`
8. `views run`

Re-running a step adds nothing: tickets are named after their Zendesk ids, users and contacts after their email, and
other records after their Zendesk ids too, so a second run finds them. Migrated triggers and automations start
disabled. Turn them on after the switch with `trigger activate` and `automation activate`.

## What migrates

| | Stock Helpdesk | With Frappe Helpdesk Essentials |
|---|---|---|
| Users, agents, teams, customers, tickets, comments, emails, attachments, tags, types, statuses, priorities, views | yes | yes |
| Trigger categories, triggers, automations, macros | listed as skipped | yes (rules disabled) |
| View team restrictions, AI triage and intents, extended ticket timestamps | listed as skipped | yes |

- Nothing is approximated. A trigger or automation with any condition or action Helpdesk cannot express exactly is
  left out whole, and so is a macro Helpdesk would refuse, such as one that clears every tag or whose response uses
  Liquid that Helpdesk's templates cannot read. A view whose filters cannot be kept goes to manual review. The plan
  lists each one with its reason.
- Tickets keep their Zendesk ids. Helpdesk's sample ticket, "Welcome to Helpdesk", is ticket 1 (`0001`), so delete
  it first (the Review step offers to), or set `--on-collision skip`.
- Attachments are copied into the site's own storage. Set `attachments.file_url` to link files you placed
  elsewhere instead.
- A ticket field the migration creates is for agents only, unless Zendesk showed the field to end users. Helpdesk
  returns every field a customer may read to the ticket's customer, whatever the ticket form shows.
- No plan is made while Frappe Helpdesk Essentials' "auto triage on create" is on. Turn it off for the migration:
  migrated tickets would otherwise be sent to the AI provider and their Zendesk triage overwritten.

## Going live

The migration is one load, with no delta sync.

1. Rehearse on a copy of the site. The timings tell you how long Zendesk must stay frozen.
2. On the day: set Zendesk read-only, then `bench --site $SITE backup --with-files`.
3. Run the migration and check that the reconciliation is clean.
4. Switch: enable rules, turn on "Auto set customer from contact" in HD Settings, and point the support email at
   Helpdesk.

If anything fails before the switch, restore the backup and unfreeze Zendesk.

## Command reference

`bench --site $SITE zendesk-to-frappe-helpdesk [--profile P] <command>`. Each command's `--help` lists its options.

| Command | Purpose |
|---|---|
| `discover`, `init`, `profile` | Inventory the source, build a profile, print the profile in effect |
| `plan`, `approve`, `apply`, `reconcile` | The planned migration (above) |
| `<group> run` for `tag`, `trigger-category`, `trigger`, `automation`, `macros`, `ticket`, `views`; `user migrate-agents`, `user migrate-customers` | Run one step. Shared options: `--start`, `--limit` (page size), `--dry-run` |
| `ticket run --workers N` | Load tickets in N parallel background jobs (needs N `long` workers). Resumes from its checkpoint after a crash. |
| `ticket attachments`, `ticket run-missing`, `ticket restore-indexes` | Copy attachments, backfill with Helpdesk-assigned ids, rebuild indexes a killed load dropped |
| `trigger activate`, `automation activate` | Enable the rules that are active in Zendesk |
| `source index`, `source stage` | Index a PostgreSQL export, or copy it into a DuckDB file |
| `<group> clean` for the groups above; `user clean-agents`, `user clean-customers` | Delete that group's data. Runs only on sites listed in `clean_sites` under `[migration]` in `config.toml` |

Every command exits non-zero when it logged an error. Errors are also written to `migration_errors_*.csv` in the
site folder.

## Development

The page's source is in `frontend/` (Vue and frappe-ui). After changing it, run `yarn build` there. The build output
is not committed.

Tests are Frappe test cases in `zendesk_to_frappe_helpdesk/tests`. Run them on scratch sites with `allow_tests` set,
one with stock Helpdesk and one with Frappe Helpdesk Essentials:

```bash
bench --site zdtest-stock.localhost run-tests --app zendesk_to_frappe_helpdesk
bench --site zdtest-hdx.localhost run-tests --app zendesk_to_frappe_helpdesk
```

- Logic tests need nothing.
- Step and pull tests need the dummy Zendesk export in PostgreSQL (`zendesk-dummy-pg`). They skip when it is down.
  The pull tests serve it as a fake Zendesk API (`tests/zendesk_fake.py`).
- `TestDummyProfileBaseline` compares everything a full migration writes with
  `tests/fixtures/dummy_baseline_*.json`. Re-record the baseline only for a change meant to alter the output:
  `bench --site zdtest-stock.localhost execute zendesk_to_frappe_helpdesk.tests.fingerprint.record --kwargs "{'force': True}"`.
