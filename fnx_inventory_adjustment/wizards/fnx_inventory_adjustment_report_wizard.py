import base64
import io

import xlsxwriter

from odoo import _, fields, models
from odoo.exceptions import UserError


class FnxInventoryAdjustmentReportWizard(models.TransientModel):
    _name = "fnx.inventory.adjustment.report.wizard"
    _description = "FnxInventoryAdjustmentReportWizard"

    date_from = fields.Date(
        default=lambda self: fields.Date.context_today(self),
        required=True,
    )

    date_to = fields.Date(
        default=lambda self: fields.Date.context_today(self),
        required=True,
    )

    def _get_warehouse(self, location):
        return self.env["stock.warehouse"].search(
            [
                ("lot_stock_id", "parent_of", location.id),
                ("company_id", "=", location.company_id.id),
            ],
            limit=1,
        )

    def _get_adjustment_export_variations(self, adjustment, line):
        if adjustment.adjustment_type in ("qty", "cost_qty"):
            qty_var = line.qty_var
            if qty_var > 0:
                direction = _("Entry")
            elif qty_var < 0:
                direction = _("Exit")
            else:
                direction = ""
        else:
            qty_var = None
            direction = ""
        if adjustment.adjustment_type == "cost":
            cost_var = line.real_cost - line.system_cost
        elif adjustment.adjustment_type == "cost_qty":
            cost_var = (line.real_cost - line.system_cost) * line.new_qty
        else:
            cost_var = None
        return qty_var, direction, cost_var

    def _get_adjustment_export_values(
        self, adjustment, line, warehouse, time_value, operation_types, show_lot_column
    ):
        qty_var, direction, cost_var = self._get_adjustment_export_variations(
            adjustment, line
        )
        values = [
            adjustment.date or "",
            time_value,
            line.product_id.default_code or "",
            line.product_id.name or "SN",
            line.system_qty,
            line.new_qty,
            qty_var,
            direction,
            line.real_cost,
            cost_var,
            warehouse.name or "",
            operation_types.get(adjustment.adjustment_type, ""),
            adjustment.reason_id.name or "",
            adjustment.user_id.name or "",
            adjustment.create_uid.name or "",
            ", ".join(line.mapped("account_move_ids").mapped("name")),
            adjustment.notes or "",
            adjustment.terms_and_conditions or "",
        ]
        if show_lot_column:
            values.insert(4, line.lot_id.name or "")
        return values

    def _write_adjustment_export_rows(
        self,
        worksheet,
        adjustments,
        show_lot_column,
        column_kinds,
        formats,
        header_row,
    ):
        operation_types = dict(
            self.env["fnx.inventory.adjustment"]
            ._fields["adjustment_type"]
            ._description_selection(self.env)
        )
        row = header_row + 1
        for adjustment in adjustments:
            warehouse = self._get_warehouse(adjustment.origin_location_id)
            time_value = ""
            if adjustment.create_date:
                time_value = fields.Datetime.context_timestamp(
                    self, adjustment.create_date
                ).strftime("%H:%M:%S")
            for line in adjustment.line_ids:
                values = self._get_adjustment_export_values(
                    adjustment,
                    line,
                    warehouse,
                    time_value,
                    operation_types,
                    show_lot_column,
                )
                suffix = "_band" if (row - header_row) % 2 == 0 else ""
                for column, value in enumerate(values):
                    if value is None:
                        value = ""
                    format_ = formats[column_kinds[column] + suffix]
                    worksheet.write(row, column, value, format_)
                row += 1
        return row

    def action_export_xlsx(self):
        self.ensure_one()
        if self.date_from > self.date_to:
            raise UserError(_("The start date must be before the end date."))

        adjustments = self.env["fnx.inventory.adjustment"].search(
            [
                ("date", ">=", self.date_from),
                ("date", "<=", self.date_to),
                ("state", "=", "done"),
            ],
            order="date, id",
        )
        lines = adjustments.mapped("line_ids")
        show_lot_column = any(line.product_id.tracking == "lot" for line in lines)
        output = io.BytesIO()
        workbook = xlsxwriter.Workbook(output, {"in_memory": True})
        worksheet = workbook.add_worksheet("Inventory Adjustments")
        header_format = workbook.add_format(
            {
                "bold": True,
                "text_wrap": True,
                "valign": "vcenter",
                "align": "center",
                "border": 1,
                "bg_color": "#D9E1F2",
            }
        )
        base_formats = {
            "text": {"border": 1, "valign": "vcenter", "text_wrap": True},
            "number": {
                "border": 1,
                "valign": "vcenter",
                "num_format": "#,##0.00;[Red]-#,##0.00",
            },
            "date": {
                "border": 1,
                "valign": "vcenter",
                "align": "center",
                "num_format": "dd/mm/yyyy",
            },
        }
        formats = {}
        for kind, base in base_formats.items():
            formats[kind] = workbook.add_format(base)
            formats[kind + "_band"] = workbook.add_format(
                dict(base, bg_color="#F2F2F2")
            )
        headers = [
            _("Date"),
            _("Time"),
            _("Product Code"),
            _("Description"),
            _("Old Qty"),
            _("Quantity"),
            _("Qty Variation"),
            _("Direction"),
            _("Cost"),
            _("Cost Variation"),
            _("Warehouse"),
            _("Operation Type"),
            _("Reason"),
            _("Responsible"),
            _("Created By"),
            _("Accounting Entry"),
            _("Notes"),
            _("Terms and Conditions"),
        ]

        column_kinds = [
            "date",
            "text",
            "text",
            "text",
            "number",
            "number",
            "number",
            "text",
            "number",
            "number",
            "text",
            "text",
            "text",
            "text",
            "text",
            "text",
            "text",
            "text",
        ]
        if show_lot_column:
            headers.insert(4, _("Lot"))
            column_kinds.insert(4, "text")
        num_cols = len(headers)
        title_format = workbook.add_format(
            {
                "bold": True,
                "font_size": 14,
                "font_color": "#1F4E78",
                "align": "center",
                "valign": "vcenter",
                "border": 1,
                "bg_color": "#DDEBF7",
            }
        )
        label_format = workbook.add_format(
            {"bold": True, "border": 1, "valign": "vcenter"}
        )
        value_format = workbook.add_format({"border": 1, "valign": "vcenter"})
        signature_format = workbook.add_format({"bold": True, "valign": "bottom"})
        signature_line_format = workbook.add_format({"bottom": 1})

        # Row 0: merged title. Rows 2-3: report period. Row 5: table header.
        worksheet.hide_gridlines(2)
        worksheet.set_row(0, 30)
        worksheet.merge_range(
            0, 0, 0, num_cols - 1, _("Inventory Adjustments"), title_format
        )
        worksheet.write(2, 0, _("Date From:"), label_format)
        worksheet.write(2, 1, fields.Date.to_string(self.date_from), value_format)
        worksheet.write(3, 0, _("Date To:"), label_format)
        worksheet.write(3, 1, fields.Date.to_string(self.date_to), value_format)

        header_row = 5
        worksheet.set_row(header_row, 30)
        for column, header in enumerate(headers):
            worksheet.write(header_row, column, header, header_format)

        row = self._write_adjustment_export_rows(
            worksheet,
            adjustments,
            show_lot_column,
            column_kinds,
            formats,
            header_row,
        )

        # Signature footer
        last_data_row = max(row - 1, header_row)
        signature_row = row + 2
        signature_blocks = [
            (_("Prepared By"), 0, num_cols // 3 - 1),
            (_("Reviewed By"), num_cols // 3, 2 * (num_cols // 3) - 1),
            (_("Approved By"), 2 * (num_cols // 3), num_cols - 1),
        ]
        for label, start_col, end_col in signature_blocks:
            worksheet.write(signature_row, start_col, label, signature_format)
            worksheet.merge_range(
                signature_row + 1,
                start_col,
                signature_row + 1,
                end_col,
                "",
                signature_line_format,
            )

        worksheet.freeze_panes(header_row + 1, 0)
        worksheet.autofilter(header_row, 0, last_data_row, num_cols - 1)
        worksheet.set_column(0, 1, 14)
        worksheet.set_column(2, 2, 18)
        worksheet.set_column(3, 3, 28)
        worksheet.set_column(4, num_cols - 1, 20)
        worksheet.set_landscape()
        worksheet.set_paper(9)
        worksheet.fit_to_pages(1, 0)
        worksheet.repeat_rows(header_row)
        worksheet.set_margins(left=0.4, right=0.4, top=0.6, bottom=0.6)
        worksheet.set_footer("&L&D&R" + _("Page") + " &P / &N")
        workbook.close()

        attachment = self.env["ir.attachment"].create(
            {
                "name": "reporte_ajustes_inventario.xlsx",
                "type": "binary",
                "datas": base64.b64encode(output.getvalue()),
                "res_model": self._name,
                "res_id": self.id,
                "mimetype": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            }
        )
        return {
            "type": "ir.actions.act_url",
            "url": f"/web/content/{attachment.id}?download=true",
            "target": "self",
        }
