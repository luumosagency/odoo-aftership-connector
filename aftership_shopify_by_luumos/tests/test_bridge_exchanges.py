# -*- coding: utf-8 -*-
"""Exchanges: the Shopify connector sees AfterShip's replacement lines, its
replacement delivery and its checkout, and never refunds its credit note."""
import json

from odoo.tests import tagged

from .common import BridgeCase


@tagged("post_install", "-at_install", "luumos_aftership_shopify_bridge")
class TestBridgeExchanges(BridgeCase):

    def _exchange(self, order):
        """A received AfterShip exchange: (return picking, replacement lines)."""
        self._delivered(order)
        picking, _credit_note = self._received_return(order, rma="RMA0002")
        paid_line = order.order_line.filtered(lambda l: l.product_uom_qty > 0)[:1]
        replacement = order.create_exchange_order_lines([(self.product, 1, paid_line)])
        replacement.write({"luumos_aftership_exchange_return_picking_id": picking.id})
        picking.luumos_aftership_is_exchange = True
        return picking, replacement

    def test_the_replacement_lines_make_the_shopify_return_an_exchange(self):
        order = self._order()
        picking, replacement = self._exchange(order)
        Queue = self.env["luumos.shopify.return.queue.line"]
        self.assertEqual(Queue._luumos_shopify_exchange_replacement_lines(order, picking),
                         replacement)
        self.assertEqual(picking._luumos_shopify_return_kind(), "exchange")

    def test_the_replacement_delivery_is_an_exchange_delivery(self):
        order = self._order()
        picking, _replacement = self._exchange(order)
        delivery = order.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing")[:1]
        delivery.luumos_aftership_exchange_for_return_id = picking
        delivery.invalidate_recordset(["luumos_shopify_delivery_kind"])
        self.assertEqual(delivery.luumos_shopify_delivery_kind, "exchange")
        self.assertIn(delivery, self.env["stock.picking"].search(
            [("luumos_shopify_delivery_kind", "=", "exchange")]))

    def test_the_exchange_credit_note_is_never_refunded_in_shopify(self):
        order = self._order()
        picking, _replacement = self._exchange(order)
        credit_note = order.invoice_ids.filtered(lambda m: m.move_type == "out_refund")
        self.assertTrue(credit_note.luumos_aftership_is_exchange_credit_note)
        self.assertTrue(credit_note._luumos_shopify_is_exchange_credit_note())
        lines, problems = self.env["luumos.shopify.return.queue.line"]._luumos_shopify_enqueue_close(
            self.instance, credit_note)
        self.assertFalse(lines)
        self.assertTrue(problems)

    def test_checkout_amounts_come_from_the_rma(self):
        order = self._order()
        picking, _replacement = self._exchange(order)
        currency = order.currency_id.name
        picking.luumos_aftership_return_payload = json.dumps({"data": {
            "checkout_total": {"amount": "15.00", "currency": currency},
            "cost_of_return": {"value": {"amount": "5.00", "currency": currency}},
        }})
        self.assertEqual(picking._luumos_shopify_exchange_checkout_amounts(), (15.0, 5.0))
        picking.luumos_aftership_return_payload = json.dumps({"data": {
            "checkout_total": {"amount": "15.00", "currency": "XXX"},
        }})
        self.assertEqual(picking._luumos_shopify_exchange_checkout_amounts(), (0.0, 0.0))

    def test_a_shopify_exchange_uses_the_shopify_discount_product(self):
        discount = self.env["product.product"].create({
            "name": "Shopify Discount", "type": "service"})
        self.env["ir.config_parameter"].sudo().set_param(
            "shopify_connector_by_luumos.discount_product_id", str(discount.id))
        self.assertEqual(self._order()._luumos_aftership_discount_product(), discount)

    def test_the_market_price_needs_a_shopify_variant(self):
        order = self._order()
        price, reason = order._luumos_aftership_exchange_market_price(self.product)
        self.assertIsNone(price)
        self.assertTrue(reason)
