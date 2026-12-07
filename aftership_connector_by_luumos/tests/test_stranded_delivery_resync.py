# -*- coding: utf-8 -*-
"""A late-created order item re-sends its stranded deliveries.

An exchange replacement line that ships before it has an AfterShip item is
fulfilled without it - i.e. not at all. Retrying the order line creates the
item, but without this nothing would revisit the done delivery, and Create
Return on the replacement would fail 422 `unfulfilled_item` until someone ran
AfterShip: Sync Delivery by hand.
"""
import json
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase


class _FakeResponse:
    def __init__(self, status_code, body=None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


@tagged("post_install", "-at_install", "luumos_aftership_stranded_delivery_resync")
class TestAftershipStrandedDeliveryResync(TransactionCase):

    def setUp(self):
        super().setUp()
        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param("aftership_connector_by_luumos.api_key", "k")
        ICP.set_param("aftership_connector_by_luumos.auto_sync_deliveries", "True")
        # Only the connector created here may match the enqueue's instance
        # lookup, so the test does not depend on the DB's own configuration.
        self.env["luumos.aftership.connector"].search([]).write({"store_id": False})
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
        self.order.luumos_aftership_order_id = "ORD1"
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
        # Shipped before the item existed: done, never fulfilled.
        self.picking.move_ids.write({"state": "done"})
        self.assertEqual(self.picking.state, "done")

        queue = self.env["luumos.aftership.order.data.queue"].create({
            "name": "Test queue",
            "luumos_aftership_instance_id": self.instance.id,
            "state": "draft",
        })
        self.queue_line = self.env["luumos.aftership.order.data.queue.line"].create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_instance_id": self.instance.id,
            "luumos_aftership_order_id": self.order.id,
        })

    def _run(self, item_patch_status=404):
        def _fake_http_call(self_log, method, url, **kwargs):
            if url.endswith("/items"):
                return _FakeResponse(201, {"data": {"id": "IT9"}})
            if "/items/" in url:
                return _FakeResponse(item_patch_status, {"meta": {"code": 40400}})
            return _FakeResponse(200, {"data": {"id": "ORD1", "items": []}})

        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", _fake_http_call):
            self.queue_line._process_one_order_queue_line(
                self.env["luumos.aftership.order.data.queue"])

    def _delivery_lines(self):
        return self.env["luumos.aftership.delivery.data.queue.line"].search([
            ("luumos_aftership_picking_id", "=", self.picking.id),
        ])

    def test_created_item_requeues_the_done_delivery(self):
        self._run()

        self.assertEqual(self.sol.luumos_aftership_order_item_id, "IT9")
        lines = self._delivery_lines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.luumos_aftership_fulfillment_status, "shipped")
        self.assertEqual(lines.state, "draft")

    def test_existing_item_does_not_requeue(self):
        """A plain PATCH of an item that exists changes nothing about delivery."""
        self.sol.luumos_aftership_order_item_id = "IT1"
        self._run(item_patch_status=200)

        self.assertFalse(self._delivery_lines())

    def test_fulfilled_delivery_is_left_alone(self):
        self.picking.luumos_aftership_fulfillment_id = "FUL1"
        self._run()

        self.assertFalse(self._delivery_lines())

    def test_open_delivery_is_left_alone(self):
        """It is synced when it is validated; queueing `shipped` now would lie."""
        self.picking.move_ids.write({"state": "assigned"})
        self._run()

        self.assertFalse(self._delivery_lines())

    def test_auto_sync_deliveries_off_is_honoured(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "aftership_connector_by_luumos.auto_sync_deliveries", False)
        self._run()

        self.assertEqual(self.sol.luumos_aftership_order_item_id, "IT9")
        self.assertFalse(self._delivery_lines())
