# -*- coding: utf-8 -*-
"""Every AfterShip status change is logged on the order's chatter.

AfterShip has no API for the notifications it sends, so customer care cannot
see from Odoo what the customer was told. The status change that triggers
each notification is the closest signal; it is posted as an internal note on
the transfer and on its sales order.
"""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "luumos_aftership_status_chatter")
class TestAftershipStatusChatter(TransactionCase):

    def setUp(self):
        super().setUp()
        warehouse = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1)
        partner = self.env["res.partner"].create({
            "name": "Chatter Customer", "email": "chatter@example.com"})
        self.order = self.env["sale.order"].create({"partner_id": partner.id})
        out_type = warehouse.out_type_id
        self.picking = self.env["stock.picking"].create({
            "partner_id": partner.id,
            "picking_type_id": out_type.id,
            "location_id": warehouse.lot_stock_id.id,
            "location_dest_id": self.env.ref("stock.stock_location_customers").id,
            "carrier_tracking_ref": "99.00.123456.78901234",
            "sale_id": self.order.id,
        })

    def _notes(self, record):
        aftership = self.env.ref("aftership_connector_by_luumos.res_partner_aftership")
        return record.message_ids.filtered(
            lambda m: m.author_id == aftership
            and m.subtype_id == self.env.ref("mail.mt_note"))

    def test_tracking_change_is_noted_on_picking_and_order(self):
        self.picking.write({"luumos_aftership_last_status": "InTransit"})
        self.picking.write({"luumos_aftership_last_status": "OutForDelivery"})
        order_notes = self._notes(self.order)
        self.assertEqual(len(order_notes), 2)
        self.assertEqual(len(self._notes(self.picking)), 2)
        first, latest = order_notes.sorted("id").mapped("body")
        self.assertIn("In Transit", first)
        self.assertIn("Out for Delivery", latest)
        self.assertIn("99.00.123456.78901234", latest)
        self.assertIn(self.picking.name, latest)

    def test_same_status_again_posts_nothing(self):
        self.picking.write({"luumos_aftership_last_status": "InTransit"})
        self.picking.write({"luumos_aftership_last_status": "InTransit"})
        self.assertEqual(len(self._notes(self.order)), 1)

    def test_clearing_the_status_posts_nothing(self):
        self.picking.write({"luumos_aftership_last_status": "InTransit"})
        self.picking.write({"luumos_aftership_last_status": False})
        self.assertEqual(len(self._notes(self.order)), 1)

    def _set_notify(self, value):
        self.env["ir.config_parameter"].sudo().set_param(
            "aftership_connector_by_luumos.returns_notify_customer", value)

    def test_return_status_change_is_noted_with_rma(self):
        self._set_notify("True")
        self.picking.write({
            "luumos_aftership_return_rma_number": "RMA-4711",
            "luumos_aftership_return_status": "submitted",
        })
        self.picking.write({"luumos_aftership_return_status": "approved"})
        notes = self._notes(self.order).sorted("id")
        self.assertEqual(len(notes), 2)
        self.assertIn("Return update on %s" % self.picking.name, notes[0].body)
        self.assertIn("Submitted", notes[0].body)
        self.assertIn("confirmation mail sent to", notes[0].body)
        self.assertIn("RMA-4711", notes[1].body)
        self.assertIn("Approved", notes[1].body)
        self.assertIn(
            "approval mail sent to Chatter Customer (chatter@example.com)",
            notes[1].body)
        self.assertNotIn("&rarr;", notes[1].body)

    def test_return_note_names_resolved_and_contact_email(self):
        self._set_notify("True")
        self.picking.luumos_aftership_return_payload = (
            '{"data": {"contact_email": "return@example.com"}}')
        self.picking.write({"luumos_aftership_return_status": "done"})
        body = self._notes(self.order).body
        self.assertIn("Resolved", body)
        self.assertIn(
            "resolution mail sent to Chatter Customer (return@example.com)", body)

    def test_return_note_claims_no_mail_when_notifications_are_off(self):
        self._set_notify("False")
        self.picking.write({"luumos_aftership_return_status": "approved"})
        body = self._notes(self.order).body
        self.assertIn("Approved", body)
        self.assertNotIn("mail", body)

    def test_tracking_note_is_one_compact_line(self):
        self.picking.write({"luumos_aftership_last_status": "InTransit"})
        body = self._notes(self.order).body
        self.assertIn("Tracking update on %s" % self.picking.name, body)
        self.assertNotIn("notification set up", body)

    def test_unrelated_write_posts_nothing(self):
        self.picking.write({"luumos_aftership_last_error": "boom"})
        self.assertFalse(self._notes(self.order))

    def test_context_flag_silences_backfills(self):
        self.picking.with_context(luumos_aftership_no_status_note=True).write(
            {"luumos_aftership_last_status": "Delivered"})
        self.assertFalse(self._notes(self.order))

    def test_picking_without_order_still_noted(self):
        self.picking.sale_id = False
        self.picking.write({"luumos_aftership_last_status": "Delivered"})
        self.assertEqual(len(self._notes(self.picking)), 1)
        self.assertFalse(self._notes(self.order))

    def test_note_is_internal_not_sent_to_customer(self):
        self.picking.write({"luumos_aftership_last_status": "Delivered"})
        note = self._notes(self.order)
        self.assertTrue(note.subtype_id.internal)
        self.assertFalse(note.partner_ids)

    def test_note_is_signed_by_the_archived_aftership_contact(self):
        self.picking.write({"luumos_aftership_last_status": "Delivered"})
        aftership = self.env.ref("aftership_connector_by_luumos.res_partner_aftership")
        self.assertEqual(self._notes(self.order).author_id, aftership)
        self.assertEqual(aftership.name, "AfterShip")
        self.assertFalse(aftership.active)
        self.assertTrue(aftership.image_128)
        self.assertNotIn(aftership, self.order.message_partner_ids)
