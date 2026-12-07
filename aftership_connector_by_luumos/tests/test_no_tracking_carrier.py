# -*- coding: utf-8 -*-
"""A delivery that can never carry a tracking closes, it does not fail.

Some carriers (franking products such as Swiss Post WebStamp, plain letter
mail) never issue a tracking number. Their tracking queue line must not fail
"Missing carrier or tracking reference." into `failed_permanent`, where it
would bury the real failures.
"""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "luumos_aftership_no_tracking_carrier")
class TestAftershipNoTrackingCarrier(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param(
            "aftership_connector_by_luumos.outgoing_picking_type_ids", ""
        )
        self.warehouse = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1
        )
        self.partner = self.env["res.partner"].create({"name": "Test Customer"})
        ship_product = self.env["product.product"].create({
            "name": "Shipping",
            "type": "service",
        })
        self.webstamp = self.env["delivery.carrier"].create({
            "name": "Swiss Post WebStamp",
            "product_id": ship_product.id,
            "luumos_aftership_no_tracking_number": True,
        })
        self.tracked = self.env["delivery.carrier"].create({
            "name": "Swiss Post Priority",
            "product_id": ship_product.id,
        })
        self.queue = self.env["luumos.aftership.tracking.data.queue"].create({})

    def _picking(self, carrier, picking_type=None):
        picking_type = picking_type or self.warehouse.out_type_id
        return self.env["stock.picking"].create({
            "partner_id": self.partner.id,
            "picking_type_id": picking_type.id,
            "location_id": picking_type.default_location_src_id.id
            or self.warehouse.lot_stock_id.id,
            "location_dest_id": picking_type.default_location_dest_id.id
            or self.env.ref("stock.stock_location_customers").id,
            "carrier_id": carrier.id if carrier else False,
        })

    def _line(self, picking):
        return self.env["luumos.aftership.tracking.data.queue.line"].create({
            "luumos_aftership_queue_id": self.queue.id,
            "luumos_aftership_picking_id": picking.id,
        })

    def _process(self, line):
        line._process_one_tracking_queue_line(self.env["luumos.aftership.tracking.data.queue"])

    def test_flagged_carrier_closes_done_with_reason(self):
        line = self._line(self._picking(self.webstamp))
        self._process(line)
        self.assertEqual(line.state, "done")
        self.assertIn("issues no tracking number", line.note)
        self.assertEqual(line.luumos_aftership_attempt_count, 0)

    def test_unflagged_carrier_without_number_still_fails(self):
        line = self._line(self._picking(self.tracked))
        self._process(line)
        self.assertNotEqual(line.state, "done")
        self.assertIn("Missing carrier or tracking reference", line.note)
        self.assertEqual(line.luumos_aftership_attempt_count, 1)

    def test_no_carrier_still_fails(self):
        line = self._line(self._picking(False))
        self._process(line)
        self.assertNotEqual(line.state, "done")
        self.assertIn("Missing carrier or tracking reference", line.note)

    def test_incoming_picking_closes_done_with_reason(self):
        line = self._line(self._picking(self.tracked, self.warehouse.in_type_id))
        self._process(line)
        self.assertEqual(line.state, "done")
        self.assertIn("not an outgoing delivery", line.note)

    def test_excluded_operation_type_closes_done_with_reason(self):
        other_type = self.warehouse.out_type_id.copy({"name": "Other Out"})
        self.env["ir.config_parameter"].sudo().set_param(
            "aftership_connector_by_luumos.outgoing_picking_type_ids",
            str(self.warehouse.out_type_id.id),
        )
        line = self._line(self._picking(self.tracked, other_type))
        self._process(line)
        self.assertEqual(line.state, "done")
        self.assertIn("excluded by the AfterShip tracking filter", line.note)

    def test_enqueue_skips_flagged_carrier(self):
        line_model = self.env["luumos.aftership.tracking.data.queue.line"]
        webstamp_picking = self._picking(self.webstamp)
        tracked_picking = self._picking(self.tracked)
        (webstamp_picking | tracked_picking)._luumos_aftership_enqueue_tracking()
        self.assertFalse(line_model.search([
            ("luumos_aftership_picking_id", "=", webstamp_picking.id),
        ]))
        self.assertTrue(line_model.search([
            ("luumos_aftership_picking_id", "=", tracked_picking.id),
        ]))

    # A sale handed over at a store counter has no address, so no carrier,
    # and nothing is posted. A sales-channel integration says which orders
    # are counter sales through `_luumos_aftership_is_counter_sale`; here the
    # hook is patched to read a marker on the order.

    def _patch_counter_sale_hook(self):
        patcher = patch.object(
            type(self.env["stock.picking"]), "_luumos_aftership_is_counter_sale",
            lambda picking: picking.sale_id.client_order_ref == "COUNTER",
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _sale_picking(self, carrier, is_counter_sale):
        self._patch_counter_sale_hook()
        sale = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "client_order_ref": "COUNTER" if is_counter_sale else False,
        })
        picking = self._picking(carrier)
        picking.group_id = self.env["procurement.group"].create({
            "name": sale.name,
            "sale_id": sale.id,
        })
        self.assertEqual(picking.sale_id, sale)
        return picking

    def test_pos_counter_sale_closes_done_with_reason(self):
        line = self._line(self._sale_picking(False, is_counter_sale=True))
        self._process(line)
        self.assertEqual(line.state, "done")
        self.assertIn("handed over at the counter", line.note)
        self.assertEqual(line.luumos_aftership_attempt_count, 0)

    def test_pos_order_with_carrier_still_needs_a_number(self):
        line = self._line(self._sale_picking(self.tracked, is_counter_sale=True))
        self._process(line)
        self.assertNotEqual(line.state, "done")
        self.assertIn("Missing carrier or tracking reference", line.note)

    def test_non_pos_order_without_carrier_still_fails(self):
        line = self._line(self._sale_picking(False, is_counter_sale=False))
        self._process(line)
        self.assertNotEqual(line.state, "done")
        self.assertIn("Missing carrier or tracking reference", line.note)

    def test_enqueue_skips_pos_counter_sale(self):
        line_model = self.env["luumos.aftership.tracking.data.queue.line"]
        counter = self._sale_picking(False, is_counter_sale=True)
        shipped = self._sale_picking(self.tracked, is_counter_sale=True)
        (counter | shipped)._luumos_aftership_enqueue_tracking()
        self.assertFalse(line_model.search([
            ("luumos_aftership_picking_id", "=", counter.id),
        ]))
        self.assertTrue(line_model.search([
            ("luumos_aftership_picking_id", "=", shipped.id),
        ]))
