# -*- coding: utf-8 -*-
from odoo import models, fields, api, _
from odoo.exceptions import ValidationError


class AftershipReturnOperationRule(models.Model):
    _name = "luumos.aftership.return.operation.rule"
    _description = "AfterShip Return Operation Rule"
    _order = "sequence, id"

    sequence = fields.Integer(default=10)
    luumos_aftership_instance_id = fields.Many2one(
        "luumos.aftership.connector",
        string="Instance",
        required=True,
        ondelete="cascade",
    )
    luumos_aftership_country_scope = fields.Selection(
        [
            ("all", "All Countries"),
            ("specific", "Specific Countries"),
        ],
        string="Country Scope",
        required=True,
        default="all",
    )
    luumos_aftership_country_ids = fields.Many2many(
        "res.country",
        string="Countries",
    )
    luumos_aftership_picking_type_id = fields.Many2one(
        "stock.picking.type",
        string="Operation Type",
        required=True,
        domain=[("code", "=", "incoming")],
    )

    @api.constrains("luumos_aftership_country_scope", "luumos_aftership_country_ids")
    def _check_country_scope(self):
        for rule in self:
            if rule.luumos_aftership_country_scope == "specific" and not rule.luumos_aftership_country_ids:
                raise ValidationError(_("Specific country rules must include at least one country."))
