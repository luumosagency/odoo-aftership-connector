# -*- coding: utf-8 -*-
"""An order line AfterShip has never seen gets created, not 404'd.

AfterShip builds an order's item list once, when the order is first pushed.
Anything added afterwards — an exchange replacement line is the everyday case
— has no item for the per-item PATCH to update, so the PATCH 404s. Without
creating the item, the line would die there permanently, taking the Create
Return wizard and the fulfillment sync with it.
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


@tagged("post_install", "-at_install", "luumos_aftership_order_item_create")
class TestAftershipOrderItemCreate(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("aftership_connector_by_luumos.api_key", "k")
        self.instance = self.env["luumos.aftership.connector"].create({
            "name": "Test instance",
            "store_id": "store-1",
        })
        country = self.env.ref("base.ch")
        partner = self.env["res.partner"].create({
            "name": "Test Customer",
            "email": "test@example.com",
            "street": "Teststrasse 1",
            "city": "Bern",
            "zip": "3000",
            "country_id": country.id,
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
        # The order is already on AfterShip: that is the PATCH path, the only
        # one where a missing item can be reached at all.
        self.order.luumos_aftership_order_id = "ORD1"
        self.sol = self.order.order_line[0]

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

    def _run(self, item_patch_status=404, item_create=None):
        """Process the queue line with every HTTP call mocked."""
        calls = []
        create_response = item_create or _FakeResponse(201, {"data": {"id": "IT9"}})

        def _fake_http_call(self_log, method, url, **kwargs):
            calls.append((method, url))
            if url.endswith("/items"):               # create an order item
                return create_response
            if "/items/" in url:                     # update an order item
                return _FakeResponse(item_patch_status, {"meta": {"code": 40400}})
            return _FakeResponse(200, {"data": {"id": "ORD1", "items": []}})

        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", _fake_http_call):
            self.queue_line._process_one_order_queue_line(
                self.env["luumos.aftership.order.data.queue"])
        return calls

    def test_missing_item_is_created_and_stamped(self):
        calls = self._run()

        creates = [c for c in calls if c[0] == "POST" and c[1].endswith("/items")]
        self.assertEqual(len(creates), 1, "the 404'd item must be created once")
        self.assertTrue(creates[0][1].endswith("/orders/ORD1/items"))
        # The stamp is the whole point: an empty luumos_aftership_order_item_id is
        # what breaks the return wizard and _luumos_aftership_fulfillment_line_items.
        self.assertEqual(self.sol.luumos_aftership_order_item_id, "IT9")
        self.assertEqual(self.queue_line.state, "done")

    def test_create_falls_back_to_our_own_line_id(self):
        """An empty create response still identifies the item: Odoo chose its id."""
        self._run(item_create=_FakeResponse(201, {}))

        self.assertEqual(self.sol.luumos_aftership_order_item_id, str(self.sol.id))
        self.assertEqual(self.queue_line.state, "done")

    def test_existing_item_is_not_created(self):
        self.sol.luumos_aftership_order_item_id = "IT1"
        calls = self._run(item_patch_status=200)

        self.assertFalse([c for c in calls if c[0] == "POST" and c[1].endswith("/items")])
        self.assertEqual(self.sol.luumos_aftership_order_item_id, "IT1")
        self.assertEqual(self.queue_line.state, "done")

    def test_failed_create_fails_the_line_without_stamping(self):
        self._run(item_create=_FakeResponse(422, {"meta": {"code": 42200}}))

        self.assertFalse(self.sol.luumos_aftership_order_item_id)
        self.assertEqual(self.queue_line.state, "failed")
        self.assertIn("422", self.queue_line.note or "")
