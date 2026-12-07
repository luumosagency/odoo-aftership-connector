# -*- coding: utf-8 -*-
"""Returns: finding the order, the line values and reasons the Shopify
connector needs, the refusal of a return and the storefront link."""
from odoo.tests import tagged

from .common import BridgeCase, ORDER_GID


@tagged("post_install", "-at_install", "luumos_aftership_shopify_bridge")
class TestBridgeReturns(BridgeCase):

    def test_a_return_on_a_shopify_order_names_its_origin_and_reason(self):
        order = self._order()
        new_lines = order.create_return_order_lines([(self.product, 1, "Size too small")])
        negative = new_lines.filtered(lambda l: l.product_uom_qty < 0)
        self.assertEqual(len(negative), 1)
        self.assertEqual(negative.luumos_shopify_return_origin_line_id,
                         order.order_line.filtered(lambda l: l.product_uom_qty > 0))
        self.assertEqual(negative.luumos_shopify_return_reason, "SIZE_TOO_SMALL")
        self.assertEqual(negative.luumos_shopify_return_note, "Size too small")
        self.assertEqual(negative.luumos_aftership_return_reason, "Size too small")

    def test_a_return_on_another_order_carries_no_shopify_values(self):
        order = self._order(shopify=False)
        negative = order.create_return_order_lines(
            [(self.product, 1, "Size too small")]).filtered(lambda l: l.product_uom_qty < 0)
        self.assertTrue(negative, "the return itself is still recorded")
        self.assertFalse(negative.luumos_shopify_return_origin_line_id)
        self.assertFalse(negative.luumos_shopify_return_reason)
        self.assertEqual(negative.luumos_aftership_return_reason, "Size too small")

    def test_return_reasons_map_to_shopify(self):
        order = self._order()
        self.assertEqual(order._luumos_aftership_shopify_return_reason(""), "UNKNOWN")
        self.assertEqual(order._luumos_aftership_shopify_return_reason("defective"), "DEFECTIVE")
        self.assertEqual(order._luumos_aftership_shopify_return_reason("Size too large"), "SIZE_TOO_LARGE")
        self.assertEqual(order._luumos_aftership_shopify_return_reason("Item arrived damaged"), "DEFECTIVE")
        self.assertEqual(order._luumos_aftership_shopify_return_reason("Wrong item received"), "WRONG_ITEM")
        self.assertEqual(order._luumos_aftership_shopify_return_reason("Heel too high"), "OTHER")
        connector = self.env["luumos.aftership.connector"].create({
            "name": "AfterShip", "store_id": "store-1"})
        self.env["luumos.aftership.return.reason"].create({
            "connector_id": connector.id, "name": "Heel too high",
            "luumos_shopify_return_reason": "STYLE"})
        self.assertEqual(order._luumos_aftership_shopify_return_reason("heel too high"), "STYLE",
                         "a reason configured on the instance wins over the wording")

    def test_the_order_is_found_by_its_shopify_id_or_name(self):
        order = self._order()
        Sale = self.env["sale.order"]
        self.assertEqual(Sale._luumos_aftership_find_order_for_return(
            {"external_id": "5550001001"}, "5550001001", ""), order)
        self.assertEqual(Sale._luumos_aftership_find_order_for_return(
            {}, ORDER_GID, ""), order)
        self.assertEqual(Sale._luumos_aftership_find_order_for_return(
            {}, "", "#1001"), order)
        self.assertEqual(Sale._luumos_aftership_find_order_for_return(
            {}, "", "1001"), order)
        self.assertFalse(Sale._luumos_aftership_find_order_for_return(
            {}, "999", "#9999"))

    def test_a_shopify_order_can_be_returned_without_an_rma(self):
        self.assertTrue(self._order()._luumos_aftership_can_return_without_rma())

    def test_refusing_a_return_cancels_it_in_shopify(self):
        order = self._order()
        self._delivered(order)
        picking, _credit_note = self._received_return(order)
        picking.luumos_shopify_return_id = "gid://shopify/Return/77"
        Queue = self.env["luumos.shopify.return.queue.line"]
        before = Queue.search_count([])
        picking._luumos_aftership_after_return_refused()
        line = Queue.search([], order="id desc", limit=1)
        self.assertEqual(Queue.search_count([]), before + 1)
        self.assertEqual(line.external_id, "gid://shopify/Return/77")

    def test_a_return_cancelled_in_shopify_is_declined(self):
        order = self._order()
        self._delivered(order)
        picking, _credit_note = self._received_return(order)
        self.assertFalse(picking._luumos_aftership_externally_declined())
        order.order_line.filtered(lambda l: l.luumos_aftership_return_picking_id == picking).write(
            {"luumos_shopify_return_status": "CANCELED"})
        self.assertTrue(picking._luumos_aftership_externally_declined())

    def test_the_storefront_link_is_sent_to_aftership(self):
        template = self.product.product_tmpl_id
        self.assertFalse(template._luumos_aftership_product_url())
        template.luumos_shopify_online_store_url = "https://shop.example/products/trail-runner"
        self.assertEqual(template._luumos_aftership_product_url(),
                         "https://shop.example/products/trail-runner")
