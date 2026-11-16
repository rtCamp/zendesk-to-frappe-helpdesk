# Zendesk to Frappe Helpdesk by rtCamp

A Frappe app that migrates a Zendesk instance into Frappe Helpdesk.

It reads Zendesk from one of two sources and bulk-inserts it into stock Helpdesk's doctypes, plus the
optional `frappe_helpdesk_extended` app's when the site has it:

- **The Zendesk account itself.** A pull reads it through the Zendesk API (an admin email and API token)
  into a DuckDB file in the site's private folder, in the background (see [Pulling from
  Zendesk](#pulling-from-zendesk)).
- **A Zendesk export already loaded into PostgreSQL**, such as Airbyte's.

```
Zendesk account ──pull──► sealed DuckDB file ─┐
                                              ├──► migration ──►  HD Ticket, HD Agent, HD Customer,
Zendesk export (PostgreSQL) ──────────────────┘                   HD Team, HD View, Tag, …
                                                                  with frappe_helpdesk_extended: triggers,
                                                                  automations, macros, AI triage, …
```

Both read the same way: a pulled file has the tables and columns of an Airbyte export, and the migration's
SQL runs on it through a small compatibility layer (`zendesk_migration/source/duck.py`).

Attachments are copied into the site's own storage: the run downloads each one from Zendesk and saves it
as a File, so whatever the site stores files in (its disk, an S3 or Azure app, Frappe Cloud) holds it. A
team that has placed the files somewhere itself sets `attachments.file_url` instead, and the Files link
there.

Run it from the connector page on the site (`/zendesk_migration`) or from the command line: both run the same code and write the same records.

---

## Table of contents

1. [Before you start](#1-before-you-start)
2. [Install the app](#2-install-the-app)
3. [Configure the data source](#3-configure-the-data-source) (and the [client profile](#client-profile))
4. [Check your source data](#4-check-your-source-data)
5. [Do a dry run](#5-do-a-dry-run)
6. [Run the migration in order](#6-run-the-migration-in-order)
7. [The connector page](#7-the-connector-page)
8. [Going live](#8-going-live)
9. [Command reference](#9-command-reference)
10. [Tests](#10-tests)

---

## 1. Before you start

Work through this checklist before running anything.

| # | Requirement | Why |
|---|---|---|
| 1 | A Frappe bench on **Python ≥ 3.14**, Frappe `>=16.0.0,<17` | The app targets `py314` |
| 2 | `helpdesk` installed on the site | Owns the `HD *` doctypes |
| 3 | Optional: `frappe_helpdesk_extended` installed on the site | Holds rules, macros, view team restrictions and AI triage; without it they are skipped and reported (see [Target](#target-stock-helpdesk-with-or-without-helpdesk-extended)) |
| 4 | A Zendesk admin email and API token, or your Zendesk export loaded into PostgreSQL | The pull reads the account through the API; an export in PostgreSQL is read as it is. With an export, the token is optional: it downloads attachments from an account that requires sign-in (sent only to its own hosts) |
| 5 | Network access from the site to the Zendesk account | Attachments are downloaded from Zendesk into the site's storage |
| 6 | A running scheduler on the site | Resumes pulls and migrations after a restart, a handover or a wait (see [Runs that outlive the page](#runs-that-outlive-the-page)) |
| 7 | **A database backup of the target site** | Migrations bulk-insert and `clean` commands truncate tables |

> [!IMPORTANT]
> Run this against a **fresh or scratch site first**. Several commands truncate whole tables, and
> `user clean-agents` deletes every `User` except Administrator and Guest.

Take a backup now if you have not:

```bash
bench --site $SITE backup --with-files
```

---

## 2. Install the app

```bash
cd $PATH_TO_YOUR_BENCH

# Fetch the app
bench get-app $URL_OF_THIS_REPO --branch main

# Install onto your site, and build the connector page
bench --site $SITE install-app zendesk_to_frappe_helpdesk
bench build --app zendesk_to_frappe_helpdesk

# Runs work in background jobs: the site needs its scheduler on and a worker on the long queue
bench --site $SITE enable-scheduler
bench restart
```

If `install-app` reports a missing dependency, install the apps listed in `required_apps` in
`zendesk_to_frappe_helpdesk/hooks.py` first, then run it again.

Confirm the CLI is wired up:

```bash
bench --site $SITE zendesk-to-frappe-helpdesk --help
```

You should see the commands `discover`, `init`, `profile`, `plan`, `approve`, `apply` and `reconcile`,
and the command groups `automation`, `macros`, `source`, `tag`, `ticket`, `trigger`,
`trigger-category`, `user` and `views`.

Every command exits non-zero when it logged an error, even if it ran to the end; check the log and
the `migration_errors_*.csv` files in the site directory.

<details>
<summary>Installing from a local directory instead</summary>

If the app is already sitting in `apps/`, add `zendesk_to_frappe_helpdesk` on its own line in
`sites/apps.txt`, then register it with the bench environment and site:

```bash
cd $PATH_TO_YOUR_BENCH
./env/bin/pip install -e apps/zendesk_to_frappe_helpdesk
bench build --app zendesk_to_frappe_helpdesk   # the connector page (section 7)
bench --site $SITE install-app zendesk_to_frappe_helpdesk
```
</details>

---

## 3. Configure the data source

Copy the sample and fill it in:

```bash
cd apps/zendesk_to_frappe_helpdesk
cp config.toml.sample config.toml
```

The file is looked up in this order — **the first one found wins**:

1. `sites/$SITE/config.toml`  ← use this for per-site credentials
2. `$BENCH/config.toml`
3. `apps/zendesk_to_frappe_helpdesk/config.toml`

Settings saved on the [connector page](#7-the-connector-page) are laid over the file, section by section.

### What each section does

```toml
[postgres]                # The database holding the Zendesk export
host = "localhost"
port = 5432
database = "zendesk"
username = ""
password = ""

[zendesk]                 # The account a pull reads; also attachments and inline images
url = ""                  # https://<subdomain>.zendesk.com
email = ""                # an admin's email
token = ""                # API token

[staging]                 # Read a sealed DuckDB file instead of [postgres] (set by the page after a pull)
file = ""                 # its name in sites/$SITE/private/zendesk_migration/, or a path
```

Choosing **Zendesk account** as the source on the connector page sets `[zendesk]` and, after each pull,
`[staging]`; `[staging]` in the file is for tests and for an export staged with `source stage`.

> [!WARNING]
> `config.toml` holds live credentials and is gitignored. Never commit it.

### Client profile

What differs between one Zendesk account and the next lives in a profile, not in the code: custom
status ids, the category drop-down fields, a view's custom column, attachment file-name repairs, the
intelligent-triage intents, requester fields and placeholders in rules, the account's attachment
hosts, conditions to leave out of rules, and these policies:

| Setting | Default | What it decides |
|---|---|---|
| `users.unknown_assignee` | `unassigned` | Assignees and followers missing from the users export (`--unknown-assignee` overrides it) |
| `users.unknown_author` | `Administrator` | Who requesters, submitters and comment authors missing from the export become |
| `customers.duplicate_name_suffix` | `" ({email})"` | Added to a customer name another customer already has |
| `teams.assignment_rule` | Helpdesk's own team rule | Name, condition, days and priority of the rule made for a team that has none |
| `tickets.on_collision` | `stop` | Tickets keep their Zendesk ids; what to do with an id the site already uses (`--on-collision` overrides it) |
| `attachments.file_url` | empty: copy | Empty: each attachment is copied into the site's storage. Set (with `{id}` and `{file_name}`): Files link to attachments the team placed there, and nothing is copied |

A profile is a YAML file laid over [`profiles/default.yaml`](zendesk_to_frappe_helpdesk/profiles/default.yaml)
(mappings merge key by key; lists and single values replace) and checked against
[`profiles/profile.schema.json`](zendesk_to_frappe_helpdesk/profiles/profile.schema.json), which describes every
key. Only the defaults ship with the app: a client's profile is built by `init` (below) and kept in the
client's site or bench folder.

The migration uses, in order: `--profile`, then `profile` under `[migration]` in `config.toml`, then
the defaults alone. Give a path to a YAML file:

```toml
[migration]
profile = "sites/acme.localhost/acme.yaml"
```

```bash
bench --site $SITE zendesk-to-frappe-helpdesk --profile sites/$SITE/acme.yaml ticket run
bench --site $SITE zendesk-to-frappe-helpdesk --profile sites/$SITE/acme.yaml profile   # check it and print it as read
```

> [!IMPORTANT]
> Without a profile the migration uses the defaults alone: no custom statuses, categories, intents or
> file-name repairs, and Helpdesk's own team rule; attachments are copied into the site's storage.

### Target: stock Helpdesk, with or without Helpdesk Extended

The migrator needs only `helpdesk`. The optional `frappe_helpdesk_extended` app holds what stock Helpdesk has no
place for; the migrator checks for it once at start-up:

| Feature | With `frappe_helpdesk_extended` | Without it |
|---|---|---|
| Users, agents, teams, customers, tickets, comments, emails, attachments, tags, ticket types, statuses, priorities, plain views | imported | imported |
| Trigger categories, triggers, automations, macros | imported (rules disabled) | skipped and listed |
| View team restrictions and disabling | imported | view imported without them; each one listed |
| Intents, sub-intents, sentiments and each ticket's AI triage (Helpdesk Extended's triage fields, seen by agents only) | imported (even with AI triage switched off in its settings) | skipped and listed |
| Extended ticket timestamps (status changed, solved, closed directly, satisfaction offered) | set | not set |

`plan` and `reconcile` list every skipped feature with the reason "frappe_helpdesk_extended not installed";
skipping is not an error. The migrator never creates the app's doctypes or fields and never writes its
settings; their names live in `zendesk_migration/targets.py`. While its settings have AI triage and
"auto triage on create" both on, `plan` and the ticket step refuse: the app would send every migrated
ticket to its AI provider and overwrite the triage imported from Zendesk. Switch auto triage off for the
migration. Each Zendesk end user becomes a User with
Helpdesk's portal role (HD Customer), an HD Customer and a Contact that is a member of it, as Helpdesk
links them; an address a user no longer has in the export is not imported, nor one no User can have (not
an email, or over 140 characters), which `plan` lists. A suspended or deactivated agent becomes a disabled
user and an inactive agent. Each group becomes a team named after it (one line, 140 characters at most);
groups whose names MariaDB takes as one (it ignores case, accents and which emoji) get " (2)", " (3)"...
in id order, so two groups never become one team. Assignees become Helpdesk's own assignment (`_assign`
and an open `ToDo`, also on resolved tickets, as Helpdesk leaves them), written in bulk.

**Custom fields.** The value of the category drop-down (`ticket_fields.category`) becomes each ticket's
type, as rules, views and macros compare it; without a value, Zendesk's own type. Every other ticket field
goes where `ticket_fields.fields` says (field id -> HD Ticket fieldname), and each user field where
`customers.fields` or `contacts.fields` says (key -> HD Customer or Contact fieldname). A drop-down is
written as its option's label, a multi-select as its labels joined by ", ", a checkbox as 1 or 0.
A field in none of these is not migrated, and `plan` lists it with the tickets or users that have a value.

A field the site does not have yet goes in `create_fields`; the run's first step creates it (after the
plan is approved), named `zendesk_<title>`, of the type that fits the Zendesk field (Select with the
option labels for a drop-down, Int, Float, Date, Check, else Small Text; a user field is Small Text).
`plan` refuses a profile that writes to a field the site neither has nor creates. Resetting the site
keeps created fields.

```yaml
ticket_fields:
  category: "360001234567"
  fields: {"360001234568": zendesk_order_number, "360001234569": custom_vip}
create_fields:
  - {doctype: HD Ticket, fieldname: zendesk_order_number, label: Order number, fieldtype: Small Text}
contacts:
  fields: {amember_link: custom_member_link}
```

Helpdesk fills a new ticket's customer from its contact only with "Auto set customer from contact" on in
HD Settings; turn it on if new tickets from migrated customers should carry their customer.

### Build a profile from the export: `discover` and `init`

`discover` writes an inventory of the export (Postgres only): row counts, tickets by status, custom
status and channel, the ticket fields and the values tickets use, user fields, attachments and those
whose file name has no extension, brands, and what the business rules refer to. Every table is read
by one aggregate query: about 1.2 s for 100,000 tickets, so about 20 s for 1.5 million.

```bash
bench --site $SITE zendesk-to-frappe-helpdesk discover                       # sites/$SITE/zendesk_inventory.json
bench --site $SITE zendesk-to-frappe-helpdesk init --name acme               # asks the open questions
bench --site $SITE zendesk-to-frappe-helpdesk init --name acme --non-interactive --answers answers.yaml
```

`init` derives what the data and the site already decide, and asks the rest:

| Setting | Derived from |
|---|---|
| `zendesk.hosts` | the brands: each `<subdomain>.zendesk.com` and custom domain |
| `statuses.custom` | the custom statuses of the system "Ticket status" field |
| `ticket_fields.category` | drop-downs titled "<value> Subcategory" and the most used field that has those values; where every other used ticket field goes is asked |
| `rules.requester_fields`, `rules.skip_conditions` | user fields matched to HD Customer columns by name; rule conditions on the others are skipped |
| `ai.intents` | the options of the triage intent field, then any other value tickets use |
| `attachments.file_names` | attachments with no extension in their name: `<id>` plus the extension of their content type |

It asks what nothing decides: which HD Ticket field a custom view column shows, which user fields to
copy onto customers, what replaces placeholders with no Helpdesk equivalent (an unanswered one renders
empty in Helpdesk), the sub-intents, and
where attachment files are stored. A question's setting keeps its default; the profile file lists
the open questions at the top with what was found and a suggestion. `--answers` takes a YAML file of
`question key: value` (for example `attachments.file_url: "/files/{file_name}"`), so a scripted run
can answer them all.

---

## 4. Check your source data

Each command reads a specific table in PostgreSQL. **The names below are
the defaults**, as Airbyte's Zendesk connector writes them. An export loaded another way can name its
tables and columns as it likes: choose them on the connector page's Tables and Mapping steps, or give
them in the profile:

```yaml
source:
  tables:
    tickets: zd_tickets           # kind of data -> the export's table
  columns:
    tickets:
      subject: title              # field the migration reads -> the table's column
      via: null                   # not in this export: read as empty
values:                           # Zendesk value -> Helpdesk name, over default.yaml's
  role: {staff: "Agent", bot: "Not migrated"}   # Customer, Agent, Agent Manager or Not migrated
  status: {hold: "Paused"}
  priority: {urgent: "Urgent"}
  type: {incident: "Bug", task: null}           # Zendesk's own type; null = no ticket type
```

| Default name | Used by |
|---|---|
| `zendesk_tags` | `tag run` |
| `zendesk_incremental_users` | `user`, `ticket`, `macros`, `trigger`, `automation`, `views` |
| `zendesk_groups` | `user migrate-agents`, `ticket`, `macros`, `trigger`, `automation`, `views` |
| `zendesk_group_memberships` | `user migrate-agents` |
| `zendesk_trigger_categories` | `trigger-category run` |
| `zendesk_triggers` | `trigger run` |
| `zendesk_automations` | `automation run` |
| `zendesk_macros` | `macros run` |
| `zendesk_views` | `views run` |
| `zendesk_incremental_tickets` | `ticket run` |
| `zendesk_ticket_fields` | `ticket`, `trigger`, `automation` |
| `zendesk_ticket_comments` | `ticket run` |
| `zendesk_ticket_scores` | `ticket run` |
| `zendesk_ticket_metric_events` | `ticket run` |
| `zendesk_email_notifications` | `ticket run` |

Quick sanity check that the app can reach your source and the tables are populated:

```bash
psql "$PG_URI" -c '\dt'
psql "$PG_URI" -c 'SELECT count(*) FROM zendesk_incremental_tickets;'
```

---

## 5. Do a dry run

Every `run` command accepts `--dry-run`. Start small:

```bash
bench --site $SITE zendesk-to-frappe-helpdesk ticket run --limit 10 --dry-run
```

This connects, reads, transforms and logs everything it *would* insert. Use it to confirm your
config and collection names are right before touching data.


---

## 6. Run the migration in order

### Plan, approve, apply

The safe way to migrate is a plan you review before anything is written:

```bash
bench --site $SITE zendesk-to-frappe-helpdesk plan                   # writes sites/$SITE/zendesk_plan.json, changes nothing
bench --site $SITE zendesk-to-frappe-helpdesk approve sites/$SITE/zendesk_plan.json
bench --site $SITE zendesk-to-frappe-helpdesk apply sites/$SITE/zendesk_plan.json
```

`plan` counts, per doctype, the records the migration would create and the ones it would skip
because the site already has them, and lists every ticket id the site uses for another ticket and
every source record it leaves out (users without an email or with an invalid one, users whose role
is not migrated, views for manual review). It refuses to plan while the users use a role, or the
tickets a status or priority, that the profile maps to nothing: no user becomes an agent and no
ticket gets a status by guess. An email with spaces or without an "@" is listed with its value, to be
fixed in the export; it is never repaired.
`approve` signs the plan file. `apply` runs the steps below in order, and only an approved plan that
was not edited since, made for this site and profile, while the site's and the export's row counts
are still what the plan saw; otherwise it asks for a new plan. It then checks that it wrote exactly
the counts the plan gave, reconciles the site with the export, and writes
`zendesk_plan.result.json`. `plan --steps tickets,views` plans part of the migration.

`reconcile` runs that check on its own: for every counted doctype the records still missing, then a
fixed sample of tickets compared field by field with the export (subject, status, priority,
creation, requester, and the number of replies, notes and attachments) and a sample of customers.

```bash
bench --site $SITE zendesk-to-frappe-helpdesk reconcile --sample 50   # sites/$SITE/zendesk_reconciliation.json
```

Migrated triggers and automations start **disabled**, so none acts on live tickets before you are
ready. After the switch, turn on the ones that are active in Zendesk:

```bash
bench --site $SITE zendesk-to-frappe-helpdesk trigger activate
bench --site $SITE zendesk-to-frappe-helpdesk automation activate
```

`--keep-active` on `trigger run` and `automation run` (`--keep-rules-active` on `plan`) keeps each
rule as it is in Zendesk instead.

### The steps

Before the first step, index the export. Airbyte creates no indexes, and the ticket migration looks
comments, metric events, scores and notifications up by ticket id for every batch; without indexes
each batch scans those tables. The command is safe to run again (`CREATE INDEX IF NOT EXISTS`):

```bash
bench --site $SITE zendesk-to-frappe-helpdesk source index
```

A fresh Helpdesk site holds a sample ticket, "Welcome to Helpdesk", as ticket 1 (named `0001`). Zendesk
ticket 1 needs that number, so `plan` lists it as a collision and `ticket run` stops before writing
anything and names the colliding ids. Delete the sample ticket first, or see `--on-collision` below.

**Order matters.** Later steps look up records that earlier steps create — for example the ticket
migration resolves `HD Agent` and `HD Customer` rows, and views/triggers resolve `HD Team` names
created by the agent migration.

```mermaid
graph LR
    A["1. tag"] --> B["2. user<br/>migrate-agents"]
    B --> C["3. user<br/>migrate-customers"]
    C --> D["4. trigger-category"]
    D --> E["5. trigger"]
    E --> F["6. automation"]
    F --> G["7. macros"]
    G --> H["8. ticket"]
    H --> J["9. ticket<br/>attachments"]
    J --> I["10. views"]
```

| Step | Command | Creates | Depends on |
|---|---|---|---|
| 1 | `tag run` | `Tag` | — |
| 2 | `user migrate-agents` | `User`, `HD Agent`, **`HD Team`**, `HD Team Member`, `Assignment Rule` | — |
| 3 | `user migrate-customers` | `User`, `Contact`, `HD Customer` | — |
| 4 | `trigger-category run` | trigger categories (with `frappe_helpdesk_extended`) | — |
| 5 | `trigger run` | triggers and their actions (with `frappe_helpdesk_extended`), plus the `HD Ticket Type` of each category value a condition uses; a condition on another custom field needs that field in `ticket_fields.fields` and is reported otherwise | steps 2, 4 |
| 6 | `automation run` | automations and their actions (with `frappe_helpdesk_extended`) | step 2 |
| 7 | `macros run` | macros, their actions and teams (with `frappe_helpdesk_extended`) | step 2 |
| 8 | `ticket run` | `HD Ticket`, `Communication`, `HD Ticket Comment`, `File` (linked, when `attachments.file_url` is set), `Tag Link`, `Document Follow`, `ToDo`, plus **`HD Ticket Status`**, `HD Ticket Type` and the AI intent / sub-intent / sentiment records and the tickets' triage fields (with `frappe_helpdesk_extended`) | steps 1, 2, 3 |
| 9 | `ticket attachments` | `File`: each attachment downloaded from Zendesk and saved into the site's storage, on its message (and its ticket with `--ticket-file-copies`). Nothing to do when `attachments.file_url` is set: `ticket run` linked them. A failed download is logged with the attachment and its ticket; a re-run fetches only what is missing | step 8 |
| 10 | `views run` | `HD View`, and their team restrictions with `frappe_helpdesk_extended` | steps 2, 8 |

Re-running a step is safe: migrated rows are named after their Zendesk ids (or derived from them),
or are skipped when the site already has them, so a second run adds and changes nothing. A record
that changed in Zendesk after it was migrated is not updated: the migration is one load at cutover.

`views run` does not create a view whose conditions Helpdesk cannot express without changing which
tickets it shows, and never drops a condition: `group_id is current_groups` (no "my teams" filter), a
specific organization, several tags in one condition, an OR across fields or with "unassigned",
satisfaction values other than good and bad, "hours since" conditions with "greater than" (a Frappe
timespan reaches up to now, so it cannot hold "longer ago than"), and hours-since-status conditions
without `frappe_helpdesk_extended` (with it they filter on its status timestamps). Those views are listed as
`[manual]` in the log and by `plan`, to be rebuilt by hand. An "hours since" condition with "less than"
becomes the nearest timespan that reaches up to now (today, or the last 7, 14, 30 or 90 days), with a
warning, because a timespan counts whole days rather than hours. Status and priority ranges ("less than
solved") are written as explicit lists in Zendesk's order, never as a comparison on Helpdesk's own status
order. Likewise a trigger or automation with any condition or action Helpdesk cannot hold exactly is
left out whole and listed.


## 7. The connector page

System Managers open **`/zendesk_migration`** on the site that receives the data. It walks through the
same steps as the commands above and calls the same code, so a run through the page writes exactly what
a run from the command line writes (a test checks this against the baseline):

| Step | What it does | Command line |
|---|---|---|
| Connect | Chooses the source. **Zendesk account**: the account URL, admin email and API token, a sign-in test that counts tickets and users, and the pull of the account's fields ([below](#pulling-from-zendesk)). **PostgreSQL export**: the export's settings and a read-only connection test. The form shows the settings in effect; secrets are never sent to the page, and an empty secret keeps the saved one. | edit `config.toml` |
| Tables | Which table of the export holds each kind of Zendesk data. **Detect tables** picks the standard Airbyte names; any table can be chosen instead. Tickets, comments, users, groups, memberships and ticket fields are required. From a Zendesk account, the tables the data pull writes read **To be pulled** until it has run. | `source.tables` in the profile |
| Mapping | Per table, which column holds each field the migration reads, with a sample value; then every ticket and user custom field (each to an existing field of a fitting type, to a new field created on the doctype you choose, or not migrated; one that has values must be decided), rule placeholders, and role, status, priority and ticket type values. A role, status or priority the export uses that is not Zendesk's own starts empty and must be chosen (a role is never Agent by default). **Refresh suggestions** fills what the export decides (same names, the fields' own options) and keeps every row you set. Lock it to plan. From a Zendesk account it is decided before the data is pulled, from the fields alone: Zendesk's own statuses, priorities, types and roles are offered, and every active ticket and user field must be decided. | `source.columns`, `values` and the rest of the profile |
| Pull | Zendesk account only. A rough estimate of the disk the data takes (from Zendesk's counts of tickets and users) and the disk free; once you confirm it, the data pull ([below](#pulling-from-zendesk)). If the data holds values the fields did not show, the mapping is unlocked for them; otherwise it stays locked. Here you also choose whether to pull first or to [pull and migrate together](#pull-and-migrate-together). | the page only |
| Review | The plan: what will be created and skipped, what is left out and why, and ticket numbers already taken (Helpdesk's sample ticket can be deleted from here). Approve it. | `plan`, `approve` |
| Run | Applies the approved plan in the background, with live progress per step, and resumes it after any interruption ([below](#runs-that-outlive-the-page)); then reconciles and offers a Markdown report. "Enable rules" and "Set customer from contact" are here for going live | `apply`, `trigger activate`, `automation activate` |

Everything the page saves is in the site's doctypes, under the module *Zendesk to Frappe Helpdesk*:

| Doctype | Holds |
|---|---|
| Zendesk Migration Settings | The connection and API settings (laid over `config.toml`, section by section), the run options, the tables and the mapping lock |
| Zendesk Migration Mapping | One record per mapping section, with a row per field or value: Auto (suggested), Mapped (set by you), Unresolved or Skipped |
| Zendesk Migration Run | Each pull, plan, run, pull and migrate run, and reset: a row per step (or stream) with its counts, timing and cursor; the plan, the profile it was built from and the reconciliation; the attempt, heartbeat and wait; a pull's file; and, as comments, its timeline |

The profile a run uses is built from these records when you plan, and stored on the run. Columns and
tables that are named differently are read through temporary views under the standard names, so the
migration code reads one shape of export; a field with no column reads as empty.

### Pulling from Zendesk

**Pull** copies the account into the site through the Zendesk API, in the background: the page can be
closed and opened again at any time. It runs in two parts, each into the tables and columns Airbyte writes.
On Connect, the fields: the lists (groups, memberships, ticket fields, user field definitions, tags,
brands, views, trigger categories, triggers, automations, macros), read whole on every pull, from which the
mapping is decided. On Pull, once the mapping is locked and the disk confirmed, the data: users, tickets and
comments (from the ticket events export) by Zendesk's incremental exports, satisfaction ratings, and two
optional streams chosen on Connect:
ticket metric events (100 a request, so slow on large accounts; only response and resolution times read
them) and email notifications (email threading).

- **Pages and cursors.** Each page is appended to the pull file, `pull.duckdb`, in one insert, and its
  stream's cursor is saved on the run in the site database. A pull resumes from the last page saved, and a
  new pull starts each stream where the last one left it, so a top-up before cutover fetches only what
  changed. The pull file records its account, and its cursors are only used with it: a pull whose pull
  file was deleted pulls everything again, and a pull file of another account must be deleted first. The
  ledger records its account too: while it holds one account's migrated tickets, a pull or run of another
  account is refused until a reset with the first account clears it, because both accounts use the same ticket IDs.
- **Rate limits.** Zendesk allows 10 incremental-export requests a minute (30 with its High Volume
  add-on); the pull follows `Retry-After`. A wait over a minute ends the job, and the run resumes when the
  wait is over. At 1,000 records a request, 1.5M tickets take about 2.5 hours, and comments take at least
  as many requests as there are thousands of comments.
- **The seal.** The last step writes the pulled file, `export-<run>.duckdb`: every table sorted by
  `ticket_id`, else `id`, with only the latest copy of each record. Migrations read this file, and the sort is what makes their
  lookups fast (on 15M comments, a batch's comments in 0.08 s instead of 15 s). DuckDB is held to 1 GB and
  2 threads per connection (2 GB for the seal), and spills to a folder beside its file.
- **Files stay until you delete them.** Each pull keeps its pulled file. **All runs → Pulled files** lists
  them and the pull file with their sizes, marks the one migrations read, and deletes the ones you choose;
  a pull's own form has **Delete file**. While a run is live, the file it reads and the pull file are
  refused. Deleting the pull file makes the next pull start from the beginning.

### Pull and migrate together

For a Zendesk account, the Pull step asks how to move the data once the mapping is locked:

- **Pull first, then migrate** (the default): the whole account is pulled and sealed, then planned, approved
  and run, as above. A ticket shows its state at the end of the pull, and the plan gives exact counts first.
- **Pull and migrate together**: one run, of type *Pull and migrate*, pulls the account and migrates it as it
  arrives, so the migration is done shortly after the pull. There is no plan to approve and no cutover: the
  page asks for a confirmation (the locked mapping, Zendesk's counts, the disk, a backup) and shows exact counts
  as the run goes.

The run has three phases, recorded on it so any attempt carries on:

1. **Master data.** The lists and every user are pulled, then custom fields, tags, agents and teams,
   customers, trigger categories, triggers, automations, macros and views are migrated.
2. **Pull and migrate.** One job pulls a page of the stream that has reached least far whenever Zendesk's rate
   limit allows, and migrates ready tickets in the time it would spend waiting. A ticket is ready when every
   comment it had at its last update is pulled (every new comment updates its ticket, so the comments stream
   having passed that time is enough), as are its ratings, metric events and notifications when pulled; when
   its requester, submitter and assignee are among the pulled users; and when its status, priority and type
   are mapped. Each ticket moves as it was when pulled, whatever its status, with the comments it had then.
   Users are pulled again every 10 minutes and new ones migrated.
3. **Finish.** Once every stream has caught up with Zendesk, the last tickets move (a user that never came
   does not hold a ticket back from here on), the pull file is sealed as a pull's is, and the reconciliation runs.

A ticket is written once and never updated. If Zendesk sends a newer copy of a migrated ticket, the newer copy
is counted as *Changed after migration* and listed, not applied; teams that need every ticket's latest state
should pull first.

**Built for failures.** Each round copies its ready tickets into a small slice file, sorted the way the seal
sorts, and the ticket step reads it as it reads any pulled file. Then:

- **Batches** are 1,000 tickets by default (*Tickets per batch*, 25 to 2,000). A batch is one transaction: the
  tickets with every row they need, a row per ticket in the ledger (`__zendesk_migration_ledger`), and the
  step's counters. Before it commits, it counts what it wrote per doctype against what it built. A ticket is in
  Helpdesk with all its rows or not at all, and nothing falls back to row-by-row inserts.
- **Before writing**, each ticket's rows are checked against the database's column sizes; a ticket the
  database would refuse is recorded as Failed with the field, and the rest carry on.
- **A deadlock, a lock timeout or a lost connection** rolls the batch back and tries it again, up to five
  attempts in all, with a growing wait. **Bad data** (a duplicate key, a refused value, rows that did not land) splits the
  batch in halves until the ticket at fault is alone; it is Failed with its error, and the others are written.
- **Waiting tickets** (a value the mapping does not cover, a user not pulled yet) are parked with the reason,
  not failed. The run adds each such value to its section of the mapping, waiting for a decision. Pause the run,
  unlock the mapping, decide those values and lock it again: the run takes the new mapping on resume only if
  nothing already mapped changed, and the parked tickets move. **Retry failed
  tickets** on a paused or finished run gives the failed tickets another try.
- **Zendesk** being slow, down or rate limiting only delays pulling, with a growing wait, and migrating carries
  on meanwhile. How far a stream's data is complete is measured by Zendesk's own clock (the `Date` of its
  answers), never by this server's. A refused sign-in stops pulling, lets the ready tickets finish, then asks for a person.
- **The breaker** pauses the run with Needs attention when more than 5% of the last 1,000 tickets failed (at
  least 20), when 25 tickets in a row failed for the same reason, when a sample of migrated tickets read back
  differs from the source, or when the database stays unreachable for 30 minutes. Every attempt starts with a
  canary round of 25 tickets that are read back and compared before full rounds go on, and five tickets are
  compared again every 50 batches.
- **The job** runs without a time limit and never hands over. It keeps the lease, attempt number and heartbeat
  of every run, so the watchdog starts a new attempt when its worker dies, and the attempt rebuilds what it knows
  from the streams' cursors and the ledger: at most one page and one batch repeat, and neither writes twice.
  It runs on a `zendesk_migration` queue when the bench has a worker for it (`workers` in
  `common_site_config.json`), else on `long`; it holds that worker until it ends, so a bench with a single long
  worker is warned before the start.
- **Helpdesk's sample ticket** holds a ticket ID a Zendesk ticket may use. The confirmation warns about it and
  offers to delete it, as the Review step does for a plan; otherwise that Zendesk ticket fails as an ID the site
  already uses.
- **Reset** after a pull and migrate run reads a sealed copy of the pull file (every copy of each user, so a user
  whose email changed during the run is found under both emails) and also deletes every ticket the ledger
  records as migrated.

### Runs that outlive the page

Pulls, migrations and resets are runs of the site, not of the page: each works in background jobs on the
`long` queue (a pull and migrate run on its own queue when the bench has one, see above) and saves its progress as it goes (a pull after each page, a migration after each step and
each ticket batch, a reset after each batch it deletes). At every scheduler tick (4 minutes by default in
Frappe 16), the watchdog starts the next attempt of any run whose job the queue no longer has: after a
pull's 50-minute handover, the queue's time limit, a rate-limit wait, a pull's transient error (retried
after 15 minutes), or a restarted worker (once the queue notices it is gone). Five failures in a row with
no progress between make the run **Needs attention**, as does anything a person must fix, such as a refused
sign-in. Each attempt carries a number, and a job that finds the run on a newer attempt stops without
writing; starting or resuming a run takes a lock, so only one run is ever live. A pull or a migration can be
paused on the page (a pull after its page, a migration after its step) and resumed; a migration cannot be
resumed after a reset or a pull that came after it started. The page shows the last activity, what a run waits for and its timeline, and whoever
started the run gets a notification when it ends or needs attention. If the site's scheduler is off, the
page says so: nothing then resumes a run that stops, except **Resume**.

**Reset the site** (in the sidebar) removes what a migration of the connected export wrote, so the site
can be migrated again: the export's tickets with everything attached to them, its customers and agents
(never the signed-in user or a System Manager), the teams the migration created once empty (teams
the site had before stay), its views and rules, and the ticket checkpoints. The connection, the tables,
the mapping and the run history are kept; a plan not yet run is dropped. Records are found by the
export's ids and emails, so nothing else on the site is touched. It asks you to type the site's name,
runs in the background, and cannot be undone: take a backup first if the data matters.

The page is a Vue app built with [frappe-ui](https://github.com/frappe/frappe-ui), as Helpdesk's own
desk is. Its source is in `frontend/`; `bench build --app zendesk_to_frappe_helpdesk` builds it into
`zendesk_to_frappe_helpdesk/public/frontend` and `zendesk_to_frappe_helpdesk/www/zendesk_migration.html` (both generated,
not committed), so a site needs that build after installing or updating the app. After changing the
page, run `yarn build` in `frontend/` and reload. The background jobs need a worker on the `long` queue
that can reach the site's database (and, for a pull, the Zendesk account), and the scheduler to resume
them.

---

## 8. Going live

The migration is one load: there is no delta sync, so Zendesk is frozen while it runs.

1. **Try it on a copy first.** Restore copies of the export and of the site on the server you will use,
   and run the migration there. The run's timings tell you how long the freeze lasts; check the result in
   Helpdesk. To try again, reset the site.
2. **On the day:** tell agents and customers; set Zendesk read-only; let the final export sync finish;
   `bench --site $SITE backup --with-files`.
3. **Run** the migration on the real site and check the reconciliation is clean.
4. **Switch:** turn rules on, turn on "Auto set customer from contact", point the support email at
   Helpdesk and send a test email.

If the run or the check fails before you switch, restore the backup and end the Zendesk freeze.

---

## 9. Command reference

All commands take the form:

```bash
bench --site $SITE zendesk-to-frappe-helpdesk <group> <command> [options]
```

Every `clean` command deletes data. It asks for confirmation (`--yes` skips it) and runs only on a
site listed under `clean_sites` in `[migration]` of `config.toml`, so it cannot run on a live site
by mistake:

```toml
[migration]
clean_sites = ["scratch.localhost"]
```

### Top-level commands

These take the form `bench --site $SITE zendesk-to-frappe-helpdesk [--profile <path or name>] <command>`.
`--profile` defaults to `profile` under `[migration]` in `config.toml`, else the defaults alone.

| Command | Options |
|---|---|
| `discover` | `--output` (default `zendesk_inventory.json` in the site folder), `--table name=table` (repeatable) |
| `init` | `--name` (required), `--output` (default `<name>.yaml` in the site folder), `--inventory` (default: run `discover` now), `--answers`, `--non-interactive`, `--table name=table` |
| `plan` | `--output` (default `zendesk_plan.json`), `--steps`, `--on-collision stop\|skip`, `--unknown-assignee unassigned\|administrator`, `--ticket-file-copies`, `--keep-rules-active` |
| `approve <plan>` | none |
| `apply <plan>` | `--sample` (default 25: tickets and customers checked in the reconciliation) |
| `reconcile` | `--sample` (default 25), `--output` (default `zendesk_reconciliation.json`) |
| `profile` | none: prints the profile as the migration reads it |

### Options shared by every `run` command

| Option | Default | Meaning |
|---|---|---|
| `--start` | `0` | Records to skip (offset) |
| `--limit` | `1000` | Page size: source rows read and inserted per batch |
| `--dry-run` | off | Read and transform, do not insert |
| `--collection-name` | per group | Source collection/table override |

### `tag`

| Command | Options |
|---|---|
| `tag run` | shared only (`--collection-name` default `zendesk_tags`) |
| `tag clean` | truncates `Tag` |

### `user`

| Command | Options |
|---|---|
| `user migrate-customers` | shared |
| `user migrate-agents` | shared, `--group-name` (`zendesk_groups`), `--group-membership-name` (`zendesk_group_memberships`) |
| `user clean-customers` | truncates `HD Customer`, `Contact`; **deletes all non-System Users** |
| `user clean-agents` | truncates `HD Agent`, `HD Team`, `HD Team Member`; **deletes all Users except Administrator/Guest** |

End users become Website Users with one `HD Customer` each. `HD Customer.customer_name` is unique
(compared case- and trailing-space-insensitively), so a name that several customers share, or that a
customer on the site already has, gets the email appended: `Jane Doe (jane@example.com)`.

### `trigger-category`

| Command | Options |
|---|---|
| `trigger-category run` | shared (`--collection-name` default `zendesk_trigger_categories`) |
| `trigger-category clean` | truncates the trigger categories (with `frappe_helpdesk_extended`) |

### `trigger`

| Command | Options |
|---|---|
| `trigger run` | shared, `--group-collection-name`, `--user-collection-name`, `--ticket-fields-collection-name`, `--with-intent`, `--keep-active` |
| `trigger activate` | turns on the migrated triggers that are active in Zendesk (nothing without `frappe_helpdesk_extended`) |
| `trigger clean` | truncates the triggers and their actions (with `frappe_helpdesk_extended`) |

### `automation`

| Command | Options |
|---|---|
| `automation run` | shared, `--group-collection-name`, `--user-collection-name`, `--ticket-fields-collection-name`, `--with-intent`, `--keep-active` |
| `automation activate` | turns on the migrated automations that are active in Zendesk (nothing without `frappe_helpdesk_extended`) |
| `automation clean` | truncates the automations and their actions (with `frappe_helpdesk_extended`) |

### `macros`

| Command | Options |
|---|---|
| `macros run` | shared, `--group-collection-name`, `--user-collection-name` |
| `macros clean` | truncates the macros, their actions and teams (with `frappe_helpdesk_extended`) |

### `views`

| Command | Options |
|---|---|
| `views run` | shared, `--group-collection-name`, `--user-collection-name` |
| `views clean` | deletes `HD View` rows scoped to `HD Ticket`, and their team rows (with `frappe_helpdesk_extended`) |

### `ticket`

`ticket run` has the largest surface. Source collection overrides:

| Option | Default |
|---|---|
| `--collection-name` | `zendesk_incremental_tickets` |
| `--ticket-fields-collection-name` | `zendesk_ticket_fields` |
| `--ticket-comment-collection-name` | `zendesk_ticket_comments` |
| `--ticket-score-collection-name` | `zendesk_ticket_scores` |
| `--ticket-matrix-collection-name` | `zendesk_ticket_metric_events` |
| `--ticket-notification-collection-name` | `zendesk_email_notifications` |
| `--group-collection-name` | `zendesk_groups` |
| `--user-collection-name` | `zendesk_incremental_users` |

Filters:

| Option | Meaning |
|---|---|
| `--status` | Only tickets with this Zendesk status |
| `--updated-at-from`, `--updated-at-to` | Date window, e.g. `2024-01-01` or `2024-01-01 00:00:00` |

Partial / backfill passes — each one skips the main import and does only that job:

| Option | Meaning |
|---|---|
| `--only-tags` | Attach tags to already-migrated tickets |
| `--only-follower` | Attach followers to already-migrated tickets |
| `--only-files` | Download inline images (`<img>` in comment bodies) from Zendesk for already-migrated Communications. The main load makes no network calls; run this pass afterwards if you need the images |
| `--only-missing` | Import only tickets absent from `HD Ticket` |
| `--only-missing-communications` | Import comments missing from already-migrated tickets |
| `--from-attachment` | Migrate attachments for already-migrated Communications |

Load control:

| Option | Default | Meaning |
|---|---|---|
| `--limit` | `1000` | Tickets per page; each page is inserted and committed as one batch |
| `--workers N` | `1` | Split the selected tickets into N id ranges and load each as a background job on the `long` queue. The command waits and prints progress. Needs N workers on that queue to run in parallel, started after this app was installed or updated (`bench restart`): a worker keeps the code it imported |
| `--inline` | off | With `--workers`, load the ranges one after another in this process (no background workers) |
| `--restart` | off | Ignore the checkpoint of an unfinished run and start over |
| `--drop-indexes / --keep-indexes` | drop with `--workers` above 1, keep otherwise | Drop the secondary indexes of `HD Ticket`, `Communication` and `File` for the load and rebuild them afterwards. Parallel workers need this: their concurrent commits contend on those indexes (on 100k tickets, 4 workers took 32 minutes with them and 95 seconds without, rebuild included). For a single process it makes no difference at 100k; use it for the initial bulk load, not for small top-ups |
| `--ticket-file-copies` | off | Also attach each attachment to its ticket. The agent UI reads only the comment's copy; the ticket copy only feeds Desk's sidebar list |
| `--id-from`, `--id-to` | | Only tickets in this Zendesk id range |
| `--post-load / --no-post-load` | on | Queue the post-load job when the load ends |
| `--save-files-from-url` | off | Download inline images during the load (network calls in the hot path; prefer `--only-files` later) |

Every page commits a checkpoint with its rows. If a run stops part way (crash, kill, failed job), run
the same command again: it continues after the last committed page, so at most the page in flight is
loaded twice, which deterministic names make harmless. A finished run started again goes through all
tickets once more and adds nothing. Parallel runs keep one checkpoint per id range.

Policies:

| Option | Default | Meaning |
|---|---|---|
| `--on-collision stop\|skip` | the profile's `tickets.on_collision` (`stop`) | A Zendesk ticket id the site already uses for a different ticket (one whose creation time is not the Zendesk ticket's). `stop` writes nothing and names the ids; `skip` migrates the rest and logs the skipped ids. `--only-missing` reports such ids as errors. |
| `--unknown-assignee unassigned\|administrator` | the profile's `users.unknown_assignee` (`unassigned`) | Assignees and followers that are not in the users export (deleted Zendesk users). `unassigned` leaves them out; `administrator` gives them to Administrator. Either way the ids are logged. Also on `run-missing`. |

Requesters, submitters and comment authors missing from the export become the profile's `users.unknown_author` (Administrator).
Comment authors without an email get the sender `zendesk-user-<id>@invalid`.

| Command | Purpose |
|---|---|
| `ticket run` | Main import. Reuses Zendesk ticket IDs as `HD Ticket` names. |
| `ticket run-missing` | Same import but with **Frappe-assigned IDs**, for backfilling into a site where the Zendesk IDs are already taken. Writes a mapping log — `--id-map-filename`, default `zendesk_ticket_id_map.jsonl` under the site directory. Each ticket commits with its comments before it is logged, and a ticket committed but not yet logged is found again by its source note, so a re-run never inserts it twice. Requesters get no acknowledgement email. |
| `ticket post-load` | Refresh what a bulk load leaves stale: Helpdesk's per-document attachment cache. Queued automatically at the end of `ticket run`; `--now` runs it in place |
| `ticket restore-indexes` | Rebuild indexes that a killed ticket or customer load left dropped (the definitions are kept in the site database before any index is dropped) |
| `ticket attachments` | Copy each attachment of the migrated tickets into the site's storage (step 9); a re-run downloads only what is missing. `--workers` downloads that many at a time (default 8), `--ticket-file-copies` also attaches each file to its ticket, `--dry-run` downloads but saves nothing |
| `ticket clean` | Truncates `HD Ticket`, the triage log (with `frappe_helpdesk_extended`), `Communication`, `HD Ticket Comment`; deletes their `File` attachments and the `Tag Link`, `Document Follow` and `ToDo` rows of tickets. `--yes` skips the prompt. |

### `source`

| Command | Purpose |
|---|---|
| `source index` | Create the Postgres indexes the migration relies on (`--dry-run` prints them). Run before migrating, and again after Airbyte recreates the tables. A sealed pull needs none. |
| `source stage [--name N]` | Copy the PostgreSQL export, as it is, into a sealed DuckDB file, `export-<N>.duckdb`, in the site's private folder: an export moved off PostgreSQL, and the second backend the tests run on. |

---

## 10. Tests

The tests are Frappe test cases in `zendesk_to_frappe_helpdesk/tests`. Run them on a scratch site that has the
app installed (`bench --site <site> set-config allow_tests true` once):

```bash
bench --site zdtest-stock.localhost run-tests --app zendesk_to_frappe_helpdesk   # stock Helpdesk
bench --site zdtest-hdx.localhost run-tests --app zendesk_to_frappe_helpdesk     # with frappe_helpdesk_extended
```

| Kind | Files | What they need |
|---|---|---|
| Logic tests | `test_logic.py`, `test_rule_translation.py` | Nothing: they feed dicts to the transformation code and check the output. `test_rule_translation.py` holds golden cases for trigger and automation rules. |
| Step tests | `test_step_*.py` | The dummy Zendesk export in Postgres (`zendesk-dummy-pg`), reached through the site's `config.toml`. Each runs one migration step and checks the site's data against the source. They skip with "start zendesk-dummy-pg first" when Postgres is down. |
| Pull tests | `test_pull.py` | The dummy export, served as a Zendesk API by `tests/zendesk_fake.py`. A pull stages every record once; the migration of a pull matches the baseline; a second pull fetches only changes; handovers, waits, a refused sign-in, a failure partway, a newer attempt and a pause all end where they should. |
| Profile tests | `test_profile.py` | The loader, schema and target checks need nothing; one test scans the app for any former client's name. `TestDummyProfileBaseline` runs every step with the dummy profile and compares row counts and column hashes of every table the migration writes with this target's baseline, `tests/fixtures/dummy_baseline_stock.json` or `dummy_baseline_extended.json` (`tests/fingerprint.py`). `TestDefaultProfile` runs every step with the defaults alone. Both need the dummy export. |

Step tests delete the rows they check before running, because the migrator commits as it goes. Run
them only on scratch sites. They use the `dummy` profile (`tests/fixtures/dummy.yaml`), built by `init`
from the dummy export with the answers in `tests/fixtures/dummy_answers.yaml`. Tests of
`frappe_helpdesk_extended`'s features skip with "install frappe_helpdesk_extended on zdtest-hdx.localhost first" on a
site without it.

To run the whole suite on DuckDB, stage the dummy export and name the file in the site's `config.toml`,
then remove `[staging]` again:

```bash
bench --site zdtest-stock.localhost zendesk-to-frappe-helpdesk source stage --name dummy
printf '\n[staging]\nfile = "export-dummy.duckdb"\n' >> sites/zdtest-stock.localhost/config.toml
```

A change meant to alter what the migration writes fails `TestDummyProfileBaseline` until the baseline
is recorded again; record it only for such a change:

```bash
bench --site zdtest-stock.localhost execute zendesk_to_frappe_helpdesk.tests.fingerprint.record --kwargs "{'force': True}"
```
