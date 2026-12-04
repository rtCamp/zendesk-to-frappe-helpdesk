# Core Development Standards

## General

- Set up every local environment through `fm` (Frappe Manager), unless instructed otherwise.
- Follow the frappe-skeleton structure at all times.
  - New apps are generated from the skeleton, existing apps converge toward it. A predictable layout lets anyone open any app and immediately know where hooks, APIs, tests, and config live.
- Every newly initialized app must include a `.pre-commit-config.yaml` file.
  - When creating a new app from the skeleton template, this file will already be included. Any app-specific pre-commit configurations should be added to the respective app.
- Every commit follows [Conventional Commits](https://www.conventionalcommits.org/) and passes the pre-commit step.
- Never disable Semgrep silently. Always state the reason:

  ```python
  # nosemgrep: reason — status is a fixed enum validated above, not user input
  ```

- Type-hint every method or API.
- Route every user-facing string through the translation function.
- Keep secrets out of the codebase.
  - Credentials, keys, and tokens should be stored either in the site configuration or in an app-specific settings page.
  - If the credentials need to be configurable at any time by a defined user or role, they should be stored in the app's settings page. Otherwise, they should be stored in `site_config.json`.
- Every external dependency defined in `pyproject.toml` must be pinned to a specific version and should not be loosely specified.

  ```toml
  dependencies = ["requests==2.32.4"]  # ✅
  dependencies = ["requests"]          # ❌
  ```

- Design methods to be concise and focused on a single responsibility, utilizing intent-based naming.

## API

- Bind every whitelisted method to explicit HTTP methods.
  - `@frappe.whitelist(methods=["POST"])` for writes, `["GET"]` for reads. The default whitelist accepts any verb — being explicit stops a create endpoint from firing on a GET and documents intent at a glance.
- Wrap every read/fetch API with `@frappe.read_only()`.

  ```python
  @frappe.whitelist(methods=["GET"])
  @frappe.read_only()
  def get_tickets(status: str | None = None) -> list[dict]:
      ...
  ```

- Name APIs for what they do, with a verb prefix.
  - `create_`, `get_`, `update_`, `delete_`, `assign_`. No loose names like `handle` or `data`. The name is the contract: `get_ticket_summary` is self-documenting.
- Every API has a docstring stating what it does, its parameters, and its return value.
- Return only what the caller needs.
  - Select explicit fields; never return whole rows or internal columns by default. Over-fetching leaks internal fields, bloats payloads, and creates accidental coupling.

  ```python
  # ✅
  fields=["name", "subject", "status"]
  # ❌
  fields=["*"]
  ```

- Check permissions before any data is fetched.
  - Prefer permission-aware calls such as `frappe.get_list` and `frappe.has_permission` over permission-bypassing methods for any user-triggered operation.
  - When using the Query Builder to fetch data from multiple sources:
    - Clearly define which table is the primary source of truth.
    - Permission checks must be performed against the primary source of truth.
    - Return only the fields required by the end-user use case.
    - Do not expose additional fields from joined tables or related sources unless they are explicitly required and authorized.
- Validate and sanitize every input.
  - Never trust client data. Check required fields, types, and allowed values up front, and fail with a clear message rather than deep in the logic.
- Guest-accessible endpoints are a security surface. Any guest access must be intentional and called out in review.

## Database Queries

- Never write raw SQL. Use the query builder (`frappe.qb`).

  ```python
  # ❌
  frappe.db.sql(f"select name from `tabHD Ticket` where status = '{status}'")

  # ✅
  Ticket = frappe.qb.DocType("HD Ticket")
  (
      frappe.qb.from_(Ticket)
      .select(Ticket.name)
      .where(Ticket.status == status)
      .run(as_dict=True)
  )
  ```

- Never run queries inside loops. Fetch as one set-based query, then process in memory. A query-per-row loop (the classic N+1) is the single most common cause of slow endpoints.

  ```python
  # ❌ one query per row
  for name in names:
      frappe.db.get_value("HD Ticket", name, "status")

  # ✅ one query total
  frappe.get_all("HD Ticket", filters={"name": ["in", names]}, fields=["name", "status"])
  ```

- Limit report queries by default and expose filters in the report's JS.
  - A report should never fetch the whole table on load. Ship a sensible default limit and let users narrow via filters, so the first render is fast and the DB isn't scanned needlessly.
- Index frequently-accessed columns (single or composite), guided by Frappe's Recorder.
  - Profile with Recorder first rather than guessing. Composite indexes must match the query's column order to be used.
- Don't use `self.db_update()` for direct updates. Use `db_set()` for a single field, or a proper `save()` when controller logic should run.
  - `db_update()` rewrites the whole row and obscures intent; `db_set` is explicit, updates `modified`, and reads clearly.
- In cron / scheduled jobs, use `frappe.get_all` with filters and skip permission checks.
- Batch your writes.
  - For bulk insert/update, prefer set-based operations over a save-per-row loop, and be deliberate about where you `frappe.db.commit()`.

## DocTypes

- Put validation in controller hooks, not in API or util functions.
- Use random hash-based document names and provide a correct title field for the DocType. Avoid using expression-based naming series.
- Export all customizations via fixtures only.

## Permissions & Security

- DocType permissions should not include Guest user permissions unless explicitly required.
  - If Guest access is required:
    - Grant only Create permission. Read, Write, and Delete permissions must not be granted.
    - Enable **If Owner** so that Guest users can access only records they own.
    - Do not grant any other permissions to Guest users unless there is an explicit and documented requirement.
- Rate-limit sensitive endpoints.
- Any use of `ignore_permissions` to bypass permission checks must be explicitly justified and accompanied by a clear code comment explaining why the permission check is intentionally being bypassed.
- Every CRUD operation and API must be tested against the following three scenarios:
  1. **Owner without the required role:** Verify that being the document owner alone does not grant access when the appropriate role/permission is not provided.
  2. **Unauthenticated user:** Verify that unauthenticated users cannot access or modify protected data.
  3. **User permissions:** Verify that when user-level permissions are configured, the user cannot access data beyond the scope defined by those permissions.
