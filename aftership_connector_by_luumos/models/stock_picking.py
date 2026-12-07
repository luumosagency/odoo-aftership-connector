# -*- coding: utf-8 -*-
import json
import logging
import re

import pytz
from dateutil import parser
from markupsafe import Markup

from odoo import models, fields, api, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


AFTERSHIP_STATUS_LABELS = {
    "InfoReceived": "Information Received",
    "InTransit": "In Transit",
    "OutForDelivery": "Out for Delivery",
    "AttemptFail": "Failed Attempt",
    "Delivered": "Delivered",
    "AvailableForPickup": "Available for Pickup",
    "Exception": "Exception",
    "Expired": "Expired",
    "Pending": "Pending",
}


# AfterShip enforces a forward-only fulfillment lifecycle and
# rejects anything else on POST /fulfillments/{id}/update-status with
# HTTP 422 `{"path": "request_body.status", "info": "`status` is not
# allowed."}`. That message reads like a schema error, but it means
# "this status is not allowed FOR THIS FULFILLMENT RIGHT NOW": the identical
# POST to the identical endpoint succeeds on a fulfillment that has not yet
# reached the status, and 422s on one that already has.
#
# Vocabulary taken from the Commerce API OpenAPI spec (request body of
# POST /fulfillments/{id}/update-status), not from guesswork. Two parallel
# branches:
#   delivery_method = shipping: pending → processing → shipped   (+ canceled)
#   delivery_method = pickup:   pending → processing → ready_for_pickup
#                                       → picked_up             (+ canceled)
# Merchants may also define custom statuses, which is why an unknown value
# means "no opinion" below rather than "skip".
#
# NOTE: `delivered` is deliberately absent — it is a *tracking* status, not a
# fulfillment one. Never invent vocabulary here: a status AfterShip does not
# know is pushed to every matching picking before anyone notices.
#
# Ranks are "how far along", so `>=` means at-or-past. The two branches never
# mix on one fulfillment, so sharing a scale is safe.
AFTERSHIP_FULFILLMENT_STATUS_RANK = {
    "pending": 0,
    "processing": 1,
    "ready_for_pickup": 2,
    "shipped": 3,
    "picked_up": 3,
}
# Nothing may follow these. `canceled` is a legal *target* from any earlier
# state, so it is intentionally not in the rank table above — a cancel must
# always be allowed through.
AFTERSHIP_FULFILLMENT_DEAD_STATUSES = ("canceled", "cancelled")


