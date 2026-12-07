# -*- coding: utf-8 -*-
"""Permanently-failed deliveries get re-read, not written off.

"No line items to sync" is a snapshot — the delivery could not name a single
AfterShip order item at the moment it was attempted. It stops being true on
its own once the order sync stamps the items, but without a re-read those
lines would stay in `failed_permanent` for good.
"""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.aftership_connector_by_luumos.models\
    .luumos_aftership_delivery_data_queue import AFTERSHIP_DELIVERY_RECHECK_PASSES


@tagged("post_install", "-at_install", "luumos_aftership_delivery_recheck")
class TestAftershipDeliveryRecheckSlice(TransactionCase):

    def setUp(self):
        super().setUp()
        self.instance = self.env["luumos.aftership.connector"].create({
            "name": "Test instance",
            "store_id": "store-1",
        })
        partner = self.env["res.partner"].create({
            "name": "Test Customer",
            "email": "test@example.com",
            "country_id": self.env.ref("base.ch").id,
        })
        product = self.env["product.product"].create({
            "name": "Test Shoe",
            "default_code": "test_shoe_recheck",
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
        self.order.luumos_aftership_order_id = str(self.order.id)
        self.sol = self.order.order_line[0]

        warehouse = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1)
        src = warehouse.lot_stock_id
        dest = self.env.ref("stock.stock_location_customers")
        self.picking = self.env["stock.picking"].create({
            "partner_id": partner.id,
            "picking_type_id": warehouse.out_type_id.id,
            "location_id": src.id,
            "location_dest_id": dest.id,
            "origin": self.order.name,
        })
        self.env["stock.move"].create({
            "name": product.name,
            "product_id": product.id,
            "product_uom_qty": 1,
            "product_uom": product.uom_id.id,
            "picking_id": self.picking.id,
            "location_id": src.id,
            "location_dest_id": dest.id,
            "sale_line_id": self.sol.id,
        })
        self.picking.sale_id = self.order

        queue = self.env["luumos.aftership.delivery.data.queue"].create({
            "name": "Test queue",
            "luumos_aftership_instance_id": self.instance.id,
            "state": "draft",
        })
        self.line_model = self.env["luumos.aftership.delivery.data.queue.line"]
        self.line = self.line_model.create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_instance_id": self.instance.id,
            "luumos_aftership_picking_id": self.picking.id,
            # "processing" so the re-read measures the ordered quantity: a
            # "shipped" line reads the *done* quantity, which only exists once
            # the picking is validated.
            "luumos_aftership_fulfillment_status": "processing",
            "state": "failed_permanent",
            "note": "No line items to sync. [permanent after 5 attempt(s)]",
            "luumos_aftership_attempt_count": 5,
        })

    def test_a_line_whose_items_arrived_is_handed_back_to_the_cron(self):
        self.sol.luumos_aftership_order_item_id = str(self.sol.id)

        revived = self.line_model._luumos_aftership_delivery_recheck_slice()

        self.assertIn(self.line, revived)
        self.assertEqual(self.line.state, "draft")
        self.assertEqual(self.line.luumos_aftership_attempt_count, 0)
        self.assertFalse(self.line.note)

    def test_a_line_still_missing_its_items_stays_permanently_failed(self):
        revived = self.line_model._luumos_aftership_delivery_recheck_slice()

        self.assertNotIn(self.line, revived)
        self.assertEqual(self.line.state, "failed_permanent")
        self.assertEqual(
            self.line.luumos_aftership_attempt_count, 6,
            "a futile re-read spends one of the line's extra passes",
        )

    def test_the_re_reads_run_out(self):
        """A hopeless line is not re-read forever."""
        budget = (self.line_model._luumos_aftership_max_retry_attempts()
                  + AFTERSHIP_DELIVERY_RECHECK_PASSES)
        self.line.luumos_aftership_attempt_count = budget
        self.sol.luumos_aftership_order_item_id = str(self.sol.id)

        revived = self.line_model._luumos_aftership_delivery_recheck_slice()

        self.assertNotIn(
            self.line, revived,
            "out of passes — the slice must stop selecting this line",
        )
        self.assertEqual(self.line.state, "failed_permanent")

    def test_only_the_no_line_items_complaint_is_re_read(self):
        self.line.note = "HTTP 422: something else entirely"
        self.sol.luumos_aftership_order_item_id = str(self.sol.id)

        revived = self.line_model._luumos_aftership_delivery_recheck_slice()

        self.assertNotIn(self.line, revived)
        self.assertEqual(self.line.state, "failed_permanent")
