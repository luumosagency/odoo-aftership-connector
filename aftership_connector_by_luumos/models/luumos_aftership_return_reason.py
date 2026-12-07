# -*- coding: utf-8 -*-
from odoo import fields, models


class AftershipReturnReason(models.Model):
    _name = "luumos.aftership.return.reason"
    _description = "AfterShip Return Reason"
    _order = "sequence, id"

    connector_id = fields.Many2one(
        "luumos.aftership.connector",
        string="Instance",
        required=True,
        ondelete="cascade",
    )
    sequence = fields.Integer(default=10)
    name = fields.Char(string="Return Reason", required=True)
