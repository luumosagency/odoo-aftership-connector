# -*- coding: utf-8 -*-
from odoo import fields, models

# Shopify's ReturnReason enum. Kept in the order Shopify documents it.
SHOPIFY_RETURN_REASONS = [
    ("COLOR", "Color"),
    ("DEFECTIVE", "Defective"),
    ("NOT_AS_DESCRIBED", "Not as described"),
    ("OTHER", "Other"),
    ("SIZE_TOO_LARGE", "Size too large"),
    ("SIZE_TOO_SMALL", "Size too small"),
    ("STYLE", "Style"),
    ("UNKNOWN", "Unknown"),
    ("UNWANTED", "Unwanted"),
    ("WRONG_ITEM", "Wrong item"),
]


class AftershipReturnReason(models.Model):
    _inherit = "luumos.aftership.return.reason"

    luumos_shopify_return_reason = fields.Selection(
        SHOPIFY_RETURN_REASONS,
        string="Shopify Reason",
        help="The Shopify return reason sent when a return with this "
             "AfterShip reason is created in Shopify. Left empty, the "
             "reason is guessed from its wording, and OTHER is sent when "
             "nothing matches. The shopper's own wording always goes along "
             "as the return note.",
    )
