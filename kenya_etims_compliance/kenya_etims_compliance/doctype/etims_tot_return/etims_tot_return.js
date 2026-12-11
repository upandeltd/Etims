const API = "kenya_etims_compliance.kenya_etims_compliance.doctype.etims_tot_return.etims_tot_return.";

frappe.ui.form.on("eTIMS TOT Return", {
	refresh(frm) {
		if (frm.is_new()) return;
		const d = frm.doc;

		if (d.status === "Filed") {
			frm.dashboard.set_headline(
				__("Filed. Acknowledgement {0}, PRN {1}, tax payable {2}", [
					d.ack_number,
					d.prn,
					format_currency(d.tax_payable),
				]),
				"green"
			);
			return;
		}
		if (d.status === "Failed") {
			frm.dashboard.set_headline(__("KRA did not accept this return: {0}", [d.response_message]), "red");
		}
		if (frm.doc.__onload?.vat_registered) {
			frm.set_intro(
				__("eTIMS Settings says this company is VAT Registered. TOT is only for traders who are not registered for VAT."),
				"orange"
			);
		}

		frm.add_custom_button(__("Compute Turnover from Sales"), async () => {
			const total = await frappe.xcall(API + "compute_turnover", {
				company: d.company,
				month: d.month,
				year: d.year,
			});
			await frm.set_value("gross_turnover", total);
		});

		frm.add_custom_button(__("File with KRA"), () => {
			const mode = frm.doc.__onload?.gava_mode || "Sandbox";
			frappe.confirm(
				__(
					"File the TOT return for {0}/{1}, PIN {2}, gross turnover {3} on KRA <b>{4}</b>?<br>Once accepted it cannot be undone.",
					[d.month, d.year, d.taxpayer_pin, format_currency(d.gross_turnover), mode]
				),
				async () => {
					await frm.save();
					await frappe.xcall(API + "file_return", { name: d.name });
					frm.reload_doc();
				}
			);
		}).addClass("btn-primary");
	},
});
