# -*- coding: utf-8 -*-
import json
import logging

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from .luumos_aftership_cron_health import luumos_aftership_apply_statement_timeout
from .luumos_aftership_queue_retry_mixin import luumos_aftership_is_concurrency_error

_logger = logging.getLogger(__name__)


class AftershipProductDataQueue(models.Model):
    _name = 'luumos.aftership.product.data.queue'
    _description = 'AfterShip Product Data Queue'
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
        "luumos.aftership.product.data.queue.line",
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

    def _luumos_aftership_image_urls(self, template, product=None):
        base_url = (self.env["ir.config_parameter"].sudo().get_param("web.base.url") or "").rstrip("/")
        if not base_url:
            return []
        if product and product.image_1024:
            return [f"{base_url}/web/image/product.product/{product.id}/image_1024"]
        if template.image_1024:
            return [f"{base_url}/web/image/product.template/{template.id}/image_1024"]
        return []

    def _luumos_aftership_product_link(self, template):
        """Storefront link of the product, for AfterShip's product `url`.

        Asked from `product.template._luumos_aftership_product_url()`.
        AfterShip has no link per variant, so only the product carries one.
        Without a link the payloads leave `url` out.
        """
        return (template._luumos_aftership_product_url() or "").strip()[:2048] or False

    def _luumos_aftership_variant_payload(self, product):
        sku = (product.default_code or "").strip()
        if not sku:
            raise UserError(_("Missing Internal Reference (SKU) for product %s.") % product.display_name)

        created_at = product.luumos_aftership_initial_variant_sync_date or product.create_date
        updated_at = product.luumos_aftership_last_variant_sync_date or product.write_date or created_at

        price_value = product.list_price
        price_str = f"{price_value:.2f}"
        title = product.display_name or product.name
        if title and title.startswith("[") and "] " in title:
            title = title.split("] ", 1)[1]
        if title:
            title = title.strip()

        options = []
        for value in product.product_template_variant_value_ids:
            attr_name = (value.attribute_id.name or "").strip()
            val_name = (value.name or "").strip()
            if attr_name and val_name:
                options.append({
                    "name": attr_name,
                    "value": val_name,
                })

        return {
            "id": str(product.id),
            "sku": sku,
            "title": title,
            "price": price_str,
            "options": options,
            "allow_backorder": False,
            "weight": {
                "value": product.weight or 0.0,
                "unit": "kg",
            },
            "source_created_at": created_at.isoformat() if created_at else None,
            "source_updated_at": updated_at.isoformat() if updated_at else None,
        }

    def _luumos_aftership_product_payload(self, template, products):
        categories = []
        if template.categ_id:
            categories = [template.categ_id.name]

        image_urls = self._luumos_aftership_image_urls(template, product=products[0] if products else None)
        if not image_urls:
            raise UserError(_("Missing product image for template %s.") % template.display_name)

        variants = [self._luumos_aftership_variant_payload(product) for product in products]
        payload = {
            "title": template.name,
            "categories": categories,
            "image_urls": image_urls,
            "published": bool(template.active),
            "variants": variants,
        }
        url = self._luumos_aftership_product_link(template)
        if url:
            payload["url"] = url
        if template.luumos_aftership_return_group_tag:
            payload["tags"] = [template.luumos_aftership_return_group_tag]
        return payload

    def _luumos_aftership_product_template_patch_payload(self, template, products):
        """Template-level PATCH payload — no variants to avoid replacing/deleting them."""
        categories = []
        if template.categ_id:
            categories = [template.categ_id.name]

        image_urls = self._luumos_aftership_image_urls(template, product=products[0] if products else None)
        payload = {
            "title": template.name,
            "categories": categories,
            "published": bool(template.active),
        }
        if image_urls:
            payload["image_urls"] = image_urls
        url = self._luumos_aftership_product_link(template)
        if url:
            payload["url"] = url
        if template.luumos_aftership_return_group_tag:
            payload["tags"] = [template.luumos_aftership_return_group_tag]
        return payload

    def _luumos_aftership_update_queue_state(self, queue):
        states = queue.luumos_aftership_queue_line_ids.mapped("state")
        if states and all(state == "done" for state in states):
            queue.write({"state": "done"})
        elif any(state in ("failed", "failed_permanent") for state in states):
            queue.write({"state": "failed"})
        else:
            queue.write({"state": "draft"})

    def action_process_queue_manually(self):
        lines = self.mapped("luumos_aftership_queue_line_ids").filtered(lambda l: l.state in ["draft", "failed"])
        lines._process_luumos_aftership_product_queue_lines(manual=True)


