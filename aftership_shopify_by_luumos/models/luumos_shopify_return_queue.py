# -*- coding: utf-8 -*-
from odoo import _, models


class LuumosShopifyReturnQueueLine(models.Model):
    _inherit = "luumos.shopify.return.queue.line"

    def _luumos_shopify_exchange_replacement_lines(self, order, picking):
        """Add the replacement lines of an AfterShip exchange.

        The AfterShip connector tags the replacement line and its discount
        line with the return picking they answer. With them in the result,
        the Shopify connector creates the return as an exchange
        (``returnCreate`` with ``exchangeLineItems``) when the goods are back.
        """
        lines = super()._luumos_shopify_exchange_replacement_lines(order, picking)
        if not order or not picking:
            return lines
        return lines | order.order_line.filtered(
            lambda s: s.luumos_aftership_exchange_return_picking_id == picking)

    def _luumos_shopify_enqueue_close(self, instance, credit_note, **kwargs):
        """Never refund the credit note of an AfterShip exchange.

        An exchange is an even swap: its credit note is offset by the
        replacement invoice and owes the shopper nothing.
        """
        if credit_note.luumos_aftership_is_exchange_credit_note:
            return self.browse(), [_(
                "%s is the credit note of an AfterShip exchange. It is offset "
                "by the replacement invoice and is never refunded in Shopify."
            ) % credit_note.display_name]
        return super()._luumos_shopify_enqueue_close(instance, credit_note, **kwargs)
