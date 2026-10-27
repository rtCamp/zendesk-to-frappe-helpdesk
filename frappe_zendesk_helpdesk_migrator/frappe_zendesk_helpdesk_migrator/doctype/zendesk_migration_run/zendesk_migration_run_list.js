// The "Pulled files" dialog on the All runs list. It lists the pulled files and the pull file on the site, and
// deletes the ones chosen.
const API = "frappe_zendesk_helpdesk_migrator.api";

function size(bytes) {
	return bytes >= 1e9 ? `${(bytes / 1e9).toFixed(1)} GB` : `${((bytes || 0) / 1e6).toFixed(1)} MB`;
}

function show_files(list) {
	frappe.call({ method: `${API}.get_files`, type: "GET" }).then(({ message: files }) => {
		if (!files.length) {
			frappe.msgprint(__("No pulled files on this site."));
			return;
		}
		const dialog = new frappe.ui.Dialog({
			title: __("Pulled files"),
			fields: [
				{
					fieldtype: "HTML",
					options: `<p class="text-muted">${__(
						"Each pull keeps its pulled file, and pulls append to the pull file; nothing deletes them on its own. Deleting the pull file makes the next pull start from the beginning."
					)}</p>`,
				},
				{
					fieldname: "files",
					fieldtype: "MultiCheck",
					columns: 1,
					options: files.map((file) => ({
						label: [
							file.file,
							size(file.size),
							file.run || __("the pull file"),
							file.active ? __("in use by migrations") : "",
						]
							.filter(Boolean)
							.join(" · "),
						value: file.file,
					})),
				},
			],
			primary_action_label: __("Delete"),
			primary_action({ files: chosen }) {
				if (!chosen?.length) return;
				frappe.confirm(__("Delete {0} file(s)? They cannot be recovered.", [chosen.length]), () => {
					frappe.call({ method: `${API}.delete_files`, args: { names: chosen } }).then(() => {
						dialog.hide();
						frappe.show_alert({ message: __("Deleted"), indicator: "green" });
						list.refresh();
					});
				});
			},
		});
		dialog.show();
	});
}

frappe.listview_settings["Zendesk Migration Run"] = {
	onload(list) {
		list.page.add_inner_button(__("Pulled files"), () => show_files(list));
	},
};
