# -*- coding: utf-8 -*-
from odoo import models


class ResPartner(models.Model):
    _inherit = "res.partner"

    def _luumos_aftership_derive_state(self):
        """Extension point: the state of this address when none is set.

        AfterShip needs a state for addresses in countries with states. When
        the partner has none and its country has more than one, the order
        sync asks this method. Return a ``res.country.state`` record (for
        example derived from the zip code) or an empty recordset. The
        default returns an empty recordset.
        """
        self.ensure_one()
        return self.env["res.country.state"]
