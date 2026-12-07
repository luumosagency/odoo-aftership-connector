# -*- coding: utf-8 -*-
"""A delivery recovers its order's item ids instead of failing.

A fulfillment can only name items whose sale line carries
`luumos_aftership_order_item_id`. Synced orders can reach the delivery sync without
it in two ways, and the delivery would fail "No line items to sync." on every
attempt:
the order sync adopted a remote order without stamping its items,
or a line was added after the push and AfterShip has no item for it.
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


@tagged("post_install", "-at_install", "luumos_aftership_fulfillment_item_heal")
class TestAftershipFulfillmentItemHeal(TransactionCase):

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
        self.product = self.env["product.product"].create({
            "name": "Test Shoe",
            "default_code": "test_shoe",
            "type": "consu",
        })
        self.order = self.env["sale.order"].create({
            "partner_id": partner.id,
            "order_line": [(0, 0, {
                "product_id": self.product.id,
                "product_uom_qty": 1,
                "price_unit": 100.0,
            })],
        })
        self.order.luumos_aftership_order_id = str(self.order.id)
        self.sol = self.order.order_line[0]

        warehouse = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1)
        out_type = warehouse.out_type_id
        src = warehouse.lot_stock_id
        dest = self.env.ref("stock.stock_location_customers")
        self.picking = self.env["stock.picking"].create({
            "partner_id": partner.id,
            "picking_type_id": out_type.id,
            "location_id": src.id,
            "location_dest_id": dest.id,
            "origin": self.order.name,
        })
        self.env["stock.move"].create({
            "name": self.product.name,
            "product_id": self.product.id,
            "product_uom_qty": 1,
            "product_uom": self.product.uom_id.id,
            "picking_id": self.picking.id,
            "location_id": src.id,
            "location_dest_id": dest.id,
            "sale_line_id": self.sol.id,
        })
        self.picking.sale_id = self.order

    def _run(self, remote_items):
        calls = []

        def _fake_http_call(self_log, method, url, **kwargs):
            calls.append((method, url, kwargs.get("json")))
            if method == "GET" and "/orders/" in url:
                return _FakeResponse(200, {"data": {
                    "id": str(self.order.id), "items": remote_items}})
            if method == "POST" and url.endswith("/fulfillments"):
                return _FakeResponse(201, {"data": {"id": "FUL1", "status": "processing"}})
            return _FakeResponse(200, {"data": {}})

        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", _fake_http_call):
            ok, message = self.picking._luumos_aftership_create_fulfillment(
                "processing", instance=self.instance)
        return ok, message, calls

    def test_remote_items_are_stamped_and_fulfillment_created(self):
        ok, message, calls = self._run([{"id": str(self.sol.id), "sku": "test_shoe"}])

        self.assertTrue(ok, message)
        self.assertEqual(self.sol.luumos_aftership_order_item_id, str(self.sol.id))
        self.assertEqual(self.picking.luumos_aftership_fulfillment_id, "FUL1")
        posts = [c for c in calls if c[0] == "POST" and c[1].endswith("/fulfillments")]
        self.assertEqual(posts[0][2]["line_items"], [{"id": str(self.sol.id), "quantity": 1}])

    def test_missing_remote_item_enqueues_order_resync(self):
        line_model = self.env["luumos.aftership.order.data.queue.line"]
        before = line_model.search_count([("luumos_aftership_order_id", "=", self.order.id)])

        ok, message, calls = self._run([])

        self.assertFalse(ok)
        self.assertIn("not on AfterShip yet", message)
        self.assertFalse([c for c in calls if c[1].endswith("/fulfillments")])
        after = line_model.search_count([("luumos_aftership_order_id", "=", self.order.id)])
        self.assertEqual(after, before + 1, "an order re-sync must be enqueued")

    def test_unsynced_order_keeps_the_plain_message(self):
        self.order.luumos_aftership_order_id = False
        ok, message, calls = self._run([])

        self.assertFalse(ok)
        self.assertEqual(message, "No line items to sync.")
        self.assertFalse(calls)

    def test_adopted_remote_order_gets_its_items_stamped(self):
        self.order.luumos_aftership_order_id = False
        queue = self.env["luumos.aftership.order.data.queue"].create({
            "name": "Test queue",
            "luumos_aftership_instance_id": self.instance.id,
            "state": "draft",
        })
        line = self.env["luumos.aftership.order.data.queue.line"].create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_instance_id": self.instance.id,
            "luumos_aftership_order_id": self.order.id,
        })
        remote = {"data": {
            "id": str(self.order.id),
            "number": self.order.name,
            "items": [{"id": str(self.sol.id), "sku": "test_shoe"}],
        }}

        def _fake_http_call(self_log, method, url, **kwargs):
            if method == "GET" and url.endswith(f"/orders/{self.order.id}"):
                return _FakeResponse(200, remote)
            return _FakeResponse(404, {})

        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", _fake_http_call):
            line._process_one_order_queue_line(self.env["luumos.aftership.order.data.queue"])

        self.assertEqual(line.state, "done")
        self.assertEqual(self.order.luumos_aftership_order_id, str(self.order.id))
        self.assertEqual(self.sol.luumos_aftership_order_item_id, str(self.sol.id))

    def test_a_zero_quantity_order_line_is_terminal_not_a_retry(self):
        """An order line edited down to qty 0 never gets an item.

        A move can ship after its sale line was set to quantity 0. The order
        API refuses a zero-quantity item, so the order re-sync could never
        create one — the delivery would burn all its attempts waiting.
        """
        from odoo.addons.aftership_connector_by_luumos.models\
            .luumos_aftership_queue_retry_mixin import luumos_aftership_is_terminal_queue_error

        self.sol.product_uom_qty = 0

        ok, message, calls = self._run([])

        self.assertFalse(ok)
        self.assertIn("can never exist on AfterShip", message)
        self.assertIn(self.sol.name, message)
        self.assertFalse(calls, "nothing to ask AfterShip about")
        self.assertTrue(
            luumos_aftership_is_terminal_queue_error(message),
            "the retry mixin must read this note as terminal",
        )

    def test_a_zero_quantity_line_does_not_block_its_siblings(self):
        """Only the hopeless line drops out; a stamped sibling still ships."""
        sibling = self.env["sale.order.line"].create({
            "order_id": self.order.id,
            "product_id": self.product.id,
            "product_uom_qty": 1,
            "price_unit": 100.0,
        })
        sibling.luumos_aftership_order_item_id = str(sibling.id)
        warehouse = self.picking.picking_type_id.warehouse_id
        self.env["stock.move"].create({
            "name": self.product.name,
            "product_id": self.product.id,
            "product_uom_qty": 1,
            "product_uom": self.product.uom_id.id,
            "picking_id": self.picking.id,
            "location_id": warehouse.lot_stock_id.id,
            "location_dest_id": self.env.ref("stock.stock_location_customers").id,
            "sale_line_id": sibling.id,
        })
        self.sol.product_uom_qty = 0

        ok, message, calls = self._run([])

        self.assertTrue(ok, message)
        posts = [c for c in calls if c[1].endswith("/fulfillments")]
        self.assertEqual(
            posts[0][2]["line_items"],
            [{"id": str(sibling.id), "quantity": 1}],
        )
