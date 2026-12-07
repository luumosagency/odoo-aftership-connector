# -*- coding: utf-8 -*-
from odoo import models


class AccountMove(models.Model):
    _inherit = "account.move"

    # ------------------------------------------------------------------
    # AfterShip connector extension points
    # ------------------------------------------------------------------

    def _luumos_aftership_refund_id_fields(self):
        """Shopify writes its refund id here when the refund is made."""
        return super()._luumos_aftership_refund_id_fields() + ("luumos_shopify_refund_id",)

    def _luumos_aftership_awaits_external_refund(self):
        """True for credit notes Shopify refunds.

        That is a credit note of a Shopify order whose store sends returns to
        Shopify. The refund id then resolves the AfterShip return. Credit
        notes of any other order keep resolving when they are paid in Odoo.
        """
        self.ensure_one()
        order = self._luumos_aftership_shopify_order()
        instance = order._luumos_shopify_resolve_instance() if order else False
        return bool(instance and instance._luumos_shopify_owns_returns_of(order))

    def _luumos_aftership_is_external_refund_proven(self):
        """A credit note Shopify refunds counts once its refund id is there."""
        self.ensure_one()
        if self._luumos_aftership_awaits_external_refund():
            return bool(self.luumos_shopify_refund_id)
        return super()._luumos_aftership_is_external_refund_proven()

    # ------------------------------------------------------------------
    # Shopify connector extension points
    # ------------------------------------------------------------------

    def _luumos_shopify_is_exchange_credit_note(self):
        """The credit note of an AfterShip exchange owes goods, not money."""
        self.ensure_one()
        return bool(self.luumos_aftership_is_exchange_credit_note
                    or super()._luumos_shopify_is_exchange_credit_note())

    # ------------------------------------------------------------------

    def _luumos_aftership_shopify_order(self):
        """The Shopify sale order behind this credit note, or an empty one."""
        self.ensure_one()
        order = (self.luumos_shopify_order_id
                 or self.line_ids.sale_line_ids.order_id[:1])
        return order if order.luumos_shopify_instance_id else order.browse()
