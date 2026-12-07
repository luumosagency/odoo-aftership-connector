# -*- coding: utf-8 -*-
from odoo import models, fields

class DeliveryCarrier(models.Model):
    _inherit = "delivery.carrier"

    luumos_aftership_slug = fields.Char(
        string="AfterShip Courier Slug",
        help="Courier slug used by AfterShip (e.g. ups, dhl, fedex)."
    )
    # The one place that says "this carrier can never produce a
    # tracking number". Deliberately a per-carrier switch rather than a guess
    # from an empty `carrier_tracking_ref`: a trackable carrier that arrives
    # without a reference is a defect that must stay visible, so the
    # two cases must not share a signal.
    luumos_aftership_no_tracking_number = fields.Boolean(
        string="Issues No Tracking Number",
        default=False,
        help="Tick for a carrier or franking product that never produces a "
             "tracking number - Swiss Post WebStamp, plain letter mail, "
             "customer pickup. Deliveries on such a carrier are not enqueued "
             "for AfterShip tracking, and any line that already exists closes "
             "as done with the reason instead of failing. Leave it off for "
             "every carrier that normally does issue a number: a missing "
             "number there is a real failure and must stay visible.",
    )
