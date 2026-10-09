# Zendesk Migrator

A Frappe app that migrates a Zendesk instance into Frappe Helpdesk.

It reads a Zendesk export that has already been loaded into **PostgreSQL**, pulls
attachments from **S3**, calls the **Zendesk API** for a few fields that exports omit, and bulk-inserts
everything into stock Helpdesk's doctypes, plus the optional `helpdesk_extended` app's when the site has it.

```
Zendesk export  ─┐
 (PostgreSQL)    │
                 ├──►  bench migrate-zendesk  ──►  HD Ticket, HD Agent, HD Customer,
S3 attachments  ─┤                                  HD Team, HD View, Tag, …
                 │                                  with helpdesk_extended: triggers,
Zendesk API     ─┘                                  automations, macros, AI triage, …
```

Everything runs from the command line. There is no UI.

---

## Table of contents

1. [Before you start](#1-before-you-start)
2. [Install the app](#2-install-the-app)
3. [Configure the data source](#3-configure-the-data-source) (and the [client profile](#client-profile))
4. [Check your source data](#4-check-your-source-data)
5. [Do a dry run](#5-do-a-dry-run)
6. [Run the migration in order](#6-run-the-migration-in-order)
7. [Command reference](#7-command-reference)
8. [Tests](#8-tests)

---

## 1. Before you start

Work through this checklist before running anything.

| # | Requirement | Why |
|---|---|---|
| 1 | A Frappe bench on **Python ≥ 3.14**, Frappe `>=15.40.4,<17` | The app targets `py314` |
| 2 | `helpdesk` installed on the site | Owns the `HD *` doctypes |
| 3 | Optional: `helpdesk_extended` installed on the site | Holds rules, macros, view team restrictions and AI triage; without it they are skipped and reported (see [Target](#target-stock-helpdesk-with-or-without-helpdesk-extended)) |
| 4 | Your Zendesk export loaded into PostgreSQL | This app does not call the Zendesk export API for you |
| 5 | S3 (or S3-compatible) credentials for attachments | Ticket attachments are fetched from object storage |
| 6 | Zendesk API email + token | A few ticket fields are read live from Zendesk |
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

# Install onto your site
bench --site $SITE install-app zendesk_migrator
```

If `install-app` reports a missing dependency, install the apps listed in `required_apps` in
`zendesk_migrator/hooks.py` first, then run it again.

Confirm the CLI is wired up:

```bash
bench --site $SITE migrate-zendesk --help
```

You should see the commands `discover`, `init`, `profile`, `plan`, `approve`, `apply` and `reconcile`,
and the command groups `automation`, `macros`, `source`, `tag`, `ticket`, `trigger`,
`trigger-category`, `user` and `views`.

> [!IMPORTANT]
> Another app may register its own `migrate-zendesk` command, and bench runs the one of whichever app
> comes later in `sites/apps.txt`. If `migrate-zendesk --help` does not list `source`, you are reaching
> that one: use `bench zendesk-migrator`, which always runs this app.

Every command exits non-zero when it logged an error, even if it ran to the end; check the log and
the `migration_errors_*.csv` files in the site directory.

<details>
<summary>Installing from a local directory instead</summary>

If the app is already sitting in `apps/`, register it with the bench environment and site:

```bash
cd $PATH_TO_YOUR_BENCH
./env/bin/pip install -e apps/zendesk_migrator
bench --site $SITE install-app zendesk_migrator
```
</details>

---

## 3. Configure the data source

Copy the sample and fill it in:

```bash
cd apps/zendesk_migrator
cp config.toml.sample config.toml
```

The file is looked up in this order — **the first one found wins**:

1. `sites/$SITE/config.toml`  ← use this for per-site credentials
2. `$BENCH/config.toml`
3. `apps/zendesk_migrator/config.toml`

### What each section does

```toml
[env]
db_type = "postgres"      # PostgreSQL is the only supported source.

[postgres]                # The database holding the Zendesk export
host = "localhost"
port = 5432
database = "zendesk"
username = ""
password = ""

[s3]                      # Ticket attachments. endpoint_url, access_key and
endpoint_url = ""         # secret_key are all required or the run aborts.
access_key = ""
secret_key = ""
bucket_name = ""
bucket_region = ""        # defaults to us-east-1
bucket_path = ""
secure = false            # true for https endpoints

[zendesk]                 # Live API lookups during ticket migration
email = ""                # your Zendesk account email
token = ""                # API token
```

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
| `attachments.file_url` | none: required | File URL of a migrated attachment; `ticket run` stops without it |

A profile is a YAML file laid over [`profiles/default.yaml`](zendesk_migrator/profiles/default.yaml)
(mappings merge key by key; lists and single values replace) and checked against
[`profiles/profile.schema.json`](zendesk_migrator/profiles/profile.schema.json), which describes every
key. Only the defaults ship with the app: a client's profile is built by `init` (below) and kept in the
client's site or bench folder.

The migration uses, in order: `--profile`, then `profile` under `[migration]` in `config.toml`, then
the defaults alone. Give a path to a YAML file:

```toml
[migration]
profile = "sites/acme.localhost/acme.yaml"
```

```bash
bench --site $SITE migrate-zendesk --profile sites/$SITE/acme.yaml ticket run
bench --site $SITE migrate-zendesk --profile sites/$SITE/acme.yaml profile   # check it and print it as read
```

> [!IMPORTANT]
> Without a profile the migration uses the defaults alone: no custom statuses, categories, intents or
> file-name repairs, and Helpdesk's own team rule, and `ticket run` stops until `attachments.file_url`
> is set.

### Target: stock Helpdesk, with or without Helpdesk Extended

The migrator needs only `helpdesk`. The optional `helpdesk_extended` app holds what stock Helpdesk has no
place for; the migrator checks for it once at start-up:

| Feature | With `helpdesk_extended` | Without it |
|---|---|---|
| Users, agents, teams, customers, tickets, comments, emails, attachments, tags, ticket types, statuses, priorities, plain views | imported | imported |
| Trigger categories, triggers, automations, macros | imported (rules disabled) | skipped and listed |
| View team restrictions and disabling | imported | view imported without them; each one listed |
| Intents, sub-intents, sentiments and ticket triage rows | imported (even with AI triage switched off in its settings) | skipped and listed |
| Extended ticket timestamps (status changed, solved, closed directly, satisfaction offered) | set | not set |

`plan` and `reconcile` list every skipped feature with the reason "helpdesk_extended not installed";
skipping is not an error. The migrator never creates the app's doctypes or fields and never writes its
settings; their names live in `zendesk_migration/targets.py`. Each Zendesk end user becomes a User with
Helpdesk's portal role (HD Customer), an HD Customer and a Contact that is a member of it, as Helpdesk
links them; an address a user no longer has in the export is not imported. A suspended or deactivated
agent becomes a disabled user and an inactive agent. Assignees become Helpdesk's own assignment (`_assign`
and an open `ToDo`, also on resolved tickets, as Helpdesk leaves them), written in bulk.

The value of the category drop-down (`ticket_fields.category`) becomes each ticket's type, as rules,
views and macros compare it; without a value, Zendesk's own type. A subcategory fills the HD Ticket field
`ticket_fields.subcategory_fields` maps it to: add that field to the site first (Customize Form), as the
migrator creates no fields.

Helpdesk fills a new ticket's customer from its contact only with "Auto set customer from contact" on in
HD Settings; turn it on if new tickets from migrated customers should carry their customer.

### Build a profile from the export: `discover` and `init`

`discover` writes an inventory of the export (Postgres only): row counts, tickets by status, custom
status and channel, the ticket fields and the values tickets use, user fields, attachments and those
whose file name has no extension, brands, and what the business rules refer to. Every table is read
by one aggregate query: about 1.2 s for 100,000 tickets, so about 20 s for 1.5 million.

```bash
bench --site $SITE migrate-zendesk discover                       # sites/$SITE/zendesk_inventory.json
bench --site $SITE migrate-zendesk init --name acme               # asks the open questions
bench --site $SITE migrate-zendesk init --name acme --non-interactive --answers answers.yaml
```

`init` derives what the data and the site already decide, and asks the rest:

| Setting | Derived from |
|---|---|
| `zendesk.hosts` | the brands: each `<subdomain>.zendesk.com` and custom domain |
| `statuses.custom` | the custom statuses of the system "Ticket status" field |
| `ticket_fields` | drop-downs titled "<value> Subcategory" and the most used field that has those values |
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
the defaults** — if your export used different names, override them with the matching
`--*-collection-name` option.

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
bench --site $SITE migrate-zendesk ticket run --limit 10 --dry-run
```

This connects, reads, transforms and logs everything it *would* insert. Use it to confirm your
config and collection names are right before touching data.

> [!CAUTION]
> **`--dry-run` on `ticket run` is not completely side-effect free.** It still creates:
> - `HD Ticket Status` and `HD Ticket Type` records (seeded from the built-in status/type maps)
> - with `helpdesk_extended`, the triage intent, sentiment and sub-intent records
>
> Tickets, comments, attachments and followers are correctly skipped. Do your first dry run on a
> scratch site.

---

## 6. Run the migration in order

### Plan, approve, apply

The safe way to migrate is a plan you review before anything is written:

```bash
bench --site $SITE migrate-zendesk plan                   # writes sites/$SITE/zendesk_plan.json, changes nothing
bench --site $SITE migrate-zendesk approve sites/$SITE/zendesk_plan.json
bench --site $SITE migrate-zendesk apply sites/$SITE/zendesk_plan.json
```

`plan` counts, per doctype, the records the migration would create and the ones it would skip
because the site already has them, and lists every ticket id the site uses for another ticket and
every source record it leaves out (agents and end users without an email, views for manual review).
`approve` signs the plan file. `apply` runs the steps below in order, and only an approved plan that
was not edited since, made for this site and profile, while the site's and the export's row counts
are still what the plan saw; otherwise it asks for a new plan. It then checks that it wrote exactly
the counts the plan gave, reconciles the site with the export, and writes
`zendesk_plan.result.json`. `plan --steps tickets,views` plans part of the migration.

`reconcile` runs that check on its own: for every counted doctype the records still missing, then a
fixed sample of tickets compared field by field with the export (subject, status, priority,
creation, requester, and the number of replies, notes and attachments) and a sample of customers.

```bash
bench --site $SITE migrate-zendesk reconcile --sample 50   # sites/$SITE/zendesk_reconciliation.json
```

Migrated triggers and automations start **disabled**, so none acts on live tickets before you are
ready. After the switch, turn on the ones that are active in Zendesk:

```bash
bench --site $SITE migrate-zendesk trigger activate
bench --site $SITE migrate-zendesk automation activate
```

`--keep-active` on `trigger run` and `automation run` (`--keep-rules-active` on `plan`) keeps each
rule as it is in Zendesk instead.

### The steps

Before the first step, index the export. Airbyte creates no indexes, and the ticket migration looks
comments, metric events, scores and notifications up by ticket id for every batch; without indexes
each batch scans those tables. The command is safe to run again (`CREATE INDEX IF NOT EXISTS`):

```bash
bench --site $SITE migrate-zendesk source index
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
    H --> I["9. views"]
```

| Step | Command | Creates | Depends on |
|---|---|---|---|
| 1 | `tag run` | `Tag` | — |
| 2 | `user migrate-agents` | `User`, `HD Agent`, **`HD Team`**, `HD Team Member`, `Assignment Rule` | — |
| 3 | `user migrate-customers` | `User`, `Contact`, `HD Customer` | — |
| 4 | `trigger-category run` | trigger categories (with `helpdesk_extended`) | — |
| 5 | `trigger run` | triggers and their actions (with `helpdesk_extended`), plus the `HD Ticket Type` of each category value a condition uses; a subcategory condition needs a ticket field mapped in `ticket_fields.subcategory_fields` and is reported otherwise | steps 2, 4 |
| 6 | `automation run` | automations and their actions (with `helpdesk_extended`) | step 2 |
| 7 | `macros run` | macros, their actions and teams (with `helpdesk_extended`) | step 2 |
| 8 | `ticket run` | `HD Ticket`, `Communication`, `HD Ticket Comment`, `File`, `Tag Link`, `Document Follow`, `ToDo`, plus **`HD Ticket Status`**, `HD Ticket Type` and the AI intent / sub-intent / sentiment records and triage rows (with `helpdesk_extended`) | steps 1, 2, 3 |
| 9 | `views run` | `HD View`, and their team restrictions with `helpdesk_extended` | steps 2, 8 |

Re-running a step is safe: migrated rows are named after their Zendesk ids (or derived from them),
or are skipped when the site already has them, so a second run adds and changes nothing. A record
that changed in Zendesk after it was migrated is not updated: the migration is one load at cutover.

`views run` does not create a view whose conditions Helpdesk cannot express without changing which
tickets it shows, and never drops a condition: `group_id is current_groups` (no "my teams" filter), a
specific organization, several tags in one condition, an OR across fields or with "unassigned",
satisfaction values other than good and bad, and hours-since-status conditions without
`helpdesk_extended` (with it they filter on its status timestamps). Those views are listed as
`[manual]` in the log and by `plan`, to be rebuilt by hand. Status and priority ranges ("less than
solved") are written as explicit lists in Zendesk's order, never as a comparison on Helpdesk's own status
order. Likewise a trigger or automation with any condition or action Helpdesk cannot hold exactly is
left out whole and listed.


## 7. Command reference

All commands take the form:

```bash
bench --site $SITE migrate-zendesk <group> <command> [options]
```

Every `clean` command deletes data. It asks for confirmation (`--yes` skips it) and runs only on a
site listed under `clean_sites` in `[migration]` of `config.toml`, so it cannot run on a live site
by mistake:

```toml
[migration]
clean_sites = ["scratch.localhost"]
```

### Options shared by every `run` command

| Option | Default | Meaning |
|---|---|---|
| `--start` | `0` | Records to skip (offset) |
| `--limit` | `1000` | Page size: records read and inserted per batch |
| `--dry-run` | off | Read and transform, do not insert (see the caveat in [step 5](#5-do-a-dry-run)) |
| `--collection-name` | per group | Source collection/table override |

### `tag`

| Command | Options |
|---|---|
| `tag run` | shared only (`--collection-name` default `zendesk_tags`) |
| `tag clean` | truncates `Tag` |

### `user`

| Command | Options |
|---|---|
| `user migrate-customers` | shared, `--migrate-unsubscribe <value>` (also import `Email Unsubscribe`) |
| `user migrate-agents` | shared, `--group-name` (`zendesk_groups`), `--group-membership-name` (`zendesk_group_memberships`) |
| `user clean-customers` | truncates `HD Customer`, `Contact`; **deletes all non-System Users** |
| `user clean-agents` | truncates `HD Agent`, `HD Team`, `HD Team Member`; **deletes all Users except Administrator/Guest** |

> [!NOTE]
> Despite the name, `--migrate-unsubscribe` is **not a flag** — it takes a value, so write
> `--migrate-unsubscribe 1`. Passing it bare will swallow the next argument on the command line.

End users become Website Users with one `HD Customer` each. `HD Customer.customer_name` is unique
(compared case- and trailing-space-insensitively), so a name that several customers share, or that a
customer on the site already has, gets the email appended: `Jane Doe (jane@example.com)`.

### `trigger-category`

| Command | Options |
|---|---|
| `trigger-category run` | shared (`--collection-name` default `zendesk_trigger_categories`) |
| `trigger-category clean` | truncates the trigger categories (with `helpdesk_extended`) |

### `trigger`

| Command | Options |
|---|---|
| `trigger run` | shared, `--group-collection-name`, `--user-collection-name`, `--ticket-fields-collection-name`, `--with-intent`, `--keep-active` |
| `trigger activate` | turns on the migrated triggers that are active in Zendesk (nothing without `helpdesk_extended`) |
| `trigger clean` | truncates the triggers and their actions (with `helpdesk_extended`) |

### `automation`

| Command | Options |
|---|---|
| `automation run` | shared, `--group-collection-name`, `--user-collection-name`, `--ticket-fields-collection-name`, `--with-intent`, `--keep-active` |
| `automation activate` | turns on the migrated automations that are active in Zendesk (nothing without `helpdesk_extended`) |
| `automation clean` | truncates the automations and their actions (with `helpdesk_extended`) |

### `macros`

| Command | Options |
|---|---|
| `macros run` | shared, `--group-collection-name`, `--user-collection-name` |
| `macros clean` | truncates the macros, their actions and teams (with `helpdesk_extended`) |

### `views`

| Command | Options |
|---|---|
| `views run` | shared, `--group-collection-name`, `--user-collection-name` |
| `views clean` | deletes `HD View` rows scoped to `HD Ticket`, and their team rows (with `helpdesk_extended`) |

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
| `ticket run-missing` | Same import but with **Frappe-assigned IDs**, for backfilling into a site where the Zendesk IDs are already taken. Writes a mapping log — `--id-map-filename`, default `zendesk_ticket_id_map.jsonl` under the site directory. |
| `ticket post-load` | Refresh what a bulk load leaves stale: Helpdesk's per-document attachment cache. Queued automatically at the end of `ticket run`; `--now` runs it in place |
| `ticket restore-indexes` | Rebuild indexes that a killed `ticket run --drop-indexes` left dropped (the definitions are kept in the site database before any index is dropped) |
| `ticket clean` | Truncates `HD Ticket`, the triage rows (with `helpdesk_extended`), `Communication`, `HD Ticket Comment`; deletes their `File` attachments and the `Tag Link`, `Document Follow` and `ToDo` rows of tickets. `--yes` skips the prompt. |

### `source`

| Command | Purpose |
|---|---|
| `source index` | Create the Postgres indexes the migration relies on (`--dry-run` prints them). Run before migrating, and again after Airbyte recreates the tables. |

---

## 8. Tests

The tests are Frappe test cases in `zendesk_migrator/tests`. Run them on a scratch site that has the
app installed (`bench --site <site> set-config allow_tests true` once):

```bash
bench --site zdtest-stock.localhost run-tests --app zendesk_migrator   # stock Helpdesk
bench --site zdtest-hdx.localhost run-tests --app zendesk_migrator     # with helpdesk_extended
```

| Kind | Files | What they need |
|---|---|---|
| Logic tests | `test_logic.py`, `test_rule_translation.py` | Nothing: they feed dicts to the transformation code and check the output. `test_rule_translation.py` holds golden cases for trigger and automation rules. |
| Step tests | `test_step_*.py` | The dummy Zendesk export in Postgres (`zendesk-dummy-pg`), reached through the site's `config.toml`. Each runs one migration step and checks the site's data against the source. They skip with "start zendesk-dummy-pg first" when Postgres is down. |
| Profile tests | `test_profile.py` | The loader, schema and target checks need nothing; one test scans the app for any former client's name. `TestDummyProfileBaseline` runs every step with the dummy profile and compares row counts and column hashes of every table the migration writes with this target's baseline, `tests/fixtures/dummy_baseline_stock.json` or `dummy_baseline_extended.json` (`tests/fingerprint.py`). `TestDefaultProfile` runs every step with the defaults alone. Both need the dummy export. |

Step tests delete the rows they check before running, because the migrator commits as it goes. Run
them only on scratch sites. They use the `dummy` profile (`tests/fixtures/dummy.yaml`), built by `init`
from the dummy export with the answers in `tests/fixtures/dummy_answers.yaml`. Tests of
`helpdesk_extended`'s features skip with "install helpdesk_extended on zdtest-hdx.localhost first" on a
site without it.

A change meant to alter what the migration writes fails `TestDummyProfileBaseline` until the baseline
is recorded again; record it only for such a change:

```bash
bench --site zdtest-stock.localhost execute zendesk_migrator.tests.fingerprint.record --kwargs "{'force': True}"
```

