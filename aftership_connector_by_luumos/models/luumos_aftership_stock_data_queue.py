# -*- coding: utf-8 -*-
import json
import logging
import math

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from .luumos_aftership_cron_health import luumos_aftership_apply_statement_timeout
from .luumos_aftership_queue_retry_mixin import luumos_aftership_is_concurrency_error

_logger = logging.getLogger(__name__)


class AftershipStockDataQueue(models.Model):
    _name = 'luumos.aftership.stock.data.queue'
    _description = 'AfterShip Stock Data Queue'
    _order = 'create_date desc, id desc'

    name = fields.Char(string="Reference", required=True, default=lambda self: "New")
    luumos_aftership_instance_id = fields.Many2one(
        "luumos.aftership.connector",
        string="Instance",
        required=True,
        ondelete="cascade",
    )
    state = fields.Selection(
        [('draft', 'Draft'), ('done', 'Done'), ('failed', 'Failed')],
        default='draft',
        string="Status",
        required=True,
    )
    note = fields.Text(string="Note")
    luumos_aftership_queue_line_ids = fields.One2many(
        "luumos.aftership.stock.data.queue.line",
        "luumos_aftership_queue_id",
        string="Products",
    )
    luumos_aftership_total_records = fields.Integer(
        string="Total Records",
        compute="_compute_luumos_aftership_total_records",
    )

    @api.depends("luumos_aftership_queue_line_ids")
    def _compute_luumos_aftership_total_records(self):
        for record in self:
            record.luumos_aftership_total_records = len(record.luumos_aftership_queue_line_ids)

    def _luumos_aftership_api_headers(self, instance):
        api_key = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_key") or "").strip()
        if not api_key:
            raise UserError(_("Missing AfterShip API key in settings."))
        if not instance.store_id:
            raise UserError(_("Missing AfterShip Store ID on the instance."))
        return {
            "as-api-key": api_key,
            "as-store-id": instance.store_id,
            "Content-Type": "application/json",
        }

    def _luumos_aftership_api_base(self, instance):
        return instance._luumos_aftership_commerce_api_base().rstrip("/")

    def _luumos_aftership_compute_free_qty(self, product, instance):
        location = instance.luumos_aftership_stock_location_id
        if location:
            qty = product.with_context(location=location.id).free_qty
        else:
            qty = product.free_qty

        threshold = instance.luumos_aftership_stock_threshold or 0
        if instance.luumos_aftership_stock_threshold_logic == "reduce_over_one":
            if qty > 1:
                qty = qty - threshold
        else:
            qty = qty - threshold

        qty = max(qty, 0)
        return int(math.floor(qty))

    def _luumos_aftership_update_queue_state(self, queue):
        states = queue.luumos_aftership_queue_line_ids.mapped("state")
        if states and all(state == "done" for state in states):
            queue.write({"state": "done"})
        elif any(state in ("failed", "failed_permanent") for state in states):
            queue.write({"state": "failed"})
        else:
            queue.write({"state": "draft"})

    def action_process_queue_manually(self):
        # A manual run is an explicit decision to try again,
        # so it also picks up permanently-failed lines and resets their
        # budget. The cron does NOT — that is the point of the cap.
        lines = self.mapped("luumos_aftership_queue_line_ids").filtered(
            lambda l: l.state in ["draft", "failed", "failed_permanent"]
        ).sorted("id")
        lines.filtered(lambda l: l.luumos_aftership_attempt_count).write(
            {"luumos_aftership_attempt_count": 0}
        )
        lines._process_luumos_aftership_stock_queue_lines(manual=True)


