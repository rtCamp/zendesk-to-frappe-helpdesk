<div align="center">

<img src="zendesk_to_frappe_helpdesk/public/logo.svg" alt="" width="88" height="88">

# Zendesk to Frappe Helpdesk

**Move a whole Zendesk account into Frappe Helpdesk: tickets, conversations, people, rules and views.<br>
Planned before it writes, checked after, and safe to run again.**

[![Frappe 16](https://img.shields.io/badge/Frappe-16-0089ff?style=flat-square)](https://frappe.io/framework)
[![Helpdesk 16.2+](https://img.shields.io/badge/Helpdesk-16.2%2B-0089ff?style=flat-square)](https://github.com/frappe/helpdesk)
[![Python 3.14](https://img.shields.io/badge/Python-3.14-3776ab?style=flat-square)](https://www.python.org)
[![License: AGPL-3.0](https://img.shields.io/badge/License-AGPL--3.0-171717?style=flat-square)](license.txt)
[![by rtCamp](https://img.shields.io/badge/by-rtCamp-d4145a?style=flat-square)](https://rtcamp.com)

[Features](#features) · [Tour](#a-guided-tour) · [Install](#install) · [Command line](#command-line) ·
[**Wiki**](https://github.com/rtCamp/zendesk-to-frappe-helpdesk/wiki)

<br>

<img src="docs/screenshots/hero.png" alt="A finished migration in front of the migrated tickets in Helpdesk: every step succeeded, and the reconciliation found nothing missing or different" width="100%">

</div>

## Features

<table>
<tr>
<td width="50%" valign="top">

**Guided, six steps, no code.** A System Manager connects the account, checks the mapping, reviews the plan and
starts the run, all from one page.

</td>
<td width="50%" valign="top">

**Nothing written until you approve.** The plan counts every record that will be created, skipped or left out, and
says why for each one.

</td>
</tr>
<tr>
<td valign="top">

**Straight from the Zendesk API,** or from an export already loaded into PostgreSQL. Rate limits, restarts and a
closed browser tab are handled: the scheduler picks the work back up.

</td>
<td valign="top">

**Pull and migrate together.** Tickets move while the account is still being pulled, so the migration ends soon
after the pull does.

</td>
</tr>
<tr>
<td valign="top">

**Rules that behave as they did.** Triggers and automations keep every condition and action, and start disabled
until you switch over.

</td>
<td valign="top">

**Checked when it ends.** A reconciliation counts what is missing in Helpdesk and compares a sample of tickets and
customers with the source.

</td>
</tr>
<tr>
<td valign="top">

**Safe to repeat.** Records are found again by their Zendesk ids and emails, so a rerun adds nothing. **Reset the site** removes
what a migration wrote and keeps everything else.

</td>
<td valign="top">

**More with [Frappe Helpdesk Essentials](#what-migrates).** Triggers, automations, macros, view team restrictions
and AI triage come across too.

</td>
</tr>
</table>

```mermaid
flowchart LR
    A[Zendesk account] -- pull --> D[(Pulled file)]
    D --> M{{Migration}}
    P[(Zendesk export<br>in PostgreSQL)] --> M
    M --> H[Frappe Helpdesk<br>tickets · conversations · attachments<br>agents · customers · teams · tags · views]
    M -. with Frappe Helpdesk Essentials .-> X[triggers · automations · macros<br>view teams · AI triage]
```

## A guided tour

System Managers open **`/zendesk_migration`** on the site.

<table>
<tr>
<td width="50%" valign="top">
<img src="docs/screenshots/connect.png" alt="Connect step">
<p><b>1 · Connect.</b> Choose the source: a Zendesk account, signed in with OAuth or an API token, or a
PostgreSQL export. Secrets never reach the page.</p>
</td>
<td width="50%" valign="top">
<img src="docs/screenshots/tables.png" alt="Tables step">
<p><b>2 · Tables.</b> Which table holds each kind of data. <b>Detect tables</b> picks the standard names.</p>
</td>
</tr>
<tr>
<td valign="top">
<img src="docs/screenshots/mapping.png" alt="Mapping step">
<p><b>3 · Mapping.</b> Where each column, custom field and value goes. A value with no safe default must be
decided. Lock it to go on.</p>
</td>
<td valign="top">
<img src="docs/screenshots/pull.png" alt="Pull step">
<p><b>4 · Pull.</b> Zendesk account only: check the disk estimate, choose how to move the data, and pull the
account.</p>
</td>
</tr>
<tr>
<td valign="top">
<img src="docs/screenshots/review.png" alt="Review step">
<p><b>5 · Review.</b> The plan: what will be created, skipped and left out, and why. Approve it.</p>
</td>
<td valign="top">
<img src="docs/screenshots/run.png" alt="Run step">
<p><b>6 · Run.</b> Live progress, then the reconciliation. <b>Enable rules</b> and <b>Set customer from
contact</b> wait here for going live.</p>
</td>
</tr>
<tr>
<td valign="top">
<img src="docs/screenshots/together.png" alt="A pull and migrate together run in progress">
<p><b>Pull and migrate together.</b> Each ticket moves as soon as it and its comments are pulled. Pause and resume
at any time.</p>
</td>
<td valign="top">
<img src="docs/screenshots/helpdesk-ticket.png" alt="A migrated ticket in Helpdesk">
<p><b>The result.</b> Conversations, internal comments, assignee, team, priority and tags, as they were in
Zendesk.</p>
</td>
</tr>
</table>

<details>
<summary><b>More screens</b>: the migrated ticket list, every run, pulled files, and resetting the site</summary>
<br>

| | |
|---|---|
| <img src="docs/screenshots/helpdesk-tickets.png" alt="Migrated tickets in Helpdesk"> | <img src="docs/screenshots/all-runs.png" alt="All runs"> |
| Migrated tickets keep their Zendesk numbers. | **All runs**: every pull, migration and reset, in Desk. |
| <img src="docs/screenshots/pulled-files.png" alt="Pulled files dialog"> | <img src="docs/screenshots/reset.png" alt="Reset the site dialog"> |
| **Pulled files**: see what the pulls keep on disk and delete it. | **Reset the site** says what it deletes and what it keeps, before it starts. |

</details>

> [!TIP]
> The [wiki](https://github.com/rtCamp/zendesk-to-frappe-helpdesk/wiki) walks through every step in plain
> words, for the people running the migration: preparing, each screen, watching runs, troubleshooting and going live.

## What migrates

| | Stock Helpdesk | With Frappe Helpdesk Essentials |
|---|:---:|:---:|
| Users, agents, teams, customers, tickets, comments, emails, attachments, tags, types, statuses, priorities, views | ✓ | ✓ |
| Trigger categories, triggers, automations, macros | | ✓ rules start disabled |
| View team restrictions, AI triage and intents, extended ticket timestamps | | ✓ |

- **Rules, macros and views keep their behaviour.** Anything that needs your decision is listed in the plan with its
  reason, before anything is written.
- **Tickets keep their Zendesk ids.** Helpdesk's sample ticket, "Welcome to Helpdesk", is ticket 1 (`0001`), so
  delete it first (the Review step offers to), or set `--on-collision skip`.
- **Attachments are copied** into the site's own storage. Set `attachments.file_url` to link files you placed
  elsewhere instead.
- **New ticket fields are for agents only,** unless Zendesk showed the field to end users. Helpdesk returns every
  field a customer may read to the ticket's customer, whatever the ticket form shows.
- **Turn off Frappe Helpdesk Essentials' auto triage on create** for the migration. No plan is made while it is on:
  migrated tickets would otherwise be sent to the AI provider and their Zendesk triage overwritten.

## Install

Needs Frappe 16 on Python 3.14 with Helpdesk 16.2 or a later 16.x (`frappe_helpdesk_essentials` is optional), the
site's scheduler on, and a worker on the `long` queue.

```bash
bench get-app https://github.com/rtCamp/zendesk-to-frappe-helpdesk --branch main
bench --site $SITE install-app zendesk_to_frappe_helpdesk
bench build --app zendesk_to_frappe_helpdesk
bench --site $SITE enable-scheduler
bench restart
```

> [!IMPORTANT]
> Back up the site first (`bench --site $SITE backup --with-files`) and rehearse on a copy.

**Signing in to Zendesk.** The Connect step signs in to the account as an admin, with OAuth or an API token. For
OAuth, add an OAuth client in Zendesk's Admin Center (Apps and integrations, then APIs, then OAuth clients). A Public
client needs no secret. Add the redirect URL the Connect step shows, save the client's identifier on the page, and
click **Sign in with Zendesk**. The app asks for read access only, keeps the tokens encrypted in the site's private
folder, and renews them on its own during long pulls. The command line uses the same sign-in once it's done on the
page.

## Going live

The migration moves the account in one cutover.

1. Rehearse on a copy of the site. The timings tell you how long Zendesk must stay frozen.
2. On the day: set Zendesk read-only, then `bench --site $SITE backup --with-files`.
3. Run the migration and check that the reconciliation is clean.
4. Switch: enable rules, turn on "Auto set customer from contact" in HD Settings, and point the support email at
   Helpdesk.

If anything fails before the switch, restore the backup and unfreeze Zendesk.

## Command line

The page and the command line run the same code and write the same records. Copy `config.toml.sample` to
`sites/$SITE/config.toml` and fill in `[postgres]` (or `[zendesk]` and `[staging]` for a pulled file). Settings
saved on the page are laid over this file.

**Client profile.** What differs between accounts lives in a YAML profile, not in the code: custom statuses, where
each custom field goes, value maps, attachment hosts, and policies such as `tickets.on_collision`. A profile is laid
over [`profiles/default.yaml`](zendesk_to_frappe_helpdesk/profiles/default.yaml) and checked against
[`profiles/profile.schema.json`](zendesk_to_frappe_helpdesk/profiles/profile.schema.json), which documents every
key.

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

`apply` refuses a plan that was edited, or whose site or source changed since, and then checks it wrote what the
plan counted. Its steps run in this order. Each one after the first can also be run on its own, with `--dry-run`:

1. The profile's `create_fields`, the custom fields the migration needs. This step has no command of its own.
2. `tag`
3. `user migrate-agents` (users, agents, teams), then `user migrate-customers`
4. `trigger-category run`, `trigger run`, `automation run`, `macros run` (Frappe Helpdesk Essentials)
5. `ticket run` (tickets, comments, tags, followers, assignments), then `ticket attachments`
6. `views run`

Re-running a step adds nothing: tickets are named after their Zendesk ids, users and contacts after their email, and
other records after their Zendesk ids too, so a second run finds them. Migrated triggers and automations start
disabled; turn them on after the switch with `trigger activate` and `automation activate`.

<details>
<summary><b>Command reference</b></summary>
<br>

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

</details>

## Development

The page's source is in `frontend/` (Vue and frappe-ui). After changing it, run `yarn build` there. The build output
is not committed.

Run the tests with `bench --site $SITE run-tests --app zendesk_to_frappe_helpdesk` on a site with `allow_tests` set.

<div align="center">
<br>
<sub>Built by <a href="https://rtcamp.com">rtCamp</a> · Licensed under <a href="license.txt">AGPL-3.0</a></sub>
</div>
