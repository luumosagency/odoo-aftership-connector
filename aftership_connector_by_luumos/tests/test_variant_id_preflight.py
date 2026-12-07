# -*- coding: utf-8 -*-
"""One GET instead of a 409 per variant.

Variant sync decides POST-vs-PATCH from the local `luumos_aftership_variant_id`.
When that stamp is missing but the variant exists on AfterShip, the POST comes
back 409/40900 and the self-heal backfills the id and re-sends as a PATCH —
two calls per variant, which adds up fast on a product with many variants.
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


@tagged("post_install", "-at_install", "luumos_aftership_variant_preflight")
class TestAftershipVariantIdPreflight(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("aftership_connector_by_luumos.api_key", "k")
        self.instance = self.env["luumos.aftership.connector"].create({
            "name": "Test instance",
            "store_id": "store-1",
        })
        self.template = self.env["product.template"].create({
            "name": "Preflight Shoe",
            "type": "consu",
            "list_price": 100.0,
        })
        self.template.luumos_aftership_template_id = "tmpl-1"
        self.product = self.template.product_variant_ids[0]
        self.product.default_code = "preflight_shoe"

        queue = self.env["luumos.aftership.product.data.queue"].create({
            "name": "Test queue",
            "luumos_aftership_instance_id": self.instance.id,
            "state": "draft",
        })
        self.line = self.env["luumos.aftership.product.data.queue.line"].create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_instance_id": self.instance.id,
            "luumos_aftership_product_id": self.product.id,
            "luumos_aftership_default_code": self.product.default_code,
            "luumos_aftership_operation": "update",
        })

    def _run(self, remote_variants, get_status=200, post_status=201):
        calls = []

        def _fake_http_call(self_log, method, url, **kwargs):
            calls.append((method.upper(), url))
            if method.upper() == "GET":
                if get_status >= 400:
                    return _FakeResponse(get_status, {})
                return _FakeResponse(200, {"data": {
                    "id": "tmpl-1", "variants": remote_variants}})
            if method.upper() == "POST":
                if post_status == 409:
                    return _FakeResponse(409, {"meta": {
                        "code": 40900,
                        "message": ("Request conflict, please confirm if there "
                                    "is any repeated idempotent key used."),
                    }})
                return _FakeResponse(post_status, {"data": {"id": "var-new"}})
            return _FakeResponse(200, {"data": {"id": "var-9"}})

        model = type(self.env["luumos.aftership.execution.log"])
        queue_model = self.env["luumos.aftership.product.data.queue.line"]
        with patch.object(model, "_http_call", _fake_http_call):
            queue_model._sync_luumos_aftership_variants(
                "https://api.aftership.com/commerce/2025-07",
                {"as-api-key": "k"},
                self.template,
                self.line,
            )
        return calls

    def test_a_variant_aftership_already_holds_is_patched_not_posted(self):
        calls = self._run([{"id": "var-9", "sku": "preflight_shoe"}])

        self.assertEqual(self.product.luumos_aftership_variant_id, "var-9")
        self.assertFalse(
            [c for c in calls if c[0] == "POST"],
            "the pre-flight GET must spare the 409 round trip",
        )
        self.assertEqual(
            [c[0] for c in calls], ["PATCH", "GET", "PATCH"],
            "template PATCH, one pre-flight GET, then the variant PATCH",
        )

    def test_a_genuinely_new_variant_is_still_posted(self):
        """The pre-flight only spares the variants AfterShip already holds."""
        calls = self._run([])

        self.assertTrue([c for c in calls if c[0] == "POST"])
        self.assertEqual(self.product.luumos_aftership_variant_id, "var-new")

    def test_a_failed_preflight_falls_back_to_the_409_self_heal(self):
        calls = self._run([], get_status=500, post_status=409)

        posts = [c for c in calls if c[0] == "POST"]
        self.assertTrue(posts, "the batch must carry on without the pre-flight")
        self.assertEqual(
            self.product.luumos_aftership_variant_id, str(self.product.id),
            "the 409 self-heal still backfills the assumed id",
        )

    def test_a_variant_already_stamped_needs_no_preflight(self):
        self.product.luumos_aftership_variant_id = "var-7"

        calls = self._run([{"id": "var-9", "sku": "preflight_shoe"}])

        self.assertFalse(
            [c for c in calls if c[0] == "GET"],
            "nothing to look up — the id is already known",
        )
        self.assertEqual(
            self.product.luumos_aftership_variant_id, "var-7",
            "a known id is never overwritten from a sync response",
        )
