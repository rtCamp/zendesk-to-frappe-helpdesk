// A finished pull's, or pull and migrate run's, form offers to delete its pulled file.
frappe.ui.form.on("Zendesk Migration Run", {
  refresh(frm) {
    const doc = frm.doc;
    if (!["Pull", "Pull and migrate"].includes(doc.run_type)) return;
    if (!doc.staging_file || doc.file_deleted_on) return;
    if (["Queued", "Running", "Paused"].includes(doc.status)) return;
    frm.add_custom_button(__("Delete file"), () =>
      frappe.confirm(__("Delete {0}? It cannot be recovered.", [doc.staging_file]), () =>
        frappe
          .call({
            method: "zendesk_to_frappe_helpdesk.api.delete_files",
            args: { names: [doc.staging_file] },
          })
          .then(() => frm.reload_doc())
      )
    );
  },
});
