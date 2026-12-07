# -*- coding: utf-8 -*-
import logging
import re

from odoo import api, models

from odoo.addons.shopify_connector_by_luumos.models.queues.luumos_shopify_return_sync_queue import (
    RETURN_REASONS,
)

_logger = logging.getLogger(__name__)

# Today's price of a variant in the order's market. `contextualPricing` is the
# price the shopper is billed in that market, directly comparable with what
# was paid. `ProductVariant.price` is the shop's own currency and must not be
# used for this.
EXCHANGE_PRICING_QUERY = """
    query AftershipExchangePricing($orderId: ID!, $variantIds: [ID!]!, $country: CountryCode!) {
      order(id: $orderId) {
        presentmentCurrencyCode
      }
      nodes(ids: $variantIds) {
        id
        ... on ProductVariant {
          contextualPricing(context: {country: $country}) {
            price {
              amount
              currencyCode
            }
          }
        }
      }
    }
"""

# Wording found in return portals, mapped to Shopify's ReturnReason enum.
# Checked in order; the first pattern that matches wins. A reason configured
# on the AfterShip instance (Shopify Reason) always comes first.
RETURN_REASON_PATTERNS = [
    (re.compile(r"too\s+(small|tight|short|narrow)|runs?\s+small", re.I), "SIZE_TOO_SMALL"),
    (re.compile(r"too\s+(large|big|loose|long|wide)|runs?\s+(large|big)", re.I), "SIZE_TOO_LARGE"),
    (re.compile(r"defect|faulty|broken|damaged|poor\s+quality", re.I), "DEFECTIVE"),
    (re.compile(r"wrong|incorrect|not\s+what\s+i\s+ordered", re.I), "WRONG_ITEM"),
    (re.compile(r"not\s+as\s+described|different\s+from|looks?\s+different", re.I), "NOT_AS_DESCRIBED"),
    (re.compile(r"colou?r", re.I), "COLOR"),
    (re.compile(r"style|suit|fit\s+my\s+taste|don.?t\s+like", re.I), "STYLE"),
    (re.compile(r"no\s+longer|changed\s+my\s+mind|don.?t\s+(want|need)|unwanted|arrived\s+too\s+late", re.I), "UNWANTED"),
]


