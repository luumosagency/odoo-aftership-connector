# -*- coding: utf-8 -*-
from odoo import fields, models


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    luumos_aftership_order_item_id = fields.Char(
        string="AfterShip Order Item ID",
        readonly=True,
        copy=False,
    )
    luumos_aftership_return_picking_id = fields.Many2one(
        "stock.picking",
        string="AfterShip Return Picking",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
    luumos_aftership_return_origin_line_id = fields.Many2one(
        "sale.order.line",
        string="Returned From Line",
        readonly=True,
        copy=False,
        index="btree_not_null",
        ondelete="set null",
        help="On a negative return line: the original sale order line the "
             "returned goods are credited from.",
    )
    luumos_aftership_return_reason = fields.Char(
        string="AfterShip Return Reason",
        readonly=True,
        copy=False,
        help="The return reason as the shopper chose it in the AfterShip "
             "returns portal.",
    )
    # Marks the POSITIVE replacement line of an exchange, the
    # mirror of luumos_aftership_return_picking_id on the negative return line. Both
    # point at the same incoming return picking, which is what lets the credit
    # note step see that the two sides cancel out.
    luumos_aftership_exchange_return_picking_id = fields.Many2one(
        "stock.picking",
        string="AfterShip Exchange For Return",
        readonly=True,
        copy=False,
        ondelete="set null",
    )