class AftershipProductDataQueueLine(models.Model):
    _name = "luumos.aftership.product.data.queue.line"
    _description = "AfterShip Product Data Queue Line"
    _order = "id desc"
    _rec_name = "luumos_aftership_default_code"

    luumos_aftership_queue_id = fields.Many2one(
        "luumos.aftership.product.data.queue",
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
    luumos_aftership_operation = fields.Selection(
        [("create", "Create"), ("update", "Update")],
        string="Operation",
        required=True,
        default="create",
    )
    state = fields.Selection(
        [
            ('draft', 'Draft'),
            ('done', 'Done'),
            ('failed', 'Failed'),
            ('failed_permanent', 'Permanently Failed'),
        ],
        default='draft',
        string="Status",
        required=True,
    )
    luumos_aftership_attempt_count = fields.Integer(
        string="Attempts",
        default=0,
        readonly=True,
        copy=False,
        help="Number of times this line has been attempted. After the configured "
             "maximum (ir.config_parameter "
             "aftership_connector_by_luumos.product_max_retry_attempts, default 5) "
             "the line moves to 'Permanently Failed' and is excluded from the cron retry loop.",
    )
    note = fields.Text(string="Note")
    luumos_aftership_product_payload = fields.Text(string="Product Payload")

    @api.model
    def _luumos_aftership_product_max_retry_attempts(self):
        raw = self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.product_max_retry_attempts", "5"
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 5
        return max(value, 1)

    def _log_failure(self, message, status_code=None, http_method=None, url=None,
                     payload=None, response_body=None, permanent=False):
        """Mark lines as failed and emit an luumos.aftership.log entry.

        Increments luumos_aftership_attempt_count. If `permanent` is True (e.g. for
        UserError raised while building the payload — missing SKU or missing
        image — which will never recover without manual intervention) or the
        attempt count reaches the configured maximum, the line moves to the
        'failed_permanent' state and the cron stops retrying it.
        """
        max_attempts = self._luumos_aftership_product_max_retry_attempts()
        for line in self:
            new_count = (line.luumos_aftership_attempt_count or 0) + 1
            terminal = permanent or new_count >= max_attempts
            line.write({
                "state": "failed_permanent" if terminal else "failed",
                "note": message,
                "luumos_aftership_attempt_count": new_count,
            })
            product = line.luumos_aftership_product_id
            suffix = (
                f" [permanent after {new_count} attempt(s)]"
                if terminal else
                f" [attempt {new_count}/{max_attempts}]"
            )
            existing_log = self.env["luumos.aftership.log"].sudo().search([
                ("level", '=', "error"),
                ("operation", '=', "product_sync"),
                ("luumos_aftership_product_sku", '=', product.default_code or ""),
                ("message", '=', (message or "") + suffix),
                ("status_code", '=', status_code),
                ("http_method", '=', http_method),
                ("url", '=', url),
                ("request_payload", '=', payload),
                ("response_body", '=', response_body)
            ])
            if not existing_log:
                self.env["luumos.aftership.log"].sudo().create({
                    "level": "error",
                    "operation": "product_sync",
                    "luumos_aftership_product_sku": product.default_code or "",
                    "message": (message or "") + suffix,
                    "status_code": status_code,
                    "http_method": http_method,
                    "url": url,
                    "request_payload": payload,
                    "response_body": response_body,
                })

    def _mark_done(self):
        self.write({"state": "done", "note": False, "luumos_aftership_attempt_count": 0})

    def action_luumos_aftership_retry_line(self):
        """Reset a permanently-failed (or failed) line so the cron picks it up again."""
        eligible = self.filtered(lambda l: l.state in ("failed", "failed_permanent"))
        if not eligible:
            return False
        eligible.write({
            "state": "draft",
            "luumos_aftership_attempt_count": 0,
            "note": False,
        })
        # If the parent queue was marked failed because of these lines, re-evaluate.
        queue_model = self.env["luumos.aftership.product.data.queue"]
        for queue in eligible.mapped("luumos_aftership_queue_id"):
            queue_model._luumos_aftership_update_queue_state(queue)
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("AfterShip"),
                "message": _("Retry queued for %d line(s).") % len(eligible),
                "type": "success",
                "sticky": False,
            },
        }

    def _process_luumos_aftership_product_queue_lines(self, manual=False):
        lines = self
        if not manual:
            # Parent-queue state dropped from the selection — see
            # the long note in luumos_aftership_stock_data_queue. A queue closed as
            # `done` while the producer was still appending to it would strand
            # its own draft lines; the line's own state is authoritative.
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
        queue_model = self.env["luumos.aftership.product.data.queue"]
        # One cursor for the whole run means every product and
        # template row written stays locked until the run commits. Group the
        # batch across queues and walk it in template-id order, so concurrent
        # runs lock in the same sequence and cannot deadlock in a circle. One
        # group per template also means one AfterShip round per template,
        # even when a template is queued twice.
        groups = self._group_lines_by_instance_template(lines)
        for instance, template in sorted(
                groups, key=lambda key: (key[1].id, key[0].id)):
            grouped_lines = groups[(instance, template)]
            try:
                with self.env.cr.savepoint():
                    try:
                        headers = queue_model._luumos_aftership_api_headers(instance)
                        base = queue_model._luumos_aftership_api_base(instance)
                    except UserError as exc:
                        grouped_lines._log_failure(str(exc))
                        continue

                    if not template.luumos_aftership_template_id:
                        self._create_luumos_aftership_product(base, headers, template, grouped_lines)
                    else:
                        self._sync_luumos_aftership_variants(base, headers, template, grouped_lines)
            except Exception as exc:
                if luumos_aftership_is_concurrency_error(exc):
                    # Lost a lock race; the savepoint undid the
                    # writes and the next tick retries — no attempt, no alert.
                    _logger.warning(
                        "AfterShip product sync for template %s lost a lock "
                        "race (%s); left for the next tick.", template.id, exc)
                    continue
                grouped_lines._log_failure(str(exc))

        for queue in lines.mapped("luumos_aftership_queue_id"):
            queue_model._luumos_aftership_update_queue_state(queue)

    def _group_lines_by_instance_template(self, lines):
        grouped = {}
        for line in lines:
            template = line.luumos_aftership_product_id.product_tmpl_id
            key = (line.luumos_aftership_instance_id, template)
            grouped.setdefault(key, self.env["luumos.aftership.product.data.queue.line"])
            grouped[key] |= line
        return grouped

    def _create_luumos_aftership_product(self, base, headers, template, lines):
        products = lines.mapped("luumos_aftership_product_id")
        try:
            payload = self.env["luumos.aftership.product.data.queue"]._luumos_aftership_product_payload(template, products)
        except UserError as exc:
            # Payload-build errors (missing SKU / missing image) won't recover
            # without manual data fix → mark permanent immediately.
            lines._log_failure(str(exc), permanent=True)
            return

        for line in lines:
            line.luumos_aftership_product_payload = json.dumps(payload)

        url = f"{base}/products"
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers,
                                                                      timeout=30)
        except Exception as exc:
            lines._log_failure(str(exc))
            return

        if response.status_code >= 400:
            lines._log_failure(
                f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
                http_method="POST",
                url=url,
                payload=json.dumps(payload),
                response_body=response.text,
            )
            return

        try:
            data = response.json() or {}
        except ValueError:
            lines._log_failure("Invalid JSON response from AfterShip.")
            return

        product_data = data.get("data") or {}
        luumos_aftership_template_id = product_data.get("id")
        if not luumos_aftership_template_id:
            lines._log_failure("Missing product id in AfterShip response.")
            return

        now_dt = fields.Datetime.now()
        template.write({
            "luumos_aftership_template_id": luumos_aftership_template_id,
            "luumos_aftership_last_template_sync_date": now_dt,
            "luumos_aftership_initial_template_sync_date": template.luumos_aftership_initial_template_sync_date or now_dt,
        })

        variants = product_data.get("variants") or []
        by_sku = {v.get("sku"): v for v in variants if v.get("sku")}
        by_id = {str(v.get("id")): v for v in variants if v.get("id")}

        for line in lines:
            product = line.luumos_aftership_product_id
            match = by_sku.get((product.default_code or "").strip()) or by_id.get(str(product.id))
            if not match:
                line._log_failure("Variant not returned in AfterShip response.")
                continue
            product.write({
                "luumos_aftership_variant_id": match.get("id"),
                "luumos_aftership_last_variant_sync_date": now_dt,
                "luumos_aftership_initial_variant_sync_date": product.luumos_aftership_initial_variant_sync_date or now_dt,
                "luumos_aftership_variant_auto_sync": True,
            })
            line._mark_done()

    def _luumos_aftership_backfill_variant_ids(self, base, headers, template, lines):
        """Learn the variant ids AfterShip already holds.

        Variant sync decides POST-vs-PATCH from the local
        `luumos_aftership_variant_id`. When that stamp is missing but the variant
        does exist on AfterShip, every POST comes back 409/40900 ("A product
        variant with the provided ID already exists") and the 409 self-heal
        below backfills the id and re-sends as a PATCH — two calls per variant
        instead of one, which adds up fast on a product with many variants.

        One GET of the product returns the whole remote variant set, so the
        loop can PATCH straight away. Best-effort on purpose: if the GET
        fails, say nothing and let the 409 self-heal carry the batch — a
        saved call is not worth failing a sync over.
        """
        unstamped = lines.mapped("luumos_aftership_product_id").filtered(
            lambda p: not p.luumos_aftership_variant_id)
        if not unstamped:
            return
        url = f"{base}/products/{template.luumos_aftership_template_id}"
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call(
                "GET", url, headers=headers, timeout=30)
            if response.status_code >= 400:
                return
            data = (response.json() or {}).get("data") or {}
        except Exception as exc:
            _logger.info(
                "AfterShip: variant id pre-flight for product %s failed "
                "(%s); falling back to the 409 self-heal.",
                template.luumos_aftership_template_id, exc,
            )
            return

        remote = data.get("variants") or []
        by_sku = {(v.get("sku") or "").strip(): v for v in remote if v.get("sku")}
        by_id = {str(v.get("id")): v for v in remote if v.get("id")}
        for product in unstamped:
            match = (by_sku.get((product.default_code or "").strip())
                     or by_id.get(str(product.id)))
            if match and match.get("id"):
                product.luumos_aftership_variant_id = str(match["id"])

    def _sync_luumos_aftership_variants(self, base, headers, template, lines):
        # PATCH the product (template-level fields: title, categories, tags, image_urls, published)
        products = lines.mapped("luumos_aftership_product_id")
        template_payload = self.env["luumos.aftership.product.data.queue"]._luumos_aftership_product_template_patch_payload(
            template, products
        )
        template_url = f"{base}/products/{template.luumos_aftership_template_id}"
        try:
            template_response = self.env["luumos.aftership.execution.log"]._http_call("PATCH", template_url,
                                                                               json=template_payload, headers=headers,
                                                                               timeout=30)
            if template_response.status_code >= 400:
                lines._log_failure(
                    f"Template PATCH HTTP {template_response.status_code}: {template_response.text}",
                    status_code=template_response.status_code,
                    http_method="PATCH",
                    url=template_url,
                    payload=json.dumps(template_payload),
                    response_body=template_response.text,
                )
                return
        except Exception as exc:
            lines._log_failure(str(exc))
            return

        now_dt = fields.Datetime.now()
        template.write({"luumos_aftership_last_template_sync_date": now_dt})

        # One GET beats N 409s — see the helper.
        self._luumos_aftership_backfill_variant_ids(base, headers, template, lines)

        for line in lines:
            product = line.luumos_aftership_product_id
            try:
                payload = self.env["luumos.aftership.product.data.queue"]._luumos_aftership_variant_payload(product)
            except UserError as exc:
                # Payload-build error (missing SKU) → permanent, no retry.
                line._log_failure(str(exc), permanent=True)
                continue

            line.luumos_aftership_product_payload = json.dumps(payload)

            if not product.luumos_aftership_variant_id:
                url = f"{base}/products/{template.luumos_aftership_template_id}/variants"
                method = "post"
            else:
                url = f"{base}/products/{template.luumos_aftership_template_id}/variants/{product.luumos_aftership_variant_id}"
                method = "patch"

            try:
                response = self.env["luumos.aftership.execution.log"]._http_call(method, url, json=payload, headers=headers,
                                                                          timeout=30)
            except Exception as exc:
                line._log_failure(str(exc))
                continue

            # 409 self-heal: AfterShip already has a variant with the id sent
            # (Odoo's product.id is used as the AfterShip variant id). The local
            # luumos_aftership_variant_id was missing or stale — backfill it and PATCH instead.
            if response.status_code == 409 and method == "post":
                assumed_variant_id = str(product.id)
                product.write({"luumos_aftership_variant_id": assumed_variant_id})
                existing_log = self.env["luumos.aftership.log"].sudo().search([
                    ("level", '=', "info"),
                    ("operation", '=', "product_sync"),
                    ("luumos_aftership_product_sku", '=', product.default_code or ""),
                    ("message", '=', (f"409 Conflict on POST variant — variant id {assumed_variant_id} "
                                      f"already existed on AfterShip. Backfilled local luumos_aftership_variant_id "
                                      f"and retrying as PATCH.")),
                    ("status_code", '=', 409),
                    ("http_method", '=', "POST"),
                    ("url", '=', url)
                ])
                if not existing_log:
                    self.env["luumos.aftership.log"].sudo().create([{
                        "level": "info",
                        "operation": "product_sync",
                        "luumos_aftership_product_sku": product.default_code or "",
                        "message": (
                            f"409 Conflict on POST variant — variant id {assumed_variant_id} "
                            f"already existed on AfterShip. Backfilled local luumos_aftership_variant_id "
                            f"and retrying as PATCH."
                        ),
                        "status_code": 409,
                        "http_method": "POST",
                        "url": url,
                    }])
                url = f"{base}/products/{template.luumos_aftership_template_id}/variants/{assumed_variant_id}"
                method = "patch"
                try:
                    response = self.env["luumos.aftership.execution.log"]._http_call(method, url, json=payload,
                                                                              headers=headers, timeout=30)
                except Exception as exc:
                    line._log_failure(str(exc))
                    continue

            if response.status_code >= 400:
                line._log_failure(
                    f"HTTP {response.status_code}: {response.text}",
                    status_code=response.status_code,
                    http_method=method.upper(),
                    url=url,
                    payload=json.dumps(payload),
                    response_body=response.text,
                )
                continue

            try:
                data = response.json() or {}
            except ValueError:
                data = {}

            variant_data = data.get("data") or {}
            variant_id = variant_data.get("id") or product.luumos_aftership_variant_id

            now_dt = fields.Datetime.now()
            vals = {
                "luumos_aftership_last_variant_sync_date": now_dt,
            }
            if not product.luumos_aftership_initial_variant_sync_date:
                vals["luumos_aftership_initial_variant_sync_date"] = now_dt
            if not product.luumos_aftership_variant_id and variant_id:
                vals["luumos_aftership_variant_id"] = variant_id
                vals["luumos_aftership_variant_auto_sync"] = True
            product.write(vals)
            line._mark_done()
