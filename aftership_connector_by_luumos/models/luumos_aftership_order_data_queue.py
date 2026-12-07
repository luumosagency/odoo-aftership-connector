# -*- coding: utf-8 -*-
import json
import logging
import re

import pytz

from odoo import api, fields, models, _
from odoo.exceptions import UserError
from odoo.modules.registry import Registry
from .luumos_aftership_cron_health import luumos_aftership_apply_statement_timeout
from .luumos_aftership_queue_retry_mixin import luumos_aftership_is_concurrency_error

try:
    import pycountry
except Exception:
    pycountry = None

_logger = logging.getLogger(__name__)

ALPHA2_TO_ALPHA3 = {
    "AD": "AND",
    "AE": "ARE",
    "AF": "AFG",
    "AG": "ATG",
    "AI": "AIA",
    "AL": "ALB",
    "AM": "ARM",
    "AO": "AGO",
    "AR": "ARG",
    "AS": "ASM",
    "AT": "AUT",
    "AU": "AUS",
    "AW": "ABW",
    "AZ": "AZE",
    "BA": "BIH",
    "BB": "BRB",
    "BD": "BGD",
    "BE": "BEL",
    "BF": "BFA",
    "BG": "BGR",
    "BH": "BHR",
    "BI": "BDI",
    "BJ": "BEN",
    "BM": "BMU",
    "BN": "BRN",
    "BO": "BOL",
    "BR": "BRA",
    "BS": "BHS",
    "BT": "BTN",
    "BW": "BWA",
    "BY": "BLR",
    "BZ": "BLZ",
    "CA": "CAN",
    "CD": "COD",
    "CF": "CAF",
    "CG": "COG",
    "CH": "CHE",
    "CI": "CIV",
    "CL": "CHL",
    "CM": "CMR",
    "CN": "CHN",
    "CO": "COL",
    "CR": "CRI",
    "CU": "CUB",
    "CV": "CPV",
    "CY": "CYP",
    "CZ": "CZE",
    "DE": "DEU",
    "DK": "DNK",
    "DO": "DOM",
    "DZ": "DZA",
    "EC": "ECU",
    "EE": "EST",
    "EG": "EGY",
    "ES": "ESP",
    "ET": "ETH",
    "FI": "FIN",
    "FJ": "FJI",
    "FO": "FRO",
    "FR": "FRA",
    "GA": "GAB",
    "GB": "GBR",
    "GD": "GRD",
    "GE": "GEO",
    "GF": "GUF",
    "GH": "GHA",
    "GI": "GIB",
    "GL": "GRL",
    "GM": "GMB",
    "GN": "GIN",
    "GQ": "GNQ",
    "GR": "GRC",
    "GT": "GTM",
    "GU": "GUM",
    "GW": "GNB",
    "GY": "GUY",
    "HK": "HKG",
    "HN": "HND",
    "HR": "HRV",
    "HT": "HTI",
    "HU": "HUN",
    "ID": "IDN",
    "IE": "IRL",
    "IL": "ISR",
    "IN": "IND",
    "IQ": "IRQ",
    "IR": "IRN",
    "IS": "ISL",
    "IT": "ITA",
    "JM": "JAM",
    "JO": "JOR",
    "JP": "JPN",
    "KE": "KEN",
    "KG": "KGZ",
    "KH": "KHM",
    "KR": "KOR",
    "KW": "KWT",
    "KZ": "KAZ",
    "LA": "LAO",
    "LB": "LBN",
    "LK": "LKA",
    "LT": "LTU",
    "LU": "LUX",
    "LV": "LVA",
    "LY": "LBY",
    "MA": "MAR",
    "MC": "MCO",
    "MD": "MDA",
    "ME": "MNE",
    "MG": "MDG",
    "MK": "MKD",
    "ML": "MLI",
    "MM": "MMR",
    "MN": "MNG",
    "MO": "MAC",
    "MR": "MRT",
    "MT": "MLT",
    "MU": "MUS",
    "MV": "MDV",
    "MW": "MWI",
    "MX": "MEX",
    "MY": "MYS",
    "MZ": "MOZ",
    "NA": "NAM",
    "NG": "NGA",
    "NI": "NIC",
    "NL": "NLD",
    "NO": "NOR",
    "NP": "NPL",
    "NZ": "NZL",
    "OM": "OMN",
    "PA": "PAN",
    "PE": "PER",
    "PH": "PHL",
    "PK": "PAK",
    "PL": "POL",
    "PR": "PRI",
    "PT": "PRT",
    "PY": "PRY",
    "QA": "QAT",
    "RO": "ROU",
    "RS": "SRB",
    "RU": "RUS",
    "RW": "RWA",
    "SA": "SAU",
    "SE": "SWE",
    "SG": "SGP",
    "SI": "SVN",
    "SK": "SVK",
    "SL": "SLE",
    "SN": "SEN",
    "SO": "SOM",
    "SV": "SLV",
    "TD": "TCD",
    "TG": "TGO",
    "TH": "THA",
    "TN": "TUN",
    "TR": "TUR",
    "TT": "TTO",
    "TW": "TWN",
    "TZ": "TZA",
    "UA": "UKR",
    "UG": "UGA",
    "US": "USA",
    "UY": "URY",
    "UZ": "UZB",
    "VE": "VEN",
    "VN": "VNM",
    "ZA": "ZAF",
    "ZM": "ZMB",
    "ZW": "ZWE",
}


