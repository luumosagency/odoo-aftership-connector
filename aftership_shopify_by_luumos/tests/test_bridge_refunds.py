# -*- coding: utf-8 -*-
"""Refunds: Shopify's refund id resolves the AfterShip return of a Shopify
order; other orders keep resolving when their credit note is paid. And the
order workflow does not invoice lines an open return owns."""
from unittest.mock import patch

from odoo.tests import tagged

from .common import BridgeCase


@tagged("post_install", "-at_install", "luumos_aftership_shopify_bridge")
class TestBridgeRefunds(BridgeCase):

    def _resolves(self):
        return [p for p, action in self.enqueued if action == "resolve"]

    def test_shopify_refund_id_resolves_a_shopify_return(self):
        order = self._order()
        self._delivered(order)
        picking, credit_note = self._received_return(order)
        self.assertTrue(credit_note._luumos_aftership_awaits_external_refund())
        self.assertFalse(credit_note._luumos_aftership_is_external_refund_proven())
        self._pay(credit_note)
        self.assertFalse(self._resolves(), "payment alone does not resolve a Shopify return")
        credit_note.luumos_shopify_refund_id = "gid://shopify/Refund/7701"
        self.assertEqual(self._resolves(), [picking])
        self.assertTrue(credit_note._luumos_aftership_is_external_refund_proven())

    def test_a_second_write_of_the_refund_id_queues_nothing_more(self):
        order = self._order()
        self._delivered(order)
        _picking, credit_note = self._received_return(order)
        credit_note.luumos_shopify_refund_id = "gid://shopify/Refund/7701"
        credit_note.luumos_shopify_refund_id = "gid://shopify/Refund/7701"
        self.assertEqual(len(self._resolves()), 1)

    def test_other_orders_still_resolve_when_paid(self):
        order = self._order(shopify=False)
        self._delivered(order)
        picking, credit_note = self._received_return(order)
        self.assertFalse(credit_note._luumos_aftership_awaits_external_refund())
        self.assertTrue(credit_note._luumos_aftership_is_external_refund_proven())
        self._pay(credit_note)
        self.assertEqual(self._resolves(), [picking])

    def test_a_store_that_keeps_returns_in_odoo_resolves_when_paid(self):
        self.instance.luumos_shopify_return_sync_outbound = False
        order = self._order()
        self._delivered(order)
        picking, credit_note = self._received_return(order)
        self.assertFalse(credit_note._luumos_aftership_awaits_external_refund())
        self._pay(credit_note)
        self.assertEqual(self._resolves(), [picking])

    def test_the_order_workflow_leaves_an_open_return_alone(self):
        order = self._order()
        self._delivered(order)
        summary = {"skipped": [], "invoices_posted": 0}
        with patch.object(type(order), "_luumos_aftership_return_flow_owns_invoicing",
                          lambda so, what="invoicing": True):
            moves = order._luumos_shopify_workflow_invoice(
                self.env["luumos.shopify.payment.gateway"], "paid", summary)
        self.assertIn("aftership-return-open", summary["skipped"])
        self.assertFalse(moves.filtered(lambda m: m.state == "draft"))
        self.assertFalse(order.invoice_ids, "nothing was invoiced")

    def test_the_order_workflow_runs_without_an_open_return(self):
        order = self._order()
        summary = {"skipped": [], "invoices_posted": 0}
        order._luumos_shopify_workflow_invoice(
            self.env["luumos.shopify.payment.gateway"], "paid", summary)
        self.assertNotIn("aftership-return-open", summary["skipped"])
