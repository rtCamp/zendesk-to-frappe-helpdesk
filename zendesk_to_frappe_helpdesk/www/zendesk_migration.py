"""The migration connector page at /zendesk_migration, for System Managers.

The page is the Vue app in frontend/, built into public/frontend and this folder's
zendesk_migration.html by `bench build --app zendesk_to_frappe_helpdesk`."""

import frappe

no_cache = 1


def get_context(context):
    if frappe.session.user == "Guest":
        frappe.local.flags.redirect_location = "/login?redirect-to=/zendesk_migration"
        raise frappe.Redirect
    frappe.only_for("System Manager")
    context.no_cache = 1
    # frappe-ui reads window.csrf_token for its requests, and the page reads window.site_name.
    context.boot = {"csrf_token": frappe.sessions.get_csrf_token(), "site_name": frappe.local.site}
