from odoo.exceptions import ValidationError
from odoo.tests.common import TransactionCase


class TestFnxInventoryAdjustmentLot(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.location = cls.env.ref("stock.stock_location_stock")
        cls.category = cls.env["product.category"].create(
            {"name": "Fenix Adjustment Test"}
        )
        cls.product_lot = cls.env["product.product"].create(
            {
                "name": "Lot Product",
                "default_code": "LOT001",
                "type": "product",
                "tracking": "lot",
                "categ_id": cls.category.id,
            }
        )
        cls.product_serial = cls.env["product.product"].create(
            {
                "name": "Serial Product",
                "default_code": "SER001",
                "type": "product",
                "tracking": "serial",
                "categ_id": cls.category.id,
            }
        )
        cls.product_plain = cls.env["product.product"].create(
            {
                "name": "Plain Product",
                "default_code": "PLAIN001",
                "type": "product",
                "categ_id": cls.category.id,
            }
        )
        cls.lot1 = cls.env["stock.lot"].create(
            {
                "name": "LOT-A",
                "product_id": cls.product_lot.id,
                "company_id": cls.company.id,
            }
        )
        cls.lot2 = cls.env["stock.lot"].create(
            {
                "name": "LOT-B",
                "product_id": cls.product_lot.id,
                "company_id": cls.company.id,
            }
        )
        cls.reason = cls.env["fnx.adjustment.reason"].create({"name": "Physical count"})
        gain_account = cls.env["account.account"].create(
            {
                "code": "999001",
                "name": "Inventory Adjustment Gain Test",
                "account_type": "expense",
                "company_id": cls.company.id,
            }
        )
        loss_account = cls.env["account.account"].create(
            {
                "code": "999002",
                "name": "Inventory Adjustment Loss Test",
                "account_type": "expense",
                "company_id": cls.company.id,
            }
        )
        cls.company.write(
            {
                "fnx_inventory_adjustment_gain_account_id": gain_account.id,
                "fnx_inventory_adjustment_loss_account_id": loss_account.id,
            }
        )

    def _create_quant(self, product, quantity, lot=None):
        return self.env["stock.quant"]._update_available_quantity(
            product,
            self.location,
            quantity,
            lot_id=lot,
        )

    def _create_adjustment(self, line_vals):
        return self.env["fnx.inventory.adjustment"].create(
            {
                "adjustment_type": "qty",
                "reason_id": self.reason.id,
                "company_id": self.company.id,
                "origin_location_id": self.location.id,
                "line_ids": [(0, 0, line_vals)],
            }
        )

    def _quant_qty(self, product, lot=None):
        quant = self.env["stock.quant"].search(
            [
                ("product_id", "=", product.id),
                ("location_id", "=", self.location.id),
                ("lot_id", "=", lot.id if lot else False),
            ],
            limit=1,
        )
        return quant.quantity

    def test_system_qty_is_per_lot(self):
        self._create_quant(self.product_lot, 10, lot=self.lot1)
        self._create_quant(self.product_lot, 4, lot=self.lot2)
        adjustment = self.env["fnx.inventory.adjustment"].create(
            {
                "adjustment_type": "qty",
                "reason_id": self.reason.id,
                "company_id": self.company.id,
                "origin_location_id": self.location.id,
                "line_ids": [
                    (
                        0,
                        0,
                        {
                            "product_id": self.product_lot.id,
                            "lot_id": self.lot1.id,
                            "new_qty": 12,
                        },
                    ),
                    (
                        0,
                        0,
                        {
                            "product_id": self.product_lot.id,
                            "lot_id": self.lot2.id,
                            "new_qty": 3,
                        },
                    ),
                ],
            }
        )
        qty_by_lot = {line.lot_id.name: line.system_qty for line in adjustment.line_ids}
        self.assertEqual(qty_by_lot, {"LOT-A": 10, "LOT-B": 4})

    def test_qty_adjustment_with_lot(self):
        self._create_quant(self.product_lot, 10, lot=self.lot1)
        self._create_quant(self.product_lot, 4, lot=self.lot2)
        adjustment = self._create_adjustment(
            {
                "product_id": self.product_lot.id,
                "lot_id": self.lot1.id,
                "new_qty": 12,
            }
        )
        adjustment.action_confirm()
        adjustment.action_process()
        self.assertEqual(adjustment.state, "done")
        self.assertEqual(self._quant_qty(self.product_lot, lot=self.lot1), 12)
        self.assertEqual(self._quant_qty(self.product_lot, lot=self.lot2), 4)

    def test_lot_required_for_qty_adjustment(self):
        self._create_quant(self.product_lot, 10, lot=self.lot1)
        with self.assertRaises(ValidationError):
            self._create_adjustment(
                {
                    "product_id": self.product_lot.id,
                    "new_qty": 20,
                }
            )

    def test_serial_product_is_blocked(self):
        adjustment = self._create_adjustment(
            {
                "product_id": self.product_serial.id,
                "new_qty": 1,
            }
        )
        with self.assertRaises(ValidationError):
            adjustment.action_confirm()

    def test_plain_product_still_works(self):
        self._create_quant(self.product_plain, 5)
        adjustment = self._create_adjustment(
            {
                "product_id": self.product_plain.id,
                "new_qty": 8,
            }
        )
        adjustment.action_confirm()
        adjustment.action_process()
        self.assertEqual(adjustment.state, "done")
        self.assertEqual(self._quant_qty(self.product_plain), 8)
