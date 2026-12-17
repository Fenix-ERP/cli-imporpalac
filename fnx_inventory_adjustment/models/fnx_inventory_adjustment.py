import base64
import io
import unicodedata

import openpyxl
import xlsxwriter

from odoo import Command, _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import float_compare, float_is_zero


class FnxInventoryAdjustment(models.Model):
    _name = "fnx.inventory.adjustment"
    _description = "FnxInventoryAdjustment"
    _inherit = ["mail.thread", "mail.activity.mixin"]

    name = fields.Char(
        string="Reference",
        required=True,
        copy=False,
        readonly=True,
        default="/",
        tracking=True,
    )

    company_id = fields.Many2one(
        "res.company",
        default=lambda self: self.env.company.id,
    )

    date = fields.Date(
        default=lambda self: fields.Date.context_today(self),
        required=True,
        tracking=True,
    )

    excel_file = fields.Binary(
        help="Optional when the adjustment lines are entered manually. "
        "Required only to import the template.",
    )

    excel_filename = fields.Char()

    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("confirmed", "Confirmed"),
            ("done", "Done"),
            ("cancel", "Cancel"),
        ],
        default="draft",
        tracking=True,
    )

    adjustment_type = fields.Selection(
        [
            ("cost", "Adjust Global Cost"),
            ("qty", "Adjust Quantity"),
            ("cost_qty", "Adjust Quantity and Cost"),
        ],
        default="cost",
        required=True,
        tracking=True,
    )

    reason_id = fields.Many2one(
        "fnx.adjustment.reason",
        required=True,
        tracking=True,
    )

    origin_location_id = fields.Many2one(
        "stock.location",
        tracking=True,
        domain=[
            (
                "usage",
                "in",
                [
                    "internal",
                ],
            )
        ],
    )

    warehouse_id = fields.Many2one(
        "stock.warehouse",
        related="origin_location_id.warehouse_id",
    )

    notes = fields.Text()
    terms_and_conditions = fields.Text()

    user_id = fields.Many2one(
        "res.users",
        default=lambda self: self.env.user.id,
        string="Responsible",
        required=True,
        tracking=True,
    )

    line_ids = fields.One2many(
        "fnx.inventory.adjustment.line",
        "adjustment_id",
    )

    # Kept for backward compatibility. Quantity and cost adjustments now use
    # the account configured on the company.
    account_id = fields.Many2one(
        "account.account",
        tracking=True,
    )

    # pickings for cost_qty adjustment_type
    picking_ids = fields.Many2many("stock.picking")

    account_move_ids = fields.Many2many(
        "account.move",
        string="Accounting Entries",
        copy=False,
    )

    def action_open_pickings(self):
        self.ensure_one()
        action = {
            "name": _("Adjustment Pickings"),
            "type": "ir.actions.act_window",
            "res_model": "stock.picking",
            "view_mode": "tree,form",
            "domain": [("id", "in", self.picking_ids.ids)],
        }
        return action

    @api.constrains("adjustment_type", "origin_location_id", "company_id")
    def _check_origin_location_id(self):
        for record in self:
            if record.adjustment_type not in ("qty", "cost_qty"):
                continue
            if not record.origin_location_id:
                raise ValidationError(
                    _("The origin location is required for quantity adjustments.")
                )
            if record.origin_location_id.usage != "internal":
                raise ValidationError(
                    _(
                        "The origin location '%(location)s' must be an internal "
                        "location.",
                        location=record.origin_location_id.display_name,
                    )
                )
            if (
                record.origin_location_id.company_id
                and record.origin_location_id.company_id != record.company_id
            ):
                raise ValidationError(
                    _(
                        "The origin location '%(location)s' must belong to the "
                        "same company as the adjustment.",
                        location=record.origin_location_id.display_name,
                    )
                )

    def _validate_lines(self, for_processing=False):
        """Validate the adjustment lines for confirmation or processing.

        The same checks apply to the template import and to the manual edition
        of the lines, so both flows behave consistently.
        """
        self.ensure_one()
        if not self.line_ids:
            raise ValidationError(
                _("Add at least one adjustment line before continuing.")
            )

        errors = []
        seen_products = set()
        qty_adjustment = self.adjustment_type in ("qty", "cost_qty")
        cost_adjustment = self.adjustment_type in ("cost", "cost_qty")
        company = self.company_id
        for line in self.line_ids:
            product = line.product_id
            label = product.display_name or _("New line")
            if line.lot_id:
                label = "%s (%s)" % (label, line.lot_id.name)
            seen_key = (product.id, line.lot_id.id)
            if seen_key in seen_products:
                errors.append(
                    _(
                        "The product '%(product)s' is already included in the "
                        "adjustment.",
                        product=label,
                    )
                )
            seen_products.add(seen_key)

            if line.new_qty < 0:
                errors.append(
                    _(
                        "The new quantity of product '%(product)s' cannot be "
                        "negative.",
                        product=label,
                    )
                )
            if line.real_cost < 0:
                errors.append(
                    _(
                        "The new cost of product '%(product)s' cannot be negative.",
                        product=label,
                    )
                )
            if product.company_id and product.company_id != company:
                errors.append(
                    _(
                        "Product '%(product)s' belongs to another company than "
                        "the adjustment.",
                        product=label,
                    )
                )

            if company.fnx_inventory_adjustment_account_mode == "product_category":
                try:
                    line._get_inventory_adjustment_account(is_gain=True)
                except UserError as error:
                    errors.append(str(error))

            qty_var = line.new_qty - line.system_qty
            if qty_adjustment and not float_is_zero(
                qty_var, precision_rounding=product.uom_id.rounding
            ):
                if product.tracking == "serial":
                    errors.append(
                        _(
                            "Product '%(product)s' is tracked by serial "
                            "number. Adjust its quantity from Inventory > "
                            "Operations > Physical Inventory.",
                            product=label,
                        )
                    )
                elif product.tracking == "lot" and not line.lot_id:
                    errors.append(
                        _(
                            "Product '%(product)s' is tracked by lot. "
                            "Select a lot for the line or add the 'Lot' "
                            "column in the Excel template.",
                            product=label,
                        )
                    )

            if not for_processing or not cost_adjustment:
                continue
            if (
                self.adjustment_type == "cost"
                and product.categ_id.property_cost_method == "standard"
            ):
                errors.append(
                    _(
                        "Product '%(product)s' uses the standard cost method "
                        "and cannot be revalued.",
                        product=label,
                    )
                )
                continue
            if (
                self.adjustment_type == "cost"
                and float_compare(
                    product.sudo().with_company(company).quantity_svl,
                    0.0,
                    precision_rounding=product.uom_id.rounding,
                )
                <= 0
            ):
                errors.append(
                    _(
                        "Product '%(product)s' has no stock in company "
                        "'%(company)s', so its cost cannot be adjusted.",
                        product=label,
                        company=company.display_name,
                    )
                )

        if errors:
            raise ValidationError("\n".join(errors))

    def export_template(self):
        self.ensure_one()
        option_map = {
            "qty": {
                "value": "qty",
                "label": _("Quantity"),
            },
            "cost": {
                "value": "cost",
                "label": _("Cost"),
            },
        }
        for record in self:
            try:
                output = io.BytesIO()
                workbook = xlsxwriter.Workbook(
                    output,
                    {
                        "in_memory": True,
                    },
                )
                worksheet = workbook.add_worksheet("Template")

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
                text_format = workbook.add_format(
                    {
                        "valign": "vcenter",
                        "align": "left",
                        "border": 1,
                    }
                )
                number_format = workbook.add_format(
                    {
                        "valign": "vcenter",
                        "align": "right",
                        "border": 1,
                        "num_format": "#,##0.00",
                    }
                )
                header = [
                    _("Product Code"),
                ]
                if record.line_ids:
                    header.append(
                        _("System Qty (Dont Fill)"),
                    )
                header.append(
                    _("New Qty"),
                )
                if record.line_ids:
                    header.append(
                        _("ACtual Cost (Dont Fill)"),
                    )

                header.append(
                    _("New Cost"),
                )
                header.append(
                    _("Lot (tracked products only)"),
                )
                header.append(
                    _("Adjustment Type"),
                )

                technical_fields = (
                    [
                        "product_code",
                        "system_qty",
                        "new_qty",
                        "system_cost",
                        "real_cost",
                        "lot_name",
                    ]
                    if record.line_ids
                    else ["product_code", "new_qty", "real_cost", "lot_name"]
                )
                for col_num, tech_field in enumerate(technical_fields):
                    worksheet.write(1, col_num, tech_field, text_format)

                for col_num, header in enumerate(header):
                    worksheet.write(0, col_num, header, header_format)

                worksheet.set_column(0, 6, 25)

                options_list = [str(opt["label"]) for opt in option_map.values()]
                max_row = max(1000, len(record.line_ids) + 100)
                col_validation = 6 if record.line_ids else 4
                worksheet.data_validation(
                    2,
                    col_validation,
                    max_row,
                    col_validation,
                    {
                        "validate": "list",
                        "source": options_list,
                        "input_title": _("Adjustment Type"),
                        "input_message": _("Select an option"),
                        "error_title": _("No valid value"),
                        "error_message": _("Select an option in the list %s")
                        % ", ".join(options_list),
                    },
                )

                row = 2
                for line in record.line_ids:
                    code = line.product_id.default_code or line.product_id.name or ""
                    worksheet.write(row, 0, code, text_format)
                    (
                        worksheet.write(row, 1, line.system_qty, number_format)
                        if record.line_ids
                        else None
                    )
                    worksheet.write(
                        row, 2 if record.line_ids else 1, line.new_qty, number_format
                    )
                    (
                        worksheet.write(row, 3, line.system_cost, number_format)
                        if record.line_ids
                        else None
                    )
                    worksheet.write(
                        row, 4 if record.line_ids else 3, line.real_cost, number_format
                    )
                    worksheet.write(
                        row,
                        5 if record.line_ids else 3,
                        line.lot_id.name or "",
                        text_format,
                    )
                    row += 1

                workbook.close()
                file_data = base64.b64encode(output.getvalue())
                output.close()

                attachment = self.env["ir.attachment"].create(
                    {
                        "name": "plantilla_ajuste_inventario.xlsx",
                        "type": "binary",
                        "datas": file_data,
                        "res_model": record._name,
                        "res_id": record.id if isinstance(record.id, int) else 0,
                        "mimetype": (
                            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
                        ),
                    }
                )

                return {
                    "type": "ir.actions.act_url",
                    "url": f"/web/content/{attachment.id}?download=true",
                    "target": "self",
                }
            except Exception as e:
                record.env.user.notify_danger(_("Error: %s") % str(e))

    _TECHNICAL_HEADERS = {
        "product_code",
        "system_qty",
        "new_qty",
        "system_cost",
        "real_cost",
        "lot_name",
        "lot",
        "adjustment_type",
    }

    @staticmethod
    def _normalize_header(value):
        if value is None:
            return ""
        text = unicodedata.normalize("NFKD", str(value))
        text = "".join(char for char in text if not unicodedata.combining(char))
        text = text.strip().lower().replace("_", " ").replace("-", " ")
        return " ".join(text.split())

    def _find_template_header(self, worksheet):
        """Return the technical header row and the column index of every field.

        The generated template keeps a hidden technical row with the field
        names (``product_code``, ``new_qty``, ``real_cost``, ...). That row must
        not be removed, so it is the only one used to locate the columns.
        """
        max_row = max(1, min(worksheet.max_row or 1, 10))
        for row_number, row in enumerate(
            worksheet.iter_rows(min_row=1, max_row=max_row, values_only=True),
            start=1,
        ):
            columns = {}
            for column_index, value in enumerate(row):
                if value is None:
                    continue
                field_name = str(value).strip()
                if field_name in self._TECHNICAL_HEADERS:
                    columns[field_name] = column_index
            if "product_code" in columns and (
                "new_qty" in columns or "real_cost" in columns
            ):
                return row_number, columns

        raise UserError(
            _(
                "The file does not contain the technical header row. Download "
                "the template again and do not delete the row that contains "
                "'product_code', 'new_qty' and 'real_cost'."
            )
        )

    def _get_row_type_values(self):
        return {
            "qty": "qty",
            "quantity": "qty",
            self._normalize_header(_("Quantity")): "qty",
            "cantidad": "qty",
            "cost": "cost",
            self._normalize_header(_("Cost")): "cost",
            "costo": "cost",
        }

    @staticmethod
    def _clean_product_code(value):
        if value is None:
            return ""
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        return str(value).strip()

    def _parse_float(self, value, row_number, field_label):
        if value is None:
            return None
        if isinstance(value, bool):
            raise UserError(
                _(
                    "Row %(row)s: '%(value)s' is not a valid number for "
                    "'%(field)s'.",
                    row=row_number,
                    value=value,
                    field=field_label,
                )
            )
        if isinstance(value, (int, float)):
            return float(value)

        text = str(value).replace("\u00a0", "").strip()
        if not text:
            return None
        text = text.replace(" ", "")
        if "," in text and "." in text:
            if text.rfind(",") > text.rfind("."):
                text = text.replace(".", "").replace(",", ".")
            else:
                text = text.replace(",", "")
        elif "," in text:
            text = text.replace(".", "").replace(",", ".")
        try:
            return float(text)
        except (TypeError, ValueError):
            raise UserError(
                _(
                    "Row %(row)s: '%(value)s' is not a valid number for "
                    "'%(field)s'.",
                    row=row_number,
                    value=value,
                    field=field_label,
                )
            ) from None

    @staticmethod
    def _get_row_value(row, columns, field_name):
        column = columns.get(field_name)
        if column is None or column >= len(row):
            return None
        return row[column]

    def _parse_excel_row(self, row, row_number, columns, row_types):
        errors = []
        code = self._clean_product_code(
            self._get_row_value(row, columns, "product_code")
        )
        if not code:
            return None, [
                _("Row %(row)s: the product code is required.", row=row_number)
            ]

        if "adjustment_type" in columns:
            raw_row_type = self._get_row_value(row, columns, "adjustment_type")
            row_type = self._normalize_header(raw_row_type)
            row_type_code = row_types.get(row_type)
            if row_type and not row_type_code:
                errors.append(
                    _(
                        "Row %(row)s: '%(value)s' is not a valid adjustment type.",
                        row=row_number,
                        value=raw_row_type,
                    )
                )
            elif (
                row_type_code
                and self.adjustment_type in ("qty", "cost")
                and row_type_code != self.adjustment_type
            ):
                errors.append(
                    _(
                        "Row %(row)s: the adjustment type '%(row_type)s' does "
                        "not match the adjustment type '%(adjustment_type)s'.",
                        row=row_number,
                        row_type=raw_row_type,
                        adjustment_type=dict(
                            self._fields["adjustment_type"]._description_selection(
                                self.env
                            )
                        ).get(self.adjustment_type, self.adjustment_type),
                    )
                )

        new_qty = None
        real_cost = None
        try:
            if self.adjustment_type in ("qty", "cost_qty"):
                new_qty = self._parse_float(
                    self._get_row_value(row, columns, "new_qty"),
                    row_number,
                    _("New Qty"),
                )
            if self.adjustment_type in ("cost", "cost_qty"):
                real_cost = self._parse_float(
                    self._get_row_value(row, columns, "real_cost"),
                    row_number,
                    _("New Cost"),
                )
        except UserError as error:
            return None, errors + [str(error)]

        if self.adjustment_type in ("qty", "cost_qty") and new_qty is None:
            errors.append(
                _(
                    "Row %(row)s: 'New Qty' is required for a quantity adjustment.",
                    row=row_number,
                )
            )
        if self.adjustment_type in ("cost", "cost_qty") and real_cost is None:
            errors.append(
                _(
                    "Row %(row)s: 'New Cost' is required for a cost adjustment.",
                    row=row_number,
                )
            )
        if new_qty is not None and new_qty < 0:
            errors.append(
                _(
                    "Row %(row)s: the new quantity cannot be negative.",
                    row=row_number,
                )
            )
        if real_cost is not None and real_cost < 0:
            errors.append(
                _(
                    "Row %(row)s: the new cost cannot be negative.",
                    row=row_number,
                )
            )
        raw_lot = self._get_row_value(row, columns, "lot_name")
        if raw_lot in (None, ""):
            raw_lot = self._get_row_value(row, columns, "lot")
        lot_name = self._clean_product_code(raw_lot) or None
        return {
            "row": row_number,
            "code": code,
            "new_qty": new_qty,
            "real_cost": real_cost,
            "lot_name": lot_name,
        }, errors

    def _read_excel_file(self, excel_file):
        try:
            file_data = base64.b64decode(excel_file)
            workbook = openpyxl.load_workbook(io.BytesIO(file_data), data_only=True)
        except Exception as error:
            raise UserError(_("The Excel file could not be read: %s", error)) from error

        worksheet = workbook.active
        if worksheet is None:
            raise UserError(_("The Excel file does not contain any worksheet."))

        header_row, columns = self._find_template_header(worksheet)
        row_types = self._get_row_type_values()
        result = []
        errors = []
        seen_codes = {}

        for row_number, row in enumerate(
            worksheet.iter_rows(min_row=header_row + 1, values_only=True),
            start=header_row + 1,
        ):
            row_values = [value for value in row if value not in (None, "")]
            if not row_values:
                continue

            row_data, row_errors = self._parse_excel_row(
                row, row_number, columns, row_types
            )
            errors.extend(row_errors)
            if not row_data:
                continue

            code = row_data["code"]
            seen_key = (code, row_data.get("lot_name") or "")
            if seen_key in seen_codes:
                errors.append(
                    _(
                        "Row %(row)s: the product code '%(code)s' is duplicated "
                        "(first found in row %(first_row)s).",
                        row=row_number,
                        code=code,
                        first_row=seen_codes[seen_key],
                    )
                )
                continue
            seen_codes[seen_key] = row_number
            result.append(row_data)

        workbook.close()
        if errors:
            raise UserError(
                _("The file contains the following errors:")
                + "\n\n"
                + "\n".join("- %s" % error for error in errors)
            )
        return result

    def _find_import_product(self, row, products_by_code, errors):
        matches = products_by_code.get(row["code"], [])
        if not matches:
            errors.append(
                _(
                    "Row %(row)s: no product was found with the code " "'%(code)s'.",
                    row=row["row"],
                    code=row["code"],
                )
            )
            return None
        if len(matches) > 1:
            errors.append(
                _(
                    "Row %(row)s: the product code '%(code)s' matches more "
                    "than one product (%(products)s).",
                    row=row["row"],
                    code=row["code"],
                    products=", ".join(product.display_name for product in matches),
                )
            )
            return None
        return matches[0]

    def _validate_import_product(self, product, row, errors):
        if not product.active:
            errors.append(
                _(
                    "Row %(row)s: the product '%(product)s' is archived.",
                    row=row["row"],
                    product=product.display_name,
                )
            )
        elif product.type != "product":
            errors.append(
                _(
                    "Row %(row)s: the product '%(product)s' is not a "
                    "storable product.",
                    row=row["row"],
                    product=product.display_name,
                )
            )
        elif product.company_id and product.company_id != self.company_id:
            errors.append(
                _(
                    "Row %(row)s: the product '%(product)s' belongs to "
                    "another company.",
                    row=row["row"],
                    product=product.display_name,
                )
            )

    def _validate_import_lot(
        self, product, row, qty_adjustment, lot_cache, lots_by_row, errors
    ):
        lot_name = row.get("lot_name")
        if product.tracking == "serial" and qty_adjustment:
            errors.append(
                _(
                    "Row %(row)s: the product '%(product)s' is tracked "
                    "by serial number. Adjust its quantity from "
                    "Inventory > Operations > Physical Inventory.",
                    row=row["row"],
                    product=product.display_name,
                )
            )
            return
        if lot_name and product.tracking != "lot":
            errors.append(
                _(
                    "Row %(row)s: lot '%(lot)s' was provided but the "
                    "product '%(product)s' is not tracked by lot.",
                    row=row["row"],
                    lot=lot_name,
                    product=product.display_name,
                )
            )
            return
        if product.tracking == "lot" and qty_adjustment and not lot_name:
            errors.append(
                _(
                    "Row %(row)s: the lot is required for product "
                    "'%(product)s' because it is tracked by lot.",
                    row=row["row"],
                    product=product.display_name,
                )
            )
            return
        if not lot_name:
            return

        cache_key = (product.id, lot_name)
        if cache_key not in lot_cache:
            lot_cache[cache_key] = self.env["stock.lot"].search(
                [
                    ("product_id", "=", product.id),
                    ("name", "=", lot_name),
                ],
                limit=1,
            )
        lot = lot_cache[cache_key]
        if not lot:
            errors.append(
                _(
                    "Row %(row)s: no lot '%(lot)s' was found for "
                    "product '%(product)s'.",
                    row=row["row"],
                    lot=lot_name,
                    product=product.display_name,
                )
            )
        else:
            lots_by_row[row["row"]] = lot

    def _get_existing_import_lines(self, errors):
        existing_by_product = {}
        for line in self.line_ids:
            existing_key = (line.product_id.id, line.lot_id.id)
            if existing_key in existing_by_product:
                label = line.product_id.display_name
                if line.lot_id:
                    label = "%s (%s)" % (label, line.lot_id.name)
                errors.append(
                    _(
                        "The product '%(product)s' has more than one line in the "
                        "adjustment. Remove the duplicated lines before "
                        "importing.",
                        product=label,
                    )
                )
            existing_by_product[existing_key] = line
        return existing_by_product

    def _raise_import_errors(self, errors):
        if errors:
            raise UserError(
                _("The file contains the following errors:")
                + "\n\n"
                + "\n".join("- %s" % error for error in errors)
            )

    def _build_import_line_commands(
        self, excel_data_list, products_by_code, lots_by_row, existing_by_product
    ):
        line_commands = []
        for row in excel_data_list:
            product = products_by_code[row["code"]][0]
            values = {}
            if self.adjustment_type in ("qty", "cost_qty"):
                values["new_qty"] = row["new_qty"]
            if self.adjustment_type in ("cost", "cost_qty"):
                values["real_cost"] = row["real_cost"]

            lot = lots_by_row.get(row["row"])
            if lot:
                values["lot_id"] = lot.id

            line = existing_by_product.get((product.id, lot.id if lot else False))
            if line:
                line_commands.append(Command.update(line.id, values))
            else:
                line_commands.append(
                    Command.create({"product_id": product.id, **values})
                )
        return line_commands

    def _prepare_line_commands(self, excel_data_list):
        codes = [row["code"] for row in excel_data_list]
        products = (
            self.env["product.product"]
            .with_context(active_test=False)
            .search([("default_code", "in", codes)])
        )
        products_by_code = {}
        for product in products:
            products_by_code.setdefault(product.default_code, []).append(product)

        errors = []
        lots_by_row = {}
        lot_cache = {}
        qty_adjustment = self.adjustment_type in ("qty", "cost_qty")
        for row in excel_data_list:
            product = self._find_import_product(row, products_by_code, errors)
            if not product:
                continue
            self._validate_import_product(product, row, errors)
            self._validate_import_lot(
                product, row, qty_adjustment, lot_cache, lots_by_row, errors
            )

        existing_by_product = self._get_existing_import_lines(errors)
        self._raise_import_errors(errors)
        return self._build_import_line_commands(
            excel_data_list, products_by_code, lots_by_row, existing_by_product
        )

    def import_template(self):
        for record in self:
            if record.state != "draft":
                raise UserError(
                    _(
                        "Lines can only be imported while the adjustment is in "
                        "draft state."
                    )
                )
            if not record.excel_file:
                raise UserError(
                    _(
                        "Upload an Excel file in the 'Excel File' field before "
                        "importing, or enter the lines manually."
                    )
                )

            excel_data = record._read_excel_file(record.excel_file)
            if not excel_data:
                raise UserError(
                    _("The file does not contain any product row to import.")
                )

            line_commands = record._prepare_line_commands(excel_data)
            record.write({"line_ids": line_commands})
            record._validate_lines()
            record.env.user.notify_success(
                _(
                    "%(count)s line(s) imported successfully.",
                    count=len(excel_data),
                ),
                title=_("Success"),
            )

    def action_confirm(self):
        code_map = {
            "cost": "fnx.cost.inventory.adjustment.sequence",
            "qty": "fnx.qty.inventory.adjustment.sequence",
            "cost_qty": "fnx.qty.cost.inventory.adjustment.sequence",
        }
        for record in self:
            if record.state != "draft":
                raise UserError(_("Only adjustments in draft state can be confirmed."))
            record._validate_lines()

            if record.name == "/":
                record.name = (
                    self.env["ir.sequence"].next_by_code(
                        code_map.get(record.adjustment_type),
                    )
                    or "/"
                )

            record.write(dict(state="confirmed"))

    def action_cancel(self):
        for record in self:
            if record.state == "done":
                raise UserError(_("A processed adjustment cannot be cancelled."))
            record.write(
                dict(
                    state="cancel",
                ),
            )

    def action_process(self):
        for record in self:
            if record.state != "confirmed":
                raise UserError(_("Only confirmed adjustments can be processed."))
            record._validate_lines(for_processing=True)
            lines = record.line_ids

            # Qty Process
            if record.adjustment_type == "qty":
                lines._process_qty()

            # Cost Process
            elif record.adjustment_type == "cost":
                lines._process_cost()

            # Qty and Cost Process
            elif record.adjustment_type == "cost_qty":
                lines._process_qty_cost()

            else:
                raise UserError(
                    _("The adjustment type '%s' is not supported.")
                    % record.adjustment_type
                )

            record.write(
                dict(
                    state="done",
                ),
            )
            record.env.user.notify_success(
                _("Adjustment processed successfully."),
                title=_("Success"),
            )


