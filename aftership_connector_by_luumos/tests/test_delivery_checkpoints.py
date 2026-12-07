# -*- coding: utf-8 -*-
"""The carrier's checkpoints in the delivery chatter, and a
Customer Care task whenever one of them is an exception.

The interesting cases are all about the fact that AfterShip replays the full
checkpoint history on every single webhook, and that checkpoints carry no id.
"""
import json
from datetime import timedelta

from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


def _cp(when, tag="InTransit", subtag_message="", message="", location="Wien"):
    return {
        "checkpoint_time": when,
        "tag": tag,
        "subtag_message": subtag_message,
        "message": message,
        "location": location,
    }


@tagged("post_install", "-at_install", "luumos_aftership_delivery_checkpoints")
class TestAftershipDeliveryCheckpoints(TransactionCase):

    def setUp(self):
        super().setUp()
        warehouse = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1)
        partner = self.env["res.partner"].create({"name": "Checkpoint Customer"})
        self.order = self.env["sale.order"].create({"partner_id": partner.id})
        self.picking = self.env["stock.picking"].create({
            "partner_id": partner.id,
            "picking_type_id": warehouse.out_type_id.id,
            "location_id": warehouse.lot_stock_id.id,
            "location_dest_id": self.env.ref("stock.stock_location_customers").id,
            "carrier_tracking_ref": "TEST0000000001",
            "sale_id": self.order.id,
        })
        self.project = self.env["project.project"].create(
            {"name": "Customer Care Tasks (test)"})
        self.handlers = self.env["res.users"].create([{
            "name": "Agent One Test",
            "login": "agent1.checkpoint.test",
        }, {
            "name": "Agent Two Test",
            "login": "agent2.checkpoint.test",
        }])
        self._configure(self.project, self.handlers)

    def _configure(self, project, users):
        params = self.env["ir.config_parameter"].sudo()
        params.set_param("aftership_connector_by_luumos.exception_project_id",
                         str(project.id) if project else "")
        params.set_param("aftership_connector_by_luumos.exception_user_ids",
                         ",".join(str(uid) for uid in users.ids))

    def _iso(self, hours_ago):
        return (fields.Datetime.now() - timedelta(hours=hours_ago)).isoformat() + "+00:00"

    def _notes(self):
        return self.picking.message_ids.filtered(
            lambda m: "Checkpoint:" in (m.body or ""))

    def _tasks(self):
        return self.env["project.task"].search([("project_id", "=", self.project.id)])

    # -- the chatter ----------------------------------------------------

    def test_new_checkpoints_are_posted_oldest_first(self):
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": [
            _cp(self._iso(1), message="arrived at the parcel center"),
            _cp(self._iso(3), tag="InfoReceived", message="order data received"),
        ]})
        notes = self._notes().sorted("id")
        self.assertEqual(len(notes), 2)
        self.assertIn("order data received", notes[0].body)
        self.assertIn("arrived at the parcel center", notes[1].body)
        self.assertIn("Information Received", notes[0].body)

    def test_the_note_does_not_repeat_the_status_label(self):
        """The carrier echoes the status in `subtag_message` — say it once."""
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": [_cp(
            self._iso(1), tag="OutForDelivery",
            subtag_message="Out for Delivery",
            message="Loading into delivery vehicle",
        )]})
        body = self._notes().body
        self.assertEqual(body.count("Out for Delivery"), 1)
        self.assertIn("Loading into delivery vehicle", body)

    def test_the_replayed_history_posts_nothing_a_second_time(self):
        checkpoints = [_cp(self._iso(2), message="in transit")]
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": checkpoints})
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": checkpoints})
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": checkpoints})
        self.assertEqual(len(self._notes()), 1)

    def test_only_the_new_checkpoint_of_a_replay_is_posted(self):
        first = _cp(self._iso(5), message="in transit")
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": [first]})
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": [
            first, _cp(self._iso(1), tag="Delivered",
                       message="handed over to the recipient")]})
        notes = self._notes().sorted("id")
        self.assertEqual(len(notes), 2)
        self.assertIn("handed over to the recipient", notes[1].body)

    def test_first_sight_posts_only_the_recent_history(self):
        """First sight must not dump weeks of history into every open delivery."""
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": [
            _cp(self._iso(100), tag="InfoReceived", message="ancient"),
            _cp(self._iso(50), message="old"),
            _cp(self._iso(2), message="recent"),
        ]})
        notes = self._notes()
        self.assertEqual(len(notes), 1)
        self.assertIn("recent", notes.body)
        # The silently-skipped ones are remembered, so they never surface later.
        self.assertEqual(len(json.loads(
            self.picking.luumos_aftership_checkpoint_digest)), 3)
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": [
            _cp(self._iso(100), tag="InfoReceived", message="ancient"),
            _cp(self._iso(50), message="old"),
            _cp(self._iso(2), message="recent"),
        ]})
        self.assertEqual(len(self._notes()), 1)

    def test_the_note_is_internal_and_signed_by_aftership(self):
        self.picking._luumos_aftership_sync_checkpoint_notes(
            {"checkpoints": [_cp(self._iso(1), message="in transit")]})
        note = self._notes()
        self.assertTrue(note.subtype_id.internal)
        self.assertFalse(note.partner_ids)
        self.assertEqual(note.author_id, self.env.ref(
            "aftership_connector_by_luumos.res_partner_aftership"))

    def test_the_silencing_context_is_honoured(self):
        self.picking.with_context(luumos_aftership_no_status_note=True)\
            ._luumos_aftership_sync_checkpoint_notes(
                {"checkpoints": [_cp(self._iso(1), message="in transit")]})
        self.assertFalse(self._notes())

    def test_a_payload_without_checkpoints_is_a_no_op(self):
        self.picking._luumos_aftership_sync_checkpoint_notes({})
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": []})
        self.assertFalse(self._notes())
        self.assertFalse(self.picking.luumos_aftership_checkpoint_digest)

    # -- the task -------------------------------------------------------

    def _report_exception(self, hours_ago=1,
                          reason="Shipment held at the parcel center"):
        self.picking._luumos_aftership_sync_checkpoint_notes({"checkpoints": [_cp(
            self._iso(hours_ago),
            tag="Exception",
            subtag_message="Exception",
            message=reason,
        )]})

    def test_an_exception_opens_one_task_for_both_handlers(self):
        self._report_exception()
        task = self._tasks()
        self.assertEqual(len(task), 1)
        self.assertEqual(task.user_ids, self.handlers)
        self.assertEqual(task.partner_id, self.picking.partner_id)
        self.assertIn(self.env.ref(
            "aftership_connector_by_luumos.tag_delivery_exception"), task.tag_ids)
        self.assertEqual(self.picking.luumos_aftership_exception_task_id, task)
        self.assertEqual(
            task.name, "Exception: Shipment held at the parcel center")
        self.assertFalse(task.sale_line_id)
        self.assertIn("TEST0000000001", task.description)

    def test_a_second_exception_lands_in_the_open_task(self):
        self._report_exception(hours_ago=3)
        self._report_exception(hours_ago=1, reason="Address checked")
        self.assertEqual(len(self._tasks()), 1)
        self.assertTrue(self._tasks().message_ids.filtered(
            lambda m: "Address checked" in (m.body or "")))

    def test_an_exception_after_the_task_was_done_opens_a_new_one(self):
        self._report_exception(hours_ago=3)
        self._tasks().state = "1_done"
        self._report_exception(hours_ago=1, reason="Refused by recipient")
        self.assertEqual(len(self._tasks()), 2)

    def test_a_plain_checkpoint_opens_no_task(self):
        self.picking._luumos_aftership_sync_checkpoint_notes(
            {"checkpoints": [_cp(self._iso(1), message="in transit")]})
        self.assertFalse(self._tasks())

    def test_an_old_exception_is_not_resurrected_on_first_sight(self):
        self._report_exception(hours_ago=100)
        self.assertFalse(self._tasks())
        self.assertFalse(self._notes())

    def test_without_a_project_the_note_is_still_posted(self):
        self._configure(self.env["project.project"], self.handlers)
        self._report_exception()
        self.assertEqual(len(self._notes()), 1)
        self.assertFalse(self.picking.luumos_aftership_exception_task_id)
