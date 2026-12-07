# -*- coding: utf-8 -*-
import json
import logging

from odoo import api, fields, models, _
from odoo.modules.registry import Registry
from .luumos_aftership_cron_health import luumos_aftership_apply_statement_timeout
from .luumos_aftership_queue_retry_mixin import luumos_aftership_is_concurrency_error

_logger = logging.getLogger(__name__)


class AftershipTrackingDataQueue(models.Model):
    _name = "luumos.aftership.tracking.data.queue"
    _description = "AfterShip Tracking Data Queue"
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
        "luumos.aftership.tracking.data.queue.line",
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
        # A manual run is an explicit decision to try again, so
        # it also picks up permanently-failed lines and resets their budget.
        # The cron does NOT — that is the point of the cap.
        lines = self.mapped("luumos_aftership_queue_line_ids").filtered(
            lambda l: l.state in ["draft", "failed", "failed_permanent"]
        ).sorted("id")
        lines.filtered(lambda l: l.luumos_aftership_attempt_count).write(
            {"luumos_aftership_attempt_count": 0}
        )
        lines._process_luumos_aftership_tracking_queue_lines(manual=True)


class AftershipTrackingDataQueueLine(models.Model):
    _name = "luumos.aftership.tracking.data.queue.line"
    _inherit = ["luumos.aftership.queue.retry.mixin"]
    _description = "AfterShip Tracking Data Queue Line"
    _order = "id desc"
    _rec_name = "luumos_aftership_picking_id"

    luumos_aftership_queue_id = fields.Many2one(
        "luumos.aftership.tracking.data.queue",
        string="Queue",
        ondelete="cascade",
        required=True,
    )
    luumos_aftership_picking_id = fields.Many2one(
        "stock.picking",
        string="Delivery",
        required=True,
        ondelete="cascade",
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

    def _log_failure(self, message, permanent=False):
        # Bounded retries — see luumos.aftership.queue.retry.mixin.
        for line in self:
            line.write(line._luumos_aftership_failure_vals(message, permanent=permanent))

    def _mark_done(self):
        self.write({"state": "done", "note": False, "luumos_aftership_attempt_count": 0})

    def _mark_skipped(self, reason):
        """Close a line that never had any AfterShip work to do.

        Unlike `_mark_done` this KEEPS the note. The line is done because the
        delivery is out of AfterShip's reach, not because a call succeeded, and
        whoever opens the queue should be able to read why instead of finding a
        silently empty success. Same convention as the return queue's
        `_mark_skipped`.
        """
        self.write({
            "state": "done",
            "note": reason,
            "luumos_aftership_attempt_count": 0,
        })

    def _luumos_aftership_tracking_skip_reason(self, picking):
        """Why this delivery can never carry an AfterShip tracking, or False.

        Four conditions, none of which is a failure - there was never any work
        to do, so the line must close `done` with the reason rather than burn
        its attempts into `failed_permanent`, where nothing picks it up again.

        Deliberately says NOTHING about an empty `carrier_tracking_ref`. A
        carrier that normally issues a number and arrives without one is a real
        defect and must keep failing loudly: typically a delivery validated
        with no carrier outside the POS counter case below, or a delivery whose
        warehouse write-back landed after the retry budget was already spent -
        those still have work to do, and a Retry syncs them. A carrier that
        never issues numbers is told apart by its own
        `luumos_aftership_no_tracking_number` flag, not by the missing number.
        """
        if picking.picking_type_code != "outgoing":
            return _(
                "%s is not an outgoing delivery, so it can never carry an "
                "AfterShip tracking."
            ) % picking.name
        allowed_type_ids = picking._luumos_aftership_allowed_outgoing_picking_type_ids()
        if allowed_type_ids and picking.picking_type_id.id not in allowed_type_ids:
            return _(
                "Operation type %s is excluded by the AfterShip tracking "
                "filter, so this delivery is never synced."
            ) % picking.picking_type_id.display_name
        carrier = picking.carrier_id
        if carrier and carrier.luumos_aftership_no_tracking_number:
            return _(
                "Carrier %s issues no tracking number (e.g. Swiss Post "
                "WebStamp), so there is nothing for AfterShip to track."
            ) % carrier.display_name
        if picking._luumos_aftership_is_untracked_counter_sale():
            return _(
                "%s is a point-of-sale order handed over at the counter: no "
                "carrier, nothing posted, so there is nothing for AfterShip "
                "to track."
            ) % picking.sale_id.name
        return False

    def _process_one_tracking_queue_line(self, queue_model):
        """Process a single tracking queue line. Must be called within a dedicated cursor."""
        line = self
        picking = line.luumos_aftership_picking_id

        if not picking:
            line._log_failure(_("Missing delivery."))
            return

        # Close the never-syncable cases as done-with-a-reason
        # before any of the failure paths below can count an attempt.
        skip_reason = line._luumos_aftership_tracking_skip_reason(picking)
        if skip_reason:
            line._mark_skipped(skip_reason)
            return

        if not picking.carrier_id or not picking.carrier_tracking_ref:
            line._log_failure(_("Missing carrier or tracking reference."))
            return

        if picking.luumos_aftership_created or picking.luumos_aftership_tracking_id:
            line._mark_done()
            return

        slug = (picking.carrier_id.luumos_aftership_slug or "").strip()
        if not slug:
            msg = _("Missing AfterShip courier slug on carrier.")
            picking.write({"luumos_aftership_last_error": msg})
            picking._luumos_aftership_log(
                level="error",
                operation="create_tracking",
                message=msg,
            )
            line._log_failure(msg)
            return

        api_key = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_key") or "").strip()
        api_base = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_base") or "").strip() \
                   or "https://api.aftership.com/tracking/2025-07"

        if not api_key:
            msg = _("Missing AfterShip API key in settings.")
            picking.write({"luumos_aftership_last_error": msg})
            picking._luumos_aftership_log(level="error", operation="create_tracking", message=msg)
            line._log_failure(msg)
            return

        url = f"{api_base}/trackings"
        headers = {"as-api-key": api_key, "Content-Type": "application/json"}

        payload = {
            "slug": slug,
            "tracking_number": (picking.carrier_tracking_ref or "").strip(),
            "title": picking.name,
            "order_id": picking.origin or None,
            "language": picking._luumos_aftership_language_code(),
        }

        email, phone = picking._luumos_aftership_recipient_contact()
        name = picking._luumos_aftership_recipient_name()
        if email or phone:
            payload["customers"] = [{
                **({"name": name} if name else {}),
                **({"email": email} if email else {}),
                **({"phone_number": phone} if phone else {}),
            }]

        try:
            r = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=20)

            if r.status_code >= 400:
                try:
                    err_data = r.json()
                except ValueError:
                    err_data = {}
                if (r.status_code == 400
                        and (err_data.get("meta") or {}).get("code") == 4003):
                    existing = err_data.get("data") or {}
                    existing_id = existing.get("id")
                    if existing_id:
                        picking.write({
                            "luumos_aftership_tracking_id": existing_id,
                            "luumos_aftership_created": True,
                            "luumos_aftership_last_error": False,
                        })
                        picking._luumos_aftership_log(
                            level="info",
                            operation="create_tracking",
                            message="Tracking already existed in AfterShip — ID stored.",
                            status_code=r.status_code,
                            request_payload=json.dumps(payload),
                            response_body=r.text,
                            http_method="POST",
                            url=url,
                        )
                        picking.action_luumos_aftership_fetch_status()
                        line._mark_done()
                        return
                msg = f"HTTP {r.status_code}: {r.text}"
                picking.write({"luumos_aftership_last_error": msg, "luumos_aftership_created": False})
                picking._luumos_aftership_log(
                    level="error",
                    operation="create_tracking",
                    message=msg,
                    status_code=r.status_code,
                    request_payload=json.dumps(payload),
                    response_body=r.text,
                    http_method="POST",
                    url=url,
                )
                line._log_failure(msg)
                return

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
                "luumos_aftership_tracking_id": tracking.get("id"),
                "luumos_aftership_created": True,
                "luumos_aftership_last_error": False,
                "luumos_aftership_last_status": tag,
                "luumos_aftership_last_update_date": last_update,
            }
            delivery_dt = picking._luumos_aftership_extract_delivery_dt(tracking)
            if delivery_dt:
                vals["luumos_aftership_arrival_date"] = delivery_dt
            picking.write(vals)
            # The create response already carries whatever the
            # carrier has reported so far. Syncing it here starts the
            # checkpoint digest, so the first webhook that arrives afterwards
            # is no longer the delivery's "first sight" and posts in full.
            picking._luumos_aftership_sync_checkpoint_notes(tracking)
            picking._luumos_aftership_log(
                level="info",
                operation="create_tracking",
                message="AfterShip tracking created.",
                status_code=r.status_code,
                request_payload=json.dumps(payload),
                response_body=json.dumps(data),
                http_method="POST",
                url=url,
            )
            line._mark_done()

        except Exception as e:
            picking.write({"luumos_aftership_last_error": str(e)})
            picking._luumos_aftership_log(
                level="error",
                operation="create_tracking",
                message=str(e),
                request_payload=json.dumps(payload),
                http_method="POST",
                url=url,
            )
            line._log_failure(str(e))

    def _process_luumos_aftership_tracking_queue_lines(self, manual=False):
        # Ride along on a cron that is demonstrably alive. Placed
        # before the search on purpose — an idle queue returns early below, and
        # an idle queue is exactly when it still matters to know that some
        # *other* queue's cron has stopped. Throttled internally, so this costs one
        # config-parameter read per tick.
        if not manual:
            self.env["luumos.aftership.connector"]._luumos_aftership_watchdog_tick()
            # Parent-queue state dropped from the selection — see
            # the long note in luumos_aftership_stock_data_queue. A queue closed as
            # `done` while the producer was still appending to it stranded its
            # own draft lines; the line's own state is authoritative.
            line_ids = self.search([
                ("state", "in", ["draft", "failed"]),
            ], limit=200).ids
        else:
            line_ids = self.ids

        if not line_ids:
            return

        dbname = self.env.cr.dbname
        uid = self.env.uid
        context = self.env.context

        for line_id in line_ids:
            # One line must not be able to take the whole run
            # down. Without this handler, any exception out of
            # _process_one_tracking_queue_line would abandon every later line in
            # the batch with nothing written and nothing logged. The statement
            # timeout below makes that path reachable on purpose, so it needs
            # to land somewhere useful: fail this line, keep the run going.
            try:
                with Registry(dbname).cursor() as new_cr:
                    luumos_aftership_apply_statement_timeout(new_cr, self.env)
                    env = api.Environment(new_cr, uid, context)
                    line = env["luumos.aftership.tracking.data.queue.line"].browse(line_id)
                    queue_model = env["luumos.aftership.tracking.data.queue"]
                    line._process_one_tracking_queue_line(queue_model)
                    queue_model._luumos_aftership_update_queue_state(line.luumos_aftership_queue_id)
                    new_cr.commit()  # pylint: disable=E8102
            except Exception as exc:
                if luumos_aftership_is_concurrency_error(exc):
                    # Lost a lock race. Its cursor rolled back,
                    # so the line is untouched and the next tick retries it —
                    # no attempt spent, no alert mailed.
                    _logger.warning(
                        "AfterShip tracking queue line %s lost a lock race (%s); "
                        "left for the next tick.", line_id, exc)
                    continue
                # A fresh cursor, because the one above is rolled back and
                # closed by now.
                _logger.exception(
                    "AfterShip tracking queue line %s aborted; continuing with the "
                    "rest of the batch.", line_id)
                try:
                    with Registry(dbname).cursor() as err_cr:
                        err_env = api.Environment(err_cr, uid, context)
                        err_env["luumos.aftership.tracking.data.queue.line"].browse(
                            line_id)._log_failure(str(exc))
                        err_cr.commit()  # pylint: disable=E8102
                except Exception:
                    _logger.exception(
                        "Could not record the failure of tracking queue line %s.",
                        line_id)
