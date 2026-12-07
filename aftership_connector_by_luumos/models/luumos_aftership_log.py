# -*- coding: utf-8 -*-
import logging

from markupsafe import Markup

from odoo import models, fields, api

from .luumos_aftership_execution_log import luumos_aftership_isolated_env

_logger = logging.getLogger(__name__)

class AftershipLog(models.Model):
    _name = "luumos.aftership.log"
    _description = "AfterShip Log"
    _order = "create_date desc"

    create_date = fields.Datetime(readonly=True)
    level = fields.Selection(
        [("info", "Info"), ("warning", "Warning"), ("error", "Error")],
        default="info",
        required=True,
        index=True,
    )
    operation = fields.Char(index=True)
    picking_id = fields.Many2one("stock.picking", ondelete="set null")
    tracking_number = fields.Char(index=True)
    luumos_aftership_product_sku = fields.Char(string="Product", index=True)
    carrier_slug = fields.Char(index=True)
    http_method = fields.Char()
    url = fields.Char()
    status_code = fields.Integer()
    message = fields.Text()
    request_payload = fields.Text()
    response_body = fields.Text()

    # Map fine-grained `operation` values used at call sites to the coarser alert
    # codes shown in Configuration → Alerts. Operations not in this map fall
    # through and bypass the per-channel toggle (fail-open) so brand-new sources
    # still surface until an admin chooses to mute them.
    _AFTERSHIP_OPERATION_ALERT_MAP = {
        "product_sync": "product",
        "stock_sync": "stock",
        "create_tracking": "tracking",
        "fetch_status": "tracking",
        "fulfillment_create": "fulfillment",
        "fulfillment_status": "fulfillment",
        "fulfillment_update": "fulfillment",
        "return_create_unannounced": "return",
        "return_create_wizard": "return",
        "return_receive_items": "return",
        # The pull importer and the per-order Sync Return
        # action. Mapped so they mute with the other return alerts
        # rather than falling through fail-open.
        "return_import": "return",
        # Queue cron watchdog.
        "cron_watchdog": "cron_watchdog",
    }

    def _luumos_aftership_alert_code(self):
        """Map this log's `operation` to an alert config code (or None if unmapped)."""
        self.ensure_one()
        return self._AFTERSHIP_OPERATION_ALERT_MAP.get(self.operation)

    @api.model_create_multi
    def create(self, vals):
        records = super().create(vals)
        # One at a time: both senders ensure_one, so a batch create would
        # raise on the second record.
        for record in records:
            record._send_alert_emails()
            record._send_discuss_alert()
        return records

    def _send_alert_emails(self):
        """Send alert email to configured users for error/warning log entries."""
        self.ensure_one()
        if self.level not in ("error", "warning"):
            return

        # Per-operation mute (Configuration → Alerts → Send Email)
        code = self._luumos_aftership_alert_code()
        if code and not self.env["luumos.aftership.alert.config"].is_enabled(code, "email"):
            return

        params = self.env["ir.config_parameter"].sudo()
        user_ids_param = (params.get_param("aftership_connector_by_luumos.alert_user_ids") or "").strip()
        if not user_ids_param:
            return

        user_ids = [int(uid) for uid in user_ids_param.split(",") if uid.strip().isdigit()]
        if not user_ids:
            return

        users = self.env["res.users"].sudo().browse(user_ids).exists()
        emails = [u.partner_id.email for u in users if u.partner_id.email]
        if not emails:
            return

        template = self.env.ref("aftership_connector_by_luumos.luumos_aftership_log_alert_email_template", raise_if_not_found=False)
        if not template:
            return

        email_to = ",".join(emails)
        # Rendered here, where this log row exists, and sent on a cursor of
        # its own. A conflict on mail_mail cannot poison the caller's
        # transaction, and an alert about a failure is not rolled back with
        # the failure.
        try:
            rendered = template.sudo()._generate_template(
                [self.id], ("subject", "body_html", "email_from"))[self.id]
            with luumos_aftership_isolated_env(self.env) as env:
                mail = env["mail.mail"].sudo().create({
                    "subject": rendered.get("subject") or "",
                    "body_html": rendered.get("body_html") or "",
                    "email_from": rendered.get("email_from") or False,
                    "email_to": email_to,
                    "auto_delete": True,
                })
                mail.send()
        except Exception as exc:
            _logger.warning(
                "AfterShip alert email skipped for log %s: %s", self.id, exc)

    def _send_discuss_alert(self):
        """Post a notification to the AfterShip Watcher Discuss channel for error/warning entries."""
        self.ensure_one()
        if self.level not in ("error", "warning"):
            return

        # Per-operation mute (Configuration → Alerts → Send Discuss)
        code = self._luumos_aftership_alert_code()
        if code and not self.env["luumos.aftership.alert.config"].is_enabled(code, "discuss"):
            return

        params = self.env["ir.config_parameter"].sudo()
        user_ids_param = (params.get_param("aftership_connector_by_luumos.discuss_alert_user_ids") or "").strip()
        if not user_ids_param:
            return

        channel = self.env["discuss.channel"].sudo().search([("name", "=", "AfterShip Watcher")], limit=1)
        if not channel:
            return

        level_icon = {"info": "ℹ️", "warning": "⚠️", "error": "🔴"}.get(self.level, "")
        # Markup with escaped values: the message is AfterShip's text.
        body = Markup(
            "%s <b>AfterShip Log — %s</b><br/>"
            "<b>Operation:</b> %s<br/>"
            "<b>Status:</b> %s<br/>"
            "<b>Message:</b> %s"
        ) % (level_icon, (self.level or "").capitalize(), self.operation or "—",
             self.status_code or "—", self.message or "—")
        # Posted on a cursor of its own. Several AfterShip crons post to the
        # AfterShip Watcher channel at once, and the loser of a
        # SerializationFailure on discuss_channel would otherwise take the
        # running cron's transaction down with it ("cursor already closed").
        # This way only the post is lost, and only when it really collides.
        try:
            with luumos_aftership_isolated_env(self.env) as env:
                env["discuss.channel"].sudo().browse(channel.id).message_post(
                    body=body,
                    message_type="comment",
                    subtype_xmlid="mail.mt_comment",
                )
        except Exception as exc:
            _logger.warning(
                "AfterShip Discuss alert skipped for log %s on channel %s: %s",
                self.id, channel.id, exc,
            )
