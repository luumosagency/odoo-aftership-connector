# -*- coding: utf-8 -*-
from odoo import models


class StockMove(models.Model):
    _inherit = "stock.move"

    def _search_picking_for_assignation_domain(self):
        """Keep each AfterShip return in its own picking.

        Procurement appends a new move to any open picking with the same
        group, locations and type. Two RMAs on one order a few minutes apart
        (for example a refund, then an exchange) would otherwise land in ONE
        return picking, and stamping the second RMA would overwrite the
        first: the first RMA loses its picking and the catch-up import keeps
        failing on it with "no auto-created picking found". While a return's
        lines are created (context ``luumos_aftership_return_own_picking``), a
        picking that already belongs to another RMA is never reused.
        """
        domain = super()._search_picking_for_assignation_domain()
        if self.env.context.get("luumos_aftership_return_own_picking"):
            domain += [("luumos_aftership_return_id", "=", False)]
        return domain