class AftershipOrderDataQueue(models.Model):
    _name = "luumos.aftership.order.data.queue"
    _description = "AfterShip Order Data Queue"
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
        "luumos.aftership.order.data.queue.line",
        "luumos_aftership_queue_id",
        string="Orders",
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

    def _luumos_aftership_find_existing_order(self, instance, order):
        """Return the AfterShip order id for an order that already exists remotely.

        Two-stage lookup, both against the ``orders`` list endpoint:

          1. ``GET /orders?external_id=<order.id>`` — matches on the echoed
             ``external_id`` field. This is the canonical lookup for orders
             synced via a code path that set ``external_id`` on the POST
             payload explicitly.
          2. ``GET /orders?id=<order.id>`` — matches on the echoed ``id``
             field. Catches orders POSTed with the ``sale.order.id`` sent as
             the top-level ``id`` field of the request body (which
             ``_order_payload`` does: ``"id": str(order.id)``). AfterShip's
             own ``id`` field then holds the Odoo value, and ``external_id``
             may be absent or set to some other value on AfterShip's side, so
             lookup (1) silently misses. Without this fallback, the blind POST
             that follows collides with AfterShip's ``id`` uniqueness check
             and 409s on every retry.

        Used to pre-empt the 409 ID-conflict that a blind POST hits when a
        prior sync created the order remotely but never persisted the id
        locally.

        Strictly matches on the echoed field (``external_id`` in step 1,
        ``id`` in step 2) so an unrelated remote order is never adopted. Any
        error, non-2xx, or no strict match on a given lookup falls through to
        the next lookup; if both miss, returns None and the caller falls back
        to the normal POST path.
        """
        target = str(order.id)
        try:
            base = self._luumos_aftership_api_base(instance)
            headers = self._luumos_aftership_api_headers(instance)
        except Exception:
            return None

        # Direct GET /orders/{id} first. The Commerce API
        # 2025-07 LIST endpoint silently IGNORES unsupported filter params
        # (?external_id= / ?id= return the unfiltered first page). The
        # strict-match guard below then correctly refuses to adopt anything,
        # so the list lookups only work for orders young enough to sit on
        # page one. The direct GET is deterministic: the id that POST
        # collides with IS the sale.order.id, so fetch exactly that
        # resource and strict-match the echoed number/name before adopting.
        url = f"{base}/orders/{target}"
        try:
            # A 404 here is the ANSWER, not a failure — it means
            # "this order is not on AfterShip yet, go ahead and create it",
            # which is the normal path for every new order. Logging it as
            # failed would put one red row per new order into the execution
            # log, burying the errors that actually matter.
            response = self.env["luumos.aftership.execution.log"]._http_call(
                "GET", url, headers=headers, timeout=30, expected_codes=(404,)
            )
            if response is not None and response.status_code < 400:
                data = response.json() or {}
                candidate = data.get("data") or {}
                if isinstance(candidate, dict) and candidate.get("id"):
                    remote_number = str(
                        candidate.get("number") or candidate.get("name") or ""
                    )
                    if str(candidate.get("id")) == target and (
                        not remote_number or remote_number == (order.name or "")
                    ):
                        return candidate.get("id")
        except Exception:
            pass

        for query_field in ("external_id", "id"):
            url = f"{base}/orders?{query_field}={target}"
            try:
                response = self.env["luumos.aftership.execution.log"]._http_call(
                    "GET", url, headers=headers, timeout=30
                )
            except Exception:
                continue
            if not response or response.status_code >= 400:
                continue
            try:
                data = response.json() or {}
            except ValueError:
                continue

            payload = data.get("data") or data
            orders = []
            if isinstance(payload, dict):
                orders = payload.get("orders") or payload.get("order") or []
                if isinstance(orders, dict):
                    orders = [orders]
            elif isinstance(payload, list):
                orders = payload

            for candidate in orders:
                if not isinstance(candidate, dict):
                    continue
                if str(candidate.get(query_field)) == target and candidate.get("id"):
                    return candidate.get("id")
            # No strict match on this field — try the next one.
        return None

    def _amount_str(self, value):
        return f"{value:.2f}"

    def _format_datetime(self, value):
        if not value:
            return ""
        tz_name = self.env.context.get("tz") or self.env.user.tz or "UTC"
        tz = pytz.timezone(tz_name)
        value_utc = value.replace(tzinfo=pytz.UTC)
        return value_utc.astimezone(tz).isoformat()

    def _split_name(self, name):
        name = (name or "").strip()
        if not name:
            return "", ""
        parts = name.split()
        if len(parts) == 1:
            return parts[0], ""
        return parts[0], " ".join(parts[1:])

    def _format_number(self, name):
        digits = re.sub(r"\D+", "", name or "")
        return digits or (name or "")

    def _partner_company(self, partner):
        return (partner.company_name or (partner.parent_id.name if partner.parent_id else "") or "").strip()

    def _country_alpha3(self, country, label):
        # Log the concrete failure cause before raising so the operator can
        # jump straight to the offending partner in Odoo. The queue-line
        # `note` shows only the abstract error text; the server log
        # carries the queue-line id + partner id/name.
        line_id = self.id if isinstance(self.id, int) else "?"
        if not country:
            _logger.warning(
                "AfterShip: queue line %s — %s missing country_id on partner. "
                "Set the country on the customer address and re-sync.",
                line_id, label,
            )
            raise UserError(_("%s missing required field: country_region") % label)
        code = (country.code or "").strip().upper()
        if len(code) == 3:
            return code
        if pycountry and code:
            try:
                match = pycountry.countries.get(alpha_2=code)
                if match and match.alpha_3:
                    return match.alpha_3
            except Exception:
                pass
        if code in ALPHA2_TO_ALPHA3:
            return ALPHA2_TO_ALPHA3[code]
        _logger.warning(
            "AfterShip: queue line %s — %s country code %r on country %s (id=%s) "
            "is not ISO 3166-1 alpha-3 and not mappable via pycountry or the "
            "ALPHA2_TO_ALPHA3 override table. Add a mapping entry or fix the "
            "res.country.code.",
            line_id, label, code or "", country.name or "?", country.id or "?",
        )
        raise UserError(
            _("%s country code %s must be ISO 3166-1 alpha-3") % (label, code or "")
        )

    def _derive_partner_state(self, partner):
        """Try to auto-allocate partner.state_id when it's empty.

        1. If the partner's country has exactly one state, use it
           (single-state countries).
        2. Otherwise ask `res.partner._luumos_aftership_derive_state()`, an
           extension point a localisation or geocoding module can fill
           (state from the zip code, for example).
        3. On success, persist state_id back to the partner so the next sync
           skips the lookup.

        Returns res.country.state(): an empty recordset when nothing matched.
        The caller handles the empty case.
        """
        if not partner.country_id:
            return self.env["res.country.state"]
        state_model = self.env["res.country.state"]
        country_states = state_model.search([("country_id", "=", partner.country_id.id)])
        if len(country_states) == 1:
            state = country_states
        else:
            try:
                state = partner.sudo()._luumos_aftership_derive_state() or state_model
            except Exception as exc:
                _logger.warning(
                    "AfterShip: state derivation raised for partner %s (%s): %s",
                    partner.id, partner.name or "?", exc,
                )
                state = state_model
        if state:
            try:
                partner.sudo().write({"state_id": state.id})
            except Exception:
                pass
        else:
            # Surface the concrete cause, so a data fix, a country mapping or
            # a derivation module can be chosen with the facts at hand.
            line_id = self.id if isinstance(self.id, int) else "?"
            _logger.warning(
                "AfterShip: queue line %s: could not derive state for partner "
                "%s (%s): country=%s zip=%r city=%r. Set state_id manually and "
                "re-sync, or install a module that derives states.",
                line_id, partner.id, partner.name or "?",
                partner.country_id.code or "?", partner.zip or "",
                partner.city or "",
            )
        return state

    def _address_payload(self, partner, label):
        first_name, last_name = self._split_name(partner.name)
        street_1 = (partner.street or partner.street2 or "").strip()
        street_2 = (partner.street2 or "").strip() if partner.street else ""
        state_record = partner.state_id
        if not state_record:
            state_record = self._derive_partner_state(partner)
        state = state_record.code or state_record.name or ""
        country = self._country_alpha3(partner.country_id, label)
        missing = []
        if not street_1:
            missing.append("street_1")
        # The Commerce API rejects an empty state with HTTP 422
        # `state is required` on both shipping_address.state and
        # billing_address.state: the `state` key must be present AND carry a
        # non-empty value. An empty state never hard-fails the sync (orders
        # must sync); instead of sending "" the ISO country code is used as a
        # placeholder (see below, before payload assembly), following
        # AfterShip's own example (`"state": "SWE"`). A real derived state
        # still wins when available.
        if not country:
            missing.append("country_region")
        if missing:
            # Diagnostic: a line can fail on "missing state" even though the
            # partner appears to have a valid state_id. Log exactly what the
            # sync reads at the failure point — partner id, the live state_id,
            # the computed `state` string, and where state_record came from —
            # so an empty read (cache/txn/wrong partner) can be told apart from
            # a serialization bug (state_id set but code+name both falsy).
            line_id = self.id if isinstance(self.id, int) else "?"
            _logger.warning(
                "AfterShip: queue line %s — %s payload missing %s. "
                "partner id=%s name=%r state_id=%s(%r) source=%s state_str=%r "
                "country=%r zip=%r city=%r",
                line_id, label, missing, partner.id, partner.name or "?",
                (partner.state_id.id or False), (partner.state_id.name or ""),
                ("partner.state_id" if partner.state_id else "derive"),
                state, (partner.country_id.code or "?"),
                partner.zip or "", partner.city or "",
            )
            raise UserError(_("%s missing required fields: %s") % (label, ", ".join(missing)))
        # AfterShip requires a non-empty `state` (empty string → HTTP 422
        # `state is required`; see the note above). When the partner's state
        # is unresolvable, use the ISO country code (already validated non-empty
        # as `country`, e.g. "SWE") as the placeholder so the order still syncs
        # regardless of whether state derivation succeeded.
        if not state:
            state = country
        payload = {
            "type": "business" if (partner.company_name or partner.parent_id) else "residential",
            "street_1": street_1,
            "street_2": street_2,
            "street_3": "",
            "city": partner.city or "",
            "state": state,
            "postal_code": partner.zip or "",
            "country_region": country,
            "company": self._partner_company(partner),
            "first_name": first_name,
            "last_name": last_name,
            "email": partner.email or "",
            "phone": partner.phone or partner.mobile or "",
        }
        return payload

    def _customer_payload(self, partner, email=None, lang=None):
        """Customer block of the AfterShip order.

        ``locale`` drives the language of AfterShip's customer emails (return
        approval, label, ...): the order's language first, the customer's as
        fallback, so a customer who ordered in French gets French mails even
        when their contact record says German.
        """
        first_name, last_name = self._split_name(partner.name)
        email_value = (email or partner.email or "").strip()
        emails = [email_value] if email_value else []
        phones = [partner.phone or partner.mobile] if (partner.phone or partner.mobile) else []
        return {
            "id": str(partner.id),
            "first_name": first_name,
            "last_name": last_name,
            "emails": emails,
            "locale": lang or partner.lang or "",
            "phones": phones,
        }

    def _order_contact_email(self, order, shipping_partner, billing_partner):
        candidates = [
            (shipping_partner.email or "").strip(),
            (billing_partner.email or "").strip(),
            (order.partner_id.email or "").strip(),
        ]
        for email in candidates:
            if email:
                return email
        return ""

    def _order_has_contact_email(self, order):
        shipping_partner = order.partner_shipping_id or order.partner_id
        billing_partner = order.partner_invoice_id or order.partner_id
        return bool(self._order_contact_email(order, shipping_partner, billing_partner))

    def _order_is_unshippable(self, order):
        """No country on the shipping address == can never sync.

        AfterShip requires `country_region`; with no country there is nothing
        to send, so the POST fails identically on every retry. That is the
        normal shape of a point-of-sale or draft order: the sales channel
        holds no shipping or billing address, because the customer bought in
        person and carried the goods away. Nothing is shipped, so there is
        nothing for a tracking product to track.

        Retrying would burn the whole attempt budget on every such order. Same
        treatment as orders without a customer email and never-syncable
        delivery lines: close terminally with a reason rather than retry
        something that cannot succeed.

        Deliberately keyed on the LOCAL, causal field rather than on the sales
        channel's order source — it is free to evaluate, it is exactly the
        condition that makes the sync impossible, and it also catches non-POS
        orders that genuinely lack an address.
        """
        partner = order.partner_shipping_id or order.partner_id
        return not (partner and partner.country_id)

    def _luumos_aftership_skip_missing_email(self):
        """Whether to skip (rather than fail) orders with no customer email.

        Controlled by the `aftership_connector_by_luumos.skip_missing_email`
        config parameter; defaults to True when the parameter was never set.
        """
        param = self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.skip_missing_email", default="True"
        )
        return str(param).strip().lower() not in ("false", "0", "")

    def _image_urls(self, template, product=None):
        base_url = (self.env["ir.config_parameter"].sudo().get_param("web.base.url") or "").rstrip("/")
        if not base_url:
            return []
        if product and product.image_1024:
            return [f"{base_url}/web/image/product.product/{product.id}/image_1024"]
        if template.image_1024:
            return [f"{base_url}/web/image/product.template/{template.id}/image_1024"]
        return []

    def _line_discount_amount(self, line):
        if not line.discount:
            return 0.0
        return (line.price_unit * line.product_uom_qty) * (line.discount / 100.0)

    def _is_discount_line(self, line):
        """A discount service line: the order's exchange discount product.

        Its amount is folded into the item it follows instead of being sent
        to AfterShip as an item of its own.
        """
        discount_product = line.order_id._luumos_aftership_discount_product()
        return bool(discount_product and line.product_id == discount_product)

    def _luumos_aftership_item_lines_with_discounts(self, order):
        lines = order.order_line.filtered(lambda l: not l.display_type and not l.is_delivery)
        lines = lines.sorted(key=lambda l: (l.sequence, l.id))
        items = []
        discounts = {}

        i = 0
        while i < len(lines):
            line = lines[i]

            if self._is_discount_line(line):
                i += 1
                continue

            if line.product_uom_qty <= 0 or line.price_unit < 0:
                i += 1
                continue

            discount_amount = 0.0
            if i + 1 < len(lines) and self._is_discount_line(lines[i + 1]):
                discount_line = lines[i + 1]
                discount_amount = abs(discount_line.price_total)
                i += 1

            items.append(line)
            if discount_amount:
                discounts[line.id] = discount_amount

            i += 1

        return items, discounts

    def _product_variant_title(self, product):
        title = product.display_name or product.name
        if title and title.startswith("[") and "] " in title:
            title = title.split("] ", 1)[1]
        return (title or "").strip()

    def _item_payload(self, line, discount_amount=0.0, returnable_qty=None, include_returnable=True):
        product = line.product_id
        template = product.product_tmpl_id
        qty = line.product_uom_qty or 0.0
        if returnable_qty is None:
            returnable_qty = qty
            if hasattr(line, "qty_delivered"):
                returnable_qty = line.qty_delivered
        if qty:
            returnable_qty = min(max(returnable_qty, 0.0), qty)
        else:
            returnable_qty = max(returnable_qty or 0.0, 0.0)
        # Gate on the product's own returnable flag
        # AND on product.type. Without this, non-returnable SKUs (shipping
        # insurance, gift wrap, digital add-ons, service items) show up in
        # AfterShip's customer return portal alongside real goods. Services
        # are ALWAYS non-returnable — there is no delivered physical good
        # to send back — so the type check catches anything not explicitly
        # flagged yet. The flag defaults to True (see
        # product.template.luumos_aftership_qualified_for_return) so this only
        # zeroes out services + the small, explicitly-marked-False set. Item
        # stays in the payload — only returnable_quantity is forced to 0.
        if product.type == "service" or not product.luumos_aftership_qualified_for_return:
            returnable_qty = 0.0
        unit_price_incl = (line.price_total / qty) if qty else 0.0

        payload = {
            "id": str(line.id),
            # Same reason as the order-level external_id: give AfterShip a
            # stable Odoo key so item lookups never have to fall back
            # to variant/SKU, which are ambiguous on exchange orders.
            "external_id": str(line.id),
            "sku": (product.default_code or "").strip(),
            "quantity": int(qty) if float(qty).is_integer() else qty,
            "unit_weight": {
                "unit": "kg",
                "value": product.weight or 0.0,
            },
            "unit_price": {
                "currency": line.order_id.currency_id.name,
                "amount": self._amount_str(max(0.0, unit_price_incl)),
            },
            "product_title": template.name,
            "product_variant_title": self._product_variant_title(product),
            "discount": self._amount_str(max(0.0, discount_amount)),
            "tax": self._amount_str(0.0),
            "product_id": template.luumos_aftership_template_id or str(template.id),
            "product_variant_id": product.luumos_aftership_variant_id or str(product.id),
        }
        if include_returnable:
            payload["returnable_quantity"] = (
                int(returnable_qty) if float(returnable_qty).is_integer() else returnable_qty
            )

        image_urls = self._image_urls(template, product=product)
        if image_urls:
            payload["image_urls"] = image_urls

        if hasattr(template, "hs_code") and template.hs_code:
            payload["hs_code"] = template.hs_code

        if hasattr(template, "country_of_origin_id") and template.country_of_origin_id:
            payload["origin_country_region"] = template.country_of_origin_id.code or template.country_of_origin_id.name

        tags = []
        if hasattr(template, "product_tag_ids"):
            tags = list(template.product_tag_ids.mapped("name"))
        elif hasattr(template, "tag_ids"):
            tags = list(template.tag_ids.mapped("name"))
        if template.luumos_aftership_return_group_tag:
            tags.append(template.luumos_aftership_return_group_tag)
        if tags:
            payload["product_tags"] = tags

        if template.categ_id:
            payload["product_categories"] = [template.categ_id.name]

        return payload

    def _order_payload(self, order):
        shipping_partner = order.partner_shipping_id or order.partner_id
        billing_partner = order.partner_invoice_id or order.partner_id
        order_email = self._order_contact_email(order, shipping_partner, billing_partner)
        if not order_email:
            raise UserError(_("Order %s has no customer email.") % (order.display_name or order.name))
        item_lines, discounts = self._luumos_aftership_item_lines_with_discounts(order)
        shipping_address = self._address_payload(shipping_partner, _("Shipping address"))
        # Billing address is secondary — AfterShip primarily
        # tracks the shipping side, and B2C billing usually equals shipping.
        # Do not let an unresolvable billing partner block the whole order
        # sync; fall back to the shipping-partner payload and log the swap
        # so it is greppable. Shipping stays hard-required — a broken
        # shipping address genuinely blocks tracking and must raise.
        if billing_partner == shipping_partner:
            billing_address = shipping_address
        else:
            try:
                billing_address = self._address_payload(
                    billing_partner, _("Billing address"),
                )
            except UserError as exc:
                billing_reason = exc.args[0] if exc.args else str(exc)
                _logger.warning(
                    "AfterShip: order %s billing address unresolvable "
                    "(partner=%s id=%s reason=%s) — falling back to shipping "
                    "address for billing_address payload.",
                    order.display_name or order.name,
                    billing_partner.name or "?", billing_partner.id or "?",
                    billing_reason,
                )
                billing_address = self._address_payload(
                    shipping_partner, _("Billing address"),
                )
        payload = {
            "id": str(order.id),
            # The Returns API (a separate product from Commerce)
            # resolves an order by ``order.external_id`` — see
            # _luumos_aftership_api_create_wizard_return(). If Commerce only
            # received the sale.order.id as the top-level ``id``,
            # external_id would stay empty on AfterShip's side and every
            # Create Return would 404 with 40400 "Order not found". Send
            # both: ``id`` keeps the Commerce identity (and the dedup
            # lookups) unchanged, ``external_id`` gives Returns the key it
            # looks up. PATCH re-sync carries this onto already-synced orders.
            "external_id": str(order.id),
            "name": order.name,
            "number": order.name,
            "currency": order.currency_id.name,
            "status": self._map_order_status(order),
            "financial_status": self._map_financial_status(order),
            "fulfillment_status": self._map_fulfillment_status(order),
            "order_total": self._amount_str(order.amount_total),
            "shipping_total": self._amount_str(self._order_shipping_total(order)),
            "tax_total": self._amount_str(0.0),
            "discount_total": self._amount_str(self._order_discount_total(order)),
            "subtotal": self._amount_str(
                order.amount_total - self._order_shipping_total(order) + self._order_discount_total(order)
            ),
            "items": [
                self._item_payload(
                    line,
                    discounts.get(line.id, 0.0),
                    returnable_qty=line.product_uom_qty,
                    include_returnable=True,
                )
                for line in item_lines
            ],
            "note": order.note or "",
            "source_created_at": self._format_datetime(order.create_date),
            "source_updated_at": self._format_datetime(order.write_date),
            "customer": self._customer_payload(
                order.partner_id, email=order_email, lang=order._luumos_aftership_order_lang(),
            ),
            "shipping_address": shipping_address,
            "billing_address": billing_address,
            "shipping_method": (order.carrier_id.name if order.carrier_id else ""),
            "delivery_method": "shipping",
        }

        if not payload["shipping_address"].get("email"):
            payload["shipping_address"]["email"] = order_email
        if not payload["billing_address"].get("email"):
            payload["billing_address"]["email"] = order_email

        if hasattr(order, "tag_ids"):
            tags = order.tag_ids.mapped("name")
            if tags:
                payload["tags"] = tags

        # A cancelled sales-channel order is imported with every line
        # at quantity 0, so no item survives the filter above. AfterShip
        # rejects `items: []` outright; the PATCH that marks an already-synced
        # order `canceled` is a partial update and needs no items, so leave
        # the key out rather than send an empty list.
        if not payload["items"] and order.state == "cancel":
            del payload["items"]

        return payload

    def _item_lines_for_sync(self, order):
        return self._luumos_aftership_item_lines_with_discounts(order)

    def _luumos_aftership_order_id_from_response(self, data, order):
        order_data = data.get("data") or {}
        luumos_aftership_order_id = order_data.get("id")
        if not luumos_aftership_order_id:
            orders = order_data.get("orders") or []
            if orders:
                luumos_aftership_order_id = (orders[0] or {}).get("id")
        return luumos_aftership_order_id or order.luumos_aftership_order_id or None

    def _luumos_aftership_order_items_from_data(self, data):
        if not data:
            return []
        payload = data.get("data") or data
        if isinstance(payload, dict):
            if payload.get("orders"):
                payload = (payload.get("orders") or [])[0] or {}
            elif payload.get("order"):
                payload = payload.get("order") or {}
        if not isinstance(payload, dict):
            return []
        return payload.get("items") or []

    def _sync_luumos_aftership_order_item_ids(self, order, instance, data=None):
        items = self._luumos_aftership_order_items_from_data(data or {})
        if not items and order.luumos_aftership_order_id:
            base = self._luumos_aftership_api_base(instance).rstrip("/")
            headers = self._luumos_aftership_api_headers(instance)
            url = f"{base}/orders/{order.luumos_aftership_order_id}"
            try:
                response = self.env["luumos.aftership.execution.log"]._http_call("GET", url, headers=headers, timeout=30)
            except Exception:
                response = None
            if response and response.status_code < 400:
                try:
                    items = self._luumos_aftership_order_items_from_data(response.json() or {})
                except ValueError:
                    items = []

        if not items:
            return

        lines = order.order_line.filtered(lambda l: not l.display_type and not l.is_delivery)
        line_by_id = {str(line.id): line for line in lines}
        line_by_sku = {}
        line_by_variant = {}
        for line in lines:
            sku = (line.product_id.default_code or "").strip()
            if sku and sku not in line_by_sku:
                line_by_sku[sku] = line
            variant_id = line.product_id.luumos_aftership_variant_id or str(line.product_id.id)
            # First wins, like line_by_sku above. An exchange puts TWO lines
            # for the same variant on one order (the original plus the
            # `[Replacement]` line), and last-wins would make the variant map
            # point at the replacement — which carries qty 0 and a cancelled
            # move. The item id would then land on the line that never ships,
            # the shipping line would keep luumos_aftership_order_item_id = False,
            # and _luumos_aftership_fulfillment_line_items() would drop every move:
            # "No line items to sync.", permanent after the retry budget.
            if str(variant_id) not in line_by_variant:
                line_by_variant[str(variant_id)] = line

        updates = {}
        claimed = set()
        for item in items:
            if not isinstance(item, dict):
                continue
            luumos_aftership_item_id = item.get("id")
            if not luumos_aftership_item_id:
                continue

            external_id = item.get("external_order_item_id") or item.get("external_id")
            line = line_by_id.get(str(external_id)) if external_id else None
            # The item's OWN id is the Odoo sale.order.line id: _item_payload posts
            # "id": str(line.id) and AfterShip echoes it back. That is an exact
            # identity, so try it before falling back to the ambiguous
            # variant/SKU guesses, which cannot tell two lines of the same
            # product apart.
            if not line:
                line = line_by_id.get(str(luumos_aftership_item_id))
            if not line:
                variant_id = (
                    item.get("product_variant_id")
                    or item.get("variant_id")
                    or item.get("external_variant_id")
                )
                if variant_id:
                    candidate = line_by_variant.get(str(variant_id))
                    if candidate is not None and candidate.id not in claimed:
                        line = candidate
            if not line:
                sku = (item.get("sku") or "").strip()
                if sku:
                    candidate = line_by_sku.get(sku)
                    if candidate is not None and candidate.id not in claimed:
                        line = candidate
            if line:
                updates[line.id] = str(luumos_aftership_item_id)
                claimed.add(line.id)

        if updates:
            for line_id, item_id in updates.items():
                line = self.env["sale.order.line"].browse(line_id)
                if line.luumos_aftership_order_item_id != item_id:
                    line.write({"luumos_aftership_order_item_id": item_id})

    def _order_shipping_total(self, order):
        delivery_lines = order.order_line.filtered(lambda l: l.is_delivery)
        return sum(delivery_lines.mapped("price_total")) if delivery_lines else 0.0

    def _order_discount_total(self, order):
        _, discounts = self._luumos_aftership_item_lines_with_discounts(order)
        return sum(discounts.values())

    def _map_order_status(self, order):
        # AfterShip spells it `canceled` and accepts nothing else
        # (open / closed / canceled). `cancelled` is rejected with 422/42200.
        if order.state in ("cancel",):
            return "canceled"
        if order.state in ("done",):
            return "closed"
        return "open"

    def _map_financial_status(self, order):
        if order.invoice_status == "invoiced":
            return "paid"
        if order.invoice_status == "to invoice":
            return "partially_paid"
        return "unpaid"

    def _map_fulfillment_status(self, order):
        pickings = order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        if not pickings:
            return "unfulfilled"
        if all(p.state == "done" for p in pickings):
            return "fulfilled"
        return "partially_fulfilled"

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
        lines._process_luumos_aftership_order_queue_lines(manual=True)


