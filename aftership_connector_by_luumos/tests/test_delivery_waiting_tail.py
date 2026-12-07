# -*- coding: utf-8 -*-
"""A delivery waiting on an order that will never sync stops waiting.

The "order not yet synced" branch enqueues an order sync and leaves the
delivery line in draft. Two shapes could never advance and would sit in draft
forever: a cancelled order/picking, and an order whose sync had already failed
permanently (the enqueue is deduped away, so nothing ever retries it).
"""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "luumos_aftership_delivery_waiting_tail")
class TestAftershipDeliveryWaitingTail(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("aftership_connector_by_luumos.api_key", "k")
        self.instance = self.env["luumos.aftership.connector"].create({
            "name": "Test instance",
            "store_id": "store-1",
        })
        partner = self.env["res.partner"].create({
            "name": "Test Customer",
            "email": "test@example.com",
            "street": "Teststrasse 1",
            "city": "Bern",
            "zip": "3000",
            "country_id": self.env.ref("base.ch").id,
        })
        product = self.env["product.product"].create({
            "name": "Test Shoe",
            "default_code": "test_shoe",
            "type": "consu",
        })
        self.order = self.env["sale.order"].create({
            "partner_id": partner.id,
            "order_line": [(0, 0, {
                "product_id": product.id,
                "product_uom_qty": 1,
                "price_unit": 100.0,
            })],
        })
        warehouse = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1)
        self.picking = self.env["stock.picking"].create({
            "partner_id": partner.id,
            "picking_type_id": warehouse.out_type_id.id,
            "location_id": warehouse.lot_stock_id.id,
            "location_dest_id": self.env.ref("stock.stock_location_customers").id,
        })
        self.picking.sale_id = self.order
        queue = self.env["luumos.aftership.delivery.data.queue"].create({
            "luumos_aftership_instance_id": self.instance.id,
        })
        self.line = self.env["luumos.aftership.delivery.data.queue.line"].create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_instance_id": self.instance.id,
            "luumos_aftership_picking_id": self.picking.id,
            "luumos_aftership_fulfillment_status": "processing",
        })
        self.order_line_model = self.env["luumos.aftership.order.data.queue.line"]

    def _process(self):
        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", side_effect=AssertionError("no API call expected")):
            self.line._process_luumos_aftership_delivery_queue_lines(manual=True)

    def _order_queue_line(self, state, note):
        queue = self.env["luumos.aftership.order.data.queue"].create({
            "name": "Order queue",
            "luumos_aftership_instance_id": self.instance.id,
            "state": "draft",
        })
        return self.order_line_model.create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_instance_id": self.instance.id,
            "luumos_aftership_order_id": self.order.id,
            "state": state,
            "note": note,
        })

    def test_cancelled_order_closes_the_delivery_line(self):
        self.order.write({"state": "cancel"})
        self._process()

        self.assertEqual(self.line.state, "done")
        self.assertIn("cancelled", self.line.note)

    def test_cancelled_picking_closes_the_delivery_line(self):
        self.picking.action_cancel()
        self._process()

        self.assertEqual(self.line.state, "done")
        self.assertIn("cancelled", self.line.note)

    def test_permanently_failed_order_sync_fails_the_delivery_line(self):
        blocking = self._order_queue_line(
            "failed_permanent",
            "Shipping address missing required fields: street_1",
        )
        self._process()

        self.assertEqual(self.line.state, "failed_permanent")
        self.assertIn(str(blocking.id), self.line.note)
        self.assertIn("street_1", self.line.note)

    def test_pending_order_sync_keeps_waiting(self):
        self._order_queue_line("failed_permanent", "old failure")
        self._order_queue_line("draft", False)
        self._process()

        self.assertEqual(self.line.state, "draft")
        self.assertIn("Waiting", self.line.note)

    def test_never_queued_order_is_enqueued_and_waits(self):
        self._process()

        self.assertEqual(self.line.state, "draft")
        self.assertTrue(self.order_line_model.search_count(
            [("luumos_aftership_order_id", "=", self.order.id)]))
