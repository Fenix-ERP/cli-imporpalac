from odoo import _
from odoo.exceptions import UserError

from . import models


def post_init_hook(env):
    conflicting = env["ir.module.module"].search(
        [
            ("name", "=", "fnx_inventory_adjustment_res_branch"),
            ("state", "=", "installed"),
        ]
    )
    if conflicting:
        raise UserError(
            _(
                "fnx_inventory_adjustment_pf_branch cannot be installed "
                "together with fnx_inventory_adjustment_res_branch. "
                "Install only the bridge matching your branch base module."
            )
        )