class SaleOrder(models.Model):
    _inherit = "sale.order"

    # ------------------------------------------------------------------
    # Finding the order of an AfterShip return
    # ------------------------------------------------------------------

    @api.model
    def _luumos_aftership_find_order_for_return(self, order_data, order_id, order_name):
        """Also match the Shopify order id and the Shopify order name.

        On a Shopify store AfterShip reads its orders from Shopify, so a
        return names the Shopify order id (``external_id``) and the order
        name as Shopify shows it (``#1001``).
        """
        order = super()._luumos_aftership_find_order_for_return(
            order_data, order_id, order_name)
        if order:
            return order
        order_data = order_data or {}
        shopify_id = str(order_data.get("external_id") or order_id or "").strip()
        if shopify_id.isdigit():
            shopify_id = "gid://shopify/Order/%s" % shopify_id
        if shopify_id.startswith("gid://shopify/Order/"):
            order = self.search([("luumos_shopify_external_id", "=", shopify_id)], limit=1)
            if order:
                return order
        name = str(order_name or order_data.get("order_number") or "").strip()
        if name:
            bare = name.lstrip("#")
            order = self.search([
                ("luumos_shopify_order_number", "in", [name, bare, "#" + bare]),
            ], limit=1)
        return order

    # ------------------------------------------------------------------
    # Return lines
    # ------------------------------------------------------------------

    def _luumos_aftership_can_return_without_rma(self):
        """A Shopify order can be returned from Odoo without an AfterShip RMA:
        the Shopify connector creates the return in Shopify."""
        self.ensure_one()
        return bool(self.luumos_shopify_instance_id) or super()._luumos_aftership_can_return_without_rma()

    def _luumos_aftership_adjacent_service_lines(self, all_order_lines, order_line):
        """On a Shopify order, the Shopify connector's rule (the discount
        line that follows the product line)."""
        if self.luumos_shopify_instance_id:
            return self._luumos_shopify_adjacent_service_lines(all_order_lines, order_line)
        return super()._luumos_aftership_adjacent_service_lines(all_order_lines, order_line)

    def _luumos_aftership_return_line_vals(self, credit_line, qty, reason):
        """Tell the Shopify connector which line came back and why.

        Only on Shopify orders: a return on any other order has no Shopify
        return to belong to.
        """
        vals = super()._luumos_aftership_return_line_vals(credit_line, qty, reason)
        if not self.luumos_shopify_instance_id:
            return vals
        reason = (reason or "").strip()
        vals.update({
            "luumos_shopify_return_origin_line_id": credit_line.id,
            "luumos_shopify_return_reason": self._luumos_aftership_shopify_return_reason(reason),
            "luumos_shopify_return_note": reason[:255] or False,
        })
        return vals

    def _luumos_aftership_shopify_return_reason(self, reason):
        """The Shopify ReturnReason for an AfterShip return reason."""
        reason = (reason or "").strip()
        if not reason:
            return "UNKNOWN"
        configured = self.env["luumos.aftership.return.reason"].sudo().search([
            ("name", "=ilike", reason),
            ("luumos_shopify_return_reason", "!=", False),
        ], limit=1)
        if configured:
            return configured.luumos_shopify_return_reason
        enum = re.sub(r"[\s-]+", "_", reason).upper()
        if enum in RETURN_REASONS:
            return enum
        for pattern, value in RETURN_REASON_PATTERNS:
            if pattern.search(reason):
                return value
        return "OTHER"

    # ------------------------------------------------------------------
    # Exchanges
    # ------------------------------------------------------------------

    def _luumos_aftership_discount_product(self):
        """On a Shopify order, the Shopify connector's discount product.

        The Shopify connector recognises the discount of an exchange by that
        product, so both modules have to use the same one.
        """
        self.ensure_one()
        if self.luumos_shopify_instance_id:
            product = self.env["luumos.shopify.order.queue.line"]._luumos_shopify_config_product(
                "discount_product_id")
            if product:
                return product[:1]
        return super()._luumos_aftership_discount_product()

    def _luumos_aftership_exchange_market_price(self, product):
        """What Shopify lists ``product`` at today, in this order's market.

        The market follows the delivery country. Returns ``(price, reason)``,
        the price in the order currency or ``None`` with the reason the store
        could not answer.
        """
        self.ensure_one()
        instance = self._luumos_shopify_resolve_instance()
        if not instance:
            return super()._luumos_aftership_exchange_market_price(product)
        if not self.luumos_shopify_external_id:
            return None, "the order carries no Shopify order id"
        country = (self.partner_shipping_id.country_id.code or "").upper()
        if not country:
            return None, "the delivery address carries no country"
        variant_gid = self.env["luumos.shopify.external.id"].sudo()._luumos_shopify_variant_gid(
            instance, product)
        if not variant_gid:
            return None, "%s is not linked to a Shopify variant" % product.display_name
        try:
            response = instance._luumos_shopify_get_client().execute(
                EXCHANGE_PRICING_QUERY, {
                    "orderId": self.luumos_shopify_external_id,
                    "variantIds": [variant_gid],
                    "country": country,
                })
        except Exception as exc:  # noqa: BLE001 — any transport or API failure
            return None, "the Shopify price lookup failed (%s)" % exc
        data = (response or {}).get("data") or {}
        if not data:
            return None, "the Shopify price lookup returned no data"
        odoo_currency = (self.currency_id.name or "").upper()
        currency = ((data.get("order") or {}).get("presentmentCurrencyCode") or "").upper()
        if currency and currency != odoo_currency:
            return None, ("Shopify bills the order in %s, Odoo prices it in %s"
                          % (currency, odoo_currency))
        for node in data.get("nodes") or []:
            if not node or node.get("id") != variant_gid:
                continue
            money = (node.get("contextualPricing") or {}).get("price") or {}
            node_currency = (money.get("currencyCode") or "").upper()
            if node_currency and node_currency != odoo_currency:
                return None, ("Shopify priced the variant in %s, the order is in %s"
                              % (node_currency, odoo_currency))
            try:
                return round(float(money["amount"]), 2), ""
            except (KeyError, TypeError, ValueError):
                return None, "Shopify returned no current price for the variant"
        return None, "Shopify returned no price for the variant"

    # ------------------------------------------------------------------
    # Invoicing
    # ------------------------------------------------------------------

    def _luumos_shopify_workflow_invoice(self, gateway, status, summary, pay_later=False):
        """Leave the invoicing to an open AfterShip return or exchange.

        The return flow raises the credit note when the goods arrive and the
        exchange invoice when the replacement ships. Invoicing the same lines
        from the order workflow in between would bill them twice.
        """
        if self._luumos_aftership_return_flow_owns_invoicing("Shopify order invoicing"):
            summary["skipped"].append("aftership-return-open")
            return self.invoice_ids.filtered(
                lambda m: m.move_type == "out_invoice" and m.state == "posted")
        return super()._luumos_shopify_workflow_invoice(
            gateway, status, summary, pay_later=pay_later)
