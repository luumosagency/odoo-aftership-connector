# -*- coding: utf-8 -*-
import json
import logging

from odoo import api, fields, models, _
from odoo.modules.registry import Registry

from .luumos_aftership_return import luumos_aftership_normalise_return_status

# The terminal-error markers and the retry budget live in
# luumos_aftership_queue_retry_mixin so all queues share one definition.
from .luumos_aftership_queue_retry_mixin import luumos_aftership_is_terminal_queue_error
from .luumos_aftership_cron_health import luumos_aftership_apply_statement_timeout
from .luumos_aftership_queue_retry_mixin import luumos_aftership_is_concurrency_error

_logger = logging.getLogger(__name__)


class AftershipReturnDataQueue(models.Model):
    _name = "luumos.aftership.return.data.queue"
    _description = "AfterShip Return Data Queue"
    _order = "create_date desc, id desc"

    name = fields.Char(string="Reference", required=True, default=lambda self: "New")
    state = fields.Selection(
        [("draft", "Draft"), ("done", "Done"), ("failed", "Failed")],
        default="draft",
        string="Status",
        required=True,
    )
    note = fields.Text(string="Note")
    luumos_aftership_queue_line_ids = fields.One2many(
        "luumos.aftership.return.data.queue.line",
        "luumos_aftership_queue_id",
        string="Lines",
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
        if states and all(state == "done" for state in states):
            queue.write({"state": "done"})
        elif any(state in ("failed", "failed_permanent") for state in states):
            queue.write({"state": "failed"})
        else:
            queue.write({"state": "draft"})

    def action_process_queue_manually(self):
        # A manual run is an explicit human decision to try again,
        # so it also picks up permanently-failed lines and gives them a fresh
        # attempt budget. The cron does NOT — that is the whole point of the cap.
        # Oldest first here too — the o2m inherits the line
        # model's "id desc" default order.
        lines = self.mapped("luumos_aftership_queue_line_ids").filtered(
            lambda l: l.state in ["draft", "failed", "failed_permanent"]
        ).sorted("id")
        lines.filtered(lambda l: l.luumos_aftership_attempt_count).write(
            {"luumos_aftership_attempt_count": 0}
        )
        lines._process_luumos_aftership_return_queue_lines(manual=True)


class AftershipReturnDataQueueLine(models.Model):
    _name = "luumos.aftership.return.data.queue.line"
    _description = "AfterShip Return Data Queue Line"
    _order = "id desc"
    _rec_name = "luumos_aftership_picking_id"

    luumos_aftership_queue_id = fields.Many2one(
        "luumos.aftership.return.data.queue",
        string="Queue",
        ondelete="cascade",
        required=True,
    )
    luumos_aftership_picking_id = fields.Many2one(
        "stock.picking",
        string="Return",
        required=True,
        ondelete="cascade",
    )
    luumos_aftership_action = fields.Selection(
        [
            ("approve", "Approve"),
            ("refuse", "Refuse"),
            ("receive", "Receive Items"),
            ("resolve", "Resolve Refund"),  # POST /returns/{id}/resolve
            ("luumos_aftership_sync_unannounced", "Sync Unannounced Return"),
            ("create_wizard_return", "Create Wizard Return"),
        ],
        string="Action",
        required=True,
    )
    reject_reason = fields.Char(string="Reject Reason")
    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("done", "Done"),
            ("failed", "Failed"),
            # Same convention as the product queue — the cron
            # skips this state, so a hopeless line stops burning API calls.
            ("failed_permanent", "Permanently Failed"),
        ],
        default="draft",
        string="Status",
        required=True,
    )
    luumos_aftership_attempt_count = fields.Integer(
        string="Attempts",
        default=0,
        readonly=True,
        copy=False,
        help="Number of times this line has been attempted. Once the configured "
             "maximum is reached the line moves to Permanently Failed and the "
             "cron stops retrying it. Use Retry to give it a fresh budget.",
    )

    note = fields.Text(string="Note")

    @api.model
    def _luumos_aftership_return_max_retry_attempts(self):
        raw = self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.return_max_retry_attempts", "5"
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 5
        return max(value, 1)

    def _log_failure(self, message, permanent=False):
        """Mark lines failed, counting attempts.

        A line goes to `failed_permanent` — which the cron no longer picks up —
        when the caller says so, when AfterShip's error body says the request
        can never succeed, or when the attempt budget is exhausted.
        """
        max_attempts = self._luumos_aftership_return_max_retry_attempts()
        for line in self:
            new_count = (line.luumos_aftership_attempt_count or 0) + 1
            terminal = (
                permanent
                or luumos_aftership_is_terminal_queue_error(message)
                or new_count >= max_attempts
            )
            suffix = (
                _(" [permanent after %s attempt(s)]") % new_count
                if terminal else
                _(" [attempt %(count)s/%(max)s]") % {
                    "count": new_count, "max": max_attempts,
                }
            )
            line.write({
                "state": "failed_permanent" if terminal else "failed",
                "note": (message or "") + suffix,
                "luumos_aftership_attempt_count": new_count,
            })

    def _mark_done(self):
        self.write({"state": "done", "note": False, "luumos_aftership_attempt_count": 0})

    def _mark_skipped(self, reason):
        """Close a line that never had any AfterShip work to do.

        Unlike `_mark_done` this KEEPS the note. The line is done because the
        order is out of AfterShip's scope, not because a call succeeded, and
        whoever opens the queue should be able to read why instead of finding
        a silently empty success.
        """
        self.write({
            "state": "done",
            "note": reason,
            "luumos_aftership_attempt_count": 0,
        })

    def action_luumos_aftership_retry_line(self):
        """Reset a failed / permanently-failed line so the cron retries it."""
        eligible = self.filtered(lambda l: l.state in ("failed", "failed_permanent"))
        if not eligible:
            return False
        eligible.write({
            "state": "draft",
            "luumos_aftership_attempt_count": 0,
            "note": False,
        })
        queue_model = self.env["luumos.aftership.return.data.queue"]
        for queue in eligible.mapped("luumos_aftership_queue_id"):
            queue_model._luumos_aftership_update_queue_state(queue)
        return True

    def _process_one_return_queue_line(self, queue_model):
        """Process a single return queue line. Must be called within a dedicated cursor."""
        line = self
        picking = line.luumos_aftership_picking_id
        if not picking:
            line._log_failure(_("Missing return picking."))
            return

        # An order outside AfterShip's scope (excluded by the order filter)
        # never gets an `luumos_aftership_order_id`, so every action below would be a
        # request against an order AfterShip has never seen. Each one would
        # fail, count an attempt and eventually park the line in
        # `failed_permanent`. Close it cleanly instead - there was never any
        # work to do.
        # Guarded on `luumos_aftership_return_id`: once an RMA exists the return IS
        # live over there and must still be driven, whatever the filter says.
        if not picking.luumos_aftership_return_id and picking.sale_id:
            skip_reason = picking.sale_id._luumos_aftership_sync_blocked_reason()
            if skip_reason:
                line._mark_skipped(skip_reason)
                return

        # create_wizard_return creates the return from wizard-generated picking
        if line.luumos_aftership_action == "create_wizard_return":
            ok, message, status = picking._luumos_aftership_api_create_wizard_return()
            if not ok:
                line._log_failure(message or _("Failed to create wizard return in AfterShip."))
            else:
                if status:
                    picking.luumos_aftership_return_status = status
                # Last-sync bumped inside _luumos_aftership_api_create_wizard_return
                # via the write() dict, so no extra write here.
                line._mark_done()
            return

        # sync_unannounced creates the return — must run before luumos_aftership_return_id check
        if line.luumos_aftership_action == "luumos_aftership_sync_unannounced":
            ok, message, status = picking._luumos_aftership_api_create_unannounced_return()
            if not ok:
                line._log_failure(message or _("Failed to create the unannounced return in AfterShip."))
            else:
                if status:
                    picking.luumos_aftership_return_status = status
                # The unannounced flow bumps last-sync inside
                # _luumos_aftership_api_create_unannounced_return after receive-items succeeds.
                line._mark_done()
            return

        if not picking.luumos_aftership_return_id:
            line._log_failure(_("Missing return picking or AfterShip return ID."))
            return

        if line.luumos_aftership_action == "approve":
            # Mirror the receive gate — read AfterShip's real status before
            # POSTing /approve, rather than deciding from a local mirror that
            # only ever updates when Odoo itself acts. A blind decision can
            # resend a rejected approve on every cron tick.
            ok, message, status = picking._luumos_aftership_approve_checked()
        elif line.luumos_aftership_action == "refuse":
            ok, message, status = picking._luumos_aftership_api_refuse_return(
                reject_reason=line.reject_reason
            )
        elif line.luumos_aftership_action == "receive":
            # Ask AfterShip for the real status before sending
            # receive-items, rather than trusting a local mirror that only ever
            # updates when Odoo itself acts. Decides, logs its reasoning, and
            # self-heals the stored status.
            ok, message, status = picking._luumos_aftership_receive_items_checked()
        elif line.luumos_aftership_action == "resolve":
            # Enqueued when the credit note gets its external refund reference
            # transitions empty -> set. Marks AfterShip's return "Refunded".
            ok, message, status = picking._luumos_aftership_api_resolve_return()
        else:
            line._log_failure(_("Unknown action: %s") % line.luumos_aftership_action)
            return

        if not ok:
            line._log_failure(message or _("Failed to process return in AfterShip."))
            return

        if status:
            # Last line of defence — normalise before the value
            # reaches the database so the legacy/invented "refunded" can never
            # land on a picking again, whichever API helper produced it.
            picking.luumos_aftership_return_status = luumos_aftership_normalise_return_status(status)
        # Every processed queue action is a successful sync
        # touchpoint — reflect it in the Returns list "Last Sync" column.
        picking.luumos_aftership_return_last_sync_date = fields.Datetime.now()

        if line.luumos_aftership_action == "approve":
            if picking.state in ("confirmed", "waiting", "partially_available"):
                picking.action_assign()

        elif line.luumos_aftership_action == "refuse":
            if picking.state not in ("done", "cancel"):
                picking.action_cancel()
            return_so_lines = self.env["sale.order.line"].search([
                ("luumos_aftership_return_picking_id", "=", picking.id),
            ])
            if return_so_lines:
                return_so_lines.unlink()

        line._mark_done()

    def _process_luumos_aftership_return_queue_lines(self, manual=False):
        # Ride along on a cron that is demonstrably alive. Placed
        # before the search on purpose — an idle queue returns early below, and
        # an idle queue is exactly when we still want to know that some *other*
        # queue's cron has stopped. Throttled internally, so this costs one
        # config-parameter read per tick.
        if not manual:
            self.env["luumos.aftership.connector"]._luumos_aftership_watchdog_tick()
            # Process OLDEST FIRST. The model's `_order` is
            # "id desc" (right for list views, wrong for a work queue) and
            # search() inherits it, so the queue would run LIFO: a `resolve`
            # enqueued after a `receive` in the same transaction would run
            # BEFORE it, telling AfterShip the return was resolved before it
            # was told the items had arrived. Order explicitly here rather than
            # changing `_order`, which would reverse every list view.
            # The parent queue's state is deliberately not part of the
            # selection: a queue closed as `done` while the producer was still
            # appending to it would strand its own draft lines. The line's own
            # state is authoritative.
            line_ids = self.search([
                ("state", "in", ["draft", "failed"]),
            ], limit=200, order="id asc").ids
        else:
            line_ids = self.ids

        if not line_ids:
            return

        dbname = self.env.cr.dbname
        uid = self.env.uid
        context = self.env.context

        for line_id in line_ids:
            # One line must not be able to take the whole run
            # down. Without a handler, any exception out of
            # _process_one_return_queue_line would abandon every later line in
            # the batch with nothing written and nothing logged. The statement
            # timeout below makes that path reachable on purpose, so it needs
            # to land somewhere useful: fail this line, keep the run going.
            try:
                with Registry(dbname).cursor() as new_cr:
                    luumos_aftership_apply_statement_timeout(new_cr, self.env)
                    env = api.Environment(new_cr, uid, context)
                    line = env["luumos.aftership.return.data.queue.line"].browse(line_id)
                    queue_model = env["luumos.aftership.return.data.queue"]
                    line._process_one_return_queue_line(queue_model)
                    queue_model._luumos_aftership_update_queue_state(line.luumos_aftership_queue_id)
                    new_cr.commit()  # pylint: disable=E8102
            except Exception as exc:
                if luumos_aftership_is_concurrency_error(exc):
                    # Lost a lock race. Its cursor rolled back,
                    # so the line is untouched and the next tick retries it —
                    # no attempt spent, no alert mailed.
                    _logger.warning(
                        "AfterShip return queue line %s lost a lock race (%s); "
                        "left for the next tick.", line_id, exc)
                    continue
                # A fresh cursor, because the one above is rolled back and
                # closed by the time we get here.
                _logger.exception(
                    "AfterShip return queue line %s aborted; continuing with the "
                    "rest of the batch.", line_id)
                try:
                    with Registry(dbname).cursor() as err_cr:
                        err_env = api.Environment(err_cr, uid, context)
                        err_env["luumos.aftership.return.data.queue.line"].browse(
                            line_id)._log_failure(str(exc))
                        err_cr.commit()  # pylint: disable=E8102
                except Exception:
                    _logger.exception(
                        "Could not record the failure of return queue line %s.",
                        line_id)