class AftershipOrderDataQueueLine(models.Model):
    _name = "luumos.aftership.order.data.queue.line"
    _inherit = ["luumos.aftership.queue.retry.mixin"]
    _description = "AfterShip Order Data Queue Line"
    _order = "id desc"
    _rec_name = "luumos_aftership_order_name"

    luumos_aftership_queue_id = fields.Many2one(
        "luumos.aftership.order.data.queue",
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
    luumos_aftership_order_id = fields.Many2one(
        "sale.order",
        string="Order",
        required=True,
        ondelete="cascade",
    )
    luumos_aftership_order_name = fields.Char(
        related="luumos_aftership_order_id.name",
        string="Order Reference",
        store=True,
        readonly=True,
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

    def _luumos_aftership_create_order_item(self, base, headers, luumos_aftership_order_id,
                                     item_line, item_payload):
        """Create an order item AfterShip does not have yet, and stamp its id.

        The per-item PATCH can only update an item that already
        exists, and AfterShip builds its item list once, when the order is
        first pushed. Anything added later — an exchange replacement line is
        the everyday case — has no item to update, so this is the only way it
        ever gets one. `_item_payload` already sends the Odoo line id as both
        `id` and `external_id`, so the item is created under the key the
        return wizard and the fulfillment sync look it up by.

        Returns the response (so the caller can report a failed create the
        same way it reports a failed update), or None on a transport error.
        """
        url = f"{base}/orders/{luumos_aftership_order_id}/items"
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call(
                "POST", url, json=item_payload, headers=headers, timeout=30)
        except Exception:
            _logger.exception(
                "AfterShip: creating order item for sale.order.line %s failed.",
                item_line.id)
            return None

        if response.status_code >= 400:
            return response

        try:
            data = (response.json() or {}).get("data") or {}
        except ValueError:
            data = {}
        # Fall back to the Odoo line id: that is what AfterShip was asked to
        # store, so an empty response body does not mean an unidentifiable
        # item. Stamping something is what unblocks the wizard; the next
        # sync's `_sync_luumos_aftership_order_item_ids` corrects it if AfterShip
        # chose an id of its own.
        new_item_id = str(data.get("id") or item_line.id)
        if item_line.luumos_aftership_order_item_id != new_item_id:
            item_line.write({"luumos_aftership_order_item_id": new_item_id})
        self._luumos_aftership_resync_stranded_deliveries(item_line)
        return response

    def _luumos_aftership_resync_stranded_deliveries(self, so_lines):
        """Re-send done deliveries that shipped an item AfterShip lacked.

        `_luumos_aftership_fulfillment_line_items` drops every move whose
        SO line has no `luumos_aftership_order_item_id`, so a delivery that went out
        before its item existed (an exchange replacement, typically) is
        never fulfilled. Creating the item late does not revisit that
        delivery, and Create Return on the replacement then fails 422
        `unfulfilled_item` until someone runs AfterShip: Sync Delivery by
        hand. Queue it here instead, so retrying a stranded order line heals
        the whole chain.

        Only done outgoing pickings without a fulfillment: one that has a
        fulfillment already went through the normal path, and an open one
        is synced when it is validated. Honours the same
        `auto_sync_deliveries` switch as validation does.
        """
        ICP = self.env["ir.config_parameter"].sudo()
        if not ICP.get_param("aftership_connector_by_luumos.auto_sync_deliveries"):
            return
        moves = self.env["stock.move"].search([
            ("sale_line_id", "in", so_lines.ids),
            ("state", "=", "done"),
        ])
        pickings = moves.mapped("picking_id").filtered(
            lambda p: p.picking_type_code == "outgoing"
            and p.state == "done"
            and not p.luumos_aftership_fulfillment_id
        )
        if pickings:
            pickings._luumos_aftership_enqueue_delivery_status("shipped")

    def _process_one_order_queue_line(self, queue_model):
        """Process a single order queue line. Must be called within a dedicated cursor."""
        line = self
        instance = line.luumos_aftership_instance_id
        order = line.luumos_aftership_order_id

        if queue_model._luumos_aftership_skip_missing_email() and not queue_model._order_has_contact_email(order):
            line.write({
                "state": "done",
                "note": _("Skipped AfterShip sync: order has no customer email."),
            })
            return

        # An order cancelled before it ever reached AfterShip
        # has nothing to track and nothing to cancel there. POSTing it would
        # only create an order AfterShip refuses (no items left), on every retry.
        if order.state == "cancel" and not order.luumos_aftership_order_id:
            line.write({
                "state": "done",
                "note": _(
                    "Skipped AfterShip sync: the order is cancelled and was "
                    "never synced to AfterShip, so there is nothing to track "
                    "or to cancel there."
                ),
            })
            return

        # Close terminally instead of failing on every retry.
        if queue_model._order_is_unshippable(order):
            line.write({
                "state": "done",
                "note": _(
                    "Skipped AfterShip sync: the shipping address has no "
                    "country, so AfterShip cannot be given a country_region "
                    "and there is nothing to track. This is the normal shape "
                    "of a point-of-sale order handed over in person. If "
                    "this order IS shipped, add the country to the customer "
                    "address and sync it again."
                ),
            })
            return

        try:
            headers = queue_model._luumos_aftership_api_headers(instance)
            base = queue_model._luumos_aftership_api_base(instance)
            payload = queue_model._order_payload(order)
        except UserError as exc:
            line._log_failure(str(exc))
            return

        item_lines, discounts = queue_model._item_lines_for_sync(order)
        if order.luumos_aftership_order_id:
            line.luumos_aftership_payload = json.dumps(
                {
                    "order": payload,
                    "items": [
                        queue_model._item_payload(l, discounts.get(l.id, 0.0))
                        for l in item_lines
                    ],
                }
            )
        else:
            line.luumos_aftership_payload = json.dumps(payload)

        # Pre-check: if the order has no local AfterShip id but already exists
        # remotely (a prior POST succeeded but the id was never persisted, or it
        # was created manually), adopt the remote id instead of POSTing again —
        # a blind POST would 409 with an ID conflict and dead-end the line.
        if not order.luumos_aftership_order_id:
            existing_remote_id = queue_model._luumos_aftership_find_existing_order(instance, order)
            if existing_remote_id:
                now_dt = fields.Datetime.now()
                order.write({
                    "luumos_aftership_order_id": existing_remote_id,
                    "luumos_aftership_last_order_sync_date": now_dt,
                    "luumos_aftership_initial_order_sync_date": order.luumos_aftership_initial_order_sync_date or now_dt,
                })
                # Adopting the id is not enough. Without the item
                # ids on the sale lines no fulfillment can name an item, and
                # every delivery of the order would fail "No line items to sync."
                queue_model._sync_luumos_aftership_order_item_ids(order, instance)
                line._mark_done()
                return

        order_id = order.luumos_aftership_order_id or str(order.id)
        if order.luumos_aftership_order_id:
            url = f"{base}/orders/{order_id}"
        else:
            url = f"{base}/orders"

        try:
            if order.luumos_aftership_order_id:
                response = self.env["luumos.aftership.execution.log"]._http_call("PATCH", url, json=payload, headers=headers, timeout=30)
            else:
                response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            line._log_failure(str(exc))
            return

        if response.status_code >= 400:
            try:
                err_body = response.json() or {}
            except ValueError:
                err_body = {}
            err_code = (err_body.get("meta") or {}).get("code")
            if response.status_code == 409 and err_code == 40900:
                line._log_failure(
                    "Order already exists in AfterShip (ID conflict). "
                    "Open the sale order in debug mode, set the AfterShip Order ID field "
                    "to the correct AfterShip order ID, then re-sync."
                )
            else:
                line._log_failure(f"HTTP {response.status_code}: {response.text}")
            return

        try:
            data = response.json() or {}
        except ValueError:
            data = {}

        luumos_aftership_order_id = queue_model._luumos_aftership_order_id_from_response(data, order)
        now_dt = fields.Datetime.now()
        order.write({
            "luumos_aftership_order_id": luumos_aftership_order_id,
            "luumos_aftership_last_order_sync_date": now_dt,
            "luumos_aftership_initial_order_sync_date": order.luumos_aftership_initial_order_sync_date or now_dt,
        })

        if order.luumos_aftership_order_id:
            queue_model._sync_luumos_aftership_order_item_ids(order, instance, data=data)
            # Collect per-item failures instead of returning on
            # the first one. The items are independent and the whole loop is
            # replayed on the next attempt anyway, so aborting would buy nothing
            # and cost every item after the bad one its sync.
            item_errors = []
            for item_line in item_lines:
                item_id = item_line.luumos_aftership_order_item_id or item_line.id
                delivered_qty = item_line.qty_delivered if hasattr(item_line, "qty_delivered") else 0.0
                # Always include returnable_quantity on per-item
                # PATCH. Gating it on `bool(delivered_qty)` would silently
                # drop the field for service SKUs (qty_delivered always 0),
                # so AfterShip would retain whatever value the item was created
                # with (=1) and the returnable gate in _item_payload would never
                # take effect via this endpoint. AfterShip accepts 0 fine.
                item_payload = queue_model._item_payload(
                    item_line,
                    discounts.get(item_line.id, 0.0),
                    returnable_qty=delivered_qty,
                    include_returnable=True,
                )
                item_url = f"{base}/orders/{luumos_aftership_order_id}/items/{item_id}"
                try:
                    item_response = self.env["luumos.aftership.execution.log"]._http_call(
                        "PATCH",
                        item_url,
                        json=item_payload,
                        headers=headers,
                        timeout=30,
                        expected_codes=(404,),
                    )
                except Exception as exc:
                    item_errors.append(f"Item {item_line.id}: {exc}")
                    continue

                # A 404 here means AfterShip has no such item,
                # not that something went wrong. Every line added after the
                # order was first synced hits it — an exchange replacement is
                # the common case — because `item_id` then falls back to the
                # raw Odoo line id and names a URL that was never created.
                # The order-level PATCH above does not create missing items,
                # so without this the item could never come into existence and
                # the line would keep `luumos_aftership_order_item_id = False` forever.
                # That one empty field would then break the Create Return wizard
                # ("Request items mismatch order items") and
                # `_luumos_aftership_fulfillment_line_items`, which drops every move
                # whose SO line has no item id. Create it instead.
                if item_response.status_code == 404:
                    item_response = self._luumos_aftership_create_order_item(
                        base, headers, luumos_aftership_order_id, item_line, item_payload)
                    if item_response is None:
                        item_errors.append(
                            f"Item {item_line.id}: create request failed")
                        continue

                if item_response.status_code >= 400:
                    item_errors.append(
                        f"Item {item_line.id} HTTP {item_response.status_code}: "
                        f"{item_response.text}"
                    )
                    continue
            # No `if line.state == "failed": return` guard here on purpose.
            # Every failure path above collects and reports at the end of the
            # loop, so such a guard could only catch a line that *entered* the
            # run already failed -- i.e. every retry of a failed line. That
            # line could never reach done: order and items would be PATCHed
            # every minute, but the line would stay failed with its attempt
            # counter frozen (nothing logs a failure on the success path), so
            # the cron would re-select it forever.
            # A successful run marks the line done, whatever it was before.

            # The line still fails when an item did, so the cron
            # retries it — it just does not cost the other items their sync.
            if item_errors:
                line._log_failure(" | ".join(item_errors))
                return

        line._mark_done()

    def _process_luumos_aftership_order_queue_lines(self, manual=False):
        # Ride along on a cron that is demonstrably alive. Placed
        # before the search on purpose — an idle queue returns early below, and
        # an idle queue is exactly when it still matters to know that some
        # *other* queue's cron has stopped. Throttled internally, so this costs one
        # config-parameter read per tick.
        if not manual:
            self.env["luumos.aftership.connector"]._luumos_aftership_watchdog_tick()
            # Parent-queue state dropped from the selection — see
            # the long note in luumos_aftership_stock_data_queue. A queue closed as
            # `done` while the producer was still appending to it would strand
            # its own draft lines; the line's own state is authoritative.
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
            # _process_one_order_queue_line would abandon every later line in
            # the batch with nothing written and nothing logged. The statement
            # timeout below makes that path reachable on purpose, so it needs
            # to land somewhere useful: fail this line, keep the run going.
            try:
                with Registry(dbname).cursor() as new_cr:
                    luumos_aftership_apply_statement_timeout(new_cr, self.env)
                    env = api.Environment(new_cr, uid, context)
                    line = env["luumos.aftership.order.data.queue.line"].browse(line_id)
                    queue_model = env["luumos.aftership.order.data.queue"]
                    line._process_one_order_queue_line(queue_model)
                    queue_model._luumos_aftership_update_queue_state(line.luumos_aftership_queue_id)
                    new_cr.commit()  # pylint: disable=E8102
            except Exception as exc:
                if luumos_aftership_is_concurrency_error(exc):
                    # Lost a lock race. Its cursor rolled back,
                    # so the line is untouched and the next tick retries it —
                    # no attempt spent, no alert mailed.
                    _logger.warning(
                        "AfterShip order queue line %s lost a lock race (%s); "
                        "left for the next tick.", line_id, exc)
                    continue
                # A fresh cursor, because the one above is rolled back and
                # closed by now.
                _logger.exception(
                    "AfterShip order queue line %s aborted; continuing with the "
                    "rest of the batch.", line_id)
                try:
                    with Registry(dbname).cursor() as err_cr:
                        err_env = api.Environment(err_cr, uid, context)
                        err_env["luumos.aftership.order.data.queue.line"].browse(
                            line_id)._log_failure(str(exc))
                        err_cr.commit()  # pylint: disable=E8102
                except Exception:
                    _logger.exception(
                        "Could not record the failure of order queue line %s.",
                        line_id)
