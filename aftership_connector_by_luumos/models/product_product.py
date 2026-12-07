# -*- coding: utf-8 -*-
from odoo import api, fields, models, _
from odoo.exceptions import UserError


class ProductProduct(models.Model):
    _inherit = "product.product"

    luumos_aftership_variant_id = fields.Char(string="Variant ID", readonly=True, copy=False)
    luumos_aftership_initial_variant_sync_date = fields.Datetime(string="Initial Variant Sync", readonly=True)
    luumos_aftership_last_variant_sync_date = fields.Datetime(string="Last Variant Sync", readonly=True)
    luumos_aftership_variant_auto_sync = fields.Boolean(string="Auto Sync", default=False)
    luumos_aftership_last_variant_stock_sync_date = fields.Datetime(
        string="Last Stock Sync",
        readonly=True,
    )

    def action_luumos_aftership_variant_sync(self):
        if not self:
            return False

        # Defensive enqueue: skip products without SKU — they would fail
        # permanently in the queue (missing Internal Reference is unrecoverable
        # without manual data fix). Surface skipped products to the user.
        target = self.filtered(lambda p: (p.default_code or "").strip())
        skipped = self - target

        if not target:
            preview = ", ".join(skipped.mapped("display_name")[:10])
            more = "" if len(skipped) <= 10 else _(" (+%d more)") % (len(skipped) - 10)
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("AfterShip"),
                    "message": _(
                        "No products synced — all %d selected products are missing an "
                        "Internal Reference (SKU): %s%s"
                    ) % (len(skipped), preview, more),
                    "type": "warning",
                    "sticky": True,
                },
            }

        instance = self.env["luumos.aftership.connector"].search([("store_id", "!=", False)], limit=1)
        if not instance:
            raise UserError(_("No AfterShip instance with a Store ID found."))

        now_dt = fields.Datetime.now()
        queue_model = self.env["luumos.aftership.product.data.queue"]
        line_model = self.env["luumos.aftership.product.data.queue.line"]

        product_ids = target.ids
        for index, chunk in enumerate([product_ids[i:i + 50] for i in range(0, len(product_ids), 50)], start=1):
            queue = queue_model.create({
                "name": f"Variant Sync {now_dt:%Y-%m-%d %H:%M:%S} #{index}",
                "luumos_aftership_instance_id": instance.id,
                "state": "draft",
            })
            products = self.env["product.product"].browse(chunk)
            lines = [{
                "luumos_aftership_queue_id": queue.id,
                "luumos_aftership_instance_id": instance.id,
                "luumos_aftership_product_id": product.id,
                "luumos_aftership_operation": "update" if product.luumos_aftership_variant_id else "create",
            } for product in products]
            line_model.create(lines)

        if not instance.luumos_aftership_initial_product_sync_date:
            instance.write({"luumos_aftership_initial_product_sync_date": now_dt})

        for product in target:
            vals = {
                "luumos_aftership_last_variant_sync_date": now_dt,
            }
            if not product.luumos_aftership_initial_variant_sync_date:
                vals["luumos_aftership_initial_variant_sync_date"] = now_dt
            if not product.luumos_aftership_variant_id:
                vals["luumos_aftership_variant_auto_sync"] = True
            product.write(vals)

        if skipped:
            preview = ", ".join(skipped.mapped("display_name")[:10])
            more = "" if len(skipped) <= 10 else _(" (+%d more)") % (len(skipped) - 10)
            message = _(
                "Variant sync queued for %d product(s). Skipped %d without SKU: %s%s"
            ) % (len(target), len(skipped), preview, more)
            notif_type = "warning"
            sticky = True
        else:
            message = _("Variant sync queued successfully.")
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

    def action_luumos_aftership_stock_sync(self):
        if not self:
            return False

        instance = self.env["luumos.aftership.connector"].search([("store_id", "!=", False)], limit=1)
        if not instance:
            raise UserError(_("No AfterShip instance with a Store ID found."))

        now_dt = fields.Datetime.now()
        queue_model = self.env["luumos.aftership.stock.data.queue"]
        line_model = self.env["luumos.aftership.stock.data.queue.line"]

        product_ids = self.ids
        for index, chunk in enumerate([product_ids[i:i + 50] for i in range(0, len(product_ids), 50)], start=1):
            queue = queue_model.create({
                "name": f"Stock Sync {now_dt:%Y-%m-%d %H:%M:%S} #{index}",
                "luumos_aftership_instance_id": instance.id,
                "state": "draft",
            })
            products = self.env["product.product"].browse(chunk)
            lines = [{
                "luumos_aftership_queue_id": queue.id,
                "luumos_aftership_instance_id": instance.id,
                "luumos_aftership_product_id": product.id,
            } for product in products]
            line_model.create(lines)

        for product in self:
            product.write({"luumos_aftership_last_variant_stock_sync_date": now_dt})

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("AfterShip"),
                "message": _("Stock sync queued successfully."),
                "type": "success",
                "sticky": False,
            },
        }


class ProductTemplate(models.Model):
    _inherit = "product.template"

    luumos_aftership_template_id = fields.Char(string="Template ID", readonly=True, copy=False)
    luumos_aftership_initial_template_sync_date = fields.Datetime(string="Initial Template Sync", readonly=True)
    luumos_aftership_last_template_sync_date = fields.Datetime(string="Last Template Sync", readonly=True)
    luumos_aftership_return_group_tag = fields.Char(string="Return Group Tag", copy=False)
    luumos_aftership_return_restocking_tag = fields.Char(string="Return Restocking Tag", copy=False)
    luumos_aftership_qualified_for_return = fields.Boolean(
        string="Qualified for Return",
        default=True,
        help="When True (default), this product's ordered quantity is sent to "
             "AfterShip as returnable — customers can select it in the return "
             "portal. Set to False for shipping insurance, gift wrap, digital "
             "add-ons, service SKUs, and anything else the customer should "
             "never be able to return. Read by "
             "luumos.aftership.order.data.queue._item_payload before setting "
             "returnable_quantity on each item in the order-sync payload; when "
             "False, returnable_quantity is forced to 0 (item still appears on "
             "the order, just not marked as returnable). Defaults to True "
             "so the whole catalogue is returnable-by-default; non-returnable "
             "items are the small exception, not the rule.",
    )

    def action_luumos_aftership_template_sync(self):
        if not self:
            return False
        variants = self.mapped("product_variant_ids").filtered("active")
        if not variants:
            return False
        return variants.action_luumos_aftership_variant_sync()

    def action_luumos_aftership_stock_sync(self):
        """Queue a stock sync for every active variant of the selected templates."""
        if not self:
            return False
        variants = self.mapped("product_variant_ids").filtered("active")
        if not variants:
            return False
        return variants.action_luumos_aftership_stock_sync()

    def _luumos_aftership_product_url(self):
        """Extension point: the storefront link of this product.

        Sent to AfterShip as the product's ``url`` (shown on the tracking
        page and in the returns portal). Override it in a sales-channel
        integration that knows where the product is sold online. The default
        has no link.
        """
        self.ensure_one()
        return False
