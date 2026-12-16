from odoo import models


class FnxInventoryAdjustmentLine(models.Model):
    _inherit = "fnx.inventory.adjustment.line"

    def _get_picking_branch_vals(self, dest_location):
        self.ensure_one()
        return {"branch_id": dest_location.branch_id.id}