class StockPicking(models.Model):
    _inherit = "stock.picking"

    luumos_aftership_tracking_id = fields.Char(string="AfterShip Tracking ID", copy=False, readonly=True)
    luumos_aftership_created = fields.Boolean(string="AfterShip Created", default=False, copy=False, readonly=True)
    luumos_aftership_last_error = fields.Text(string="AfterShip Last Error", copy=False, readonly=True)
    luumos_aftership_last_update_date = fields.Datetime(string="AfterShip Last Tracking Update", copy=False, readonly=True)

    # technical key from AfterShip (e.g. InfoReceived, InTransit, Delivered, ...)
    luumos_aftership_last_status = fields.Char(string="AfterShip Last Status", copy=False, readonly=True)

    # human-readable label for UI
    luumos_aftership_last_status_label = fields.Char(
        string="AfterShip Status Label",
        compute="_compute_luumos_aftership_status_label",
        store=True,
        readonly=True,
    )

    # badge key (selection) - IMPORTANT: selection label is human-readable
    luumos_aftership_status_badge_key = fields.Selection(
        selection=[(k, AFTERSHIP_STATUS_LABELS[k]) for k in AFTERSHIP_STATUS_LABELS],
        string="AfterShip Status",
        compute="_compute_luumos_aftership_status_label",
        store=True,
        readonly=True,
    )

    luumos_aftership_arrival_date = fields.Datetime(string="AfterShip Arrival", copy=False, readonly=True)
    luumos_aftership_fulfillment_id = fields.Char(string="AfterShip Fulfillment ID", copy=False, readonly=True)
    luumos_aftership_fulfillment_status = fields.Char(string="AfterShip Fulfillment Status", copy=False, readonly=True)

    @api.model
    def _luumos_aftership_allowed_outgoing_picking_type_ids(self):
        raw = (self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.outgoing_picking_type_ids"
        ) or "").strip()
        return {int(x) for x in raw.split(",") if x.strip().isdigit()}

    def _luumos_aftership_is_untracked_counter_sale(self):
        """A sale handed over at a store counter: nothing to track.

        Such a delivery is validated right after it is created, with no
        shipping address and therefore no carrier, and nothing goes by post.
        Only the carrier-less case counts: a counter sale shipped to the
        customer gets a carrier and stays tracked, and a carrier-less
        delivery from any other channel keeps failing, because that is how a
        broken carrier assignment shows up.
        """
        self.ensure_one()
        return bool(not self.carrier_id and self._luumos_aftership_is_counter_sale())

    def _luumos_aftership_is_counter_sale(self):
        """Extension point: does this delivery belong to a point-of-sale order?

        Override it in a sales-channel integration that knows its point-of-
        sale orders. A counter sale without a carrier is not tracked in
        AfterShip. The default answers False.
        """
        self.ensure_one()
        return False

    @api.depends("luumos_aftership_last_status")
    def _compute_luumos_aftership_status_label(self):
        for rec in self:
            key = rec.luumos_aftership_last_status or False
            rec.luumos_aftership_status_badge_key = key if key in AFTERSHIP_STATUS_LABELS else False
            rec.luumos_aftership_last_status_label = AFTERSHIP_STATUS_LABELS.get(key) if key else False

    # AfterShip exposes no API or webhook for the e-mails / SMS it
    # sends, so the closest Odoo can get to "the customer was told" is the
    # status change that triggers them. Every change of the tracking status
    # (delivery) or the return status (return transfer) is written to the
    # transfer's and the sales order's chatter as an internal note — whatever
    # path wrote it: webhook, polling queue or the response to this module's
    # own API call. `luumos_aftership_no_status_note` in the context silences it (backfills).
    AFTERSHIP_NOTE_FIELDS = ("luumos_aftership_last_status", "luumos_aftership_return_status")

    def write(self, vals):
        watched = [f for f in self.AFTERSHIP_NOTE_FIELDS if f in vals]
        if not watched or self.env.context.get("luumos_aftership_no_status_note"):
            return super().write(vals)
        before = {rec.id: {f: rec[f] for f in watched} for rec in self}
        res = super().write(vals)
        for rec in self:
            for field_name in watched:
                old, new = before[rec.id][field_name], rec[field_name]
                if new and new != old:
                    rec._luumos_aftership_post_status_note(field_name, old, new)
        return res

    # Return statuses AfterShip mails the customer about, with the
    # name of the mail. The mail itself is AfterShip's; Odoo only knows the
    # status that triggers it and whether this module's API calls ask for notifications
    # (`returns_notify_customer`), so the note says "sent" on that basis.
    AFTERSHIP_RETURN_STATUS_LABELS = {
        "submitted": "Submitted",
        "approved": "Approved",
        "rejected": "Rejected",
        "received": "Received",
        "done": "Resolved",
        "expired": "Expired",
    }
    AFTERSHIP_RETURN_MAILS = {
        "submitted": "confirmation mail",
        "approved": "approval mail",
        "rejected": "rejection mail",
        "received": "receipt mail",
        "done": "resolution mail",
    }

    def _luumos_aftership_return_mail_recipient(self):
        """Name and address AfterShip mails about this return: the return's
        contact e-mail, else the customer's."""
        self.ensure_one()
        partner = self.partner_id or self.sale_id.partner_id
        email = False
        if hasattr(self, "_luumos_aftership_return_data"):
            try:
                email = self._luumos_aftership_return_data().get("contact_email")
            except Exception:
                email = False
        email = email or partner.email or self.sale_id.partner_id.email
        return partner.name or self.sale_id.partner_id.name, email

    def _luumos_aftership_status_note_body(self, field_name, old, new):
        """One compact line:
        "Return update on WH/RET/00001 to Approved and approval mail sent to
        Jane Doe (jane@example.com)."
        """
        self.ensure_one()
        if field_name == "luumos_aftership_last_status":
            return Markup("<p>Tracking update on %s%s to <b>%s</b>.</p>") % (
                self.name,
                Markup(" (%s)") % self.carrier_tracking_ref
                if self.carrier_tracking_ref else "",
                AFTERSHIP_STATUS_LABELS.get(new, new),
            )
        label = self.AFTERSHIP_RETURN_STATUS_LABELS.get(new) or \
            str(new).replace("_", " ").capitalize()
        rma = self.luumos_aftership_return_rma_number
        line = Markup("Return update on %s%s to <b>%s</b>") % (
            self.name, Markup(" (RMA %s)") % rma if rma else "", label)
        mail = self.AFTERSHIP_RETURN_MAILS.get(new)
        if mail and self.env["stock.picking"]._luumos_aftership_returns_notify_customer():
            name, email = self._luumos_aftership_return_mail_recipient()
            if name or email:
                who = Markup("%s (%s)") % (name, email) if name and email \
                    else (name or email)
                line += Markup(" and %s sent to %s") % (mail, who)
        return Markup("<p>%s.</p>") % line

    def _luumos_aftership_post_status_note(self, field_name, old, new):
        """Log one status change on the transfer and on its sales order.

        A chatter failure must never cost the sync its status write, so the
        notes run in a savepoint and only log on error.
        """
        self.ensure_one()
        try:
            body = self._luumos_aftership_status_note_body(field_name, old, new)
            author = self.env.ref(
                "aftership_connector_by_luumos.res_partner_aftership",
                raise_if_not_found=False,
            ) or self.env.ref("base.partner_root", raise_if_not_found=False)
            post_vals = {
                "body": body,
                "message_type": "comment",
                "subtype_xmlid": "mail.mt_note",
                "author_id": author.id if author else False,
            }
            with self.env.cr.savepoint():
                self.sudo().message_post(**post_vals)
                if self.sale_id:
                    self.sale_id.sudo().message_post(**post_vals)
        except Exception:
            _logger.exception(
                "AfterShip: could not log %s change %s -> %s on %s",
                field_name, old, new, self.name,
            )

    def _luumos_aftership_needs_unannounced_sync(self):
        """True when this validated incoming picking must be created in AfterShip.

        Only incoming pickings without an AfterShip return qualify, and only
        when `_luumos_aftership_is_unannounced_return` says so.
        """
        self.ensure_one()
        if self.picking_type_code != "incoming" or self.luumos_aftership_return_id:
            return False
        return bool(self._luumos_aftership_is_unannounced_return())

    def _luumos_aftership_is_unannounced_return(self):
        """Extension point: is this an unannounced return to create in AfterShip?

        A parcel can come back without an RMA (the customer sent it without
        using the returns portal). Override it in a warehouse (3PL)
        integration that recognises such returns: when it answers True for a
        validated incoming picking, the connector creates the return in
        AfterShip, approves it and marks the items received, so AfterShip's
        reporting stays complete. The default answers False.
        """
        self.ensure_one()
        return False

    def button_validate(self):
        # A replacement delivery for an AfterShip exchange is
        # created as soon as the return is registered, so it is visible and its
        # stock is reserved — but it must not leave the warehouse before the
        # returned item is back, unless the instance says otherwise. Blocking
        # here rather than leaving the picking in a soft state is deliberate:
        # a warehouse (or 3PL) that works the outgoing queue by validating
        # whatever is ready would ship a merely-unusual picking.
        held = self.filtered("luumos_aftership_exchange_on_hold")
        if held:
            raise UserError(_(
                "These replacement deliveries are on hold until the matching "
                "return arrives:\n%s\n\nValidate the incoming return first — "
                "the hold then clears itself — or press Release Exchange to "
                "ship before the return is back."
            ) % "\n".join("- %s" % p.display_name for p in held))

        res = super().button_validate()
        done = self.filtered(lambda p: p.state == "done")
        incoming = done.filtered(lambda p: p.picking_type_code == "incoming")
        outgoing = done.filtered(lambda p: p.picking_type_code == "outgoing")

        auto_returns = self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_returns")
        for picking in incoming:
            if auto_returns or picking.luumos_aftership_return_id:
                picking._luumos_aftership_receive_return_items()
            # The credit note is an accounting step, not an
            # AfterShip one, so it runs whether or not the picking has an
            # luumos_aftership_return_id: returns on orders never synced to
            # AfterShip (POS / pickingless / marketplace) must get their
            # credit note too, or the customer is never refunded and nothing
            # errors. The method itself only acts on sale order lines linked
            # to THIS return picking, so it is a no-op for receipts and
            # non-return incoming transfers.
            picking._luumos_aftership_create_return_credit_note()
            # The returned goods are physically back — let the
            # replacement ship. No-op unless this return has held exchange
            # deliveries and the instance releases on receipt.
            picking._luumos_aftership_release_exchange_deliveries()
            # The exchange invoice is normally raised from the
            # outgoing branch when the replacement ships. It misses that moment
            # whenever the replacement shipped before the return came back
            # (`immediate` release mode, or a manual release).
            # Catch up here — idempotent, since it invoices qty_to_invoice.
            for delivery in picking.luumos_aftership_exchange_delivery_ids.filtered(
                    lambda p: p.state == "done"):
                delivery._luumos_aftership_create_exchange_invoice()
            # Deliberately AFTER the accounting steps above: the credit note
            # and the exchange-invoice catch-up are the money-correct part of
            # this branch and must not be put at risk by a queue write.
            if picking.luumos_aftership_is_exchange:
                picking._luumos_aftership_exchange_return_received()
            # Covers the `immediate` release mode, where the
            # replacement already shipped and the return coming in is the last
            # step of the swap.
            picking._luumos_aftership_maybe_resolve_exchange()
            if not picking.luumos_aftership_return_id and auto_returns \
                    and picking._luumos_aftership_needs_unannounced_sync():
                picking._luumos_aftership_enqueue_unannounced_return_sync()

        auto_deliveries = self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_deliveries")
        if auto_deliveries:
            outgoing._luumos_aftership_enqueue_delivery_status("shipped")
        if self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_tracking"):
            outgoing._luumos_aftership_enqueue_tracking()
        for picking in outgoing:
            if picking.sale_id and self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_orders"):
                picking.sale_id.with_context(luumos_aftership_auto_sync=True).action_luumos_aftership_order_sync()
            # The usual finishing order — the return came back
            # first, which released this replacement, and shipping it completes
            # the exchange. Nothing else would ever close the RMA, because an
            # exchange never produces the refund the normal close triggers on.
            if picking.luumos_aftership_exchange_for_return_id:
                # Invoice the replacement leg, tagged `exchange`,
                # and reconcile it against the `return`-tagged credit note the
                # incoming return raised. Two offsetting documents rather than
                # one 0.00 invoice, so returned and exchanged volume stay
                # separable in reporting.
                picking._luumos_aftership_create_exchange_invoice()
                picking.luumos_aftership_exchange_for_return_id._luumos_aftership_maybe_resolve_exchange()

        return res

    def _luumos_aftership_exchange_return_received(self):
        """Extension point: the returned goods of an exchange are back.

        Called when the incoming return of an AfterShip exchange is
        validated, after the credit note and the exchange-invoice catch-up.
        This is the moment a sales channel that needs the replacement items
        on its return (exchange line items) can create it. Keep it a queue
        write: it runs inside the warehouse validation. The default does
        nothing.
        """
        self.ensure_one()

    def _luumos_aftership_delivery_hook_targets(self, states):
        """Pickings that a lifecycle hook may enqueue a delivery sync for.

        The action_confirm / action_assign overrides must not enqueue for
        EVERY picking in self, regardless of type or state. Odoo's stock
        scheduler (and other bulk jobs) call action_assign on recordsets
        that include old, already-done pickings — an unguarded hook would
        re-enqueue a `processing` sync for each of them on every scheduler
        run, and every cleanup of failed lines would be followed by a full
        re-flood on the next sweep.

        Only outgoing pickings in an explicitly-allowed pre-shipment state
        may enqueue. Done pickings are handled by button_validate
        ("shipped"), cancelled ones never sync.
        """
        return self.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state in states
        )

    def action_confirm(self):
        res = super().action_confirm()
        if self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_deliveries"):
            targets = self._luumos_aftership_delivery_hook_targets(
                ("confirmed", "waiting", "assigned")
            )
            if targets:
                targets._luumos_aftership_enqueue_delivery_status("pending")
        return res

    def action_assign(self):
        res = super().action_assign()
        if self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_deliveries"):
            targets = self._luumos_aftership_delivery_hook_targets(("assigned",))
            if targets:
                targets._luumos_aftership_enqueue_delivery_status("processing")
        return res

    def _luumos_aftership_enqueue_delivery_status(self, status):
        STATUS_ORDER = {"pending": 0, "processing": 1, "shipped": 2}
        queue_model = self.env["luumos.aftership.delivery.data.queue"]
        line_model = self.env["luumos.aftership.delivery.data.queue.line"]
        now_dt = fields.Datetime.now()

        instance = self.env["luumos.aftership.connector"].search([("store_id", "!=", False)], limit=1)
        if not instance:
            return False

        pickings = self.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and p.sale_id
            and instance._luumos_aftership_order_matches_prefix_filter(p.sale_id.name)
        )
        if not pickings:
            return False

        picking_ids = pickings.ids

        # Cancel stale draft lines with a lower status for these pickings
        current_order = STATUS_ORDER.get(status, -1)
        stale_statuses = [s for s, o in STATUS_ORDER.items() if o < current_order]
        if stale_statuses:
            stale_lines = line_model.search([
                ("luumos_aftership_instance_id", "=", instance.id),
                ("state", "=", "draft"),
                ("luumos_aftership_queue_id.state", "=", "draft"),
                ("luumos_aftership_picking_id", "in", picking_ids),
                ("luumos_aftership_fulfillment_status", "in", stale_statuses),
            ])
            if stale_lines:
                stale_queues = stale_lines.mapped("luumos_aftership_queue_id")
                stale_lines.unlink()
                for queue in stale_queues:
                    if queue.exists():
                        queue_model._luumos_aftership_update_queue_state(queue)

        existing_lines = line_model.search([
            ("luumos_aftership_instance_id", "=", instance.id),
            ("state", "=", "draft"),
            ("luumos_aftership_queue_id.state", "=", "draft"),
            ("luumos_aftership_picking_id", "in", picking_ids),
            ("luumos_aftership_fulfillment_status", "=", status),
        ])
        existing_picking_ids = set(existing_lines.mapped("luumos_aftership_picking_id").ids)
        picking_ids = [pid for pid in picking_ids if pid not in existing_picking_ids]
        if not picking_ids:
            return False

        for index, chunk in enumerate(
            [picking_ids[i:i + 50] for i in range(0, len(picking_ids), 50)],
            start=1,
        ):
            queue = queue_model.create({
                "name": f"Delivery Sync {now_dt:%Y-%m-%d %H:%M:%S} #{index}",
                "luumos_aftership_instance_id": instance.id,
                "state": "draft",
            })
            line_model.create([{
                "luumos_aftership_queue_id": queue.id,
                "luumos_aftership_instance_id": instance.id,
                "luumos_aftership_picking_id": picking_id,
                "luumos_aftership_fulfillment_status": status,
            } for picking_id in chunk])

        return True

    def _luumos_aftership_fulfillment_instance(self):
        return self.env["luumos.aftership.connector"].search([("store_id", "!=", False)], limit=1)

    def _luumos_aftership_fulfillment_line_items(self, use_done=False):
        self.ensure_one()
        items = {}
        moves = self.move_ids_without_package.filtered(
            lambda m: m.sale_line_id and m.product_uom_qty > 0
        )
        for move in moves:
            line = move.sale_line_id
            if not line or not line.luumos_aftership_order_item_id:
                continue
            qty = move.quantity if use_done else move.product_uom_qty
            if qty <= 0:
                continue
            item_id = line.luumos_aftership_order_item_id
            items[item_id] = items.get(item_id, 0.0) + qty

        payload_items = []
        for item_id, qty in items.items():
            if not qty:
                continue
            qty_val = int(qty) if float(qty).is_integer() else qty
            payload_items.append({"id": str(item_id), "quantity": qty_val})
        return payload_items

    def _luumos_aftership_heal_order_item_ids(self, instance, use_done=False):
        """Recover the AfterShip item ids a fulfillment needs, or say why not.

        A fulfillment can only name order items whose sale line
        carries `luumos_aftership_order_item_id`. That stamp can be missing on synced
        orders in two ways, and every delivery for them would then fail
        "No line items to sync." until it lands in failed_permanent:

        1. The order was already on AfterShip and the order sync adopted the
           remote id without stamping the items. The items ARE there, so one
           GET of the order stamps them.
        2. A line was added after the order was pushed, e.g. an exchange
           replacement. AfterShip has no item for it yet; the order
           re-sync creates missing items, so enqueue one and let the
           delivery line's retry budget cover the wait.

        Returns `(line_items, message)`; `message` is only meaningful when
        `line_items` is empty.
        """
        self.ensure_one()
        sale = self.sale_id
        unstamped = self.move_ids_without_package.filtered(
            lambda m: m.sale_line_id
            and m.product_uom_qty > 0
            and not m.sale_line_id.luumos_aftership_order_item_id
        )
        # A move can ship a quantity its own order line no longer
        # carries, e.g. after the line was edited down to qty 0 while the
        # move still shipped. The order sync cannot create an item
        # for a zero-quantity line (the order API refuses an empty `items`),
        # so the re-sync below would enqueue forever and the delivery would
        # burn its whole budget waiting on an item that can never appear. Say
        # that out loud instead, with a note the retry mixin reads as terminal.
        hopeless = unstamped.filtered(
            lambda m: m.sale_line_id.product_uom_qty <= 0
        )
        unstamped -= hopeless
        if not sale or not sale.luumos_aftership_order_id:
            return [], _("No line items to sync.")
        if not unstamped:
            if hopeless:
                return [], _(
                    "No line items to sync: order line(s) %s carry quantity 0 "
                    "and can never exist on AfterShip as order items."
                ) % ", ".join(hopeless.mapped("sale_line_id.name"))
            return [], _("No line items to sync.")

        queue_model = self.env["luumos.aftership.order.data.queue"]
        try:
            queue_model._sync_luumos_aftership_order_item_ids(sale, instance)
        except Exception as exc:
            _logger.warning(
                "AfterShip: item id recovery for %s failed: %s", self.name, exc,
            )
        line_items = self._luumos_aftership_fulfillment_line_items(use_done=use_done)
        if line_items:
            return line_items, ""

        sale.with_context(luumos_aftership_auto_sync=True).action_luumos_aftership_order_sync()
        return [], _(
            "No line items to sync: order line(s) %s are not on AfterShip "
            "yet. Order re-sync enqueued to create them; this delivery syncs "
            "on a later attempt."
        ) % ", ".join(unstamped.mapped("sale_line_id.name"))

    def _luumos_aftership_ship_from_location(self):
        self.ensure_one()
        warehouse = self.picking_type_id.warehouse_id
        partner = (warehouse.partner_id if warehouse else False) or self.company_id.partner_id
        if not partner:
            return None
        queue_model = self.env["luumos.aftership.order.data.queue"]
        try:
            address = queue_model._address_payload(partner, _("Warehouse address"))
        except UserError as exc:
            self._luumos_aftership_log(
                level="error",
                operation="fulfillment_create",
                message=str(exc),
            )
            return None
        return {"address": address}

    def _luumos_aftership_fulfillment_base_headers(self, instance):
        queue_model = self.env["luumos.aftership.order.data.queue"]
        base = queue_model._luumos_aftership_api_base(instance).rstrip("/")
        headers = queue_model._luumos_aftership_api_headers(instance)
        return base, headers

    def _luumos_aftership_create_fulfillment(self, status, instance=None):
        self.ensure_one()
        instance = instance or self._luumos_aftership_fulfillment_instance()
        if not instance:
            return False, _("Missing AfterShip instance.")
        line_items = self._luumos_aftership_fulfillment_line_items(use_done=(status == "shipped"))
        if not line_items:
            line_items, message = self._luumos_aftership_heal_order_item_ids(
                instance, use_done=(status == "shipped"),
            )
            if not line_items:
                return False, message
        ship_from_location = self._luumos_aftership_ship_from_location()
        payload = {
            "order_id": self.sale_id.luumos_aftership_order_id,
            "delivery_method": "shipping",
            "status": status,
            "line_items": line_items,
        }
        if ship_from_location:
            payload["ship_from_location"] = ship_from_location

        base, headers = self._luumos_aftership_fulfillment_base_headers(instance)
        url = f"{base}/fulfillments"
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            self._luumos_aftership_log(
                level="error",
                operation="fulfillment_create",
                message=str(exc),
                request_payload=json.dumps(payload),
                http_method="POST",
                url=url,
            )
            return False, str(exc)

        if response.status_code >= 400:
            self._luumos_aftership_log(
                level="error",
                operation="fulfillment_create",
                message=f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
                request_payload=json.dumps(payload),
                response_body=response.text,
                http_method="POST",
                url=url,
            )
            return False, f"HTTP {response.status_code}: {response.text}"

        try:
            data = response.json() or {}
        except ValueError:
            data = {}

        fulfillment_data = self._luumos_aftership_extract_fulfillment_data(data)
        fulfillment_id = fulfillment_data.get("id")

        self.write({
            "luumos_aftership_fulfillment_id": fulfillment_id,
            "luumos_aftership_fulfillment_status": fulfillment_data.get("status") or status,
        })

        self._luumos_aftership_log(
            level="info",
            operation="fulfillment_create",
            message="AfterShip fulfillment created.",
            status_code=response.status_code,
            request_payload=json.dumps(payload),
            response_body=response.text,
            http_method="POST",
            url=url,
        )

        return True, ""

    def _luumos_aftership_fulfillment_status_skip_reason(self, status):
        """Why sending this fulfillment status would be refused.

        Returns a human-readable reason when the push should be skipped, or
        False when it should go ahead. Decided from the local mirror, which is
        written from this module's own successful pushes and from the create response —
        good enough to stop the obvious cases without an extra GET per line.
        Genuine drift (someone advanced the fulfillment on AfterShip's side)
        still reaches the API and is handled by the 422 branch below.
        """
        self.ensure_one()
        current = (self.luumos_aftership_fulfillment_status or "").strip().lower()
        target = (status or "").strip().lower()
        if not current or not target:
            return False
        if current in AFTERSHIP_FULFILLMENT_DEAD_STATUSES:
            return _(
                "Fulfillment status '%(target)s' not sent: AfterShip has this "
                "fulfillment as '%(local)s', which is terminal."
            ) % {"target": status, "local": current}
        current_rank = AFTERSHIP_FULFILLMENT_STATUS_RANK.get(current)
        target_rank = AFTERSHIP_FULFILLMENT_STATUS_RANK.get(target)
        if current_rank is None or target_rank is None:
            return False
        if current_rank >= target_rank:
            return _(
                "Fulfillment status '%(target)s' not sent: AfterShip already "
                "has this fulfillment at '%(local)s'. The lifecycle is "
                "forward-only, so this transition would be refused."
            ) % {"target": status, "local": current}
        return False

    def _luumos_aftership_update_fulfillment_status(self, status, instance=None):
        self.ensure_one()
        if not self.luumos_aftership_fulfillment_id:
            return False, _("Missing AfterShip fulfillment id.")
        instance = instance or self._luumos_aftership_fulfillment_instance()
        if not instance:
            return False, _("Missing AfterShip instance.")

        # Not PATCH /fulfillments/{id}: it returns HTTP 200 but silently
        # ignores the `status` field (the body schema on that endpoint has NO
        # status field — see the AfterShip Commerce API 2026-07 docs). It
        # never errors, it only no-ops, so the fulfillment would stay at
        # `processing` for every delivered order — and the Returns API then
        # rejects create-return with `unfulfilled_order`.
        #
        # Correct endpoint: POST /fulfillments/{id}/update-status with body
        # {status, occurred_at}. AfterShip enforces the transition sequence
        # `pending → processing → shipped → canceled` (shipping) and
        # `pending → processing → ready_for_pickup → picked_up → canceled`
        # (pickup) — reverse transitions 422 and are treated as caller error
        # here (caught by the generic 4xx branch below).
        base, headers = self._luumos_aftership_fulfillment_base_headers(instance)
        # Pin /update-status to Commerce API 2026-07. The wider
        # config parameter `aftership_connector_by_luumos.commerce_api_base` defaults to
        # `2025-07` — AfterShip only added acceptance of the `status` field on
        # THIS endpoint in the 2026-07 version. 2025-07 responds with HTTP
        # 422 "`status` is not allowed" on every call. Rest of the Commerce
        # API stays on 2025-07 via the config
        # parameter to keep the change surgical — other endpoints
        # (/orders, /products, /variants) have their own migration risk if
        # bumped to 2026-07 wholesale.
        update_status_base = re.sub(
            r"/commerce/[0-9]{4}-[0-9]{2}", "/commerce/2026-07", base,
        )
        occurred_at = fields.Datetime.now().strftime("%Y-%m-%dT%H:%M:%SZ")
        payload = {"status": status, "occurred_at": occurred_at}
        url = f"{update_status_base}/fulfillments/{self.luumos_aftership_fulfillment_id}/update-status"

        # Don't send a transition AfterShip must reject. The
        # lifecycle is forward-only, so pushing a status the fulfillment has
        # already reached or passed 422s — e.g. a fulfillment already
        # `shipped` being sent `processing`, or `shipped` again. The local
        # mirror is written from this module's own successful pushes and
        # from the create response, so it is a sound basis for this check
        # without spending an extra GET.
        skip_reason = self._luumos_aftership_fulfillment_status_skip_reason(status)
        if skip_reason:
            self._luumos_aftership_log(
                level="info",
                operation="fulfillment_status",
                message=skip_reason,
                request_payload=json.dumps(payload),
                http_method="POST",
                url=url,
            )
            return True, skip_reason

        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            self._luumos_aftership_log(
                level="error",
                operation="fulfillment_status",
                message=str(exc),
                request_payload=json.dumps(payload),
                http_method="POST",
                url=url,
            )
            return False, str(exc)

        if response.status_code >= 400:
            # A 422 naming `status` means the transition is
            # refused, not that the field is unknown — and no number of
            # retries can make a forward-only lifecycle go backwards. Close
            # the line instead of burning the retry budget on it. The local
            # mirror can drift (a human or AfterShip can advance a
            # fulfillment outside Odoo), so this catches what the
            # pre-check above cannot see.
            if response.status_code == 422 and "status" in (response.text or "") \
                    and "not allowed" in (response.text or ""):
                message = _(
                    "AfterShip refused the transition to '%(target)s' — the "
                    "fulfillment is already at or past it, or is cancelled. "
                    "Nothing further to send; retrying can never succeed. "
                    "Local status was '%(local)s'."
                ) % {
                    "target": status,
                    "local": self.luumos_aftership_fulfillment_status or _("empty"),
                }
                self._luumos_aftership_log(
                    level="info",
                    operation="fulfillment_status",
                    message=message,
                    status_code=response.status_code,
                    request_payload=json.dumps(payload),
                    response_body=response.text,
                    http_method="POST",
                    url=url,
                )
                return True, message
            self._luumos_aftership_log(
                level="error",
                operation="fulfillment_status",
                message=f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
                request_payload=json.dumps(payload),
                response_body=response.text,
                http_method="POST",
                url=url,
            )
            return False, f"HTTP {response.status_code}: {response.text}"

        try:
            data = response.json() or {}
        except ValueError:
            data = {}

        fulfillment_data = self._luumos_aftership_extract_fulfillment_data(data)
        self.write({
            "luumos_aftership_fulfillment_status": fulfillment_data.get("status") or status,
        })

        self._luumos_aftership_log(
            level="info",
            operation="fulfillment_status",
            message="AfterShip fulfillment status updated.",
            status_code=response.status_code,
            request_payload=json.dumps(payload),
            response_body=response.text,
            http_method="POST",
            url=url,
        )
        return True, ""

    def _luumos_aftership_update_fulfillment(self, instance=None, ship_from_location=None):
        self.ensure_one()
        if not self.luumos_aftership_fulfillment_id:
            return False, _("Missing AfterShip fulfillment id.")
        instance = instance or self._luumos_aftership_fulfillment_instance()
        if not instance:
            return False, _("Missing AfterShip instance.")

        payload = {}
        if ship_from_location:
            payload["ship_from_location"] = ship_from_location
        if not payload:
            return True, ""

        base, headers = self._luumos_aftership_fulfillment_base_headers(instance)
        url = f"{base}/fulfillments/{self.luumos_aftership_fulfillment_id}"

        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("PATCH", url, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            self._luumos_aftership_log(
                level="error",
                operation="fulfillment_update",
                message=str(exc),
                request_payload=json.dumps(payload),
                http_method="PATCH",
                url=url,
            )
            return False, str(exc)

        if response.status_code >= 400:
            self._luumos_aftership_log(
                level="error",
                operation="fulfillment_update",
                message=f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
                request_payload=json.dumps(payload),
                response_body=response.text,
                http_method="PATCH",
                url=url,
            )
            return False, f"HTTP {response.status_code}: {response.text}"

        try:
            data = response.json() or {}
        except ValueError:
            data = {}

        fulfillment_data = self._luumos_aftership_extract_fulfillment_data(data)
        if fulfillment_data.get("status"):
            self.write({"luumos_aftership_fulfillment_status": fulfillment_data.get("status")})

        self._luumos_aftership_log(
            level="info",
            operation="fulfillment_update",
            message="AfterShip fulfillment updated.",
            status_code=response.status_code,
            request_payload=json.dumps(payload),
            response_body=response.text,
            http_method="PATCH",
            url=url,
        )
        return True, ""

    def _luumos_aftership_extract_fulfillment_data(self, data):
        """Extract fulfillment dict from AfterShip response, handling all known structures."""
        wrapper = data.get("data") or {}
        # Structure 1: data.data.id (flat)
        if wrapper.get("id"):
            return wrapper
        # Structure 2: data.data.fulfillment (single object)
        if isinstance(wrapper.get("fulfillment"), dict):
            return wrapper["fulfillment"]
        # Structure 3: data.data.fulfillments (list, same pattern as orders)
        fulfillments = wrapper.get("fulfillments") or []
        if fulfillments and isinstance(fulfillments[0], dict):
            return fulfillments[0]
        return wrapper

    def _luumos_aftership_log(self, level="info", operation="", message="", status_code=None,
                       request_payload=None, response_body=None, http_method=None, url=None):
        """Persist a log entry for AfterShip interactions."""
        self.ensure_one()
        existing_log = self.env["luumos.aftership.log"].sudo().search([
            ("level", '=', level),
            ("operation", '=', operation),
            ("picking_id", '=', self.id),
            ("tracking_number", '=', self.carrier_tracking_ref),
            ("carrier_slug", '=', self.carrier_id.luumos_aftership_slug),
            ("http_method", '=', http_method),
            ("url", '=', url),
            ("status_code", '=', status_code),
            ("message", '=', message),
            ("request_payload", '=', request_payload),
            ("response_body", '=', response_body)
        ])
        if not existing_log:
            self.env["luumos.aftership.log"].sudo().create([{
                "level": level,
                "operation": operation,
                "picking_id": self.id,
                "tracking_number": self.carrier_tracking_ref,
                "carrier_slug": self.carrier_id.luumos_aftership_slug,
                "http_method": http_method,
                "url": url,
                "status_code": status_code,
                "message": message,
                "request_payload": request_payload,
                "response_body": response_body,
            }])
        
    def _luumos_aftership_language_code(self):
        # Return ISO 639-1 code
        self.ensure_one()
        # Sales order language (extension point, default: the customer's)
        order_lang = self.sale_id and self.sale_id._luumos_aftership_order_lang()
        if order_lang:
            locale = order_lang
        # Partner language (delivery address)
        elif self.partner_id and self.partner_id.lang:
            locale = self.partner_id.lang
        # Fallback english
        else:
            locale = "en_US"

        return locale.split("_", 1)[0].lower()
    
    def _luumos_aftership_recipient_name(self):
        # Delivery recipient name
        self.ensure_one()
        if self.partner_id and self.partner_id.name:
            return self.partner_id.name.strip()
        return None
    
    def _luumos_aftership_recipient_contact(self):
        # Delivery mail and phone with fallback to main partner
        self.ensure_one()

        ship = self.partner_id
        main = ship.commercial_partner_id if ship else False

        email = (ship.email or "").strip()
        if not email and main:
            email = (main.email or "").strip()

        phone = (ship.phone or ship.mobile or "").strip()
        if not phone and main:
            phone = (main.phone or main.mobile or "").strip()

        return (email or None, phone or None)
    
    def _as_to_utc_naive(self, dt_str):
        # Parse ISO8601 string -> UTC-naive datetime (Odoo stores naive UTC).
        if not dt_str:
            return None
        dt = parser.isoparse(dt_str)
        if dt.tzinfo:
            dt = dt.astimezone(pytz.UTC).replace(tzinfo=None)
        else:
            # If no tzinfo, treat as UTC
            dt = dt.replace(tzinfo=None)
        return dt


    def _luumos_aftership_extract_delivery_dt(self, tracking):
        # Extract delivered datetime from AfterShip tracking payload. first shipment_delivery_date and fallback checkpoint
        dt = self._as_to_utc_naive(tracking.get("shipment_delivery_date"))
        if dt:
            return dt

        checkpoints = tracking.get("checkpoints") or []
        delivered_times = []
        for cp in checkpoints:
            if cp.get("tag") == "Delivered" and cp.get("checkpoint_time"):
                delivered_times.append(self._as_to_utc_naive(cp["checkpoint_time"]))

        delivered_times = [d for d in delivered_times if d]
        return max(delivered_times) if delivered_times else None

    def _luumos_aftership_enqueue_tracking(self):
        queue_model = self.env["luumos.aftership.tracking.data.queue"]
        line_model = self.env["luumos.aftership.tracking.data.queue.line"]
        now_dt = fields.Datetime.now()

        allowed_type_ids = self._luumos_aftership_allowed_outgoing_picking_type_ids()
        pickings = self.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and not p.luumos_aftership_created
            and not p.luumos_aftership_tracking_id
            and (not allowed_type_ids or p.picking_type_id.id in allowed_type_ids)
            # A carrier that issues no tracking number (Swiss Post
            # WebStamp, plain letter mail, pickup) can never produce a line
            # that succeeds. A pre-flight skip is cheaper than a terminal close
            # - don't create the line at all. The queue side still closes such
            # a line cleanly if one exists from before this check, or if the
            # flag is set on the carrier after the fact.
            and not p.carrier_id.luumos_aftership_no_tracking_number
            # A carrier-less POS counter sale ships nothing.
            and not p._luumos_aftership_is_untracked_counter_sale()
        )
        for skipped in self.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and not p.luumos_aftership_created
            and not p.luumos_aftership_tracking_id
            and p.carrier_id.luumos_aftership_no_tracking_number
        ):
            skipped._luumos_aftership_log(
                level="info",
                operation="create_tracking",
                message=_(
                    "Not enqueued for AfterShip tracking: carrier %s issues no "
                    "tracking number."
                ) % skipped.carrier_id.display_name,
            )
        for skipped in self.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and not p.luumos_aftership_created
            and not p.luumos_aftership_tracking_id
            and p._luumos_aftership_is_untracked_counter_sale()
        ):
            skipped._luumos_aftership_log(
                level="info",
                operation="create_tracking",
                message=_(
                    "Not enqueued for AfterShip tracking: point-of-sale order "
                    "%s was handed over at the counter."
                ) % skipped.sale_id.name,
            )
        if not pickings:
            return

        # Parent-queue state ignored here too. A pending line
        # stranded under a closed queue would be invisible to this dedup, so
        # the picking would be enqueued a second time on top of the first.
        existing_lines = line_model.search([
            ("state", "in", ["draft", "failed"]),
            ("luumos_aftership_picking_id", "in", pickings.ids),
        ])
        already_queued = set(existing_lines.mapped("luumos_aftership_picking_id").ids)
        pickings = pickings.filtered(lambda p: p.id not in already_queued)
        if not pickings:
            return

        picking_ids = pickings.ids
        for index, chunk in enumerate(
            [picking_ids[i:i + 50] for i in range(0, len(picking_ids), 50)],
            start=1,
        ):
            queue = queue_model.create({
                "name": f"Tracking Sync {now_dt:%Y-%m-%d %H:%M:%S} #{index}",
                "state": "draft",
            })
            line_model.create([{
                "luumos_aftership_queue_id": queue.id,
                "luumos_aftership_picking_id": pid,
                "state": "draft",
            } for pid in chunk])

    def _luumos_aftership_auto_create_tracking(self):
        self.ensure_one()

        # 1) Only deliveries
        if self.picking_type_code != "outgoing":
            return

        # 1b) Honor configured operation-type filter
        allowed_type_ids = self._luumos_aftership_allowed_outgoing_picking_type_ids()
        if allowed_type_ids and self.picking_type_id.id not in allowed_type_ids:
            return

        # 2) Must have tracking number + carrier
        if not self.carrier_id or not self.carrier_tracking_ref:
            return

        # 3) Don’t create twice
        if self.luumos_aftership_created or self.luumos_aftership_tracking_id:
            return

        # 4) Need AfterShip slug mapping
        slug = (self.carrier_id.luumos_aftership_slug or "").strip()
        if not slug:
            self.write({"luumos_aftership_last_error": "Missing AfterShip courier slug on carrier."})
            self._luumos_aftership_log(
                level="error",
                operation="create_tracking",
                message="Missing AfterShip courier slug on carrier.",
            )
            return

        api_key = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_key") or "").strip()
        api_base = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_base") or "").strip() \
                   or "https://api.aftership.com/tracking/2025-07"

        if not api_key:
            self.write({"luumos_aftership_last_error": "Missing AfterShip API key in settings."})
            self._luumos_aftership_log(
                level="error",
                operation="create_tracking",
                message="Missing AfterShip API key in settings.",
            )
            return

        url = f"{api_base}/trackings"
        headers = {"as-api-key": api_key, "Content-Type": "application/json"}

        payload = {
            "slug": slug,
            "tracking_number": (self.carrier_tracking_ref or "").strip(),
            "title": self.name,
            "order_id": self.origin or None,
            "language": self._luumos_aftership_language_code(),
        }

        email, phone = self._luumos_aftership_recipient_contact()
        name = self._luumos_aftership_recipient_name()

        if email or phone:
            payload["customers"] = [{
                **({"name": name} if name else {}),
                **({"email": email} if email else {}),
                **({"phone_number": phone} if phone else {}),
            }]

        try:
            r = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=20)

            if r.status_code >= 400:
                # 4003 = tracking already exists — treat as success, store existing ID
                try:
                    err_data = r.json()
                except ValueError:
                    err_data = {}
                if (r.status_code == 400
                        and (err_data.get("meta") or {}).get("code") == 4003):
                    existing = err_data.get("data") or {}
                    existing_id = existing.get("id")
                    if existing_id:
                        self.write({
                            "luumos_aftership_tracking_id": existing_id,
                            "luumos_aftership_created": True,
                            "luumos_aftership_last_error": False,
                        })
                        self._luumos_aftership_log(
                            level="info",
                            operation="create_tracking",
                            message="Tracking already existed in AfterShip — ID stored.",
                            status_code=r.status_code,
                            request_payload=json.dumps(payload),
                            response_body=r.text,
                            http_method="POST",
                            url=url,
                        )
                        self.action_luumos_aftership_fetch_status()
                        return
                self.write({
                    "luumos_aftership_last_error": f"HTTP {r.status_code}: {r.text}",
                    "luumos_aftership_created": False,
                })
                self._luumos_aftership_log(
                    level="error",
                    operation="create_tracking",
                    message=f"HTTP {r.status_code}: {r.text}",
                    status_code=r.status_code,
                    request_payload=json.dumps(payload),
                    response_body=r.text,
                    http_method="POST",
                    url=url,
                )
                return

            data = r.json()
            tracking = data.get("data") or {}

            tag = tracking.get("tag") or False
            updated_at = tracking.get("updated_at")
            last_update = (
                self._as_to_utc_naive(updated_at)
                if updated_at
                else fields.Datetime.now()
            )

            vals = {
                "luumos_aftership_tracking_id": tracking.get("id"),
                "luumos_aftership_created": True,
                "luumos_aftership_last_error": False,
                "luumos_aftership_last_status": tag,
                "luumos_aftership_last_update_date": last_update,
            }
            delivery_dt = self._luumos_aftership_extract_delivery_dt(tracking)
            if delivery_dt:
                vals["luumos_aftership_arrival_date"] = delivery_dt

            self.write(vals)

            self._luumos_aftership_log(
                level="info",
                operation="create_tracking",
                message="AfterShip tracking created",
                status_code=r.status_code,
                request_payload=json.dumps(payload),
                response_body=json.dumps(data),
                http_method="POST",
                url=url,
            )

        except Exception as e:
            self.write({"luumos_aftership_last_error": str(e)})
            self._luumos_aftership_log(
                level="error",
                operation="create_tracking",
                message=str(e),
                request_payload=json.dumps(payload),
                http_method="POST",
                url=url,
            )

    def action_luumos_aftership_sync_delivery(self):
        """Manually queue an AfterShip Commerce delivery (fulfillment) sync for
        the selected outgoing pickings. The fulfillment status is derived from
        each picking's current lifecycle state:

            done       → shipped
            assigned   → processing
            confirmed  → pending

        Drafts / waiting / cancelled pickings and incoming pickings are
        skipped silently (incoming = returns; not deliveries). Reuses the
        existing ``_luumos_aftership_enqueue_delivery_status`` entry point, which
        handles the AfterShip instance lookup, the order-name prefix filter,
        cancellation of stale lower-status draft lines, and dedup of already-
        queued lines — so running the action twice in a row is a no-op.
        """
        STATUS_BY_STATE = {
            "done": "shipped",
            "assigned": "processing",
            "confirmed": "pending",
        }
        Picking = self.env["stock.picking"]

        by_status = {}  # status → Picking recordset
        skipped_wrong_type = Picking
        skipped_wrong_state = Picking
        for picking in self:
            if picking.picking_type_code != "outgoing":
                skipped_wrong_type |= picking
                continue
            status = STATUS_BY_STATE.get(picking.state)
            if not status:
                skipped_wrong_state |= picking
                continue
            by_status.setdefault(status, Picking)
            by_status[status] |= picking

        queued_count = 0
        for status, pickings in by_status.items():
            pickings._luumos_aftership_enqueue_delivery_status(status)
            queued_count += len(pickings)

        # Build notification
        skipped_parts = []
        if skipped_wrong_type:
            skipped_parts.append(
                _("%d non-outgoing skipped") % len(skipped_wrong_type)
            )
        if skipped_wrong_state:
            preview = ", ".join(skipped_wrong_state.mapped("name")[:5])
            more = (
                ""
                if len(skipped_wrong_state) <= 5
                else _(" (+%d more)") % (len(skipped_wrong_state) - 5)
            )
            skipped_parts.append(
                _("%d not in done/assigned/confirmed: %s%s")
                % (len(skipped_wrong_state), preview, more)
            )

        if queued_count == 0:
            message = _("No deliveries queued.")
            if skipped_parts:
                message += " " + " · ".join(skipped_parts)
            notif_type = "warning"
            sticky = True
        else:
            message = _("Queued %d delivery sync(s) for AfterShip.") % queued_count
            if skipped_parts:
                message += " " + " · ".join(skipped_parts)
                notif_type = "warning"
                sticky = True
            else:
                notif_type = "success"
                sticky = False

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("AfterShip"),
                "message": message,
                "type": notif_type,
                "sticky": sticky,
            },
        }

    def action_luumos_aftership_fetch_status(self):
        api_key = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_key") or "").strip()
        api_base = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_base") or "").strip() \
                   or "https://api.aftership.com/tracking/2025-07"

        if not api_key:
            self.write({"luumos_aftership_last_error": "Missing AfterShip API key (aftership_connector_by_luumos.api_key)."})
            for picking in self:
                picking._luumos_aftership_log(
                    level="error",
                    operation="fetch_status",
                    message="Missing AfterShip API key (aftership_connector_by_luumos.api_key).",
                )
            return True

        headers = {"as-api-key": api_key, "Content-Type": "application/json"}

        # The tracking queue and this create-if-missing path are
        # two independent creators of the same tracking, and they race. A
        # validated picking is enqueued immediately; the fetch-status cron
        # POSTs the tracking inside its own long-running transaction; the
        # tracking-queue cron then still reads the pre-commit (empty)
        # luumos_aftership_tracking_id and POSTs the very same tracking again —
        # AfterShip answers 400 / meta 4003 "Tracking already exists". The
        # queue line CANNOT see the uncommitted write (MVCC), so the dedup has
        # to happen on this side: when a queue line is already waiting for a
        # picking, leave the creation to it. The manual Fetch Status button
        # still creates for pickings that were never enqueued.
        creatable = self.filtered(
            lambda p: not p.luumos_aftership_tracking_id
            and p.picking_type_code == "outgoing"
            and p.carrier_id and p.carrier_tracking_ref
        )
        queued_picking_ids = set()
        if creatable:
            queued_picking_ids = set(
                self.env["luumos.aftership.tracking.data.queue.line"].search([
                    ("state", "in", ["draft", "failed"]),
                    ("luumos_aftership_picking_id", "in", creatable.ids),
                ]).mapped("luumos_aftership_picking_id").ids
            )

        for picking in self:
            # Create-if-missing: post the tracking first, then fetch its status
            if (not picking.luumos_aftership_tracking_id
                    and picking.picking_type_code == "outgoing"
                    and picking.carrier_id
                    and picking.carrier_tracking_ref):
                if picking.id in queued_picking_ids:
                    # A tracking queue line already owns this creation.
                    continue
                picking._luumos_aftership_auto_create_tracking()
                if not picking.luumos_aftership_tracking_id:
                    # Creation attempted but failed; error already written/logged
                    # by _luumos_aftership_auto_create_tracking — don't fall through to a
                    # doomed slug/tn GET that would 404 and overwrite the real error.
                    continue

            # Prefer ID-based fetch if available
            if picking.luumos_aftership_tracking_id:
                url = f"{api_base}/trackings/{picking.luumos_aftership_tracking_id}"
            else:
                slug = (picking.carrier_id.luumos_aftership_slug or "").strip()
                tn = (picking.carrier_tracking_ref or "").strip()
                if not slug or not tn:
                    picking.write({"luumos_aftership_last_error": "Missing AfterShip tracking id OR (slug + tracking number)."})
                    picking._luumos_aftership_log(
                        level="error",
                        operation="fetch_status",
                        message="Missing AfterShip tracking id OR (slug + tracking number).",
                    )
                    continue
                url = f"{api_base}/trackings/{slug}/{tn}"

            try:
                r = self.env["luumos.aftership.execution.log"]._http_call("GET", url, headers=headers, timeout=20)
                if r.status_code >= 400:
                    picking.write({"luumos_aftership_last_error": f"HTTP {r.status_code}: {r.text}"})
                    picking._luumos_aftership_log(
                        level="error",
                        operation="fetch_status",
                        message=f"HTTP {r.status_code}: {r.text}",
                        status_code=r.status_code,
                        http_method="GET",
                        url=url,
                        response_body=r.text,
                    )
                    continue

                data = r.json()
                tracking = data.get("data") or {}

                tag = tracking.get("tag") or False
                updated_at = tracking.get("updated_at")
                last_update = (
                    picking._as_to_utc_naive(updated_at)
                    if updated_at
                    else fields.Datetime.now()
                )

                vals = {
                    "luumos_aftership_last_status": tag,
                    "luumos_aftership_last_update_date": last_update,
                    "luumos_aftership_last_error": False,
                }

                # Store ID if missing
                if not picking.luumos_aftership_tracking_id and tracking.get("id"):
                    vals.update({
                        "luumos_aftership_tracking_id": tracking.get("id"),
                        "luumos_aftership_created": True,
                    })
                delivery_dt = picking._luumos_aftership_extract_delivery_dt(tracking)
                if delivery_dt:
                    # set if empty OR correct a previously-wrong value
                    if (not picking.luumos_aftership_arrival_date) or (picking.luumos_aftership_arrival_date != delivery_dt):
                        vals["luumos_aftership_arrival_date"] = delivery_dt

                picking.write(vals)
                # A manual Fetch Status also catches up the
                # checkpoint chatter, so a delivery whose webhook was missed
                # still gets its history (and its exception task).
                picking._luumos_aftership_sync_checkpoint_notes(tracking)
                picking._luumos_aftership_log(
                    level="info",
                    operation="fetch_status",
                    message="Fetched AfterShip tracking status",
                    status_code=r.status_code,
                    http_method="GET",
                    url=url,
                    response_body=json.dumps(data),
                )

            except Exception as e:
                picking.write({"luumos_aftership_last_error": str(e)})
                picking._luumos_aftership_log(
                    level="error",
                    operation="fetch_status",
                    message=str(e),
                    http_method="GET",
                    url=url,
                )

        return True
