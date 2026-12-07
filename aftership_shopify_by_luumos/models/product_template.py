# -*- coding: utf-8 -*-
from odoo import models


class ProductTemplate(models.Model):
    _inherit = "product.template"

    def _luumos_aftership_product_url(self):
        """The product's page in the Shopify online store, when it has one."""
        self.ensure_one()
        return (self.luumos_shopify_online_store_url
                or super()._luumos_aftership_product_url())
