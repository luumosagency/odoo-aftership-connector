# -*- coding: utf-8 -*-
import json
import logging

from odoo import api, fields, models, _
from .luumos_aftership_cron_health import luumos_aftership_apply_statement_timeout
from .luumos_aftership_queue_retry_mixin import luumos_aftership_is_concurrency_error

_logger = logging.getLogger(__name__)

# How many "order not synced to AfterShip" delivery lines the cron
# looks at per tick, on top of its normal batch. Deliberately small — see
# `_luumos_aftership_delivery_tail_slice`.
AFTERSHIP_DELIVERY_TAIL_SLICE = 20

# How many permanently-failed "No line items to sync" lines the
# cron re-reads per tick, and how many times it is willing to re-read one
# before leaving it alone for good. See `_luumos_aftership_delivery_recheck_slice`.
AFTERSHIP_DELIVERY_RECHECK_SLICE = 50
AFTERSHIP_DELIVERY_RECHECK_PASSES = 3


class AftershipDeliveryDataQueue(models.Model):
    _name = "luumos.aftership.delivery.data.queue"
    _description = "AfterShip Delivery Data Queue"
    _order = "create_date desc, id desc"

    name = fields.Char(string="Reference", required=True, default=lambda self: "New")
    luumos_aftership_instance_id = fields.Many2one(
        "luumos.aftership.connector",
        string="Instance",
        required=True,
        ondelete="cascade",
    )
    state = fields.Selection(
        [("draft", "Draft"), ("done", "Done"), ("failed", "Failed")],
        default="draft",
        string="Status",
        required=True,
    )
    note = fields.Text(string="Note")
    luumos_aftership_queue_line_ids = fields.One2many(
        "luumos.aftership.delivery.data.queue.line",
        "luumos_aftership_queue_id",
        string="Deliveries",
    )
    luumos_aftership_total_records = fields.Integer(
        string="Total Records",
        compute="_compute_luumos_aftership_total_records",
    )

    @api.depends("luumos_aftership_queue_line_ids")
    def _compute_luumos_aftership_total_records(self):
        for record in self:
            record.luumos_aftership_total_records = len(record.luumos_aftership_queue_line_ids)

    def _luumos_aftership_update_queue_state(self, queue):
        states = queue.luumos_aftership_queue_line_ids.mapped("state")
        # An empty queue means every line has been unlinked (this
        # happens on every picking status transition in
        # stock_picking._luumos_aftership_enqueue_delivery_status, which drops the
        # earlier-status lines to prevent stale AfterShip pushes). Without this
        # branch, the queue's state would stay 'draft' forever and empty orphan
        # queues would accumulate in the UI. Unlink the queue instead — no lines
        # means no work is ever going to happen through this queue, and
        # `stock_picking._luumos_aftership_enqueue_delivery_status` already guards its
        # own call with `if queue.exists()`.
        if not states:
            queue.unlink()
            return
        if all(state == "done" for state in states):
            queue.write({"state": "done"})
        elif any(state in ("failed", "failed_permanent") for state in states):
            queue.write({"state": "failed"})
        else:
            queue.write({"state": "draft"})

    def action_process_queue_manually(self):
        # A manual run is an explicit decision to try again, so
        # it also picks up permanently-failed lines and resets their budget.
        # The cron does NOT — that is the point of the cap.
        lines = self.mapped("luumos_aftership_queue_line_ids").filtered(
            lambda l: l.state in ["draft", "failed", "failed_permanent"]
        ).sorted("id")
        lines.filtered(lambda l: l.luumos_aftership_attempt_count).write(
            {"luumos_aftership_attempt_count": 0}
        )
        lines._process_luumos_aftership_delivery_queue_lines(manual=True)


