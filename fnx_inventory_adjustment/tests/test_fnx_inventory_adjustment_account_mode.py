from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase


class TestFnxInventoryAdjustmentAccountMode(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.location = cls.env.ref("stock.stock_location_stock")
        cls.reason = cls.env["fnx.adjustment.reason"].create(
            {"name": "Account mode test"}
        )
        cls.gain_account = cls._create_account("999101", "Adjustment Gain Test")
        cls.loss_account = cls._create_account("999102", "Adjustment Loss Test")
        cls.category_account = cls._create_account("999103", "Category Expense Test")
        cls.other_category_account = cls._create_account(
            "999104", "Other Category Expense Test"
        )
        cls.stock_input_account = cls._create_account(
            "999105", "Stock Input Test", "asset_current"
        )
        cls.stock_output_account = cls._create_account(
            "999106", "Stock Output Test", "asset_current"
        )
        cls.stock_valuation_account = cls._create_account(
            "999107", "Stock Valuation Test", "asset_current"
        )
        journal = cls.env["account.journal"].create(
            {
                "name": "Stock Test Journal",
                "code": "STT",
                "type": "general",
                "company_id": cls.company.id,
            }
        )
        cls.category = cls._create_category(
            "Account Mode Category", cls.category_account, journal
        )
        cls.other_category = cls._create_category(
            "Other Account Mode Category", cls.other_category_account, journal
        )
        cls.product = cls._create_product(
            "ACC001", "Account Mode Product", cls.category
        )
        cls.other_product = cls._create_product(
            "ACC002", "Other Account Mode Product", cls.other_category
        )
        cls.company.write(
            {
                "fnx_inventory_adjustment_account_mode": "company",
                "fnx_inventory_adjustment_gain_account_id": cls.gain_account.id,
                "fnx_inventory_adjustment_loss_account_id": cls.loss_account.id,
            }
        )

    @classmethod
    def _create_account(cls, code, name, account_type="expense"):
        return cls.env["account.account"].create(
            {
                "code": code,
                "name": name,
                "account_type": account_type,
                "company_id": cls.company.id,
            }
        )

    @classmethod
    def _create_category(cls, name, expense_account, journal):
        return cls.env["product.category"].create(
            {
                "name": name,
                "property_account_expense_categ_id": expense_account.id,
                "property_stock_account_input_categ_id": cls.stock_input_account.id,
                "property_stock_account_output_categ_id": cls.stock_output_account.id,
                "property_stock_valuation_account_id": cls.stock_valuation_account.id,
                "property_stock_journal": journal.id,
                "property_valuation": "real_time",
                "property_cost_method": "average",
            }
        )

    @classmethod
    def _create_product(cls, code, name, category):
        product = cls.env["product.product"].create(
            {
                "name": name,
                "default_code": code,
                "type": "product",
                "categ_id": category.id,
            }
        )
        product.with_company(cls.company).with_context(disable_auto_svl=True).write(
            {"standard_price": 10}
        )
        return product

    def _create_quant(self, product, quantity):
        return self.env["stock.quant"]._update_available_quantity(
            product,
            self.location,
            quantity,
        )

    def _create_adjustment(self, product, line_values, adjustment_type="qty"):
        return self.env["fnx.inventory.adjustment"].create(
            {
                "adjustment_type": adjustment_type,
                "reason_id": self.reason.id,
                "company_id": self.company.id,
                "origin_location_id": self.location.id,
                "line_ids": [
                    (
                        0,
                        0,
                        {
                            "product_id": product.id,
                            **line_values,
                        },
                    )
                ],
            }
        )

    def test_company_mode_uses_company_accounts(self):
        adjustment = self._create_adjustment(
            self.product,
            {
                "new_qty": 8,
                "real_cost": 12,
            },
        )
        line = adjustment.line_ids
        self.assertEqual(
            line._get_inventory_adjustment_account(is_gain=True),
            self.gain_account,
        )
        self.assertEqual(
            line._get_inventory_adjustment_account(is_gain=False),
            self.loss_account,
        )

    def test_category_mode_uses_category_expense_account(self):
        self.company.write(
            {
                "fnx_inventory_adjustment_account_mode": "product_category",
                "fnx_inventory_adjustment_gain_account_id": False,
                "fnx_inventory_adjustment_loss_account_id": False,
            }
        )
        self._create_quant(self.product, 5)
        adjustment = self._create_adjustment(self.product, {"new_qty": 8})

        self.assertEqual(
            adjustment.line_ids._get_inventory_adjustment_account(is_gain=True),
            self.category_account,
        )
        adjustment.action_confirm()
        adjustment.action_process()

        self.assertEqual(adjustment.state, "done")
        self.assertEqual(self.product.qty_available, 8)
        account_moves = adjustment.line_ids.account_move_ids
        self.assertTrue(account_moves)
        self.assertIn(self.category_account, account_moves.line_ids.account_id)

    def test_category_mode_uses_same_account_for_qty_loss(self):
        self.company.fnx_inventory_adjustment_account_mode = "product_category"
        self._create_quant(self.product, 5)
        adjustment = self._create_adjustment(self.product, {"new_qty": 3})

        adjustment.action_confirm()
        adjustment.action_process()

        self.assertEqual(adjustment.state, "done")
        self.assertEqual(self.product.qty_available, 3)
        account_moves = adjustment.line_ids.account_move_ids
        self.assertTrue(account_moves)
        self.assertIn(self.category_account, account_moves.line_ids.account_id)

    def test_category_mode_uses_account_per_line_category(self):
        self.company.fnx_inventory_adjustment_account_mode = "product_category"
        self._create_quant(self.product, 5)
        self._create_quant(self.other_product, 5)
        adjustment = self.env["fnx.inventory.adjustment"].create(
            {
                "adjustment_type": "qty",
                "reason_id": self.reason.id,
                "company_id": self.company.id,
                "origin_location_id": self.location.id,
                "line_ids": [
                    (0, 0, {"product_id": self.product.id, "new_qty": 6}),
                    (0, 0, {"product_id": self.other_product.id, "new_qty": 6}),
                ],
            }
        )

        adjustment.action_confirm()
        adjustment.action_process()

        account_moves = adjustment.line_ids.account_move_ids
        used_accounts = account_moves.line_ids.account_id
        self.assertIn(self.category_account, used_accounts)
        self.assertIn(self.other_category_account, used_accounts)

    def test_category_mode_requires_expense_account(self):
        self.company.fnx_inventory_adjustment_account_mode = "product_category"
        self.category.with_company(self.company).write(
            {"property_account_expense_categ_id": False}
        )
        adjustment = self._create_adjustment(self.product, {"new_qty": 8})

        with self.assertRaises(ValidationError):
            adjustment.action_confirm()
        with self.assertRaises(UserError):
            adjustment.line_ids._get_inventory_adjustment_account(is_gain=True)

    def test_category_mode_revalues_cost_with_category_expense_account(self):
        self.company.fnx_inventory_adjustment_account_mode = "product_category"
        self._create_quant(self.product, 5)
        self.env["stock.valuation.layer"].create(
            {
                "company_id": self.company.id,
                "product_id": self.product.id,
                "value": 50,
                "unit_cost": 10,
                "quantity": 5,
                "remaining_qty": 5,
                "remaining_value": 50,
            }
        )
        adjustment = self._create_adjustment(
            self.product,
            {"real_cost": 12},
            adjustment_type="cost",
        )

        adjustment.action_confirm()
        adjustment.action_process()

        self.assertEqual(adjustment.state, "done")
        account_move_lines = self.env["account.move.line"].search(
            [
                ("company_id", "=", self.company.id),
                ("account_id", "=", self.category_account.id),
            ]
        )
        self.assertTrue(account_move_lines)
