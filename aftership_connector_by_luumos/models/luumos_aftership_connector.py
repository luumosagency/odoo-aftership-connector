# -*- coding: utf-8 -*-
import logging
from datetime import datetime, timedelta

from odoo import api, models, fields, _
from odoo.exceptions import UserError
from odoo.tools import str2bool

_logger = logging.getLogger(__name__)


class AftershipConnector(models.Model):
    _name = "luumos.aftership.connector"
    _description = "AfterShip Instance"

    @api.model
    def _neutralized_crons_off(self):
        """Keep this module's scheduled jobs off on a neutralized copy.

        A hosting platform may neutralize a copy first and update the modules after,
        and this module's cron records set active=True, so the update switches
        them back on. Called from the cron data file after those records; does
        nothing on a database that is not neutralized (production).
        """
        params = self.env["ir.config_parameter"].sudo()
        if not str2bool(params.get_param("database.is_neutralized") or "false"):
            return
        cron_ids = self.env["ir.model.data"].sudo().search([
            ("model", "=", "ir.cron"), ("module", "=", "aftership_connector_by_luumos"),
        ]).mapped("res_id")
        crons = self.env["ir.cron"].sudo().browse(cron_ids).exists()
        crons.filtered("active").write({"active": False})

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    company_id = fields.Many2one(
        "res.company",
        default=lambda self: self.env.company,
        required=True,
    )
    store_id = fields.Char(string="Store ID", readonly=True, copy=False)
    luumos_aftership_price_source = fields.Selection(
        [
            ("product_prices", "Product Prices"),
            ("pricelist", "Pricelist"),
        ],
        string="Price Source",
        default="pricelist",
        required=True,
    )
    luumos_aftership_pricelist_id = fields.Many2one(
        "product.pricelist",
        string="Pricelist",
    )
    luumos_aftership_initial_product_sync_date = fields.Datetime(
        string="Initial Sync Date",
        readonly=True,
    )

    luumos_aftership_stock_location_id = fields.Many2one(
        "stock.location",
        string="Stock Location",
        domain=[("usage", "=", "internal")],
    )
    luumos_aftership_stock_threshold = fields.Integer(string="Threshold", default=0)
    luumos_aftership_stock_threshold_logic = fields.Selection(
        [
            ("reduce_all", "Reduce Qty by Threshold"),
            ("reduce_over_one", "Reduce Qty over 1 by Threshold"),
        ],
        string="Threshold Logic",
        default="reduce_all",
    )
    luumos_aftership_order_prefix_filter = fields.Char(
        string="Order Name Prefixes",
        help="Comma-separated list of order name prefixes to sync (e.g. 'WEB-,B2C-'). Leave empty to sync all orders.",
    )
    luumos_aftership_exchange_release_mode = fields.Selection(
        [
            ("on_receipt", "Create on approval, release when the return is received"),
            ("manual", "Create on approval, hold until released manually"),
            ("immediate", "Create on approval and release immediately"),
        ],
        string="Exchange Release",
        default="on_receipt",
        required=True,
        help="When an AfterShip RMA chooses the Exchange outcome, the replacement "
             "delivery is always created as soon as the return is registered, so it "
             "is visible and stock is reserved. This setting decides when it may "
             "actually ship.\n\n"
             "- Release when the return is received: the hold clears itself the "
             "moment the incoming return picking is validated. Nothing leaves the "
             "warehouse before the old item is back. Recommended.\n"
             "- Hold until released manually: someone must press Release Exchange.\n"
             "- Release immediately: ships straight away. Best customer experience, "
             "but if the return never arrives the replacement was given away — "
             "AfterShip charges nothing for it (exchange.charge_by = 'other').",
    )
    luumos_aftership_allow_odoo_only_returns = fields.Boolean(
        string="Odoo-only Returns",
        help="Let the Create Return wizard register returns on orders that "
             "were never synced to AfterShip (counter sales, imported orders). "
             "The return picking and the credit note are created in Odoo "
             "only, with no AfterShip RMA.",
    )
    luumos_aftership_return_fee_product_id = fields.Many2one(
        "product.product",
        string="Return Fee Product",
        domain=[("type", "=", "service")],
        help="Service product for the return shipping fee AfterShip reports on "
             "a return. The fee is added to the credit note as a negative line. "
             "Leave empty to ignore return fees.",
    )
    luumos_aftership_discount_product_id = fields.Many2one(
        "product.product",
        string="Exchange Discount Product",
        domain=[("type", "=", "service")],
        help="Service product for the discount line of an exchange: when the "
             "replacement lists higher today than the shopper paid for the "
             "item it replaces, the difference is recorded on this product, "
             "so the exchange stays an even swap.",
    )
    luumos_aftership_exchange_price_source = fields.Selection(
        [
            ("pricelist_channel", "Pricelist rule, then the sales channel"),
            ("pricelist", "Pricelist only"),
        ],
        string="Exchange Price Source",
        default="pricelist_channel",
        required=True,
        help="Where the list price of an exchange replacement comes from.\n\n"
             "- Pricelist rule, then the sales channel: a pricelist rule for "
             "the product wins. Without one, a sales-channel integration may "
             "answer with the price the shopper sees in their market. The "
             "product price converted to the order currency is the last "
             "resort.\n"
             "- Pricelist only: the order's pricelist price, rule or not.",
    )
    luumos_aftership_return_rule_ids = fields.One2many(
        "luumos.aftership.return.operation.rule",
        "luumos_aftership_instance_id",
        string="Return Rules",
    )
    luumos_aftership_return_reason_ids = fields.One2many(
        "luumos.aftership.return.reason",
        "connector_id",
        string="Return Reasons",
    )

    def _luumos_aftership_order_matches_prefix_filter(self, order_name):
        """Return True if order_name matches the configured prefixes, or if no filter is set."""
        self.ensure_one()
        raw = (self.luumos_aftership_order_prefix_filter or "").strip()
        if not raw:
            return True
        prefixes = [p.strip() for p in raw.split(",") if p.strip()]
        if not prefixes:
            return True
        return any(order_name.startswith(prefix) for prefix in prefixes)

    def _luumos_aftership_return_picking_type_for_country(self, country_code):
        self.ensure_one()
        rules = self.luumos_aftership_return_rule_ids.sorted(key=lambda r: (r.sequence, r.id))
        if not rules:
            raise UserError(_("No return rules configured for this instance."))

        country = self.env["stock.picking"]._luumos_aftership_country_id_from_code(country_code)
        country_id = country.id if country else False

        for rule in rules:
            if rule.luumos_aftership_country_scope == "specific":
                if country_id and country_id in rule.luumos_aftership_country_ids.ids:
                    return rule.luumos_aftership_picking_type_id
            else:
                return rule.luumos_aftership_picking_type_id

        raise UserError(_("No return rule matched country %s.") % (country_code or ""))

    def _luumos_aftership_commerce_api_base(self):
        params = self.env["ir.config_parameter"].sudo()
        base = (params.get_param("aftership_connector_by_luumos.commerce_api_base") or "").strip()
        if base:
            return base

        tracking_base = (params.get_param("aftership_connector_by_luumos.api_base") or "").strip()
        if tracking_base:
            if "/commerce/" in tracking_base:
                return tracking_base
            if "/tracking/" in tracking_base:
                return tracking_base.replace("/tracking/", "/commerce/")

        return "https://api.aftership.com/commerce/2025-07"

    def action_create_store(self):
        self.ensure_one()

        if self.store_id:
            raise UserError(_("Store already created for this instance."))

        if not self.luumos_aftership_pricelist_id:
            raise UserError(_("Please select a pricelist before creating a store."))

        currency = self.luumos_aftership_pricelist_id.currency_id
        if not currency or not currency.name:
            raise UserError(_("Please select a pricelist with a currency."))

        api_key = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_key") or "").strip()
        if not api_key:
            raise UserError(_("Missing AfterShip API key in settings."))

        api_base = self._luumos_aftership_commerce_api_base().rstrip("/")
        url = f"{api_base}/stores"
        headers = {"as-api-key": api_key, "Content-Type": "application/json"}

        payload = {
            "name": self.name,
            "currency": currency.name,
        }

        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=20)
        except Exception as exc:
            raise UserError(_("Failed to reach AfterShip: %s") % exc) from exc

        if response.status_code >= 400:
            raise UserError(_("AfterShip error %s: %s") % (response.status_code, response.text))

        try:
            data = response.json() or {}
        except ValueError as exc:
            raise UserError(_("AfterShip response is not valid JSON.")) from exc

        store_data = data.get("data") or {}
        store_id = store_data.get("id")
        if not store_id:
            raise UserError(_("AfterShip response missing store ID."))

        self.write({"store_id": store_id})

        return {
            "type": "ir.actions.act_window",
            "res_model": self._name,
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
        }

    @api.model
    def auto_dlt_queues_logs(self):
        """Scheduled action: delete done queues and logs older than configured days."""
        def delete_old_records(model_name, days_param, log_prefix, state_filter=True, limit=100):
            try:
                days = int(self.env["ir.config_parameter"].sudo().get_param(days_param, default="0") or 0)
                if not days:
                    return
                domain = [("create_date", "<", datetime.now() - timedelta(days=days))]
                if state_filter:
                    domain.append(("state", "=", "done"))
                records = self.env[model_name].sudo().search(domain, limit=limit, order="create_date asc")
                if records:
                    records.unlink()
            except Exception as e:
                _logger.error("AfterShip auto-delete failed for %s: %s", log_prefix, e)

        params = self.env["ir.config_parameter"].sudo()

        if params.get_param("aftership_connector_by_luumos.is_queue_delete"):
            delete_old_records("luumos.aftership.product.data.queue", "aftership_connector_by_luumos.product_queue_dlt", "product queues")
            delete_old_records("luumos.aftership.stock.data.queue", "aftership_connector_by_luumos.stock_queue_dlt", "stock queues")
            delete_old_records("luumos.aftership.order.data.queue", "aftership_connector_by_luumos.order_queue_dlt", "order queues")
            delete_old_records("luumos.aftership.delivery.data.queue", "aftership_connector_by_luumos.delivery_queue_dlt", "delivery queues")
            delete_old_records("luumos.aftership.return.data.queue", "aftership_connector_by_luumos.return_queue_dlt", "return queues")

        if params.get_param("aftership_connector_by_luumos.is_logs_delete"):
            delete_old_records("luumos.aftership.log", "aftership_connector_by_luumos.logs_dlt", "logs", state_filter=False, limit=200)
            delete_old_records("luumos.aftership.execution.log", "aftership_connector_by_luumos.execution_log_dlt", "execution log", state_filter=False, limit=500)