class AftershipDeliveryDataQueueLine(models.Model):
    _name = "luumos.aftership.delivery.data.queue.line"
    _inherit = ["luumos.aftership.queue.retry.mixin"]
    _description = "AfterShip Delivery Data Queue Line"
    _order = "id desc"
    _rec_name = "luumos_aftership_picking_id"

    luumos_aftership_queue_id = fields.Many2one(
        "luumos.aftership.delivery.data.queue",
        string="Queue",
        ondelete="cascade",
        required=True,
    )
    luumos_aftership_instance_id = fields.Many2one(
        "luumos.aftership.connector",
        string="Instance",
        required=True,
        ondelete="cascade",
    )
    luumos_aftership_picking_id = fields.Many2one(
        "stock.picking",
        string="Delivery",
        required=True,
        ondelete="cascade",
    )
    luumos_aftership_fulfillment_status = fields.Selection(
        [
            ("pending", "Pending"),
            ("processing", "Processing"),
            ("shipped", "Shipped"),
        ],
        string="Fulfillment Status",
        required=True,
    )
    state = fields.Selection(
        [("draft", "Draft"), ("done", "Done"), ("failed", "Failed"),
            # The cron does not select this state,
            # so a hopeless line stops burning API calls.
            ("failed_permanent", "Permanently Failed"),
        ],
        default="draft",
        string="Status",
        required=True,
    )
    note = fields.Text(string="Note")
    luumos_aftership_payload = fields.Text(string="Payload")

    def _log_failure(self, message, permanent=False):
        # Bounded retries — see luumos.aftership.queue.retry.mixin.
        for line in self:
            line.write(line._luumos_aftership_failure_vals(message, permanent=permanent))

    def _mark_done(self):
        self.write({"state": "done", "note": False, "luumos_aftership_attempt_count": 0})

    def _luumos_aftership_delivery_tail_slice(self):
        """A bounded slice of the lines the main domain excludes.

        The cron's main domain only selects lines whose sale order already
        carries an `luumos_aftership_order_id`, because a permanent backlog of
        "waiting on order sync" lines would otherwise head-of-line-starve
        every newer delivery. That creates a blind spot: a line whose order
        will *never* carry an `luumos_aftership_order_id` could never be selected,
        so it could never be closed either — it would sit in `draft` with
        `note = False`, never processed even once.

        The loop body already knows what to do with all of them. Three shapes
        occur:

        - Terminal — the order sync closed its own queue line `done` without
          setting `luumos_aftership_order_id` (no customer email, no shipping
          country, or an order name outside the instance's prefix filter).
          The delivery can never sync because the order never will. The
          `never_reason` branch closes these `done` with an explanation,
          following the terminal-skip convention.
        - No order queue line was ever created (a perfectly syncable order
          nothing had enqueued). The branch below enqueues the order sync and
          cascades the delivery sync.
        - An order queue line exists but is itself stuck. Nothing to do here;
          it advances when that line does.

        Bounded and rotating rather than unbounded, so the starvation the
        main domain prevents cannot come back:

        - `AFTERSHIP_DELIVERY_TAIL_SLICE` lines per tick, on top of the normal
          batch of 200 — the main window keeps its full capacity.
        - Ordered by `write_date` ascending. Every branch above writes to the
          line (a terminal close, or a note recording the enqueue), which
          pushes it to the back of the queue, so a stuck line cannot hold the
          slice against the rest, and a backlog is walked a slice per tick.

        Lines whose picking has no sale order at all are included too — the
        `sale_id.luumos_aftership_order_id` join drops them from *both* domains, which
        made them a second, quieter blind spot. The loop fails them explicitly.
        """
        tail = self.search(
            [
                ("state", "in", ["draft", "failed"]),
                "|",
                ("luumos_aftership_picking_id.sale_id", "=", False),
                ("luumos_aftership_picking_id.sale_id.luumos_aftership_order_id", "=", False),
            ],
            limit=AFTERSHIP_DELIVERY_TAIL_SLICE,
            order="write_date asc, id asc",
        )
        if len(tail) == AFTERSHIP_DELIVERY_TAIL_SLICE:
            # Say out loud that the slice was capped. The whole point of
            # the slice is that a silently-excluded backlog is invisible; a
            # capped slice that logs nothing would recreate that.
            _logger.info(
                "AfterShip: delivery tail slice capped at %d line(s) with no "
                "AfterShip order id; the remainder is picked up on the next "
                "cron tick.",
                AFTERSHIP_DELIVERY_TAIL_SLICE,
            )
        return tail

    def _luumos_aftership_delivery_recheck_slice(self):
        """Re-read the lines that failed "No line items to sync".

        The complaint is a snapshot: the delivery could not name a single
        AfterShip order item at the moment it was attempted. It stops being
        true on its own: once the order line gets its
        `luumos_aftership_order_item_id`, a plain Retry would succeed — but nothing
        would ever re-read the line, and the customer would never see
        tracking for that shipment.

        So re-read them locally — no API call, just the order lines already
        in the database — and hand the ones that now have items back to the
        normal path with a fresh budget. Lines that are still genuinely
        waiting on a broken order sync (an invalid address, say) find nothing
        and stay permanently failed, which is correct.

        Strictly bounded, because the backlog it walks is mostly hopeless:

        - `AFTERSHIP_DELIVERY_RECHECK_SLICE` lines per tick.
        - A futile re-read bumps `luumos_aftership_attempt_count`, which both rotates
          the line to the back of a `write_date asc` ordering and counts down
          its allowance: after `AFTERSHIP_DELIVERY_RECHECK_PASSES` extra
          reads the domain stops selecting it, so a dead line is never re-read
          forever. `Retry` resets the counter and the allowance with it.
        """
        budget = (self._luumos_aftership_max_retry_attempts()
                  + AFTERSHIP_DELIVERY_RECHECK_PASSES)
        candidates = self.search(
            [
                ("state", "=", "failed_permanent"),
                ("note", "like", "No line items to sync"),
                ("luumos_aftership_attempt_count", "<", budget),
            ],
            limit=AFTERSHIP_DELIVERY_RECHECK_SLICE,
            order="write_date asc, id asc",
        )
        revived = self.browse()
        for line in candidates:
            picking = line.luumos_aftership_picking_id
            if not picking or not picking.exists():
                continue
            items = picking._luumos_aftership_fulfillment_line_items(
                use_done=(line.luumos_aftership_fulfillment_status == "shipped"),
            )
            if items:
                line.action_luumos_aftership_retry_line()
                revived |= line
            else:
                line.luumos_aftership_attempt_count = (
                    line.luumos_aftership_attempt_count or 0) + 1
        if revived:
            _logger.info(
                "AfterShip: %d permanently-failed delivery line(s) now have "
                "AfterShip order items and were handed back to the cron: %s",
                len(revived), ", ".join(revived.mapped("display_name")),
            )
        return revived

    def _process_luumos_aftership_delivery_queue_lines(self, manual=False):
        lines = self
        if not manual:
            # Exclude lines whose order has not yet been synced
            # to AfterShip. Those lines' pickings do not carry an
            # `luumos_aftership_fulfillment_id`, so the loop would `continue` past
            # them — but because the search is limit=200 by ascending id, a
            # permanent backlog of "waiting-on-order-sync" lines would
            # head-of-line-starve all newer delivery lines, and no new
            # delivery would ever reach `done`. Filter at the domain level so
            # the active window only contains lines whose orders exist on
            # AfterShip. When the upstream order sync eventually succeeds,
            # `sale.order.luumos_aftership_order_id` gets populated and the delivery
            # line becomes eligible again automatically — no cron restart or
            # manual poke required.
            # Parent-queue state dropped from the selection — see
            # the long note in luumos_aftership_stock_data_queue. A queue closed as
            # `done` while the producer was still appending to it would make its
            # own draft lines permanently invisible here. The line's own state
            # is enough.
            lines = self.search([
                ("state", "in", ["draft", "failed"]),
                ("luumos_aftership_picking_id.sale_id.luumos_aftership_order_id", "!=", False),
            ], limit=200)
            # Plus a small slice of the excluded tail, so the
            # domain above narrows the active window without turning it into a
            # permanent blind spot.
            lines |= self._luumos_aftership_delivery_tail_slice()
            # And the permanently-failed lines whose "No line
            # items to sync" complaint has since stopped being true. Reset
            # above the search so they ride along in this very tick.
            lines |= self._luumos_aftership_delivery_recheck_slice()

        if not lines:
            return

        # This loop works on the cron's own cursor via savepoints,
        # so one timeout setting covers the whole run. Without it a lock wait
        # inside the loop hangs the worker indefinitely while it holds its
        # ir_cron row lock.
        luumos_aftership_apply_statement_timeout(self.env.cr, self.env)
        queue_model = self.env["luumos.aftership.delivery.data.queue"]
        # Everything below must not run bare: one stale record anywhere in
        # the batch would kill the whole tick — and because nothing here
        # commits per line, the cron's transaction would roll back with it.
        # The cron would raise every minute while its lines stayed in `draft`
        # with `note = False` and `luumos_aftership_attempt_count = 0` — selected by
        # the domain every minute, never written once.
        #
        # Records go missing under this loop as a matter of course, not by
        # accident: `_luumos_aftership_update_queue_state` unlinks a queue once its
        # last line is gone, which cascades to that queue's lines, and
        # `stock_picking._luumos_aftership_enqueue_delivery_status` drops a picking's
        # earlier-status lines on every status transition. Enqueueing creates
        # one queue per event, so a 200-line batch spans up to 200 queues and
        # re-walks the whole batch on each of them — plenty of chances to touch
        # a row that has since been deleted.
        #
        # So: re-assert liveness along the way, and let no single queue take the
        # batch down with it.
        for queue in lines.mapped("luumos_aftership_queue_id"):
            if not queue.exists():
                continue
            lines = lines.exists()
            queue_lines = lines.filtered(lambda l: l.luumos_aftership_queue_id == queue)
            for line in queue_lines:
                if not line.exists():
                    continue
                try:
                    with self.env.cr.savepoint():
                        picking = line.luumos_aftership_picking_id
                        status = line.luumos_aftership_fulfillment_status
                        if not picking or not picking.sale_id:
                            line._log_failure(_("Missing sale order on delivery."))
                            continue
                        if not picking.sale_id.luumos_aftership_order_id:
                            # Before enqueuing an order sync,
                            # check whether this order can EVER sync. Orders
                            # skipped by the order-sync guards (no customer
                            # email, or excluded by the instance's
                            # order-name prefix filter) get their order queue
                            # line marked done WITHOUT setting
                            # luumos_aftership_order_id — so a delivery line waiting
                            # on them would loop forever: each manual process
                            # would re-enqueue an order sync, the sync would
                            # skip again, and the delivery line would stay
                            # draft.
                            # Terminal conditions close the delivery line as
                            # done with an explanatory note instead.
                            sale = picking.sale_id
                            order_queue_model = self.env["luumos.aftership.order.data.queue"]
                            never_reason = None
                            if picking.state == "cancel" or sale.state == "cancel":
                                # A cancelled delivery or order
                                # that never reached AfterShip has nothing to
                                # fulfil there, and the order sync skips a
                                # cancelled order.
                                never_reason = _(
                                    "the delivery or its order is cancelled "
                                    "and was never synced to AfterShip"
                                )
                            elif order_queue_model._luumos_aftership_skip_missing_email() \
                                    and not order_queue_model._order_has_contact_email(sale):
                                never_reason = _(
                                    "order has no customer email, AfterShip "
                                    "order sync always skips it"
                                )
                            elif order_queue_model._order_is_unshippable(sale):
                                # Mirrors the order side's third terminal
                                # condition (no country on the shipping
                                # address), so a delivery line never waits on
                                # an order already closed as unshippable.
                                never_reason = _(
                                    "the shipping address has no country, "
                                    "AfterShip order sync always skips it"
                                )
                            elif not line.luumos_aftership_instance_id._luumos_aftership_order_matches_prefix_filter(sale.name):
                                never_reason = _(
                                    "order name does not match the "
                                    "instance's prefix filter, AfterShip "
                                    "order sync always skips it"
                                )
                            if never_reason:
                                line.write({
                                    "state": "done",
                                    "note": _(
                                        "Skipped delivery sync: %s. This "
                                        "order will never sync to AfterShip, "
                                        "so its deliveries cannot either."
                                    ) % never_reason,
                                })
                                continue
                            # The order sync already gave up.
                            # action_luumos_aftership_order_sync dedups against
                            # failed_permanent lines, so the enqueue
                            # below is a no-op and this line would wait in
                            # draft forever, unseen by anything that lists
                            # failures. Fail it instead and name the line
                            # that blocks it.
                            blocking = self.env["luumos.aftership.order.data.queue.line"].search([
                                ("luumos_aftership_order_id", "=", sale.id),
                                ("state", "=", "failed_permanent"),
                            ], order="id desc", limit=1)
                            pending = self.env["luumos.aftership.order.data.queue.line"].search_count([
                                ("luumos_aftership_order_id", "=", sale.id),
                                ("state", "in", ["draft", "failed"]),
                            ])
                            if blocking and not pending:
                                line._log_failure(_(
                                    "Order %(order)s never reached AfterShip: "
                                    "its order sync failed permanently (order "
                                    "queue line %(line)s: %(note)s). Fix the "
                                    "order and Retry that line, then Retry "
                                    "this one."
                                ) % {
                                    "order": sale.name,
                                    "line": blocking.id,
                                    "note": blocking.note or "",
                                }, permanent=True)
                                continue
                            # Order not yet synced to AfterShip but CAN sync.
                            # Enqueue the order sync so this delivery line
                            # can advance on the next cron tick.
                            # action_luumos_aftership_order_sync already dedupes
                            # against existing draft
                            # luumos.aftership.order.data.queue.line rows for the
                            # same order, so repeat delivery-cron ticks won't
                            # multiply order-queue lines.
                            #
                            # Also cascade a delivery sync across ALL
                            # outgoing pickings on the sale order (not just
                            # the one this line handles): a single delivery
                            # cron tick that detects the unsynced order
                            # heals every downstream delivery for that order
                            # at once, so sibling pickings don't wait for
                            # their own next state-transition hook to
                            # enqueue them.
                            # `_luumos_aftership_enqueue_delivery_status` inside the
                            # cascade dedupes by picking id + status, so
                            # re-running is a no-op.
                            #
                            # Leave the delivery line as draft; the note
                            # explains what was triggered.
                            try:
                                sale = picking.sale_id
                                sale.with_context(
                                    luumos_aftership_auto_sync=True,
                                ).action_luumos_aftership_order_sync()
                                cascade_pickings = sale.picking_ids.filtered(
                                    lambda p: p.picking_type_code == "outgoing"
                                    and p.state not in ("cancel", "draft")
                                )
                                cascade_pickings.action_luumos_aftership_sync_delivery()
                                line.write({
                                    "note": _(
                                        "Waiting: order not yet synced to "
                                        "AfterShip. Order sync enqueued + "
                                        "delivery sync cascaded to %d "
                                        "outgoing picking(s) on the same "
                                        "order — deliveries will advance on "
                                        "next cron tick after the order "
                                        "lands."
                                    ) % len(cascade_pickings),
                                })
                            except Exception as exc:
                                line.write({
                                    "note": _(
                                        "Waiting: order not yet synced to "
                                        "AfterShip. Order sync + cascade "
                                        "enqueue failed: %s"
                                    ) % exc,
                                })
                            continue

                        if picking.luumos_aftership_fulfillment_id:
                            ship_from_location = picking._luumos_aftership_ship_from_location()
                            line.luumos_aftership_payload = json.dumps({"status": status})

                            # PATCH: update ship_from_location if available (line_items not supported by API)
                            ok, message = picking._luumos_aftership_update_fulfillment(
                                instance=line.luumos_aftership_instance_id,
                                ship_from_location=ship_from_location,
                            )
                            if not ok and "404" in (message or ""):
                                # Fulfillment no longer exists in AfterShip — clear ID and create fresh
                                picking.write({"luumos_aftership_fulfillment_id": False})
                                ok, message = picking._luumos_aftership_create_fulfillment(
                                    status, instance=line.luumos_aftership_instance_id
                                )
                            elif not ok:
                                line._log_failure(message or _("Failed to update AfterShip fulfillment."))
                                continue
                            else:
                                ok, message = picking._luumos_aftership_update_fulfillment_status(
                                    status,
                                    instance=line.luumos_aftership_instance_id,
                                )
                                if not ok:
                                    line._log_failure(message or _("Failed to update AfterShip fulfillment status."))
                                    continue
                        else:
                            ok, message = picking._luumos_aftership_create_fulfillment(status, instance=line.luumos_aftership_instance_id)
                            line.luumos_aftership_payload = json.dumps({
                                "status": status,
                                "line_items": picking._luumos_aftership_fulfillment_line_items(
                                    use_done=(status == "shipped")
                                ),
                                "ship_from_location": picking._luumos_aftership_ship_from_location(),
                            })

                        if not ok:
                            line._log_failure(message or _("Failed to sync delivery to AfterShip."))
                            continue

                        line._mark_done()
                except Exception as exc:
                    if luumos_aftership_is_concurrency_error(exc):
                        # Lost a lock race; the savepoint undid
                        # the writes and the next tick retries — no attempt
                        # spent, no alert mailed.
                        _logger.warning(
                            "AfterShip delivery line %s lost a lock race (%s); "
                            "left for the next tick.", line.id, exc)
                        continue
                    if line.exists():
                        line._log_failure(str(exc))

            # The rollup is bookkeeping: a queue left on the wrong state is
            # cosmetic, a lost tick of real delivery syncs is not. Savepoint so
            # a database-level failure here cannot poison the cursor for the
            # queues that follow, and log the traceback so the next occurrence
            # names itself instead of having to be inferred from the data.
            try:
                with self.env.cr.savepoint():
                    queue_model._luumos_aftership_update_queue_state(queue)
            except Exception:
                _logger.exception(
                    "AfterShip: delivery queue rollup failed for queue %s; "
                    "the rest of the batch continues.", queue.id)
