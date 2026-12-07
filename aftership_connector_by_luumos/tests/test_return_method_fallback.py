# -*- coding: utf-8 -*-
"""The /returns POST retries once with the other return method.

AfterShip enforces that `return_method.type` matches the method the order's
Return Portal routing rule resolved to, and exposes no way to ask which rule
that is. These tests pin the retry down at the only layer that can be tested
without a live store: `_http_call` is mocked, so what is asserted is exactly
what goes on the wire and what comes back out of the helper.
"""
import json
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

REFUSAL = {
    "meta": {
        "code": 42200,
        "type": "UnprocessableEntity",
        "message": "Invalid return method",
    }
}
# Same 42200, different rejection: the `request_body.status` one.
OTHER_422 = {
    "meta": {
        "code": 42200,
        "type": "UnprocessableEntity",
        "message": "`status` is not allowed",
    }
}
CREATED = {"meta": {"code": 201}, "data": {"id": "ret_1", "approval_status": "submitted"}}


class _FakeResponse:
    def __init__(self, status_code, body):
        self.status_code = status_code
        self._body = body
        self.text = json.dumps(body)

    def json(self):
        return self._body


@tagged("post_install", "-at_install", "luumos_aftership_return_method")
class TestAftershipReturnMethodFallback(TransactionCase):

    def setUp(self):
        super().setUp()
        self.picking = self.env["stock.picking"].create({
            "picking_type_id": self.env.ref("stock.picking_type_out").id,
        })
        self.url = "https://api.aftership.com/returns/2026-01/returns"
        self.payload = {
            "order": {"external_id": "1"},
            "return_items": [],
            "return_method": {
                "type": "customer_courier",
                "refund_destination": "original_payment",
            },
        }

    def _post(self, responses):
        """Run the helper with `_http_call` answering `responses` in order."""
        sent = []

        def _fake_http_call(self_log, method, url, **kwargs):
            sent.append(kwargs.get("json"))
            return responses[len(sent) - 1]

        model = type(self.env["luumos.aftership.execution.log"])
        with patch.object(model, "_http_call", _fake_http_call):
            response, payload = self.picking._luumos_aftership_post_return_with_method_fallback(
                self.url, dict(self.payload), {}, "return_create_wizard")
        return response, payload, sent

    def test_retry_with_other_method_on_invalid_return_method(self):
        """422 / 42200 "Invalid return method" → one retry with retailer_label."""
        response, payload, sent = self._post([
            _FakeResponse(422, REFUSAL),
            _FakeResponse(201, CREATED),
        ])

        self.assertEqual(len(sent), 2, "the refusal must be retried exactly once")
        self.assertEqual(sent[0]["return_method"]["type"], "customer_courier")
        self.assertEqual(sent[1]["return_method"]["type"], "retailer_label")
        # Everything but the method is carried over untouched.
        self.assertEqual(sent[1]["order"], self.payload["order"])
        self.assertEqual(
            sent[1]["return_method"]["refund_destination"], "original_payment")
        # The caller gets the accepted response and the payload that earned it,
        # so its own logging records what was really sent.
        self.assertEqual(response.status_code, 201)
        self.assertEqual(payload["return_method"]["type"], "retailer_label")
        # The refusal is on the record's log, naming the zone that flipped.
        logs = self.env["luumos.aftership.log"].search([
            ("picking_id", "=", self.picking.id),
            ("operation", "=", "return_create_wizard"),
            ("level", "=", "warning"),
        ])
        self.assertEqual(len(logs), 1)
        self.assertIn("retailer_label", logs.message)

    def test_no_retry_on_a_different_422(self):
        """42200 is AfterShip's generic UnprocessableEntity — match the message."""
        response, payload, sent = self._post([_FakeResponse(422, OTHER_422)])

        self.assertEqual(len(sent), 1, "an unrelated 422 must not be retried")
        self.assertEqual(response.status_code, 422)
        self.assertEqual(payload["return_method"]["type"], "customer_courier")

    def test_no_retry_when_accepted(self):
        response, payload, sent = self._post([_FakeResponse(201, CREATED)])

        self.assertEqual(len(sent), 1)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(payload["return_method"]["type"], "customer_courier")

    def test_non_json_body_is_not_a_refusal(self):
        class _Html(_FakeResponse):
            def json(self):
                raise ValueError("not json")

        self.assertFalse(
            self.picking._luumos_aftership_invalid_return_method_refusal(_Html(422, {})))
