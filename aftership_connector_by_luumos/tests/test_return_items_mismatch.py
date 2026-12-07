# -*- coding: utf-8 -*-
"""A return never names an item AfterShip's order does not have.

AfterShip builds an order's item list once, when the order is first pushed. A
line appended later has no item there, and because a return payload names its
items by Odoo line id, AfterShip refuses the WHOLE return with 422/42200
"Request items mismatch order items" — the line would burn all its attempts
that way and the RMA would never reach AfterShip at all.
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


@tagged("post_install", "-at_install", "luumos_aftership_return_items_mismatch")
class TestAftershipReturnItemsMismatch(TransactionCase):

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
            "name": "Mismatch Shoe",
            "default_code": "mismatch_shoe",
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
        self.picking = self.env["stock.picking"].create({
            "partner_id": partner.id,
            "picking_type_id": warehouse.in_type_id.id,
            "location_id": self.env.ref("stock.stock_location_customers").id,
            "location_dest_id": warehouse.lot_stock_id.id,
            "origin": "Return of %s" % self.order.name,
        })
        self.env["stock.move"].create({
            "name": self.product.name,
            "product_id": self.product.id,
            "product_uom_qty": 1,
            "product_uom": self.product.uom_id.id,
            "picking_id": self.picking.id,
            "location_id": self.env.ref("stock.stock_location_customers").id,
            "location_dest_id": warehouse.lot_stock_id.id,
        })
        self.picking.sale_id = self.order

    def _run(self, remote_items):
        calls = []

        def _fake_http_call(self_log, method, url, **kwargs):
            calls.append((method.upper(), url, kwargs.get("json")))
            if method.upper() == "GET" and "/orders/" in url:
                return _FakeResponse(200, {"data": {
                    "id": str(self.order.id), "items": remote_items}})
            if url.endswith("/returns"):
                return _FakeResponse(201, {"data": {
                    "id": "RET1", "status": "requested"}})
            return _FakeResponse(200, {"data": {}})

        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", _fake_http_call):
            ok, message, status = \
                self.picking._luumos_aftership_api_create_wizard_return()
        return ok, message, calls

    def test_a_line_aftership_never_saw_enqueues_the_order_sync(self):
        queue_line = self.env["luumos.aftership.order.data.queue.line"]
        before = queue_line.search_count([("luumos_aftership_order_id", "=", self.order.id)])

        ok, message, calls = self._run([])

        self.assertFalse(ok)
        self.assertIn("items mismatch order items", message)
        self.assertIn(self.sol.name, message)
        self.assertFalse(
            [c for c in calls if c[1].endswith("/returns")],
            "the return must not be POSTed with an item AfterShip lacks",
        )
        after = queue_line.search_count([("luumos_aftership_order_id", "=", self.order.id)])
        self.assertEqual(after, before + 1, "an order re-sync must be enqueued")

    def test_a_line_aftership_has_is_returned_as_before(self):
        ok, message, calls = self._run(
            [{"id": str(self.sol.id), "sku": "mismatch_shoe"}])

        self.assertTrue(ok, message)
        self.assertEqual(self.sol.luumos_aftership_order_item_id, str(self.sol.id))
        posts = [c for c in calls if c[1].endswith("/returns")]
        self.assertEqual(
            posts[0][2]["return_items"],
            [{
                "external_order_item_id": str(self.sol.id),
                "intended_return_quantity": 1,
                "resolution": "refund",
            }],
        )

    def test_an_item_an_earlier_rma_used_up_is_not_named_again(self):
        """The product sits on a paid line and a free
        replacement line. The first RMA named the paid line, so AfterShip
        has nothing left to return on it; the second return must name the
        replacement line, or AfterShip refuses it with 42200
        "returnable_quantity"."""
        second = self.env["sale.order.line"].create({
            "order_id": self.order.id,
            "product_id": self.product.id,
            "product_uom_qty": 1,
            "price_unit": 0.0,
        })
        earlier = self.picking.copy({"origin": "Return of %s" % self.order.name})
        earlier.write({
            "sale_id": self.order.id,
            "luumos_aftership_return_id": "RET0",
            "luumos_aftership_return_status": "done",
            "luumos_aftership_return_payload": json.dumps({"data": {"return_items": [{
                "external_order_item_id": str(self.sol.id),
                "intended_return_quantity": 1,
            }]}}),
        })

        ok, message, calls = self._run([
            {"id": str(self.sol.id), "sku": "mismatch_shoe"},
            {"id": str(second.id), "sku": "mismatch_shoe"},
        ])

        self.assertTrue(ok, message)
        posts = [c for c in calls if c[1].endswith("/returns")]
        self.assertEqual(
            [i["external_order_item_id"] for i in posts[0][2]["return_items"]],
            [str(second.id)],
        )

    def test_a_rejected_rma_frees_its_item_again(self):
        earlier = self.picking.copy({"origin": "Return of %s" % self.order.name})
        earlier.write({
            "sale_id": self.order.id,
            "luumos_aftership_return_id": "RET0",
            "luumos_aftership_return_status": "rejected",
            "luumos_aftership_return_payload": json.dumps({"data": {"return_items": [{
                "external_order_item_id": str(self.sol.id),
                "intended_return_quantity": 1,
            }]}}),
        })

        ok, message, calls = self._run(
            [{"id": str(self.sol.id), "sku": "mismatch_shoe"}])

        self.assertTrue(ok, message)
        posts = [c for c in calls if c[1].endswith("/returns")]
        self.assertEqual(
            posts[0][2]["return_items"][0]["external_order_item_id"],
            str(self.sol.id))
