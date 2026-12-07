# -*- coding: utf-8 -*-
from odoo import models, fields

class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    luumos_aftership_auto_sync_orders = fields.Boolean(
        string="Auto Sync Orders",
        config_parameter="aftership_connector_by_luumos.auto_sync_orders",
    )
    luumos_aftership_auto_sync_deliveries = fields.Boolean(
        string="Auto Sync Deliveries",
        config_parameter="aftership_connector_by_luumos.auto_sync_deliveries",
    )
    luumos_aftership_auto_sync_stock = fields.Boolean(
        string="Auto Sync Stock",
        config_parameter="aftership_connector_by_luumos.auto_sync_stock",
    )
    luumos_aftership_auto_sync_returns = fields.Boolean(
        string="Auto Sync Returns",
        config_parameter="aftership_connector_by_luumos.auto_sync_returns",
    )

    luumos_aftership_skip_missing_email = fields.Boolean(
        string="Skip Orders Without Email",
        default=True,
        config_parameter="aftership_connector_by_luumos.skip_missing_email",
        help="When enabled, an order with no customer email is skipped during "
             "AfterShip order sync — its queue line is marked done with a "
             "'skipped: no email' note instead of failing. Disable to hard-fail "
             "such orders instead.",
    )

    is_luumos_aftership_queue_delete = fields.Boolean(
        string="Auto Delete Queue",
        config_parameter="aftership_connector_by_luumos.is_queue_delete",
    )
    luumos_aftership_product_queue_dlt = fields.Integer(
        string="AfterShip Product Queue Delete (Days)",
        config_parameter="aftership_connector_by_luumos.product_queue_dlt",
    )
    luumos_aftership_stock_queue_dlt = fields.Integer(
        string="AfterShip Stock Queue Delete (Days)",
        config_parameter="aftership_connector_by_luumos.stock_queue_dlt",
    )
    luumos_aftership_order_queue_dlt = fields.Integer(
        string="Order Queue Delete (Days)",
        config_parameter="aftership_connector_by_luumos.order_queue_dlt",
    )
    luumos_aftership_delivery_queue_dlt = fields.Integer(
        string="Delivery Queue Delete (Days)",
        config_parameter="aftership_connector_by_luumos.delivery_queue_dlt",
    )
    luumos_aftership_return_queue_dlt = fields.Integer(
        string="Return Queue Delete (Days)",
        config_parameter="aftership_connector_by_luumos.return_queue_dlt",
    )
    is_luumos_aftership_logs_delete = fields.Boolean(
        string="Auto Delete Logs",
        config_parameter="aftership_connector_by_luumos.is_logs_delete",
    )
    luumos_aftership_logs_dlt = fields.Integer(
        string="AfterShip Logs Delete (Days)",
        config_parameter="aftership_connector_by_luumos.logs_dlt",
    )
    luumos_aftership_execution_log_dlt = fields.Integer(
        string="AfterShip Execution Log Delete (Days)",
        config_parameter="aftership_connector_by_luumos.execution_log_dlt",
    )

    luumos_aftership_api_key = fields.Char(
        string="AfterShip API Key",
        config_parameter="aftership_connector_by_luumos.api_key",
    )

    luumos_aftership_api_base = fields.Char(
        string="AfterShip Tracking API Base",
        default="https://api.aftership.com/tracking/2025-07",
        config_parameter="aftership_connector_by_luumos.api_base",
    )

    luumos_aftership_auto_sync_tracking = fields.Boolean(
        string="Auto Sync Tracking",
        config_parameter="aftership_connector_by_luumos.auto_sync_tracking",
    )

    luumos_aftership_outgoing_picking_type_ids = fields.Many2many(
        "stock.picking.type",
        relation="res_config_settings_luumos_aftership_picking_type_rel",
        column1="res_id",
        column2="picking_type_id",
        string="Tracking Operation Types",
        domain=[("code", "=", "outgoing")],
        help="Only outgoing operations of these types will be POSTed to AfterShip. Leave empty to allow all outgoing operations.",
    )

    luumos_aftership_commerce_api_base = fields.Char(
        string="AfterShip Commerce API Base",
        default="https://api.aftership.com/commerce/2025-07",
        config_parameter="aftership_connector_by_luumos.commerce_api_base",
    )

    luumos_aftership_returns_api_base = fields.Char(
        string="AfterShip Returns API Base",
        default="https://api.aftership.com/returns/2026-01",
        config_parameter="aftership_connector_by_luumos.returns_api_base",
    )

    luumos_aftership_returns_notify_customer = fields.Boolean(
        string="Notify Customer (Returns)",
        default=False,
        config_parameter="aftership_connector_by_luumos.returns_notify_customer",
        help="When enabled, AfterShip sends the customer-facing return emails "
             "(approve / refuse / receive). Disable to prevent double-messaging "
             "when those notifications come from another system.",
    )

    luumos_aftership_returns_auto_approve = fields.Boolean(
        string="Auto-Approve Submitted Returns",
        default=False,
        config_parameter="aftership_connector_by_luumos.returns_auto_approve",
        help="When enabled, returns submitted by customers via "
             "the AfterShip return portal are approved automatically as soon "
             "as the return.submitted webhook creates the return picking in "
             "Odoo — no manual Approve click needed. The approval runs "
             "asynchronously through the AfterShip return queue (next cron "
             "tick, within a minute), so a temporary AfterShip API failure "
             "lands as a retryable queue line instead of breaking the "
             "webhook. Refusing a return still works normally afterwards as "
             "long as it hasn't been received yet.",
    )

    luumos_aftership_webhook_secret = fields.Char(
        string="AfterShip Webhook Secret",
        config_parameter="aftership_connector_by_luumos.webhook_secret",
    )

    luumos_aftership_returns_submitted_webhook_secret = fields.Char(
        string="AfterShip Returns Webhook Secret",
        config_parameter="aftership_connector_by_luumos.returns_submitted_webhook_secret",
    )

    luumos_aftership_alert_user_ids = fields.Many2many(
        "res.users",
        relation="res_config_settings_luumos_aftership_alert_user_rel",
        column1="res_id",
        column2="user_id",
        string="Email Alert Recipients",
        help="Users who will receive an email when an AfterShip log is created.",
    )
    luumos_aftership_discuss_alert_user_ids = fields.Many2many(
        "res.users",
        relation="res_config_settings_luumos_aftership_discuss_alert_user_rel",
        column1="res_id",
        column2="user_id",
        string="AfterShip Discuss Alert Recipients",
        help="Users who will be subscribed to the AfterShip Watcher channel and notified via Discuss.",
    )

    # -- Delivery-exception tasks -----------------------------------------
    # The project is the off switch: with none set, an Exception checkpoint is
    # still written to the chatter but opens no task.
    luumos_aftership_exception_project_id = fields.Many2one(
        "project.project",
        string="Delivery Exception Project",
        config_parameter="aftership_connector_by_luumos.exception_project_id",
        help="Project in which a task is opened when AfterShip reports a "
             "delivery exception. Leave empty to post the checkpoint in the "
             "chatter only and open no task.",
    )
    luumos_aftership_exception_stage_id = fields.Many2one(
        "project.task.type",
        string="Delivery Exception Stage",
        config_parameter="aftership_connector_by_luumos.exception_stage_id",
        help="Stage the new task lands in. Leave empty to use the project's "
             "first unfolded stage.",
    )
    luumos_aftership_exception_user_ids = fields.Many2many(
        "res.users",
        relation="res_config_settings_luumos_aftership_exception_user_rel",
        column1="res_id",
        column2="user_id",
        string="Delivery Exception Assignees",
        help="Users assigned to every delivery-exception task.",
    )

    def set_values(self):
        res = super().set_values()
        exception_users_param = ",".join(
            str(uid) for uid in self.luumos_aftership_exception_user_ids.ids
        ) if self.luumos_aftership_exception_user_ids else ""
        self.env["ir.config_parameter"].sudo().set_param(
            "aftership_connector_by_luumos.exception_user_ids",
            exception_users_param)
        users_param = ",".join(str(uid) for uid in self.luumos_aftership_alert_user_ids.ids) if self.luumos_aftership_alert_user_ids else ""
        self.env["ir.config_parameter"].sudo().set_param("aftership_connector_by_luumos.alert_user_ids", users_param)
        discuss_param = ",".join(str(uid) for uid in self.luumos_aftership_discuss_alert_user_ids.ids) if self.luumos_aftership_discuss_alert_user_ids else ""
        self.env["ir.config_parameter"].sudo().set_param("aftership_connector_by_luumos.discuss_alert_user_ids", discuss_param)
        picking_types_param = ",".join(str(pid) for pid in self.luumos_aftership_outgoing_picking_type_ids.ids) if self.luumos_aftership_outgoing_picking_type_ids else ""
        self.env["ir.config_parameter"].sudo().set_param("aftership_connector_by_luumos.outgoing_picking_type_ids", picking_types_param)
        if self.luumos_aftership_discuss_alert_user_ids:
            self._luumos_aftership_sync_discuss_channel_members(self.luumos_aftership_discuss_alert_user_ids)
        return res

    def _luumos_aftership_sync_discuss_channel_members(self, users):
        channel = self.env["discuss.channel"].sudo().search([("name", "=", "AfterShip Watcher")], limit=1)
        if not channel:
            channel = self.env["discuss.channel"].sudo().create({
                "name": "AfterShip Watcher",
                "channel_type": "channel",
            })
        partner_ids = users.mapped("partner_id").ids
        existing_partner_ids = channel.channel_member_ids.mapped("partner_id").ids
        new_partner_ids = [pid for pid in partner_ids if pid not in existing_partner_ids]
        if new_partner_ids:
            channel.sudo().add_members(new_partner_ids)

    @property
    def luumos_aftership_alert_users_param(self):
        return (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.alert_user_ids") or "").strip()

    @property
    def luumos_aftership_alert_users_ids_list(self):
        param_val = self.luumos_aftership_alert_users_param
        return [int(x) for x in param_val.split(",") if x.strip().isdigit()]

    @property
    def luumos_aftership_discuss_alert_users_param(self):
        return (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.discuss_alert_user_ids") or "").strip()

    @property
    def luumos_aftership_discuss_alert_users_ids_list(self):
        param_val = self.luumos_aftership_discuss_alert_users_param
        return [int(x) for x in param_val.split(",") if x.strip().isdigit()]

    @property
    def luumos_aftership_outgoing_picking_type_ids_list(self):
        param_val = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.outgoing_picking_type_ids") or "").strip()
        return [int(x) for x in param_val.split(",") if x.strip().isdigit()]

    @property
    def luumos_aftership_exception_users_ids_list(self):
        param_val = (self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.exception_user_ids") or "").strip()
        return [int(x) for x in param_val.split(",") if x.strip().isdigit()]

    def get_values(self):
        res = super().get_values()
        res.update(luumos_aftership_exception_user_ids=[
            (6, 0, self.luumos_aftership_exception_users_ids_list)])
        res.update(luumos_aftership_alert_user_ids=[(6, 0, self.luumos_aftership_alert_users_ids_list)])
        res.update(luumos_aftership_discuss_alert_user_ids=[(6, 0, self.luumos_aftership_discuss_alert_users_ids_list)])
        res.update(luumos_aftership_outgoing_picking_type_ids=[(6, 0, self.luumos_aftership_outgoing_picking_type_ids_list)])
        return res
