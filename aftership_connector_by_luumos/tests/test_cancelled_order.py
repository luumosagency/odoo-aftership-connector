# -*- coding: utf-8 -*-
"""A cancelled order is skipped or marked `canceled`, never 422'd.

A cancelled sales-channel order is imported with every line at quantity 0.
POSTing it with `status: cancelled` (AfterShip spells it `canceled`) and
`items: []` is refused on both counts, and the line would burn its attempts
into failed_permanent.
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


@tagged("post_install", "-at_install", "luumos_aftership_cancelled_order")
class TestAftershipCancelledOrder(TransactionCase):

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
        # The shape a sales-channel cancellation leaves behind: lines at qty 0.
        self.order.order_line.write({"product_uom_qty": 0})
        self.order.write({"state": "cancel"})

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

    def _run(self):
        calls = []

        def _fake_http_call(self_log, method, url, **kwargs):
            calls.append((method, url, kwargs.get("json")))
            return _FakeResponse(200, {"data": {"id": "ORD1", "items": []}})

        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", _fake_http_call):
            self.queue_line._process_one_order_queue_line(
                self.env["luumos.aftership.order.data.queue"])
        return calls

    def test_status_maps_to_aftership_spelling(self):
        queue_model = self.env["luumos.aftership.order.data.queue"]
        self.assertEqual(queue_model._map_order_status(self.order), "canceled")

    def test_never_synced_cancelled_order_is_skipped(self):
        calls = self._run()

        self.assertFalse(calls, "a never-synced cancelled order makes no API call")
        self.assertEqual(self.queue_line.state, "done")
        self.assertIn("cancelled", self.queue_line.note)
        self.assertFalse(self.order.luumos_aftership_order_id)

    def test_synced_cancelled_order_is_patched_canceled_without_items(self):
        self.order.luumos_aftership_order_id = "ORD1"
        calls = self._run()

        patches = [c for c in calls if c[0] == "PATCH" and c[1].endswith("/orders/ORD1")]
        self.assertEqual(len(patches), 1)
        body = patches[0][2]
        self.assertEqual(body["status"], "canceled")
        self.assertNotIn("items", body, "AfterShip rejects an empty items list")
        self.assertEqual(self.queue_line.state, "done")

    def test_open_order_still_sends_its_items(self):
        self.order.write({"state": "sale"})
        self.order.order_line.write({"product_uom_qty": 1})
        payload = self.env["luumos.aftership.order.data.queue"]._order_payload(self.order)

        self.assertEqual(payload["status"], "open")
        self.assertEqual(len(payload["items"]), 1)
