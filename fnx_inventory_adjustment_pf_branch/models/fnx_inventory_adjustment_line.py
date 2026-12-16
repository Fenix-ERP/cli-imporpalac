from odoo import models


class FnxInventoryAdjustmentLine(models.Model):
    _inherit = "fnx.inventory.adjustment.line"

    def _get_picking_branch_vals(self, dest_location):
        self.ensure_one()
        return {"pf_branch_id": dest_location.pf_branch_id.id}
