# -*- coding: utf-8 -*-
import logging

from odoo import api, models
from odoo.osv import expression

_logger = logging.getLogger(__name__)


class StockPicking(models.Model):
    _inherit = "stock.picking"

    # ------------------------------------------------------------------
    # AfterShip connector extension points
    # ------------------------------------------------------------------

    def _luumos_aftership_externally_declined(self):
        """True when Shopify cancelled the return of this picking."""
        self.ensure_one()
        lines = self.env["sale.order.line"].search([
            ("luumos_aftership_return_picking_id", "=", self.id),
        ]) or self.move_ids.sale_line_id.filtered(lambda l: l.product_uom_qty < 0)
        if any((l.luumos_shopify_return_status or "").upper() == "CANCELED" for l in lines):
            return True
        return super()._luumos_aftership_externally_declined()

    def _luumos_aftership_after_return_refused(self):
        """Cancel the Shopify return of a refused AfterShip return.

        Queued, never sent inline: the refusal is already booked in Odoo.
        """
        super()._luumos_aftership_after_return_refused()
        if not self.luumos_shopify_return_id:
            return
        instance = self._luumos_shopify_resolve_instance()
        if not instance:
            return
        self.env["luumos.shopify.return.queue.line"].sudo()._luumos_shopify_enqueue_cancel(
            instance, self.luumos_shopify_return_id, picking=self, trigger_source="hook")

    # ------------------------------------------------------------------
    # Shopify connector extension points
    # ------------------------------------------------------------------

    @api.model
    def _luumos_shopify_delivery_kind_domains(self):
        """The replacement delivery of an AfterShip exchange is an exchange."""
        kinds = super()._luumos_shopify_delivery_kind_domains()
        marker = [("luumos_aftership_exchange_for_return_id", "!=", False)]
        kinds["exchange"] = (expression.OR([kinds["exchange"], marker])
                             if kinds.get("exchange") else marker)
        return kinds

    def _luumos_shopify_exchange_checkout_amounts(self):
        """``(paid, return_fee)`` the AfterShip checkout collected.

        Read from the RMA: ``checkout_total`` is what the shopper paid at the
        AfterShip checkout, ``cost_of_return`` the return label fee. Amounts
        in another currency than the order are ignored.
        """
        self.ensure_one()
        paid, fee = super()._luumos_shopify_exchange_checkout_amounts()
        if not self.luumos_aftership_return_id or not self.luumos_aftership_is_exchange:
            return paid, fee
        data = self._luumos_aftership_return_data()
        currency = (self.sale_id.currency_id.name or "").upper()

        def _amount(money):
            money = money if isinstance(money, dict) else {}
            code = (money.get("currency") or money.get("currency_code") or "").upper()
            if code and currency and code != currency:
                return 0.0
            try:
                return float(money.get("amount") or 0.0)
            except (TypeError, ValueError):
                return 0.0

        checkout = _amount(data.get("checkout_total"))
        cost = _amount((data.get("cost_of_return") or {}).get("value"))
        return (checkout or paid), (cost or fee)