class AftershipStockDataQueueLine(models.Model):
    _name = "luumos.aftership.stock.data.queue.line"
    _inherit = ["luumos.aftership.queue.retry.mixin"]
    _description = "AfterShip Stock Data Queue Line"
    _order = "id desc"
    _rec_name = "luumos_aftership_default_code"

    luumos_aftership_queue_id = fields.Many2one(
        "luumos.aftership.stock.data.queue",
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
    luumos_aftership_product_id = fields.Many2one(
        "product.product",
        string="Product",
        required=True,
        ondelete="cascade",
    )
    luumos_aftership_default_code = fields.Char(
        related="luumos_aftership_product_id.default_code",
        string="Default Code",
        store=True,
        readonly=True,
    )
    luumos_aftership_quantity = fields.Integer(string="Quantity")
    state = fields.Selection(
        [('draft', 'Draft'), ('done', 'Done'), ('failed', 'Failed'),
            # The cron does not select this state,
            # so a hopeless line stops burning API calls.
            ("failed_permanent", "Permanently Failed"),
        ],
        default='draft',
        string="Status",
        required=True,
    )
    note = fields.Text(string="Note")
    luumos_aftership_payload = fields.Text(string="Payload")

    def _log_failure(self, message, status_code=None, http_method=None, url=None,
                     payload=None, response_body=None, permanent=False):
        # Bounded retries — see luumos.aftership.queue.retry.mixin.
        for line in self:
            line.write(line._luumos_aftership_failure_vals(message, permanent=permanent))
        for line in self:
            product = line.luumos_aftership_product_id
            existing_log = self.env["luumos.aftership.log"].sudo().search([
                ("level", '=', "error"),
                ("operation", '=', "stock_sync"),
                ("luumos_aftership_product_sku", '=', product.default_code or ""),
                ("message", '=', message),
                ("status_code", '=', status_code),
                ("http_method", '=', http_method),
                ("url", '=', url),
                ("request_payload", '=', payload),
                ("response_body", '=', response_body),
            ])
            if not existing_log:
                self.env["luumos.aftership.log"].sudo().create({
                    "level": "error",
                    "operation": "stock_sync",
                    "luumos_aftership_product_sku": product.default_code or "",
                    "message": message,
                    "status_code": status_code,
                    "http_method": http_method,
                    "url": url,
                    "request_payload": payload,
                    "response_body": response_body,
                })

    def _mark_done(self):
        self.write({"state": "done", "note": False, "luumos_aftership_attempt_count": 0})

    def _process_luumos_aftership_stock_queue_lines(self, manual=False):
        lines = self
        if not manual:
            # The selection deliberately does NOT require the PARENT queue
            # to be draft/failed — that would strand lines forever.
            #
            # The producer (stock_quant.write) appends to the newest *draft*
            # queue until it holds 50 lines. The consumer closes a queue as
            # `done` the moment every line it can see is done. Those two race:
            # the cron can close a queue seconds before the producer writes
            # more lines into it. A `done` parent would make every one of those
            # draft lines invisible to this search — permanently. They would
            # show attempt_count 0 and no note, because they were never even
            # attempted, so the symptom reads as "cron not clearing" with no
            # error to chase.
            #
            # A line's own state is authoritative; the parent's adds nothing but
            # this failure mode.
            lines = self.search([
                ("state", "in", ["draft", "failed"]),
            ], limit=200)

        if not lines:
            return

        # This loop works on the cron's own cursor via savepoints,
        # so one timeout setting covers the whole run. Without it a lock wait
        # inside the loop hangs the worker indefinitely while it holds its
        # ir_cron row lock.
        luumos_aftership_apply_statement_timeout(self.env.cr, self.env)
        queue_model = self.env["luumos.aftership.stock.data.queue"]
        # The whole run shares the cron's cursor, so every
        # `product_product` row it writes stays locked until the run commits.
        # Walk the batch in product-id order, across queues, so two runs (or a
        # run and anything else that locks products in id order) take their
        # locks in the same sequence and cannot wait on each other in a circle.
        for line in lines.sorted(lambda l: (l.luumos_aftership_product_id.id, l.id)):
            try:
                with self.env.cr.savepoint():
                    instance = line.luumos_aftership_instance_id
                    product = line.luumos_aftership_product_id
                    template = product.product_tmpl_id

                    if not template.luumos_aftership_template_id or not product.luumos_aftership_variant_id:
                        line._log_failure("Missing AfterShip template or variant id.")
                        continue

                    try:
                        headers = queue_model._luumos_aftership_api_headers(instance)
                        base = queue_model._luumos_aftership_api_base(instance)
                    except UserError as exc:
                        line._log_failure(str(exc))
                        continue

                    qty = queue_model._luumos_aftership_compute_free_qty(product, instance)
                    payload = {"available_quantity": qty}
                    line.luumos_aftership_payload = json.dumps(payload)
                    line.luumos_aftership_quantity = qty

                    url = f"{base}/products/{template.luumos_aftership_template_id}/variants/{product.luumos_aftership_variant_id}"

                    try:
                        response = self.env["luumos.aftership.execution.log"]._http_call("PATCH", url, json=payload, headers=headers, timeout=30)
                    except Exception as exc:
                        line._log_failure(str(exc))
                        continue

                    if response.status_code >= 400:
                        line._log_failure(
                            f"HTTP {response.status_code}: {response.text}",
                            status_code=response.status_code,
                            http_method="PATCH",
                            url=url,
                            payload=json.dumps(payload),
                            response_body=response.text,
                        )
                        continue

                    product.write({"luumos_aftership_last_variant_stock_sync_date": fields.Datetime.now()})
                    line._mark_done()
            except Exception as exc:
                if luumos_aftership_is_concurrency_error(exc):
                    # Lost a lock race. The savepoint undid this
                    # line's writes, so it is still draft/failed and the next
                    # tick retries it — no attempt spent, no alert mailed.
                    _logger.warning(
                        "AfterShip stock line %s lost a lock race (%s); left "
                        "for the next tick.", line.id, exc)
                    continue
                line._log_failure(str(exc))

        for queue in lines.mapped("luumos_aftership_queue_id"):
            queue_model._luumos_aftership_update_queue_state(queue)