class FnxInventoryAdjustmentLine(models.Model):
    _name = "fnx.inventory.adjustment.line"
    _description = "FnxInventoryAdjustmentLine"

    _BUSINESS_FIELDS = {
        "product_id",
        "lot_id",
        "new_qty",
        "real_cost",
        "adjustment_id",
    }

    stock_quant_id = fields.Many2one(
        "stock.quant",
    )

    adjustment_id = fields.Many2one(
        "fnx.inventory.adjustment",
        required=True,
        ondelete="cascade",
        index=True,
    )

    stock_move_ids = fields.Many2many(
        "stock.move",
        string="Stock Moves",
        copy=False,
    )

    account_move_ids = fields.Many2many(
        "account.move",
        string="Accounting Entries",
        copy=False,
    )

    product_id = fields.Many2one(
        "product.product",
        required=True,
    )

    lot_id = fields.Many2one(
        "stock.lot",
        string="Lot",
        domain="[('product_id', '=', product_id.id)]",
        index=True,
    )

    # The web client cannot evaluate `product_id.tracking`, so the views
    # use this related field to show/hide `lot_id`.
    product_tracking = fields.Selection(
        related="product_id.tracking",
        readonly=True,
    )

    currency_id = fields.Many2one(
        "res.currency",
        related="product_id.currency_id",
    )

    system_qty = fields.Float(
        compute="_compute_system_qty",
        store=True,
    )

    new_qty = fields.Float()

    qty_var = fields.Float(
        compute="_compute_qty_var",
        store=True,
    )

    product_uom_id = fields.Many2one(
        "uom.uom",
        related="product_id.uom_id",
    )

    system_cost = fields.Float(
        compute="_compute_system_cost",
        store=True,
    )

    real_cost = fields.Float()

    parent_state = fields.Selection(
        related="adjustment_id.state",
    )

    @api.model_create_multi
    def create(self, vals_list):
        for values in vals_list:
            adjustment = self.env["fnx.inventory.adjustment"].browse(
                values.get("adjustment_id")
            )
            if adjustment and adjustment.state != "draft":
                raise UserError(
                    _(
                        "Lines can only be added while the adjustment is in draft "
                        "state."
                    )
                )
        return super().create(vals_list)

    def write(self, vals):
        if self._BUSINESS_FIELDS.intersection(vals):
            for line in self:
                if line.adjustment_id.state != "draft":
                    raise UserError(
                        _(
                            "Lines can only be modified while the adjustment "
                            "is in draft state."
                        )
                    )
        return super().write(vals)

    def unlink(self):
        for line in self:
            if line.adjustment_id.state != "draft":
                raise UserError(
                    _(
                        "Lines can only be deleted while the adjustment is in "
                        "draft state."
                    )
                )
        return super().unlink()

    @api.constrains("product_id", "lot_id", "adjustment_id", "new_qty", "real_cost")
    def _check_line_values(self):
        for line in self:
            product = line.product_id
            label = product.display_name or _("New line")
            if line.new_qty < 0:
                raise ValidationError(
                    _(
                        "The new quantity of product '%(product)s' cannot be "
                        "negative.",
                        product=label,
                    )
                )
            if line.real_cost < 0:
                raise ValidationError(
                    _(
                        "The new cost of product '%(product)s' cannot be negative.",
                        product=label,
                    )
                )
            if not product:
                continue
            if product.type != "product":
                raise ValidationError(
                    _(
                        "Product '%(product)s' must be a storable product.",
                        product=label,
                    )
                )
            adjustment = line.adjustment_id
            if not adjustment:
                continue
            if product.company_id and product.company_id != adjustment.company_id:
                raise ValidationError(
                    _(
                        "Product '%(product)s' belongs to another company than "
                        "the adjustment.",
                        product=label,
                    )
                )
            if line.lot_id and line.lot_id.product_id != product:
                raise ValidationError(
                    _(
                        "Lot '%(lot)s' does not belong to product '%(product)s'.",
                        lot=line.lot_id.name,
                        product=label,
                    )
                )
            if (
                product.tracking == "lot"
                and adjustment.adjustment_type in ("qty", "cost_qty")
                and not line.lot_id
            ):
                raise ValidationError(
                    _(
                        "Select a lot for tracked product '%(product)s' "
                        "before adjusting its quantity.",
                        product=label,
                    )
                )
            duplicated = adjustment.line_ids.filtered(
                lambda other: other != line
                and other.product_id == product
                and other.lot_id == line.lot_id
            )
            if duplicated:
                raise ValidationError(
                    _(
                        "The product '%(product)s' is already included in the "
                        "adjustment.",
                        product=label,
                    )
                )

    @api.onchange("product_id", "lot_id", "adjustment_id")
    def _onchange_product_id(self):
        if not self.product_id:
            return
        if self.product_id.tracking != "lot":
            self.lot_id = False
        # Start from the current values so a line created manually does not
        # empty the stock or the cost by accident.
        self.new_qty = self.system_qty
        self.real_cost = self.system_cost

    @api.depends("new_qty", "system_qty")
    def _compute_qty_var(self):
        for record in self:
            record.qty_var = record.new_qty - record.system_qty

    @api.depends("product_id", "adjustment_id.company_id")
    def _compute_system_cost(self):
        for record in self:
            if not record.product_id:
                record.system_cost = 0.0
                continue
            company = record.adjustment_id.company_id or self.env.company
            product = record.product_id.with_company(company)
            record.system_cost = product.standard_price

    @api.depends(
        "product_id",
        "lot_id",
        "adjustment_id.origin_location_id",
        "adjustment_id.company_id",
    )
    def _compute_system_qty(self):
        for record in self:
            location = record.adjustment_id.origin_location_id
            if not location:
                record.system_qty = 0.0
                continue
            quant = self.env["stock.quant"].search(
                [
                    ("product_id", "=", record.product_id.id),
                    ("location_id", "=", location.id),
                    ("lot_id", "=", record.lot_id.id),
                    "|",
                    ("company_id", "=", record.adjustment_id.company_id.id),
                    ("company_id", "=", False),
                ],
            )
            record.system_qty = sum(quant.mapped("quantity"))

    def _get_inventory_quant(self):
        """Return the single quant to adjust for this line, if it exists."""
        self.ensure_one()
        location = self.adjustment_id.origin_location_id
        quants = self.env["stock.quant"].search(
            [
                ("product_id", "=", self.product_id.id),
                ("location_id", "=", location.id),
                ("lot_id", "=", self.lot_id.id),
                "|",
                ("company_id", "=", self.adjustment_id.company_id.id),
                ("company_id", "=", False),
            ]
        )
        if len(quants) > 1:
            raise UserError(
                _(
                    "Several stock quants were found for product '%(product)s' "
                    "in location '%(location)s'. Adjust this product from "
                    "Inventory > Operations > Physical Inventory.",
                    product=self.product_id.display_name,
                    location=location.display_name,
                )
            )
        return quants

    def _check_quantity_adjustment(self):
        self.ensure_one()
        if self.product_id.tracking == "serial":
            raise UserError(
                _(
                    "Product '%(product)s' is tracked by serial number. "
                    "Adjust its quantity from Inventory > Operations > Physical "
                    "Inventory.",
                    product=self.product_id.display_name,
                )
            )
        if self.product_id.tracking == "lot" and not self.lot_id:
            raise UserError(
                _(
                    "Select a lot for product '%(product)s' before "
                    "adjusting its quantity.",
                    product=self.product_id.display_name,
                )
            )
        if not self.adjustment_id.origin_location_id:
            raise UserError(
                _(
                    "Configure the origin location before adjusting the "
                    "quantity of product '%(product)s'.",
                    product=self.product_id.display_name,
                )
            )

    def _get_product_category_expense_account(self):
        self.ensure_one()
        company = self.adjustment_id.company_id
        category = self.product_id.categ_id.with_company(company)
        account = category.property_account_expense_categ_id
        if not account:
            raise UserError(
                _(
                    "Configure the 'Expense Account' on the product category "
                    "'%(category)s' before processing the adjustment of "
                    "product '%(product)s'.",
                    category=category.display_name,
                    product=self.product_id.display_name,
                )
            )
        if account.company_id != company:
            raise UserError(
                _(
                    "The expense account '%(account)s' of the product category "
                    "'%(category)s' must belong to the same company as the "
                    "adjustment.",
                    account=account.display_name,
                    category=category.display_name,
                )
            )
        if account.deprecated or account.account_type == "view":
            raise UserError(
                _(
                    "The expense account '%(account)s' of the product category "
                    "'%(category)s' is not available for inventory adjustments.",
                    account=account.display_name,
                    category=category.display_name,
                )
            )
        return account

    def _get_inventory_adjustment_account(self, is_gain):
        self.ensure_one()
        company = self.adjustment_id.company_id
        if company.fnx_inventory_adjustment_account_mode == "product_category":
            return self._get_product_category_expense_account()
        return company._get_inventory_adjustment_account(is_gain)

    def _process_qty(self):
        for line in self:
            qty_var = line.new_qty - line.system_qty
            if float_is_zero(qty_var, precision_rounding=line.product_uom_id.rounding):
                continue
            line._check_quantity_adjustment()

            account = line._get_inventory_adjustment_account(is_gain=qty_var > 0)

            inventory_name = _(
                "Inventory Adjustment %(adjustment)s - %(line)s - REASON: %(reason)s",
                adjustment=line.adjustment_id.name,
                line=line.new_qty,
                reason=(
                    line.adjustment_id.reason_id.name
                    if line.adjustment_id.reason_id
                    else ""
                ),
            )
            quant_context = {
                "inventory_mode": True,
                "inventory_name": inventory_name,
                "fnx_inventory_adjustment_counterpart_account_id": account.id,
            }
            StockQuant = self.env["stock.quant"].with_context(**quant_context)

            quant = line._get_inventory_quant()
            if quant:
                quant = quant.with_context(**quant_context)
                quant.inventory_quantity = line.new_qty
            else:
                quant = StockQuant.create(
                    {
                        "product_id": line.product_id.id,
                        "location_id": line.adjustment_id.origin_location_id.id,
                        "lot_id": line.lot_id.id,
                        "inventory_quantity": line.new_qty,
                    }
                )

            line.stock_quant_id = quant.id
            apply_result = quant.action_apply_inventory()
            if isinstance(apply_result, dict):
                raise UserError(
                    _(
                        "The inventory adjustment of product '%(product)s' "
                        "could not be applied because the stock quant is "
                        "outdated. Refresh the inventory and try again.",
                        product=line.product_id.display_name,
                    )
                )

            moves = self.env["stock.move"].search(
                [
                    ("name", "=like", inventory_name + "%"),
                    ("product_id", "=", line.product_id.id),
                    ("is_inventory", "=", True),
                ],
                order="id desc",
                limit=1,
            )
            account_moves = moves.mapped("account_move_ids") | moves.mapped(
                "stock_valuation_layer_ids.account_move_id"
            )
            if moves:
                line.stock_move_ids = [Command.set((line.stock_move_ids | moves).ids)]
            if account_moves:
                line.account_move_ids = [
                    Command.set((line.account_move_ids | account_moves).ids)
                ]
                line.adjustment_id.account_move_ids = [
                    Command.link(move.id) for move in account_moves
                ]

    def _process_cost(self):
        for line in self:
            line._revalue_cost(raise_if_no_stock=True)

    def _revalue_cost(self, raise_if_no_stock=False):
        self.ensure_one()
        diff = self.real_cost - self.system_cost
        account = self._get_inventory_adjustment_account(is_gain=diff >= 0)
        wizard = self.env["stock.valuation.layer.revaluation"].create(
            {
                "added_value": diff * self.sudo().product_id.qty_available,
                "reason": self.adjustment_id.reason_id.name,
                "date": self.adjustment_id.date,
                "account_id": account.id,
                "company_id": self.adjustment_id.company_id.id,
                "product_id": self.product_id.id,
            }
        )
        wizard.action_validate_revaluation()

    def _get_picking_branch_vals(self, dest_location):
        """Branch values for the picking created by a qty/cost adjustment.

        The neutral core knows no branch model; a bridge module for a
        specific branch base overrides this hook.
        """
        self.ensure_one()
        return {}

    def _process_qty_cost(self):
        for line in self:
            adj = line.adjustment_id
            dest_loc = adj.origin_location_id
            qty_var = line.new_qty - line.system_qty

            if not float_is_zero(
                qty_var, precision_rounding=line.product_uom_id.rounding
            ):
                line._check_quantity_adjustment()
                is_gain = qty_var > 0
                account = line._get_inventory_adjustment_account(is_gain=is_gain)

                src_loc = line.product_id.with_company(
                    adj.company_id
                ).property_stock_inventory
                if not src_loc or src_loc.usage != "inventory":
                    src_loc = self.env["stock.location"].search(
                        [
                            ("usage", "=", "inventory"),
                            ("scrap_location", "=", False),
                            ("company_id", "in", [adj.company_id.id, False]),
                        ],
                        limit=1,
                    )
                if not src_loc:
                    raise UserError(
                        _("No inventory adjustment location found for company '%s'.")
                        % adj.company_id.name
                    )

                if is_gain:
                    picking_type = adj.warehouse_id.in_type_id
                    location_id = src_loc
                    location_dest_id = dest_loc
                else:
                    picking_type = adj.warehouse_id.out_type_id
                    location_id = dest_loc
                    location_dest_id = src_loc

                if not picking_type:
                    raise UserError(
                        _(
                            "No operation type found for warehouse "
                            "'%(warehouse)s'. Check the warehouse "
                            "configuration.",
                            warehouse=adj.warehouse_id.display_name or "",
                        )
                    )

                qty_to_process = abs(qty_var)
                move_vals = {
                    "name": line.product_id.display_name,
                    "product_id": line.product_id.id,
                    "product_uom": line.product_uom_id.id,
                    "product_uom_qty": qty_to_process,
                    "location_id": location_id.id,
                    "location_dest_id": location_dest_id.id,
                    "price_unit": line.real_cost,
                }
                if line.lot_id:
                    move_vals["move_line_ids"] = [
                        (
                            0,
                            0,
                            {
                                "product_id": line.product_id.id,
                                "product_uom_id": line.product_uom_id.id,
                                "quantity": qty_to_process,
                                "location_id": location_id.id,
                                "location_dest_id": location_dest_id.id,
                                "lot_id": line.lot_id.id,
                            },
                        )
                    ]
                picking = (
                    self.env["stock.picking"]
                    .with_context(
                        fnx_inventory_adjustment_counterpart_account_id=account.id,
                    )
                    .create(
                        {
                            "picking_type_id": picking_type.id,
                            "location_id": location_id.id,
                            "location_dest_id": location_dest_id.id,
                            "company_id": adj.company_id.id,
                            **line._get_picking_branch_vals(dest_loc),
                            "origin": adj.name,
                            "move_ids_without_package": [(0, 0, move_vals)],
                        }
                    )
                )

                adj.picking_ids = [Command.link(picking.id)]

                if hasattr(picking, "action_reserve_picking"):
                    picking.action_confirm()
                    picking.action_reserve_picking()
                    picking.action_confirm_picking()
                else:
                    picking.action_confirm()

                if line.lot_id:
                    picking.move_ids_without_package.move_line_ids.lot_id = (
                        line.lot_id.id
                    )
                else:
                    picking.move_ids_without_package._set_quantity_done(qty_to_process)
                validate_result = picking.button_validate()
                if isinstance(validate_result, dict) or picking.state != "done":
                    raise UserError(
                        _(
                            "The transfer '%(picking)s' could not be validated "
                            "automatically. Review the operation type "
                            "configuration and try again.",
                            picking=picking.name,
                        )
                    )

                moves = picking.move_ids_without_package
                account_moves = moves.mapped("account_move_ids") | moves.mapped(
                    "stock_valuation_layer_ids.account_move_id"
                )
                line.stock_move_ids = [Command.set((line.stock_move_ids | moves).ids)]
                if account_moves:
                    line.account_move_ids = [
                        Command.set((line.account_move_ids | account_moves).ids)
                    ]
                    adj.account_move_ids = [
                        Command.link(move.id) for move in account_moves
                    ]

    def action_view_account_moves(self):
        self.ensure_one()
        action = {
            "name": _("Adjustment Moves"),
            "view_mode": "list,form",
            "res_model": "account.move",
            "type": "ir.actions.act_window",
            "domain": [("id", "in", self.account_move_ids.ids)],
        }
        return action
