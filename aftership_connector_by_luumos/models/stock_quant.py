# -*- coding: utf-8 -*-
from odoo import fields, models


class StockQuant(models.Model):
    _inherit = "stock.quant"

    def write(self, vals):
        res = super().write(vals)
        trigger_fields = {
            "inventory_diff_quantity",
            "inventory_quantity",
            "inventory_quantity_set",
            "quantity",
            "reserved_quantity",
        }
        if not any(field in vals for field in trigger_fields):
            return res

        if not self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_stock"):
            return res

        quants = self
        instances = self.env["luumos.aftership.connector"].search([
            ("store_id", "!=", False),
            ("luumos_aftership_stock_location_id", "!=", False),
        ])
        if not instances:
            return res

        queue_model = self.env["luumos.aftership.stock.data.queue"]
        line_model = self.env["luumos.aftership.stock.data.queue.line"]
        now_dt = fields.Datetime.now()

        for instance in instances:
            location = instance.luumos_aftership_stock_location_id
            inst_quants = quants.filtered(lambda q: q.location_id == location)
            if not inst_quants:
                continue

            products = inst_quants.mapped("product_id").filtered(lambda p: p.luumos_aftership_variant_id)
            if not products:
                continue

            product_ids = products.ids
            existing_lines = line_model.search([
                ("luumos_aftership_instance_id", "=", instance.id),
                ("state", "=", "draft"),
                ("luumos_aftership_queue_id.state", "=", "draft"),
                ("luumos_aftership_product_id", "in", product_ids),
            ])
            existing_product_ids = set(existing_lines.mapped("luumos_aftership_product_id").ids)
            remaining_ids = [product_id for product_id in product_ids if product_id not in existing_product_ids]
            if not remaining_ids:
                continue
            while remaining_ids:
                queue = queue_model.search([
                    ("luumos_aftership_instance_id", "=", instance.id),
                    ("state", "=", "draft"),
                ], order="create_date desc, id desc", limit=1)
                existing_ids = []
                if queue:
                    queue_lines = queue.luumos_aftership_queue_line_ids
                    existing_ids = queue_lines.mapped("luumos_aftership_product_id").ids
                current_count = len(queue.luumos_aftership_queue_line_ids) if queue else 0

                if not queue or current_count >= 50:
                    queue = queue_model.create({
                        "name": f"Stock Sync Auto {now_dt:%Y-%m-%d %H:%M:%S}",
                        "luumos_aftership_instance_id": instance.id,
                        "state": "draft",
                    })
                    existing_ids = []
                    current_count = 0

                capacity = max(50 - current_count, 0)
                if capacity == 0:
                    continue

                to_add = []
                for product_id in remaining_ids:
                    if product_id in existing_ids:
                        continue
                    to_add.append(product_id)
                    if len(to_add) >= capacity:
                        break

                if not to_add:
                    remaining_ids = [
                        product_id for product_id in remaining_ids if product_id not in existing_ids
                    ]
                    if not remaining_ids:
                        break
                    continue

                line_model.create([{
                    "luumos_aftership_queue_id": queue.id,
                    "luumos_aftership_instance_id": instance.id,
                    "luumos_aftership_product_id": product_id,
                } for product_id in to_add])
                remaining_ids = [product_id for product_id in remaining_ids if product_id not in to_add]

        return res
