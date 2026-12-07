# -*- coding: utf-8 -*-
import json
import logging
import math
from datetime import timedelta

import pytz
from dateutil import parser
from markupsafe import Markup

from odoo import Command, models, fields, api, _
from odoo.exceptions import UserError

# The two return methods AfterShip accepts for the returns portal, and the
# refusal it answers with when the one sent is not the one the order's
# routing rule resolved to. The API does not expose which rule will apply, so
# the only way to find out is to be told — see
# `_luumos_aftership_post_return_with_method_fallback`.
AFTERSHIP_RETURN_METHOD_TYPES = ("customer_courier", "retailer_label")
AFTERSHIP_INVALID_RETURN_METHOD_CODE = 42200
AFTERSHIP_INVALID_RETURN_METHOD_TEXT = "invalid return method"

try:
    import pycountry
except Exception:
    pycountry = None

_logger = logging.getLogger(__name__)

# AfterShip's own terminal value for a resolved return is `done`
# (as in the /resolve response body: approval_status = "done"). The
# string "refunded" is NOT an AfterShip value — older versions of this module
# wrote it from their 409/empty-body fallbacks. It stays listed as a legacy
# value so historical rows are still recognised as terminal, but nothing in
# this module may write it any more.
AFTERSHIP_TERMINAL_RETURN_STATUSES = ("done", "refunded")
AFTERSHIP_LEGACY_STATUS_MAP = {"refunded": "done"}

# Statuses at or past "the parcel is back". receive-items has
# either already been recorded or is moot — sending it again is wrong.
AFTERSHIP_RECEIVED_OR_LATER_STATUSES = ("received", "done", "refunded")
# Statuses meaning this return will never be received.
AFTERSHIP_DEAD_RETURN_STATUSES = (
    "rejected", "refused", "cancelled", "withdrawn", "expired",
)


def luumos_aftership_normalise_return_status(status):
    """Map a legacy/invented status onto AfterShip's real vocabulary.

    Single choke point so the legacy "refunded" can never reach
    the database, no matter which code path produced it.
    """
    if not status:
        return status
    return AFTERSHIP_LEGACY_STATUS_MAP.get(str(status).strip().lower(), status)


class StockPicking(models.Model):
    _inherit = "stock.picking"

    luumos_aftership_return_id = fields.Char(string="AfterShip Return ID", copy=False, readonly=True)
    luumos_aftership_return_status = fields.Char(string="AfterShip Return Status", copy=False, readonly=True)
    luumos_aftership_return_rma_number = fields.Char(string="RMA Number", copy=False, readonly=True)
    luumos_aftership_return_created_at = fields.Datetime(string="AfterShip Return Created", copy=False, readonly=True)
    # Last-sync timestamp for the AfterShip Returns list view.
    # Mirror of sale.order.luumos_aftership_last_order_sync_date, but on the return
    # picking. Updated on every successful AfterShip return sync touchpoint:
    # POST /returns (wizard + unannounced returns), approve, refuse, receive-items. The
    # existing luumos_aftership_return_created_at doubles as "Initial Sync" (it
    # captures the moment the return record was first materialised on
    # AfterShip's side), so no dedicated initial_sync_date field is added.
    luumos_aftership_return_last_sync_date = fields.Datetime(string="AfterShip Return Last Sync", copy=False, readonly=True)
    luumos_aftership_return_country = fields.Char(string="Return Country", copy=False, readonly=True)
    luumos_aftership_return_order_ref = fields.Char(string="AfterShip Order Ref", copy=False, readonly=True)
    luumos_aftership_return_payload = fields.Text(string="AfterShip Return Payload", copy=False, readonly=True)
    # --- Exchange outcome ----------------------------------------------------
    luumos_aftership_is_exchange = fields.Boolean(
        string="Is Exchange",
        copy=False,
        readonly=True,
        help="Set on an INCOMING return picking whose AfterShip RMA chose the "
             "Exchange outcome. An exchange is an even swap, so it suppresses "
             "every refund path. The credit note is still raised, tagged "
             "`return`, and offset by the `exchange` invoice for the "
             "replacement.",
    )
    luumos_aftership_exchange_for_return_id = fields.Many2one(
        "stock.picking",
        string="Exchange For Return",
        copy=False,
        readonly=True,
        ondelete="set null",
        help="Set on the OUTGOING replacement delivery, pointing back at the "
             "incoming return picking it replaces.",
    )
    luumos_aftership_exchange_delivery_ids = fields.One2many(
        "stock.picking",
        "luumos_aftership_exchange_for_return_id",
        string="Exchange Deliveries",
        readonly=True,
    )
    luumos_aftership_exchange_on_hold = fields.Boolean(
        string="Exchange On Hold",
        copy=False,
        help="The replacement delivery exists and is reserved, but must not "
             "ship yet. Cleared by the instance's Exchange Release setting — "
             "automatically when the linked return is validated, or manually "
             "via the Release Exchange button.",
    )
    luumos_aftership_wizard_return_reasons = fields.Text(string="Wizard Return Reasons", copy=False)
    luumos_aftership_return_instance_id = fields.Many2one(
        "luumos.aftership.connector",
        string="AfterShip Instance",
        copy=False,
        readonly=True,
    )
    luumos_aftership_return_can_approve = fields.Boolean(
        compute="_compute_luumos_aftership_return_can_approve",
        store=False,
    )

    # Title-Case display of luumos_aftership_return_status for the list badge.
    # AfterShip's API returns lowercase strings ('submitted', 'approved',
    # 'received', 'inspection_complete', …); we render them as
    # "Submitted", "Approved", "Received", "Inspection Complete", …
    # Underscores become spaces. The raw luumos_aftership_return_status field is
    # kept as-is on the record so decoration expressions and search
    # domains keep working against the raw value.
    luumos_aftership_return_status_display = fields.Char(
        compute="_compute_luumos_aftership_return_status_display",
        string="Return Status",
    )

    # AfterShip uses `done` as the approval_status after a /resolve call —
    # meaning "return workflow resolved". Display as "Resolved" instead of
    # the more generic "Done" so ops can distinguish it from Odoo's own
    # transfer state. Same principle for any other future overrides.
    _AFTERSHIP_RETURN_STATUS_DISPLAY_OVERRIDES = {
        "done": "Resolved",
    }

    @api.depends("luumos_aftership_return_status")
    def _compute_luumos_aftership_return_status_display(self):
        overrides = self._AFTERSHIP_RETURN_STATUS_DISPLAY_OVERRIDES
        for rec in self:
            raw = (rec.luumos_aftership_return_status or "").strip().lower()
            if not raw:
                rec.luumos_aftership_return_status_display = ""
            elif raw in overrides:
                rec.luumos_aftership_return_status_display = overrides[raw]
            else:
                rec.luumos_aftership_return_status_display = raw.replace("_", " ").title()

    # Mirror the AfterShip portal's "Pending refund / Refunded"
    # column on the AfterShip Returns list + return-picking form. Not a
    # value AfterShip pushes — computed locally from the strongest
    # "money actually moved" signal available: a posted credit note whose
    # external refund is proven, reconciled with an outbound payment.
    # Everything else is inferred from that + luumos_aftership_return_status and
    # the externally-declined extension point.
    luumos_aftership_refund_status = fields.Selection(
        selection=[
            ("refunded", "Refunded"),
            ("pending", "Pending Refund"),
            ("not_refundable", "Not Refundable"),
            # Exchange progress, same column. An exchange owes
            # the shopper goods, not money, so "Pending Refund" would be
            # wrong and never clear, because no refund comes.
            ("exchange_to_build", "Exchange — To Build"),
            ("exchange_on_hold", "Exchange — On Hold"),
            ("exchange_ready", "Exchange — Ready"),
            ("exchange_shipped", "Exchange — Shipped"),
        ],
        string="Resolution",
        compute="_compute_luumos_aftership_refund_status",
        store=False,
        help=(
            "How this AfterShip return is being resolved.\n"
            "Refunded — both controlling points hold: a POSTED credit note "
            "on the sale order whose refund is proven (by default any posted "
            "credit note; a sales channel integration may require its own "
            "refund record) AND an outbound refund payment reconciled to "
            "that credit note (state in_process/paid).\n"
            "Pending Refund — AfterShip return is approved, received or "
            "resolved (done), but the credit-note + payment pair is not "
            "complete yet.\n"
            "Not Refundable — return was rejected/refused/cancelled, or "
            "the sales channel declined it; no refund expected.\n"
            "Exchange — To Build / On Hold / Ready / Shipped — the RMA chose "
            "the Exchange outcome: no replacement delivery yet / delivery "
            "reserved but held until the return is validated / released and "
            "waiting to ship / every replacement delivery done. Money wins: "
            "if AfterShip records an expected refund on the RMA, or a "
            "refunded credit note exists for it, the refund values above "
            "are shown instead.\n"
            "(blank) — not an AfterShip return, or still in flight before "
            "approval."
        ),
    )

    @api.depends("luumos_aftership_return_id", "luumos_aftership_return_status", "state")
    def _compute_luumos_aftership_return_can_approve(self):
        for rec in self:
            status = (rec.luumos_aftership_return_status or "").lower()
            rec.luumos_aftership_return_can_approve = bool(
                rec.luumos_aftership_return_id
                and rec.state == "draft"
                and (not status or status == "submitted")
            )

    @api.depends(
        "luumos_aftership_return_id",
        "luumos_aftership_return_status",
        "state",
        "sale_id.invoice_ids.move_type",
        "sale_id.invoice_ids.state",
        "sale_id.invoice_ids.payment_state",
        "sale_id.invoice_ids.invoice_line_ids.sale_line_ids.luumos_aftership_return_picking_id",
        "luumos_aftership_is_exchange",
        "luumos_aftership_return_payload",
        "luumos_aftership_exchange_delivery_ids.state",
        "luumos_aftership_exchange_delivery_ids.luumos_aftership_exchange_on_hold",
    )
    def _compute_luumos_aftership_refund_status(self):
        # Two controlling points required for "Refunded".
        # (1) A credit note (account.move, out_refund, state=posted) whose
        #     external refund is proven AND at least one of its lines maps
        #     back to a sale.order.line whose luumos_aftership_return_picking_id ==
        #     self (when such links exist).
        # (2) The credit note is reconciled with an outbound payment —
        #     read from the CN's stored payment_state (see the perf note in
        #     _luumos_aftership_refund_controlling_points).
        # Only when BOTH are true is the refund considered actually done.
        # Pending drops the state=done requirement — the moment AfterShip
        # approves or receives the return, a refund is owed.
        #
        # Perf: this compute runs for every row of the Returns
        # list, so it must not search per record. The wizard-line lookup is
        # ONE search for the whole batch and the payment leg is a
        # stored-column read (no walk over the reconciliation tables).
        candidates = self.filtered("luumos_aftership_return_id")
        lines_by_picking = {}
        if candidates:
            for line in self.env["sale.order.line"].search(
                    [("luumos_aftership_return_picking_id", "in", candidates.ids)]):
                pid = line.luumos_aftership_return_picking_id.id
                lines_by_picking.setdefault(
                    pid, self.env["sale.order.line"])
                lines_by_picking[pid] |= line
            # Warm the prefetch caches for the whole page in two reads
            # instead of one chain per record.
            candidates.mapped(
                "sale_id.invoice_ids.invoice_line_ids.sale_line_ids")
        for rec in self:
            if not rec.luumos_aftership_return_id:
                rec.luumos_aftership_refund_status = False
                continue
            as_status = (rec.luumos_aftership_return_status or "").lower()
            if as_status in ("rejected", "refused", "cancelled", "withdrawn") \
                    or rec._luumos_aftership_externally_declined():
                rec.luumos_aftership_refund_status = "not_refundable"
                continue
            picking_sale_lines = lines_by_picking.get(
                rec.id, self.env["sale.order.line"])
            if rec._luumos_aftership_refund_controlling_points(
                    picking_sale_lines=picking_sale_lines):
                rec.luumos_aftership_refund_status = "refunded"
            elif rec.luumos_aftership_is_exchange \
                    and not rec._luumos_aftership_exchange_owes_money(
                        picking_sale_lines=picking_sale_lines):
                # An exchange owes goods, not money. Show where
                # the replacement stands instead of a refund that will never
                # come. Reached only when nothing says money is due — see
                # _luumos_aftership_exchange_owes_money for the precedence rule.
                rec.luumos_aftership_refund_status = rec._luumos_aftership_exchange_progress()
            elif as_status in ("approved", "received", "done"):
                # Pending as soon as the return is approved —
                # customer is owed a refund even before items ship back.
                # `done` (displayed "Resolved") included —
                # AfterShip's resolve step closes the return WORKFLOW, not
                # the refund; a resolved return without the credit-note +
                # payment pair is still owed money, not blank.
                rec.luumos_aftership_refund_status = "pending"
            else:
                rec.luumos_aftership_refund_status = False

    def _luumos_aftership_externally_declined(self):
        """Extension point: True when the shop declined this return.

        False by default. A shop bridge returns True when its own platform
        reports the return as declined or cancelled, so the Resolution column
        shows "Not Refundable".
        """
        self.ensure_one()
        return False

    def _luumos_aftership_after_return_registered(self, new_lines, fee_amount):
        """Extension point: a return was registered on this picking.

        Called once the negative sale order lines of an AfterShip return (or
        the return wizard) exist. ``new_lines`` are those lines (product and
        service lines, without the fee line), ``fee_amount`` the return fee
        AfterShip reported (0.0 when none). Override it to announce the
        return to a sales channel. The default does nothing.
        """
        self.ensure_one()

    def _luumos_aftership_refunded_credit_notes(self, picking_sale_lines=None):
        """Posted credit notes on the sale order that count as refunded.

        A credit note counts when ``_luumos_aftership_is_external_refund_proven``
        says so (always, unless a shop bridge requires its platform's refund
        record). When wizard lines link this picking, the set is narrowed to
        the credit notes attributable to it, so one refunded return can't
        colour a sibling return on the same order.
        """
        self.ensure_one()
        if not self.sale_id:
            return self.env["account.move"]
        credit_notes = self.sale_id.invoice_ids.filtered(
            lambda m: m.move_type == "out_refund"
            and m.state == "posted"
            and m._luumos_aftership_is_external_refund_proven()
        )
        if picking_sale_lines is None:
            picking_sale_lines = self.env["sale.order.line"].search([
                ("luumos_aftership_return_picking_id", "=", self.id),
            ])
        if picking_sale_lines:
            credit_notes = credit_notes.filtered(
                lambda m: m.invoice_line_ids.sale_line_ids & picking_sale_lines
            )
        return credit_notes

    def _luumos_aftership_exchange_owes_money(self, picking_sale_lines=None):
        """Money wins over exchange progress.

        An exchange is an even swap, so normally nothing is owed and the
        Resolution column shows the replacement's progress. Two signals say
        otherwise, and either one flips the row back to the refund values:

        - AfterShip records an ``estimated_refund_total`` on the RMA — a
          contradiction with an even swap, the same one that stops
          `_luumos_aftership_maybe_resolve_exchange` from closing it.
        - A posted credit note attributable to this return already counts as
          refunded — someone refunded money in the sales channel, whatever
          the RMA said.

        The exchange credit note itself (tagged ``return``, raised at
        receipt) is NOT a signal: it exists on every received exchange and is
        offset by the replacement's invoice.
        """
        self.ensure_one()
        if self._luumos_aftership_expected_refund_total() > 0:
            return True
        return bool(self._luumos_aftership_refunded_credit_notes(
            picking_sale_lines=picking_sale_lines))

    def _luumos_aftership_exchange_progress(self):
        """Where the replacement of an exchange stands.

        Mirrors what `_luumos_aftership_maybe_resolve_exchange` waits for: cancelled
        deliveries are ignored, and the swap is only "Shipped" once every
        remaining replacement delivery is done.
        """
        self.ensure_one()
        deliveries = self.luumos_aftership_exchange_delivery_ids.filtered(
            lambda p: p.state != "cancel"
        )
        if not deliveries:
            return "exchange_to_build"
        if all(p.state == "done" for p in deliveries):
            return "exchange_shipped"
        if any(p.luumos_aftership_exchange_on_hold and p.state != "done"
               for p in deliveries):
            return "exchange_on_hold"
        return "exchange_ready"

    def _luumos_aftership_refund_controlling_points(self, picking_sale_lines=None):
        """Return True when both refund controlling points are satisfied.

        Only call it "Refunded" when both sides can be proven:

        (1) A POSTED credit note (out_refund) on the sale order whose
            external refund is proven
            (``_luumos_aftership_is_external_refund_proven``; a sales channel
            bridge may require its platform's own refund record).
        (2) An outbound refund payment reconciled to that credit note,
            state in_process/paid — money actually moved out.

        The payment itself does not need any channel-specific tag: refunds
        paid through an ordinary bank or cash journal must count too.

        The sale.order.line ``luumos_aftership_return_picking_id`` link is used
        when present (it disambiguates multiple returns per order) but is not
        a hard requirement: returns without it fall back to order-level
        credit-note matching.
        """
        self.ensure_one()
        # Wizard path: strict per-picking attribution is kept inside the
        # helper so one refunded return can't turn a sibling return green.
        credit_notes = self._luumos_aftership_refunded_credit_notes(
            picking_sale_lines=picking_sale_lines)
        if not credit_notes:
            return False
        # Perf: do not search account.payment over the NON-STORED
        # reconciled_invoice_ids field — Odoo resolves that through the
        # reconciliation tables on every call, which is slow on a list view.
        # The credit note's stored payment_state says the same thing:
        # in_payment/paid (or partial) only when an outbound payment is
        # reconciled against it. Same truth, one column read.
        return bool(credit_notes.filtered(
            lambda m: m.payment_state in ("in_payment", "partial", "paid")))

    @api.model
    def _luumos_aftership_returns_api_base(self):
        params = self.env["ir.config_parameter"].sudo()
        base = (params.get_param("aftership_connector_by_luumos.returns_api_base") or "").strip()
        return base or "https://api.aftership.com/returns/2026-01"

    @api.model
    def _luumos_aftership_returns_headers(self):
        api_key = (self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.api_key") or "").strip()
        if not api_key:
            raise UserError(_("Missing AfterShip API key in settings."))
        return {"as-api-key": api_key, "Content-Type": "application/json"}

    # ── inbound returns: webhook body ⇄ importer, one shared path ────────
    @api.model
    def _luumos_aftership_apply_return_submitted(self, return_data, raw_text="", log=None):
        """Create (or refresh) the Odoo return for ONE AfterShip return body.

        Shared by the returns webhook, the importer and the per-order sync
        action, so a shopper-filed return does not depend on an inbound HTTP
        call alone. The webhook URL is configured by hand in AfterShip and
        nothing in this module registers it; if it stops reaching this
        database, returns can still be fetched after the fact.

        Keyed on `luumos_aftership_return_id`, so re-applying a body already seen only
        refreshes the status — that idempotence is what makes the importer
        safe to re-run over an overlapping window.

        :param return_data: the `data` object of a `return.submitted` body, or
            the return object returned by ``GET /returns/{id}``.
        :param raw_text: verbatim body, stored on the picking for audit.
        :param log: ``log(level, message, status_code=None, picking=None)``.
            Defaults to the Python logger, so non-HTTP callers need none.
        :returns: ``(picking | False, created, note)``.
        """
        if log is None:
            def log(level, message, status_code=None, picking=None):
                _logger.info("AfterShip return: %s", message)

        if return_data.get("data"):
            return_data = return_data.get("data") or return_data
        return_id = return_data.get("id")
        if not return_id:
            log(
                level="warning",
                message="Return webhook missing return id (test payload?)",
                status_code=200,
            )
            return False, False, "missing return id"

        shipping_address = return_data.get("shipping_address") or {}
        country_region = shipping_address.get("country_region")
        if isinstance(country_region, dict):
            country_code = country_region.get("code") or country_region.get("name")
        else:
            country_code = country_region

        order_data = return_data.get("order") or {}
        order_id = (
            order_data.get("external_id")
            or order_data.get("order_name")
            or order_data.get("order_number")
            or order_data.get("id")
            or order_data.get("number")
            or order_data.get("name")
        )
        order_name = order_data.get("order_name", "")

        Picking = self.env["stock.picking"].sudo()
        picking = Picking.search([("luumos_aftership_return_id", "=", return_id)], limit=1)
        created = not picking

        created_at = return_data.get("created_at")
        created_dt = False
        if created_at:
            try:
                created_dt = parser.isoparse(created_at)
                if created_dt.tzinfo:
                    created_dt = created_dt.astimezone(pytz.UTC).replace(tzinfo=None)
            except Exception:
                created_dt = False

        if not picking:
            # Require a matched sale order to create SO lines
            order = self.env["sale.order"].sudo()._luumos_aftership_find_order_for_return(
                order_data, order_id, order_name)
            if not order:
                log(
                    level="warning",
                    message=f"Return webhook: no sale order found for order_id={order_id}",
                    status_code=200,
                )
                return False, False, "no sale order for order_id=%s" % order_id

            order_ref = order.name
            origin = f"Return of {order_ref}"

            # Resolve instance
            instance = False
            store_id = (return_data.get("store") or {}).get("id")
            if not store_id:
                store_id = ((order_data.get("store") or {}).get("external_id")
                            or (order_data.get("store") or {}).get("id"))
            if store_id:
                instance = self.env["luumos.aftership.connector"].sudo().search(
                    [("store_id", "=", store_id)], limit=1
                )

            # Build (product, qty) pairs from return items
            items = return_data.get("return_items") or return_data.get("items") or []
            Product = self.env["product.product"].sudo()
            product_qty_pairs = []
            # (returned_product, qty, replacement_product) for
            # items the shopper chose to exchange rather than refund.
            exchange_specs = []
            for item in items:
                product = False
                variant_id = item.get("product_variant_id") or item.get("external_variant_id")
                sku = item.get("sku")
                if variant_id:
                    product = Product.search([("luumos_aftership_variant_id", "=", str(variant_id))], limit=1)
                    if not product and str(variant_id).isdigit():
                        product = Product.search([("id", "=", int(variant_id))], limit=1)
                if not product and sku:
                    product = Product.search([("default_code", "=", sku)], limit=1)
                if not product:
                    log(
                        level="error",
                        message=f"Return item not matched to product (sku: {sku}, variant: {variant_id})",
                        status_code=200,
                    )
                    continue
                qty = (item.get("return_quantity")
                       or item.get("refund_quantity")
                       or item.get("intended_return_quantity")
                       or item.get("quantity")
                       or item.get("returnable_quantity")
                       or 1)
                return_reason = item.get('return_reason', "")
                product_qty_pairs.append((product, qty, return_reason))

                # `return.submitted` already carries the whole
                # exchange. Each returned item gets an inline
                # `exchange_variant` naming the replacement — variant id, sku,
                # and the price the shopper actually paid. The separate
                # `return.exchange.order.created` webhook is NOT needed for
                # this, and depending on the AfterShip configuration it may
                # never fire at all: with `exchange.charge_by` "other",
                # `exchange.order` is null on every exchange RMA, because
                # AfterShip cuts no exchange order and expects the merchant to
                # handle the swap.
                exchange_variant = item.get("exchange_variant") or {}
                if not exchange_variant:
                    continue
                ex_product = False
                ex_variant_id = exchange_variant.get("external_variant_id")
                ex_sku = exchange_variant.get("sku")
                if ex_variant_id:
                    ex_product = Product.search(
                        [("luumos_aftership_variant_id", "=", str(ex_variant_id))], limit=1
                    )
                    if not ex_product and str(ex_variant_id).isdigit():
                        ex_product = Product.search(
                            [("id", "=", int(ex_variant_id))], limit=1
                        )
                if not ex_product and ex_sku:
                    ex_product = Product.search([("default_code", "=", ex_sku)], limit=1)
                if not ex_product:
                    log(
                        level="error",
                        message=(
                            f"Exchange replacement not matched to product "
                            f"(sku: {ex_sku}, variant: {ex_variant_id})"
                        ),
                        status_code=200,
                    )
                    continue
                exchange_specs.append((product, qty, ex_product))

            # Create negative SO lines — Odoo auto-creates the return picking via procurement
            new_lines = order.with_context(luumos_aftership_return_own_picking=True).create_return_order_lines(product_qty_pairs) if product_qty_pairs else self.env["sale.order.line"].sudo()

            # Find the auto-created incoming return picking (one helper
            # shared with the wizard).
            picking = order._luumos_aftership_find_new_return_picking(new_lines)

            if not picking:
                log(
                    level="warning",
                    message="Return webhook: no auto-created picking found after SO line creation",
                    status_code=200,
                )
                return False, False, "no auto-created picking found"

            # Write AfterShip metadata onto the auto-created picking
            picking_write_vals = {
                "origin": origin,
                "luumos_aftership_return_id": return_id,
                "luumos_aftership_return_status": return_data.get("approval_status") or return_data.get("status"),
                "luumos_aftership_return_rma_number": return_data.get("rma_number"),
                "luumos_aftership_return_created_at": created_dt,
                "luumos_aftership_return_country": country_code or "",
                "luumos_aftership_return_order_ref": order_ref,
                "luumos_aftership_return_payload": raw_text,
            }
            if instance:
                picking_write_vals["luumos_aftership_return_instance_id"] = instance.id
            picking.write(picking_write_vals)

            # Link all new SO lines to this picking (used by credit note creation)
            if new_lines:
                new_lines.write({"luumos_aftership_return_picking_id": picking.id})

            # --- Exchange outcome ---------------------------------------------
            # Without this, an exchange RMA would be processed exactly like a
            # refund: incoming return picking plus negative SO lines, and no
            # replacement would ever ship.
            outcomes = return_data.get("outcomes") or []
            if exchange_specs and ("exchange" in outcomes or not outcomes):
                picking.luumos_aftership_is_exchange = True

                # The negative line create_return_order_lines just made carries
                # luumos_aftership_return_origin_line_id -> the original line the shopper is
                # swapping out of. That original line is where the paid price,
                # taxes and analytic distribution live.
                origin_by_product = {}
                for neg in new_lines:
                    if neg.product_uom_qty < 0 and neg.luumos_aftership_return_origin_line_id:
                        origin_by_product.setdefault(
                            neg.product_id.id, neg.luumos_aftership_return_origin_line_id
                        )

                specs = []
                for replaced_product, ex_qty, replacement_product in exchange_specs:
                    replaced_line = origin_by_product.get(replaced_product.id)
                    if not replaced_line:
                        # create_return_order_lines skipped this item (nothing
                        # returnable left on the order). Shipping a replacement
                        # for a return that was not booked would be a giveaway.
                        log(
                            level="warning",
                            message=(
                                f"Exchange skipped — no return line created for "
                                f"{replaced_product.default_code or replaced_product.id}"
                            ),
                            status_code=200,
                        )
                        continue
                    specs.append((replacement_product, ex_qty, replaced_line))

                # The replacement lines, the delivery lookup and
                # the hold live in one builder shared with the wizard. The
                # instance mode is passed explicitly so
                # this path reads the webhook's instance.
                instance_mode = (
                    instance and instance.luumos_aftership_exchange_release_mode
                ) or "on_receipt"
                exchange_lines, deliveries, _mode = picking._luumos_aftership_build_exchange(
                    specs, release_mode=instance_mode,
                )
                if exchange_lines:
                    if deliveries:
                        log(
                            level="info",
                            message=(
                                f"Exchange delivery created for {order_ref} "
                                f"(RMA {return_data.get('rma_number')}): "
                                f"{', '.join(deliveries.mapped('name'))} "
                                f"[release mode: {instance_mode}]"
                            ),
                            status_code=200,
                        )
                    else:
                        log(
                            level="warning",
                            message=(
                                f"Exchange lines created for {order_ref} but no "
                                f"outgoing delivery was generated — the "
                                f"replacement will not ship."
                            ),
                            status_code=200,
                        )

            # Create positive SO line for return shipping label cost
            cost_value = (return_data.get("cost_of_return") or {}).get("value") or {}
            cost_amount = float(cost_value.get("amount") or 0)
            # The fee is only booked when the shopper actually
            # bears it. On a refund AfterShip deducts it from the refund, so
            # the line is right. On an exchange there is no refund to deduct
            # from; without a checkout method AfterShip waives the fee (RMA
            # shows it struck through, checkout_total 0.00) and the line
            # would leave the credit note short of the exchange invoice by the
            # fee, with nobody collecting the difference. Exchanges therefore
            # ship back free, as in AfterShip. If a checkout method is
            # configured, checkout_total carries what was collected and the
            # line is booked.
            if picking.luumos_aftership_is_exchange and cost_amount > 0:
                checkout_value = (return_data.get("checkout_total") or {})
                try:
                    checkout_amount = float(checkout_value.get("amount") or 0)
                except (TypeError, ValueError, AttributeError):
                    checkout_amount = 0.0
                if checkout_amount + 0.005 < cost_amount:
                    log(
                        level="info",
                        message=(
                            f"Exchange RMA — cost of return {cost_amount:.2f} "
                            f"waived by AfterShip (checkout total "
                            f"{checkout_amount:.2f}); no fee line booked."
                        ),
                        picking=picking,
                        status_code=200,
                    )
                    cost_amount = 0.0
            if cost_amount > 0:
                fee_product = order._luumos_aftership_return_fee_product()
                if fee_product:
                    SaleLine = self.env["sale.order.line"].sudo()
                    max_seq = max((l.sequence for l in order.order_line), default=10) + 1
                    SaleLine.create({
                        "product_id": fee_product.id,
                        "order_id": order.id,
                        "product_uom_qty": 1,
                        "price_unit": cost_amount,
                        "luumos_aftership_return_picking_id": picking.id,
                        "sequence": max_seq,
                        # Never leave the tax to the default compute; see
                        # `_luumos_aftership_return_fee_taxes`.
                        "tax_ids": [(6, 0, picking._luumos_aftership_return_fee_taxes(
                            order, fee_product).ids)],
                    })
                else:
                    log(
                        level="info",
                        message=(
                            f"Return fee {cost_amount:.2f} not booked: no "
                            "Return Fee Product is set on the AfterShip "
                            "connector."
                        ),
                        picking=picking,
                        status_code=200,
                    )
            picking._luumos_aftership_after_return_registered(new_lines, cost_amount)

            # Optional auto-approve of freshly submitted portal
            # returns. Enqueued (NOT a synchronous AfterShip call) so the
            # webhook response stays fast and an AfterShip API hiccup lands
            # as a retryable luumos.aftership.return.data.queue line instead of a
            # webhook 500. The queue processor's approve branch also runs
            # action_assign afterwards, mirroring the manual Approve button.
            auto_approve = (self.env["ir.config_parameter"].sudo().get_param(
                "aftership_connector_by_luumos.returns_auto_approve", "False"
            ) or "").strip().lower() in ("true", "1", "yes", "on")
            if auto_approve:
                try:
                    picking.sudo()._luumos_aftership_enqueue_return_action("approve")
                    log(
                        level="info",
                        message="Return webhook: auto-approve enqueued "
                                "(returns_auto_approve enabled)",
                        picking=picking,
                        status_code=200,
                    )
                except Exception as exc:
                    log(
                        level="warning",
                        message="Return webhook: auto-approve enqueue "
                                "failed: %s" % exc,
                        picking=picking,
                        status_code=200,
                    )

        else:
            picking.write({
                "luumos_aftership_return_status": return_data.get("approval_status") or return_data.get("status"),
                "luumos_aftership_return_payload": raw_text,
            })

        log(level="info", message="Return webhook processed", picking=picking, status_code=200)
        return picking, created, "ok"

    def _luumos_aftership_return_fee_taxes(self, order, fee_product):
        """The tax the return-fee line must carry — one, price-INCLUDED.

        AfterShip's `cost_of_return` is gross: it is what the shopper is
        charged, and the credit note deducts exactly that from the refund. So
        the line has to end up with a price-included tax, or the deduction is
        bigger than what the shopper paid.

        Letting Odoo compute the tax is not enough. A fiscal position (for
        example an OSS one) may carry TWO rows for the same source tax,
        mapping it to both a price-included and a price-excluded variant of
        the destination tax. `map_tax` then returns both, the excluded one
        adds VAT on top of a gross amount, and the shopper is refunded short
        by that VAT. Picking the price-included tax here keeps the line right
        whatever the fiscal position holds.

        Positions that map the fee to a tax-excluded tax on purpose — the
        0% of `Import/Export` — keep it: the filter only applies when a
        price-included tax is actually among the mapped ones.
        """
        self.ensure_one()
        taxes = fee_product.taxes_id.filtered(
            lambda t: not t.company_id or t.company_id == order.company_id)
        if order.fiscal_position_id:
            taxes = order.fiscal_position_id.map_tax(taxes)
        included = taxes.filtered("price_include")
        return (included or taxes)[:1]

    # ── inbound returns: the pull path ───────────────────────────────────
    @api.model
    def _luumos_aftership_import_returns(self, date_from=None, date_to=None,
                                  order_name=None, page_size=50,
                                  max_pages=40, log=None):
        """Fetch returns from AfterShip and apply any this database is missing.

        The reconcile half of the webhook. `GET /returns` is polled over a
        created-at window and every RMA with no `stock.picking` of its own is
        run through :meth:`_luumos_aftership_apply_return_submitted` — the exact code
        path the webhook uses, so an imported return is indistinguishable from
        a delivered one.

        AfterShip does not resend a webhook once its endpoint is fixed, so
        without this a delivery gap is permanent and silent. Idempotent by
        `luumos_aftership_return_id`: already-present RMAs are counted and skipped,
        which makes overlapping windows (and a re-run after a partial failure)
        safe.

        The list rows are summaries — `return_items` carries no
        `exchange_variant`, and `cost_of_return` is absent — so each candidate
        is re-fetched individually before it is applied. Skipped RMAs cost no
        extra call.

        :param order_name: restrict to one order (the per-order Action menu
            entry). AfterShip filters this server-side, and the created-at
            window is dropped so an old order still resolves.
        :returns: dict of counts — scanned / imported / skipped / failed.
        """
        if log is None:
            def log(level, message, status_code=None, picking=None):
                _logger.info("AfterShip return import: %s", message)

        if date_from and not isinstance(date_from, str):
            date_from = fields.Datetime.to_string(date_from)
        if date_to and not isinstance(date_to, str):
            date_to = fields.Datetime.to_string(date_to)
        if not date_from and not order_name:
            date_from = fields.Datetime.to_string(
                fields.Datetime.now() - timedelta(days=7))

        def _iso(value):
            if not value:
                return None
            dt = fields.Datetime.to_datetime(value)
            return dt.replace(tzinfo=pytz.UTC).isoformat().replace("+00:00", "Z")

        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        ExecLog = self.env["luumos.aftership.execution.log"]
        Picking = self.env["stock.picking"].sudo()

        counts = {"scanned": 0, "imported": 0, "skipped": 0, "failed": 0}
        page = 1
        while page <= max_pages:
            params = {"page": page, "limit": page_size}
            if order_name:
                params["order_name"] = order_name
            if _iso(date_from):
                params["created_at_min"] = _iso(date_from)
            if _iso(date_to):
                params["created_at_max"] = _iso(date_to)
            try:
                response = ExecLog._http_call(
                    "GET", f"{base}/returns", headers=headers,
                    params=params, timeout=60,
                )
            except Exception as exc:
                log(level="error", status_code=0,
                    message=f"Return import: list call failed on page {page}: {exc}")
                counts["failed"] += 1
                break
            if response.status_code >= 400:
                log(level="error", status_code=response.status_code,
                    message=(f"Return import: list call returned "
                             f"{response.status_code} on page {page}: "
                             f"{(response.text or '')[:300]}"))
                counts["failed"] += 1
                break
            try:
                body = response.json() or {}
            except ValueError:
                log(level="error", status_code=response.status_code,
                    message=f"Return import: non-JSON list body on page {page}")
                counts["failed"] += 1
                break

            rows = self._luumos_aftership_unwrap_returns(body)
            if not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                counts["scanned"] += 1
                return_id = row.get("id")
                rma = row.get("rma_number") or return_id
                if not return_id:
                    continue
                if Picking.search_count([("luumos_aftership_return_id", "=", return_id)]):
                    counts["skipped"] += 1
                    continue
                detail, error = self._luumos_aftership_fetch_return_detail(return_id)
                if error:
                    counts["failed"] += 1
                    log(level="error", status_code=0,
                        message=f"Return import: could not fetch RMA {rma}: {error}")
                    continue
                try:
                    picking, created, note = self._luumos_aftership_apply_return_submitted(
                        detail, raw_text=json.dumps(detail), log=log,
                    )
                except Exception as exc:
                    # One malformed RMA must not strand the rest of the window.
                    counts["failed"] += 1
                    _logger.exception("AfterShip return import failed for %s", rma)
                    log(level="error", status_code=0,
                        message=f"Return import: applying RMA {rma} failed: {exc}")
                    continue
                if picking and created:
                    counts["imported"] += 1
                    log(level="info", status_code=200, picking=picking,
                        message=(f"Return import: created {picking.name} from "
                                 f"RMA {rma} (missed by webhook)"))
                elif picking:
                    counts["skipped"] += 1
                else:
                    counts["failed"] += 1
                    log(level="warning", status_code=200,
                        message=f"Return import: RMA {rma} not applied — {note}")
            if len(rows) < page_size:
                break
            page += 1

        scope = order_name or "%s → %s" % (date_from, date_to or "now")
        log(level="info", status_code=200,
            message=(
                "Return import finished for {scope}: {scanned} scanned, "
                "{imported} imported, {skipped} already present, "
                "{failed} failed".format(scope=scope, **counts)
            ))
        return counts

    @api.model
    def _luumos_aftership_unwrap_returns(self, body):
        """Pull the list of returns out of an AfterShip list envelope.

        AfterShip wraps payloads as ``{"meta": …, "data": …}``, but the key
        holding the array has moved between Returns API versions. Accept the
        known shapes rather than pin one and break on the next bump.
        """
        if isinstance(body, list):
            return body
        data = body.get("data") if isinstance(body, dict) else None
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            for key in ("returns", "return_list", "items", "records", "list"):
                rows = data.get(key)
                if isinstance(rows, list):
                    return rows
        return []

    @api.model
    def _luumos_aftership_fetch_return_detail(self, return_id):
        """``GET /returns/{id}`` → the full return object, or (None, error)."""
        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call(
                "GET", f"{base}/returns/{return_id}", headers=headers, timeout=30,
            )
        except Exception as exc:
            return None, str(exc)
        if response.status_code >= 400:
            return None, "HTTP %s: %s" % (response.status_code,
                                          (response.text or "")[:300])
        try:
            body = response.json() or {}
        except ValueError:
            return None, "non-JSON body"
        detail = body.get("data") if isinstance(body, dict) else None
        if isinstance(detail, dict) and detail.get("data"):
            detail = detail.get("data")
        return (detail or body), None

    @api.model
    def _luumos_aftership_cron_import_returns(self):
        """Cron entry: reconcile the last 7 days of returns.

        Ships INACTIVE and in its own `noupdate` block, so enabling it is a
        deliberate per-database decision that an upgrade will not undo.
        """
        def log(level, message, status_code=None, picking=None):
            self.env["luumos.aftership.log"].sudo().create({
                "level": level,
                "operation": "return_import",
                "picking_id": picking.id if picking else False,
                "http_method": "GET",
                "url": "/returns",
                "status_code": status_code or 0,
                "message": message,
            })
        return self._luumos_aftership_import_returns(log=log)

    @api.model
    def _luumos_aftership_returns_notify_customer(self):
        """Read the admin toggle for AfterShip customer-facing return emails.

        Defaults to False (no notification) so a fresh install / new param does
        not double-message the customer when notifications come from another
        system. Admin can opt back in via Settings → AfterShip → AfterShip Returns.
        """
        raw = (self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.returns_notify_customer", "False"
        ) or "").strip().lower()
        return raw in ("true", "1", "yes", "on")

    @api.model
    def _luumos_aftership_country_id_from_code(self, code):
        if not code:
            return False
        code = code.strip().upper()
        Country = self.env["res.country"].sudo()
        country = Country.search([("code", "=ilike", code)], limit=1)
        if country:
            return country
        if pycountry and len(code) == 3:
            try:
                match = pycountry.countries.get(alpha_3=code)
                if match and match.alpha_2:
                    country = Country.search([("code", "=ilike", match.alpha_2)], limit=1)
                    if country:
                        return country
            except Exception:
                pass
        return False

    @api.model
    def _luumos_aftership_return_picking_type(self, country_code, instance=False):
        if not instance:
            raise UserError(_("AfterShip instance not found for return."))
        return instance._luumos_aftership_return_picking_type_for_country(country_code)

    def _luumos_aftership_approve_should_generate_label(self):
        """Ask AfterShip to create the prepaid label at approval, when the
        routing rule says the merchant provides one.

        A hardcoded False is harmless while every routing rule is
        `customer_courier`, but once a rule provides a merchant label (e.g. an
        automatic carrier return label), an approve call sending False tells
        AfterShip not to create it, and the RMA sits at "No prepaid label"
        with no error.

        The flag means "execute label creation according to the default
        configuration" (AfterShip API reference, approve-a-return), so it is
        only sent True for the label methods and stays False for
        `customer_courier` and everything unknown.

        The stored payload is the whole API envelope — the return object sits
        under `data` — so `return_method` is read through
        `_luumos_aftership_return_data()` like every other reader.
        """
        self.ensure_one()
        method = self._luumos_aftership_return_data().get("return_method") or {}
        if not isinstance(method, dict):
            return False
        return (method.get("type") or "") in ("retailer_label", "return_care_label")

    def _luumos_aftership_api_approve_return(self):
        """Call AfterShip approve API. Returns (ok, message, status)."""
        self.ensure_one()
        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns/{self.luumos_aftership_return_id}/approve"
        payload = {
            "notify_customer": self._luumos_aftership_returns_notify_customer(),
            "generate_label": self._luumos_aftership_approve_should_generate_label(),
        }
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            return False, str(exc), None
        try:
            data = response.json() or {}
        except ValueError:
            data = {}
        if response.status_code >= 400:
            return False, _("AfterShip error %s: %s") % (response.status_code, response.text), None
        return_data = data.get("data") or {}
        status = return_data.get("approval_status") or return_data.get("status") or "approved"
        return True, None, status

    def _luumos_aftership_api_fetch_return(self):
        """Read a return back from AfterShip. Returns (ok, message, status).

        Without a read, the connector would only learn a status as a side
        effect of its own approve / receive / resolve calls (and the returns
        webhook subscription may deliver `return.submitted` only). Any status
        change made on AfterShip's side would be invisible here, and the
        local mirror would silently drift — e.g. pickings stuck on "received"
        whose returns AfterShip has long since resolved.

        It is deliberately side-effect free: it returns what AfterShip says
        and lets the caller decide what to store.
        """
        self.ensure_one()
        if not self.luumos_aftership_return_id:
            return False, _("Missing AfterShip return ID."), None
        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns/{self.luumos_aftership_return_id}"
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call(
                "GET", url, headers=headers, timeout=30,
            )
        except Exception as exc:
            return False, str(exc), None
        if response.status_code >= 400:
            return False, _("AfterShip fetch error %s: %s") % (
                response.status_code, response.text,
            ), None
        try:
            data = response.json() or {}
        except ValueError:
            return False, _("AfterShip fetch returned a non-JSON body."), None
        return_data = data.get("data") or {}
        status = return_data.get("approval_status") or return_data.get("status")
        return True, None, luumos_aftership_normalise_return_status(status)

    def _luumos_aftership_api_resolve_return(self):
        """Call AfterShip resolve API to close the return.

        AfterShip's return lifecycle ends with a "resolve" step
        that sets ``approval_status`` to ``done`` — displayed as "Resolved".
        It is triggered once the refund is recorded on the credit note (its
        external refund reference is set), to also tell AfterShip.

        resolve is **outcome-neutral**: the endpoint moves no money
        — see the body note below — it only advances the RMA to its terminal
        state. "Refunded" is simply how the portal renders a resolved return
        whose outcome was a refund. An exchange resolves through exactly the
        same call and is closed by
        ``stock.picking._luumos_aftership_maybe_resolve_exchange``.

        Endpoint: ``POST {base}/returns/{return_id}/resolve`` on the
        AfterShip Returns API. Per the API reference the body is a
        SINGLE field: ``notify_customer`` (boolean). AfterShip does not
        accept refund amount / external refund id / resolution kind on
        this endpoint — the resolve action just transitions the return
        record's status; refund amount tracking lives in Odoo (credit
        note + external refund reference) and is not synced back.

        Returns (ok, message, status). Same tuple shape as the sibling
        approve/refuse/receive-items methods.
        """
        self.ensure_one()
        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns/{self.luumos_aftership_return_id}/resolve"
        payload = {
            "notify_customer": self._luumos_aftership_returns_notify_customer(),
        }
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call(
                "POST", url, json=payload, headers=headers, timeout=30,
            )
        except Exception as exc:
            return False, str(exc), None
        try:
            data = response.json() or {}
        except ValueError:
            data = {}
        if response.status_code == 409:
            # Already in a terminal state on AfterShip's side — the desired end
            # state holds, so this is success. Do not return a hardcoded
            # status (AfterShip does not use "refunded"); read the real status
            # back instead — a 409 is precisely the signal that the local
            # mirror is stale, so it is the right moment to re-sync it. If the
            # read fails, return None: the queue line then leaves the existing
            # value untouched rather than inventing one.
            ok, _message, status = self._luumos_aftership_api_fetch_return()
            return True, None, status if ok else None
        if response.status_code >= 400:
            return False, _("AfterShip resolve error %s: %s") % (
                response.status_code, response.text,
            ), None
        return_data = data.get("data") or {}
        status = (
            return_data.get("approval_status")
            or return_data.get("status")
        )
        # No status in the body: ask AfterShip rather than guessing.
        if not status:
            ok, _message, fetched = self._luumos_aftership_api_fetch_return()
            status = fetched if ok else None
        return True, None, luumos_aftership_normalise_return_status(status)

    def _luumos_aftership_api_refuse_return(self, reject_reason=None):
        """Call AfterShip reject API. Returns (ok, message, status)."""
        self.ensure_one()
        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns/{self.luumos_aftership_return_id}/reject"
        payload = {
            "notify_customer": self._luumos_aftership_returns_notify_customer(),
            "reject_reason": reject_reason or "Return refused by warehouse.",
        }
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            return False, str(exc), None
        try:
            data = response.json() or {}
        except ValueError:
            data = {}
        if response.status_code == 409:
            # Already in terminal state — treat as success
            return True, None, "rejected"
        if response.status_code >= 400:
            return False, _("AfterShip error %s: %s") % (response.status_code, response.text), None
        return_data = data.get("data") or {}
        status = return_data.get("approval_status") or return_data.get("status") or "rejected"
        return True, None, status

    def _luumos_aftership_enqueue_return_action(self, action, reject_reason=None):
        """Enqueue an approve or refuse action for async processing by the cron."""
        self.ensure_one()
        if not self.luumos_aftership_return_id:
            raise UserError(_("Missing AfterShip return ID."))
        now = fields.Datetime.now()
        queue = self.env["luumos.aftership.return.data.queue"].create({
            "name": f"Return {action.capitalize()} {now:%Y-%m-%d %H:%M:%S}",
            "state": "draft",
        })
        self.env["luumos.aftership.return.data.queue.line"].create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_picking_id": self.id,
            "luumos_aftership_action": action,
            "reject_reason": reject_reason,
        })

    def action_luumos_aftership_approve_return(self):
        self.ensure_one()
        if not self.luumos_aftership_return_id:
            raise UserError(_("Missing AfterShip return ID."))
        ok, message, status = self._luumos_aftership_api_approve_return()
        if not ok:
            raise UserError(message or _("Failed to approve return in AfterShip."))
        if status:
            self.luumos_aftership_return_status = status
        # Bump last-sync timestamp on every successful sync
        # touchpoint so the Returns list "Last Sync" column reflects the
        # most recent AfterShip interaction, not just the initial POST.
        self.luumos_aftership_return_last_sync_date = fields.Datetime.now()
        if self.state in ("confirmed", "waiting", "partially_available"):
            self.action_assign()
        return True

    def action_luumos_aftership_refuse_return(self):
        self.ensure_one()
        if not self.luumos_aftership_return_id:
            raise UserError(_("Missing AfterShip return ID."))
        ok, message, status = self._luumos_aftership_api_refuse_return()
        if not ok:
            raise UserError(message or _("Failed to refuse return in AfterShip."))
        if status:
            self.luumos_aftership_return_status = status
        self.luumos_aftership_return_last_sync_date = fields.Datetime.now()
        if self.state not in ("done", "cancel"):
            self.action_cancel()
        return_so_lines = self.env["sale.order.line"].search([
            ("luumos_aftership_return_picking_id", "=", self.id),
        ])
        if return_so_lines:
            return_so_lines.unlink()
        # AfterShip has already refused the return: a failing follow-up must
        # not undo the local side, so it is reported instead of raised.
        try:
            with self.env.cr.savepoint():
                self._luumos_aftership_after_return_refused()
        except Exception as exc:
            _logger.exception(
                "AfterShip: follow-up after refusing return %s failed.", self.name)
            self.message_post(body=_(
                "The return was refused in AfterShip, but the follow-up sync "
                "failed: %s"
            ) % exc)

    def _luumos_aftership_after_return_refused(self):
        """Extension point: the return was refused in AfterShip.

        Called after AfterShip refused the return, the picking was cancelled
        and its negative sale order lines were removed. Override it to cancel
        the return on a sales channel as well. The default does nothing.
        """
        self.ensure_one()

    def _luumos_aftership_api_receive_items(self):
        """Call AfterShip receive-items API. Returns (ok, message, status)."""
        self.ensure_one()
        return_data = self._luumos_aftership_return_data()
        if not return_data:
            return False, _("Missing return payload data."), None

        items_payload = self._luumos_aftership_receive_items_payload(return_data)
        if not items_payload:
            return False, _("No items to receive."), None

        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns/{self.luumos_aftership_return_id}/receive-items"
        payload = {"items": items_payload, "notify_customer": self._luumos_aftership_returns_notify_customer()}

        try:
            response = self.env["luumos.aftership.execution.log"]._http_call("POST", url, json=payload, headers=headers, timeout=30)
        except Exception as exc:
            self._luumos_aftership_log(
                level="error",
                operation="return_receive_items",
                message=str(exc),
                request_payload=json.dumps(payload),
                http_method="POST",
                url=url,
            )
            return False, str(exc), None

        if response.status_code >= 400:
            self._luumos_aftership_log(
                level="error",
                operation="return_receive_items",
                message=f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
                request_payload=json.dumps(payload),
                response_body=response.text,
                http_method="POST",
                url=url,
            )
            return False, f"HTTP {response.status_code}: {response.text}", None

        self._luumos_aftership_log(
            level="info",
            operation="return_receive_items",
            message="Return items received in AfterShip.",
            status_code=response.status_code,
            request_payload=json.dumps(payload),
            response_body=response.text,
            http_method="POST",
            url=url,
        )
        return True, "", "received"

    def _luumos_aftership_receive_return_items(self):
        """Enqueue the AfterShip receive-items call for a validated return.

        This must not require the LOCAL mirror to read exactly `approved`:
        that mirror goes stale whenever a return is approved on AfterShip's
        side, and a physically received parcel would then never be reported
        to AfterShip, with no error, no log line and no chatter note.

        The status decision lives in the queue worker, which asks AfterShip
        for the real status first. Here we only decide whether this picking is
        a candidate at all, deliberately WITHOUT any HTTP call: this runs
        inside `button_validate`, and a slow or failing AfterShip must never
        delay or break a warehouse validation.
        """
        self.ensure_one()
        if not self.luumos_aftership_return_id:
            return
        if self.picking_type_code != "incoming" or self.state != "done":
            return
        self._luumos_aftership_enqueue_return_action("receive")

    def _luumos_aftership_returns_auto_approve(self):
        """Read the admin toggle for auto-approving submitted returns."""
        raw = (self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.returns_auto_approve", "False"
        ) or "").strip().lower()
        return raw in ("true", "1", "yes", "on")

    def _luumos_aftership_log_return_event(self, message, level="info"):
        """Record a return-sync decision on both the AfterShip log and chatter.

        The point of this method is that nothing about receive-items is
        ever silent. `operation` is the already-mapped
        `return_receive_items` so the Alerts page's Return channel governs
        whether a warning also emails/pings — an unmapped operation would
        bypass that toggle (fail-open) and spam.
        """
        self.ensure_one()
        Log = self.env["luumos.aftership.log"].sudo()
        # Deduplicate, exactly like the returns webhook does. A queue line that
        # fails is retried by the cron, and `warning` level triggers the alert
        # email + Discuss ping — so without this an unreadable return would
        # mail the administrator on every tick. Same picking + same message =
        # say it once.
        try:
            if Log.search_count([
                ("picking_id", "=", self.id),
                ("operation", "=", "return_receive_items"),
                ("level", "=", level),
                ("message", "=", message),
            ]):
                return
        except Exception:
            _logger.exception(
                "AfterShip: return-log dedup check failed for %s.", self.name,
            )
        try:
            Log.create({
                "level": level,
                "operation": "return_receive_items",
                "picking_id": self.id,
                "message": message,
            })
        except Exception:
            _logger.exception(
                "AfterShip: could not write return log for %s: %s", self.name, message,
            )
        try:
            self.message_post(body=message)
        except Exception:
            _logger.exception(
                "AfterShip: could not post return chatter note on %s.", self.name,
            )

    def _luumos_aftership_receive_items_checked(self):
        """Ask AfterShip for the real status, then decide about receive-items.

        Returns the same (ok, message, status) tuple as the sibling
        API helpers so the queue worker handles it identically. Runs inside the
        queue worker's own cursor, so a slow or failing read costs this one
        line and nothing else.
        """
        self.ensure_one()
        # The parcel is on its way back by the time we get here,
        # so this is the point where AfterShip is most likely to have the
        # customer's tracking. Harvest it before deciding about receive-items;
        # a failure here must never block the receive itself.
        try:
            self._luumos_aftership_sync_return_shipment()
        except Exception:
            _logger.exception(
                "Return shipment sync failed on %s — continuing with receive.",
                self.name)
        ok, message, remote_status = self._luumos_aftership_api_fetch_return()

        if not ok:
            # Could not read AfterShip. Fall back to the conservative rule
            # — proceed only if the local mirror says approved — but never skip
            # in silence.
            local = (self.luumos_aftership_return_status or "").lower()
            if local == "approved":
                return self._luumos_aftership_api_receive_items()
            self._luumos_aftership_log_return_event(
                _("Receive-items NOT sent: could not read the return from "
                  "AfterShip (%(error)s) and the local status is '%(local)s', "
                  "not 'approved'. The queue will retry.") % {
                    "error": message or _("unknown error"),
                    "local": local or _("empty"),
                },
                level="warning",
            )
            return False, message or _("AfterShip status read failed."), None

        status = (remote_status or "").lower()

        if status == "approved":
            return self._luumos_aftership_api_receive_items()

        if status in AFTERSHIP_RECEIVED_OR_LATER_STATUSES:
            # Nothing to send — and the fetched status repairs a stale mirror.
            self._luumos_aftership_log_return_event(
                _("Receive-items not needed: AfterShip already has this return "
                  "at '%s'. Local status refreshed from AfterShip.") % status,
            )
            return True, None, remote_status

        if status == "submitted":
            if self._luumos_aftership_returns_auto_approve():
                ok, message, _status = self._luumos_aftership_api_approve_return()
                if not ok:
                    self._luumos_aftership_log_return_event(
                        _("Receive-items NOT sent: the return was still "
                          "'submitted' and auto-approve failed (%s).")
                        % (message or _("unknown error")),
                        level="warning",
                    )
                    return False, message or _("AfterShip approve failed."), None
                return self._luumos_aftership_api_receive_items()
            self._luumos_aftership_log_return_event(
                _("Receive-items NOT sent: AfterShip still has this return as "
                  "'submitted' and auto-approve is off. Approve it first, then "
                  "reprocess this queue line."),
                level="warning",
            )
            return False, _("Return is still submitted in AfterShip."), remote_status

        if status in AFTERSHIP_DEAD_RETURN_STATUSES:
            # The goods came back on a return AfterShip considers dead. Not a
            # retryable sync error — a human needs to look at it.
            self._luumos_aftership_log_return_event(
                _("Receive-items NOT sent: AfterShip has this return as "
                  "'%s', so it can never be received. The goods were booked "
                  "into stock in Odoo — please reconcile manually.") % status,
                level="warning",
            )
            return True, None, remote_status

        self._luumos_aftership_log_return_event(
            _("Receive-items NOT sent: unexpected AfterShip status '%s'. "
              "Local status refreshed; no call was made.") % (status or _("empty")),
            level="warning",
        )
        return True, None, remote_status

    def _luumos_aftership_return_shipment_from_payload(self, return_data):
        """Pull the customer's return shipment out of a return payload.

        The `Return` object carries `shipments[]` (see the AfterShip Returns
        API reference), each with `tracking_number`, `slug` and
        `tracking_status`. It is typically EMPTY at `return.submitted` (e.g.
        `"shipments":[],"shipping_status":""` with
        `return_method.type = customer_courier`): the customer adds the
        tracking in a second step, so it is only populated on a later read.

        Returns (slug, tracking_number, tracking_status), any of which may be
        empty. Takes the first shipment that actually carries a number.
        """
        shipments = (return_data or {}).get("shipments") or []
        if not isinstance(shipments, list):
            return "", "", ""
        for shipment in shipments:
            if not isinstance(shipment, dict):
                continue
            tracking_number = (shipment.get("tracking_number") or "").strip()
            if not tracking_number:
                continue
            return (
                (shipment.get("slug") or "").strip(),
                tracking_number,
                (shipment.get("tracking_status") or "").strip(),
            )
        return "", "", ""

    def _luumos_aftership_carrier_for_slug(self, slug):
        """Map an AfterShip courier slug onto a delivery.carrier.

        The carrier is the Odoo `delivery.carrier` as mapped on the delivery
        method — and when the slug maps to nothing this must NOT fail
        silently, because the point is scanning the label on arrival.
        """
        if not slug:
            return self.env["delivery.carrier"]
        Carrier = self.env["delivery.carrier"]
        carrier = Carrier.search([("luumos_aftership_slug", "=ilike", slug)], limit=1)
        if carrier:
            return carrier
        # AfterShip may name the courier of a label it generated by
        # the base slug (e.g. `dhl-germany`) while the carriers in Odoo are
        # mapped on the API variant (e.g. `dhl-germany-api`), so the exact
        # match finds nothing. Fall back to the slug as a prefix; with
        # several carriers on one slug the first by carrier sequence wins,
        # and setting the bare slug on the intended carrier makes it an exact
        # hit again.
        return Carrier.search(
            [("luumos_aftership_slug", "=ilike", slug + "-%")], limit=1)

    def _luumos_aftership_stamp_return_shipment(self, return_data):
        """Store the return's carrier + tracking on the picking.

        Writes the standard `carrier_id` / `carrier_tracking_ref` rather than
        new fields, so the return transfer looks like any other shipment and
        the number is where staff and a future label scan already expect it.

        Never overwrites a tracking number the transfer already holds — a
        human or the shop's own return label wins over a later portal edit.
        Returns True when something was written.
        """
        self.ensure_one()
        slug, tracking_number, tracking_status = \
            self._luumos_aftership_return_shipment_from_payload(return_data)
        if not tracking_number:
            return False
        vals = {}
        if not self.carrier_tracking_ref:
            vals["carrier_tracking_ref"] = tracking_number
        elif self.carrier_tracking_ref.strip() != tracking_number:
            self._luumos_aftership_log_return_event(
                _("AfterShip reports return tracking %(remote)s but this "
                  "transfer already carries %(local)s — keeping the existing "
                  "one.") % {
                    "remote": tracking_number, "local": self.carrier_tracking_ref},
                level="warning",
            )
            return False
        if not self.carrier_id:
            carrier = self._luumos_aftership_carrier_for_slug(slug)
            if carrier:
                vals["carrier_id"] = carrier.id
            else:
                # NOT a warning. A shop typically does not add carriers for
                # couriers it does not ship with, and customers return via
                # whatever courier they like — so an unmapped slug is
                # expected and not actionable. At `warning` it would alert
                # (luumos.aftership.log escalates error + warning), which trains
                # people to ignore alerts. The tracking number is still
                # stored, and the row is still there for anyone who looks.
                self._luumos_aftership_log_return_event(
                    _("Return tracking %(tracking)s stored. AfterShip's courier "
                      "slug '%(slug)s' has no matching delivery method in Odoo, "
                      "so the carrier field stays empty — expected for couriers "
                      "the shop does not ship with.") % {
                        "tracking": tracking_number, "slug": slug or _("empty")},
                )
                self._luumos_aftership_log(
                    level="info",
                    operation="return_shipment",
                    message="Unmapped AfterShip courier slug '%s' on return %s "
                            "(tracking stored, carrier left empty)."
                            % (slug, self.name),
                )
        if not vals:
            return False
        self.write(vals)
        self._luumos_aftership_log_return_event(
            _("Return shipment from AfterShip: tracking %(tracking)s, courier "
              "'%(slug)s'%(status)s.") % {
                "tracking": tracking_number,
                "slug": slug or _("unknown"),
                "status": _(", status %s") % tracking_status if tracking_status else "",
            },
        )
        return True

    def _luumos_aftership_own_return_label(self):
        """Extension point: a return label the shop supplied itself.

        Return ``(tracking_number, carrier)`` (carrier: a ``delivery.carrier``
        record or False) when the return parcel travels on a label the shop
        or its warehouse generated, else ``(False, False)``. Override it in a
        warehouse (3PL) integration that prints return labels. The default
        has no label.
        """
        self.ensure_one()
        return False, False

    def _luumos_aftership_apply_own_return_label(self):
        """Carry the shop's own return label onto the return.

        When the shop supplied the label, its carrier and tracking are known
        before the parcel moves, so this wins over anything the customer
        later types into the AfterShip portal. Runs first for exactly that
        reason: `_luumos_aftership_stamp_return_shipment` never overwrites a number
        already present, so precedence falls out of the ordering.
        """
        self.ensure_one()
        if self.carrier_tracking_ref:
            return False
        tracking, carrier = self._luumos_aftership_own_return_label()
        if not tracking:
            return False
        vals = {"carrier_tracking_ref": tracking}
        if carrier and not self.carrier_id:
            vals["carrier_id"] = carrier.id
        self.write(vals)
        self._luumos_aftership_log_return_event(
            _("Return label supplied by the shop: tracking %(tracking)s%(carrier)s.") % {
                "tracking": tracking,
                "carrier": _(", carrier %s") % carrier.display_name
                if carrier else "",
            },
        )
        return True

    def _luumos_aftership_sync_return_shipment(self):
        """Read the return back and stamp its carrier + tracking.

        Reuses the GET the connector already makes rather than relying on a
        webhook alone, so the tracking is picked up even when the return
        shipment webhooks are not subscribed or not delivered.
        """
        self.ensure_one()
        # The shop's own return label first: its carrier and tracking are
        # authoritative and already known locally — no API call needed, and
        # it wins over a later portal entry.
        own_label = self._luumos_aftership_apply_own_return_label()
        if own_label and self.carrier_id:
            return True
        if not self.luumos_aftership_return_id:
            return own_label
        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns/{self.luumos_aftership_return_id}"
        try:
            response = self.env["luumos.aftership.execution.log"]._http_call(
                "GET", url, headers=headers, timeout=30)
            if response.status_code >= 400:
                return False
            return_data = (response.json() or {}).get("data") or {}
        except Exception:
            _logger.exception(
                "Return shipment sync: could not read return for %s.", self.name)
            return False
        return self._luumos_aftership_stamp_return_shipment(return_data)

    def _luumos_aftership_approve_checked(self):
        """Ask AfterShip for the real status, then decide about approve.

        Deciding from Odoo-side state alone can send rejected /approve calls
        over and over on a return that AfterShip has long moved to
        `received`, then `done`. The retry caps stop such a loop from running
        forever and the status webhooks keep the mirror fresher, but neither
        prevents the first wrong call — only reading before acting does.

        Same shape and the same (ok, message, status) contract as
        `_luumos_aftership_receive_items_checked`, so the queue worker handles it
        identically and a slow read costs this one line and nothing else.
        """
        self.ensure_one()
        ok, message, remote_status = self._luumos_aftership_api_fetch_return()

        if not ok:
            # Could not read AfterShip. Fall back to the conservative rule
            # — approve only while the local mirror still says the return has
            # not moved past submitted — but never skip in silence.
            local = (self.luumos_aftership_return_status or "").lower()
            if local in ("", "submitted"):
                return self._luumos_aftership_api_approve_return()
            self._luumos_aftership_log_return_event(
                _("Approve NOT sent: could not read the return from AfterShip "
                  "(%(error)s) and the local status is already '%(local)s', "
                  "past 'submitted'. The queue will retry.") % {
                    "error": message or _("unknown error"),
                    "local": local,
                },
                level="warning",
            )
            return False, message or _("AfterShip status read failed."), None

        status = (remote_status or "").lower()

        if status in ("", "submitted"):
            return self._luumos_aftership_api_approve_return()

        if status == "approved" or status in AFTERSHIP_RECEIVED_OR_LATER_STATUSES:
            # Nothing to send — and the fetched status repairs a stale mirror.
            self._luumos_aftership_log_return_event(
                _("Approve not needed: AfterShip already has this return at "
                  "'%s'. Local status refreshed from AfterShip.") % status,
            )
            return True, None, remote_status

        if status in AFTERSHIP_DEAD_RETURN_STATUSES:
            # Approving a rejected / cancelled return is impossible; retrying
            # it would only loop.
            self._luumos_aftership_log_return_event(
                _("Approve NOT sent: AfterShip has this return as '%s', so it "
                  "can never be approved. Local status refreshed; a human "
                  "needs to look at it.") % status,
                level="warning",
            )
            return True, None, remote_status

        self._luumos_aftership_log_return_event(
            _("Approve NOT sent: unexpected AfterShip status '%s'. Local "
              "status refreshed; no call was made.") % status,
            level="warning",
        )
        return True, None, remote_status

    def _luumos_aftership_create_return_credit_note(self):
        """Create the credit note for a validated return picking.

        Not gated on `luumos_aftership_return_id`: a credit note is an Odoo
        accounting concern and has nothing to do with AfterShip, and the
        return wizard also works on orders that were never synced there (POS
        / pickingless / marketplace). With such a gate, stock would come back
        with no credit note and the customer would never be refunded.

        Gate on being a return picking linked to a sale order instead. The
        AfterShip resolve enqueue is still gated on the AfterShip id.
        """
        self.ensure_one()
        if self.picking_type_code != "incoming" or self.state != "done":
            return

        # An exchange raises TWO documents, not one netted-to-zero invoice
        # and not nothing. This credit note covers the returned goods
        # (tagged `return`); the replacement leg is invoiced separately from
        # _luumos_aftership_create_exchange_invoice (tagged `exchange`). They offset
        # each other and are reconciled against one another, so the customer
        # owes nothing — but returned and exchanged volume stay separable in
        # reporting, which a single 0.00 document destroys.
        #
        # What must NOT happen on an exchange is a refund: AfterShip reports
        # `estimated_refund_total: 0.00` and `checkout_total: 0.00` on every
        # exchange RMA. `_luumos_aftership_after_credit_note`, where a sales
        # channel would start a refund, is therefore skipped below.

        # Resolve the sale order
        sale = self.sale_id
        if not sale:
            for move in self.move_ids:
                orig = move.origin_returned_move_id
                if orig and orig.sale_line_id and orig.sale_line_id.order_id:
                    sale = orig.sale_line_id.order_id
                    break
        if not sale:
            return

        # Find all SO lines (negative return lines + positive fee lines) for this return picking
        return_lines = sale.order_line.filtered(
            lambda l: l.qty_to_invoice != 0
            and l.luumos_aftership_return_picking_id.id == self.id
        )
        if not return_lines:
            return

        # Build credit note using SO invoice machinery
        invoice_vals = sale._prepare_invoice()
        invoice_vals["move_type"] = "out_refund"
        # Do NOT inherit the accounting date from the sale order.
        # Some _prepare_invoice overrides set {"date": order date,
        # "invoice_date": today} (e.g. an "invoice date is order date"
        # workflow option) — sensible for the ORIGINAL invoice (revenue
        # booked in the month of the order), wrong for a credit note raised
        # weeks later: the refund would be posted into the order's month and
        # break period reconciliation. Dropping the key lets Odoo date the
        # credit note on its own invoice_date, i.e. when the refund actually
        # happened. The original-invoice path is untouched.
        invoice_vals.pop("date", None)

        line_vals_list = []
        for line in return_lines:
            line_vals = line._prepare_invoice_line()
            # Negate qty_to_invoice: negative SO lines become positive (refund),
            # positive fee lines become negative (deduction from refund)
            if "quantity" in line_vals:
                line_vals["quantity"] = -line_vals["quantity"]
            line_vals_list.append(Command.create(line_vals))

        invoice_vals["invoice_line_ids"] = line_vals_list
        invoice = self.env["account.move"].create(invoice_vals)
        # On an exchange the credit note carries the same kind as the invoice
        # that offsets it, so the pair reads as one unit and can be found
        # together for reconciliation. A plain refund return is not half of a
        # pair and is marked `return`.
        invoice._luumos_aftership_tag_document(
            "exchange" if self.luumos_aftership_is_exchange else "return")
        invoice.action_post()
        if self.luumos_aftership_is_exchange:
            # No money moves on an even swap. The offsetting exchange invoice
            # is raised when the replacement ships, and the pair is reconciled
            # then — see _luumos_aftership_reconcile_exchange_documents.
            invoice.message_post(body=_(
                "AfterShip exchange: credit note raised for the returned "
                "goods only. No refund was requested: the shopper is owed "
                "nothing on an even swap. The offsetting invoice follows when "
                "the replacement ships."
            ))
            self.message_post(body=_(
                "Exchange credit note %s created for the returned items "
                "(no refund requested)."
            ) % invoice.name)
            return
        self._luumos_aftership_after_credit_note(invoice)

    def _luumos_aftership_after_credit_note(self, credit_note):
        """Extension point: the credit note of a refund return was posted.

        Called inside the warehouse validation of the incoming return, after
        the credit note is posted. Not called for exchanges (nothing is
        refunded on an even swap). Override it to start the refund on a
        sales channel or to remind someone to pay the customer. Keep the
        work short and savepointed: a failure here must not cost the
        validation. The default does nothing.
        """
        self.ensure_one()

    def _luumos_aftership_create_exchange_invoice(self):
        """Invoice the replacement leg of an exchange, tagged `exchange`.

        Called on the OUTGOING replacement delivery once it is
        validated — the mirror of the `return`-tagged credit note raised when
        the incoming return is validated.

        Two documents rather than one net-zero invoice: both legs are
        ordinary moves, so a single document that sums to 0.00
        makes returned volume and exchanged volume indistinguishable in any
        report. Two tagged documents that cancel each other keep the customer
        at nil while leaving both figures readable.

        Idempotent by construction: it invoices `qty_to_invoice > 0`, which the
        posting itself drives to zero, so a second validation (backorder,
        re-run) finds nothing to do.
        """
        self.ensure_one()
        if self.picking_type_code != "outgoing" or self.state != "done":
            return
        return_picking = self.luumos_aftership_exchange_for_return_id
        if not return_picking:
            return
        order = self.sale_id
        if not order:
            return

        # Order-level, not `self.move_ids.sale_line_id`: the replacement can
        # be two lines — the product at list price and its discount line —
        # and a service line has no stock move. Going through the moves
        # would invoice the full list price and
        # drop the discount, billing the shopper the difference the credit
        # note just returned. The tag is the link; the credit note filters
        # the same way on its own tag.
        lines = order.order_line.filtered(
            lambda l: l.qty_to_invoice > 0
            and l.luumos_aftership_exchange_return_picking_id.id == return_picking.id
        )
        if not lines:
            return

        invoice_vals = order._prepare_invoice()
        invoice_vals["move_type"] = "out_invoice"
        # Same reasoning as the credit note: do not inherit the sale
        # order's accounting date. A replacement shipped weeks after the order
        # belongs in the month it actually shipped, not the month of the sale.
        invoice_vals.pop("date", None)
        invoice_vals["invoice_line_ids"] = [
            Command.create(line._prepare_invoice_line()) for line in lines
        ]
        invoice = self.env["account.move"].create(invoice_vals)
        invoice._luumos_aftership_tag_document("exchange")
        invoice.action_post()
        self.message_post(body=_(
            "Exchange invoice %s created for the replacement items."
        ) % invoice.name)
        return_picking.message_post(body=_(
            "Exchange invoice %s created when replacement %s shipped."
        ) % (invoice.name, self.display_name))
        return_picking._luumos_aftership_reconcile_exchange_documents(invoice)
        return invoice

    def _luumos_aftership_reconcile_exchange_documents(self, invoice):
        """Match the exchange invoice against this return's credit note.

        The two documents offset economically but Odoo will not
        pair them on its own: left alone the customer's ledger carries an open
        receivable for the replacement and an unallocated credit for the
        return, both forever, and AR ageing reports a debt that does not exist.

        Best-effort by design. A reconciliation that cannot be made (different
        receivable accounts, a credit note already allocated elsewhere) is a
        bookkeeping detail for a human — it must never abort the warehouse
        validation that got us here, so it is caught and reported to chatter.
        """
        self.ensure_one()
        if not invoice:
            return
        credit_note = self.env["account.move"].search([
            ("move_type", "=", "out_refund"),
            ("state", "=", "posted"),
            ("invoice_line_ids.sale_line_ids.luumos_aftership_return_picking_id", "=", self.id),
        ], limit=1)
        if not credit_note:
            invoice.message_post(body=_(
                "No posted return credit note found for %s yet, so this "
                "invoice was left unreconciled. Reconcile it by hand once the "
                "return is validated."
            ) % self.display_name)
            return
        lines = (invoice.line_ids | credit_note.line_ids).filtered(
            lambda l: l.account_id.account_type == "asset_receivable"
            and not l.reconciled
        )
        if len(lines) < 2:
            return
        try:
            lines.reconcile()
        except Exception as err:  # noqa: BLE001 — bookkeeping, not warehouse
            _logger.exception(
                "AfterShip exchange: could not reconcile %s against %s",
                invoice.name, credit_note.name)
            invoice.message_post(body=_(
                "Could not auto-reconcile against credit note %s: %s. "
                "Reconcile the pair by hand."
            ) % (credit_note.name, err))
            return
        invoice.message_post(body=_(
            "Reconciled against return credit note %s — the exchange nets to "
            "zero for the customer."
        ) % credit_note.name)

    def _luumos_aftership_exchange_release_mode(self):
        """Instance setting deciding when a held replacement may ship.

        Read from the AfterShip instance on the INCOMING return
        picking; the outgoing replacement reaches it through
        luumos_aftership_exchange_for_return_id. Falls back to the safe option when
        no instance is linked (returns raised by the wizard on orders that were
        never synced to AfterShip still get a hold).
        """
        self.ensure_one()
        source = self
        if self.luumos_aftership_exchange_for_return_id:
            source = self.luumos_aftership_exchange_for_return_id
        instance = source.luumos_aftership_return_instance_id
        return (instance and instance.luumos_aftership_exchange_release_mode) or "on_receipt"

    def _luumos_aftership_release_exchange_deliveries(self):
        """Clear the hold on this return's replacement deliveries.

        Called from button_validate when the INCOMING return picking is
        validated — the goods are physically back, so the replacement is free
        to ship. Only acts for instances set to "release when the return is
        received"; `manual` waits for a human and `immediate` was never held.
        """
        self.ensure_one()
        held = self.luumos_aftership_exchange_delivery_ids.filtered("luumos_aftership_exchange_on_hold")
        if not held:
            return
        if self._luumos_aftership_exchange_release_mode() != "on_receipt":
            return
        held.write({"luumos_aftership_exchange_on_hold": False})
        for delivery in held:
            delivery.message_post(body=_(
                "Exchange hold released — return %s was received."
            ) % self.display_name)
        self.message_post(body=_(
            "Replacement deliveries released: %s"
        ) % ", ".join(held.mapped("display_name")))

    def _luumos_aftership_maybe_resolve_exchange(self):
        """Close the AfterShip RMA once an exchange is genuinely complete.

        The refund path enqueues `resolve` from `account.move.write` when
        the credit note's external refund reference appears. An
        exchange never produces a refund, so nothing ever closed these RMAs and
        they would sit on "Approved" forever even after the swap was finished.

        Safe on an exchange: `/returns/{id}/resolve` takes a single
        `notify_customer` boolean, carries no refund amount or destination, and
        only advances `approval_status` to `done`. On an exchange AfterShip
        reports `refund_destination: ""` and `estimated_refund_total: 0.00`, so
        there is nothing it could pay out — and the guard below refuses to
        resolve if that ever stops being true for a given RMA.

        AfterShip enforces submitted -> approved -> received -> resolved and
        will not let a step be skipped, so this fires only when BOTH halves of
        the swap are physically finished: the returned goods are in (this
        picking done, receive-items already reported by `button_validate`) and
        every replacement delivery has shipped. It is called from both sides of
        `button_validate`, because either can be the last one to complete —
        `on_receipt` finishes on the outgoing, `immediate` on the incoming.
        """
        self.ensure_one()
        if not self.luumos_aftership_is_exchange or not self.luumos_aftership_return_id:
            return
        if self.state != "done":
            return

        deliveries = self.luumos_aftership_exchange_delivery_ids.filtered(
            lambda p: p.state != "cancel"
        )
        if not deliveries or any(p.state != "done" for p in deliveries):
            return

        if (self.luumos_aftership_return_status or "").strip().lower() in (
            "done", "rejected", "expired",
        ):
            return

        # Safety belt. Resolve does not move money, but if AfterShip ever
        # records a refund due on what Odoo treats as an even swap, that is a
        # contradiction — stop and let a human look rather than closing it.
        expected_refund = self._luumos_aftership_expected_refund_total()
        if expected_refund:
            self.message_post(body=_(
                "Exchange NOT auto-resolved: AfterShip records an expected "
                "refund of %s on RMA %s, which contradicts an even swap. "
                "Resolve it by hand after checking."
            ) % (expected_refund, self.luumos_aftership_return_rma_number or "-"))
            return

        # Never stack a second resolve on one the cron has not run yet.
        pending = self.env["luumos.aftership.return.data.queue.line"].search_count([
            ("luumos_aftership_picking_id", "=", self.id),
            ("luumos_aftership_action", "=", "resolve"),
            ("state", "=", "draft"),
        ])
        if pending:
            return

        self._luumos_aftership_enqueue_return_action("resolve")
        self.message_post(body=_(
            "Exchange complete — return received and replacement %s shipped. "
            "Queued AfterShip resolve to close RMA %s."
        ) % (
            ", ".join(deliveries.mapped("display_name")),
            self.luumos_aftership_return_rma_number or "-",
        ))

    def _luumos_aftership_expected_refund_total(self):
        """Refund AfterShip expects on this return, from the stored payload.

        Returns a float, or 0.0 when there is none or the payload
        cannot be read. An unreadable payload deliberately does NOT block the
        resolve: the endpoint carries no refund fields at all, so the guard is
        a contradiction detector, not the thing standing between a customer and
        their money.
        """
        self.ensure_one()
        if not self.luumos_aftership_return_payload:
            return 0.0
        try:
            payload = json.loads(self.luumos_aftership_return_payload)
        except Exception:
            return 0.0
        data = payload.get("data") or payload
        total = data.get("estimated_refund_total") or {}
        try:
            return float(total.get("amount") or 0)
        except (TypeError, ValueError):
            return 0.0

    def _luumos_aftership_product_for_variant(self, variant_id, sku):
        """Resolve an AfterShip variant reference to an Odoo product.

        Same three-step lookup the return webhook uses: the
        AfterShip variant id, then the raw id (on an Odoo-backed store
        `external_variant_id` is often the product.product id itself), then the
        SKU.
        """
        Product = self.env["product.product"]
        product = Product.browse()
        if variant_id:
            product = Product.search(
                [("luumos_aftership_variant_id", "=", str(variant_id))], limit=1
            )
            if not product and str(variant_id).isdigit():
                product = Product.search([("id", "=", int(variant_id))], limit=1)
        if not product and sku:
            product = Product.search([("default_code", "=", sku)], limit=1)
        return product

    def _luumos_aftership_build_exchange(self, specs, release_mode=None):
        """Turn this incoming return into an exchange: replacement lines + held delivery.

        The one place that knows what an exchange
        looks like on the Odoo side, shared by the two ways an exchange
        reaches Odoo: the `return.submitted` webhook (portal or AfterShip
        admin) and the Create Return wizard when customer care keys the swap
        for a shopper.

        `specs` is what `sale.order.create_exchange_order_lines` takes:
        (replacement_product, quantity, replaced_positive_line). `release_mode`
        overrides the instance setting (the wizard offers that); None reads it
        from the instance, with the safe `on_receipt` default when the return
        has no instance — a wizard exchange has none.

        Returns (exchange_lines, deliveries, mode). Nothing here raises for an
        empty result: the webhook logs and carries on, the wizard rolls
        back — that decision stays with the caller. The picking
        is flagged `luumos_aftership_is_exchange` only once replacement lines exist,
        so a failed build leaves a plain return behind, never a half exchange.
        """
        self.ensure_one()
        order = self.sale_id
        mode = release_mode or self._luumos_aftership_exchange_release_mode()
        exchange_lines = order.create_exchange_order_lines(specs) if specs else None
        if not exchange_lines:
            return self.env["sale.order.line"], self.env["stock.picking"], mode
        exchange_lines.write({"luumos_aftership_exchange_return_picking_id": self.id})
        self.luumos_aftership_is_exchange = True

        # Locate the outgoing delivery Odoo's procurement created for those
        # lines. Go via stock.move rather than order.picking_ids: the
        # recordset is stale at this point, and a warehouse split can
        # produce more than one picking.
        moves = self.env["stock.move"].search([
            ("sale_line_id", "in", exchange_lines.ids),
        ])
        deliveries = moves.mapped("picking_id").filtered(
            lambda p: p.picking_type_code == "outgoing"
            and p.state not in ("done", "cancel")
        )
        if deliveries:
            deliveries.write({
                "origin": "Exchange for %s" % order.name,
                "luumos_aftership_exchange_for_return_id": self.id,
                "luumos_aftership_exchange_on_hold": mode != "immediate",
            })
        return exchange_lines, deliveries, mode

    def action_luumos_aftership_release_exchange(self):
        """Manual override — let a held replacement ship before the return is back."""
        for picking in self:
            if not picking.luumos_aftership_exchange_on_hold:
                continue
            picking.luumos_aftership_exchange_on_hold = False
            picking.message_post(body=_(
                "Exchange hold released manually by %s — the replacement may "
                "ship before the returned goods arrive."
            ) % self.env.user.name)
        return True

    def _luumos_aftership_invalid_return_method_refusal(self, response):
        """True when `response` is AfterShip refusing the return method sent.

        The body is `{"meta":{"code":42200,"type":"UnprocessableEntity",
        "message":"Invalid return method"}}`. 42200 is AfterShip's generic
        UnprocessableEntity code — it also carries, for instance, a
        `request_body.status` rejection — so the message has to be matched
        as well or this would retry on unrelated 422s.
        """
        if getattr(response, "status_code", None) != 422:
            return False
        try:
            body = response.json() or {}
        except Exception:
            return False
        meta = body.get("meta") or {}
        if str(meta.get("code")) != str(AFTERSHIP_INVALID_RETURN_METHOD_CODE):
            return False
        return AFTERSHIP_INVALID_RETURN_METHOD_TEXT in (meta.get("message") or "").lower()

    def _luumos_aftership_post_return_with_method_fallback(self, url, payload, headers, operation):
        """POST /returns, and retry once with the other return method if refused.

        AfterShip enforces that `return_method.type` matches the
        method the order's Return Portal routing rule resolved to, but exposes
        no way to ask which rule that is. Rules differ per zone and change
        over time (one zone may ship with a retailer label while others use
        "Ship with the carrier customers choose"), so there is no single
        correct constant. Send the configured default and let the refusal
        say which method applies.

        Both attempts are real `_http_call`s, so each lands as its own
        `luumos.aftership.execution.log` row, and the refusal is logged to
        `luumos.aftership.log` under `operation` — the zone that flipped then names
        itself in the log instead of having to be inferred from the data.

        Returns `(response, payload)`: the payload is the one actually
        accepted (or the last one tried), so the caller logs what it sent.
        """
        self.ensure_one()
        log = self.env["luumos.aftership.execution.log"]
        response = log._http_call("POST", url, json=payload, headers=headers, timeout=30)
        if not self._luumos_aftership_invalid_return_method_refusal(response):
            return response, payload

        sent = (payload.get("return_method") or {}).get("type")
        other = next((t for t in AFTERSHIP_RETURN_METHOD_TYPES if t != sent), None)
        if not other:
            return response, payload

        self._luumos_aftership_log(
            level="warning",
            operation=operation,
            message=(
                "HTTP %s: AfterShip refused return method '%s'; retrying with '%s'."
                % (response.status_code, sent, other)
            ),
            status_code=response.status_code,
            request_payload=json.dumps(payload),
            response_body=response.text,
            http_method="POST",
            url=url,
        )

        retry_payload = dict(payload)
        retry_payload["return_method"] = dict(payload["return_method"], type=other)
        response = log._http_call("POST", url, json=retry_payload, headers=headers, timeout=30)
        return response, retry_payload

    def _luumos_aftership_stamp_order_items_for_return(self, sale, instance):
        """Re-read the order's AfterShip items before a return.

        AfterShip builds an order's item list once, when the order is first
        pushed. A line appended later has no item there, and because a return
        payload names its items by Odoo line id, AfterShip refuses the WHOLE
        return with 422/42200 "Request items mismatch order items". The queue
        line would exhaust its attempts and go `failed_permanent`, so the RMA
        would never reach AfterShip at all: invisible in the returns view and
        in every customer-facing return status.

        One GET of the order stamps `luumos_aftership_order_item_id` on the lines
        AfterShip really has, which is what the callers then check. Swallows
        its own errors: a return that cannot be verified is still worth
        attempting, and the mismatch path below catches the rest.
        """
        self.ensure_one()
        try:
            self.env["luumos.aftership.order.data.queue"]._sync_luumos_aftership_order_item_ids(
                sale, instance)
        except Exception as exc:
            _logger.warning(
                "AfterShip: order item re-read for return %s failed: %s",
                self.name, exc,
            )

    def _luumos_aftership_return_items_mismatch_failure(self, sale, missing):
        """Enqueue the order sync, fail this attempt precisely.

        Same remedy as the delivery sync's missing-item heal, for the same
        reason: the order sync creates an item AfterShip has never seen, so
        the line only has to wait one tick rather than be refused outright.
        Returns the `(ok, message, status)` triple the callers hand back.
        """
        self.ensure_one()
        sale.with_context(luumos_aftership_auto_sync=True).action_luumos_aftership_order_sync()
        return False, _(
            "Order line(s) %(lines)s are missing from AfterShip's copy of "
            "%(order)s, so it would refuse the whole return (items mismatch "
            "order items). Order re-sync enqueued to create them; this return "
            "syncs on a later attempt."
        ) % {
            "lines": ", ".join(missing.mapped("name")),
            "order": sale.name,
        }, None

    def _luumos_aftership_items_named_by_other_returns(self, sale):
        """{external_order_item_id: quantity} named by the other live RMAs on
        `sale` — what AfterShip already counts as returned per item.

        Read from the stored AfterShip payload of every other return picking
        of the order. Rejected and expired RMAs free their items again.
        """
        named = {}
        others = sale.picking_ids.filtered(
            lambda p: p != self and p.luumos_aftership_return_id
            and p.luumos_aftership_return_status not in ("rejected", "expired")
        )
        for picking in others:
            for item in picking._luumos_aftership_return_data().get("return_items") or []:
                key = str(item.get("external_order_item_id") or "")
                if not key:
                    continue
                try:
                    qty = int(item.get("intended_return_quantity") or 0)
                except (TypeError, ValueError):
                    qty = 0
                named[key] = named.get(key, 0) + qty
        return named

    def _luumos_aftership_api_create_wizard_return(self):
        """POST /returns for a return created via the AfterShip return wizard.
        Builds return items from all non-cancelled moves (picking may not be done yet).
        Returns (ok, message, status).
        """
        self.ensure_one()

        instance = self.env["luumos.aftership.connector"].search([("store_id", "!=", False)], limit=1)
        if not instance:
            return False, _("No AfterShip instance with a Store ID found."), None

        sale = self.sale_id
        if not sale:
            return False, _("No sale order linked to picking %s.") % self.name, None

        if not sale.luumos_aftership_order_id:
            return False, _(
                "Sale order %s has no AfterShip order ID. Sync the order to AfterShip first."
            ) % sale.name, None

        # Load reason map {str(product_id): reason_name}
        reason_map = {}
        if self.luumos_aftership_wizard_return_reasons:
            try:
                reason_map = json.loads(self.luumos_aftership_wizard_return_reasons)
            except ValueError:
                pass

        # Stamp the item ids AfterShip really has before naming
        # them in the payload — see `_luumos_aftership_stamp_order_items_for_return`.
        self._luumos_aftership_stamp_order_items_for_return(sale, instance)

        # Build return_items from all non-cancelled moves.
        #
        # AfterShip keeps its own count of what is still
        # returnable PER ITEM. Naming "the first positive line of the
        # product" breaks once a product sits on two lines (paid + free
        # [Replacement]): the first RMA uses up that item in AfterShip,
        # Odoo credits the replacement, and the next return names the same
        # item again -> 42200 "returnable_quantity". Spread the quantity over
        # the product's lines by what earlier RMAs on this order have NOT yet
        # named, starting with the line Odoo credits.
        named = self._luumos_aftership_items_named_by_other_returns(sale)
        per_line = {}
        missing = self.env["sale.order.line"]
        for move in self.move_ids.filtered(lambda m: m.state != "cancel"):
            product = move.product_id
            qty = int(move.product_uom_qty)
            if qty <= 0:
                continue
            lines = sale.order_line.filtered(
                lambda l: l.product_id == product and l.product_uom_qty > 0
            ).sorted("id")
            if not lines:
                continue
            credited = move.sale_line_id.luumos_aftership_return_origin_line_id & lines
            ordered = credited | (lines - credited)
            for line in ordered:
                if qty <= 0:
                    break
                free = int(line.product_uom_qty) - named.get(str(line.id), 0)
                take = min(qty, free)
                if take <= 0:
                    continue
                per_line[line] = per_line.get(line, 0) + take
                named[str(line.id)] = named.get(str(line.id), 0) + take
                qty -= take
            if qty > 0:
                # Nothing left on any line by AfterShip's count: name the
                # first one and let AfterShip say why.
                per_line[ordered[0]] = per_line.get(ordered[0], 0) + qty

        return_items = []
        for original_line, qty in per_line.items():
            if not original_line.luumos_aftership_order_item_id:
                # Naming it would cost the whole return.
                missing |= original_line
                continue
            item = {
                "external_order_item_id": str(original_line.id),
                "intended_return_quantity": qty,
                "resolution": "refund",
            }
            reason = reason_map.get(str(original_line.product_id.id))
            if reason:
                item["return_reason"] = reason
            return_items.append(item)

        if missing:
            return self._luumos_aftership_return_items_mismatch_failure(sale, missing)

        if not return_items:
            return False, _("No return items could be built from picking %s moves.") % self.name, None

        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns"
        payload = {
            "order": {
                "external_id": str(sale.id),
                "store": {
                    "platform": "automizely-private",
                    "external_id": instance.store_id,
                },
            },
            "return_items": return_items,
            # AfterShip rejects a `return_method.type` that is
            # not the one the order's Return Portal routing rule resolved to
            # ("Ship with the carrier customers choose" = `customer_courier`,
            # a merchant-provided label = `retailer_label`), and rules differ
            # per zone. `customer_courier` is the default because it is what
            # most orders typically resolve to;
            # `_luumos_aftership_post_return_with_method_fallback` retries with the
            # other type when AfterShip refuses this one.
            "return_method": {
                "type": "customer_courier",
                "refund_destination": "original_payment",
            },
            "resolution": "refund",
            "refund_destination": "original_payment",
        }

        try:
            response, payload = self._luumos_aftership_post_return_with_method_fallback(
                url, payload, headers, "return_create_wizard")
        except Exception as exc:
            return False, str(exc), None

        if response.status_code >= 400:
            self._luumos_aftership_log(
                level="error",
                operation="return_create_wizard",
                message=f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
                request_payload=json.dumps(payload),
                response_body=response.text,
                http_method="POST",
                url=url,
            )
            return False, f"HTTP {response.status_code}: {response.text}", None

        try:
            data = response.json() or {}
        except ValueError:
            data = {}

        return_data = data.get("data") or {}
        return_id = return_data.get("id")
        if not return_id:
            return False, _("No return ID in AfterShip response."), None

        created_at = self._as_to_utc_naive(return_data.get("created_at"))
        self.write({
            "luumos_aftership_return_id": str(return_id),
            "luumos_aftership_return_status": return_data.get("approval_status") or "submitted",
            "luumos_aftership_return_payload": json.dumps(data),
            "luumos_aftership_return_rma_number": return_data.get("rma_number") or False,
            "luumos_aftership_return_created_at": created_at or False,
            "luumos_aftership_return_country": (return_data.get("order") or {}).get("country_region") or return_data.get("country_region") or False,
            "luumos_aftership_return_order_ref": (return_data.get("order") or {}).get("order_number") or False,
            "luumos_aftership_return_instance_id": instance.id,
            "luumos_aftership_return_last_sync_date": fields.Datetime.now(),
        })
        self._luumos_aftership_log(
            level="info",
            operation="return_create_wizard",
            message="Wizard return created in AfterShip.",
            status_code=response.status_code,
            request_payload=json.dumps(payload),
            response_body=response.text,
            http_method="POST",
            url=url,
        )
        return True, None, return_data.get("approval_status") or "submitted"

    def _luumos_aftership_api_create_unannounced_return(self):
        """POST /returns for a unannounced return, then approve, then receive-items.
        Returns (ok, message, status).
        """
        self.ensure_one()

        instance = self.env["luumos.aftership.connector"].search([("store_id", "!=", False)], limit=1)
        if not instance:
            return False, _("No AfterShip instance with a Store ID found."), None

        sale = self.sale_id
        if not sale:
            return False, _("No sale order linked to picking %s.") % self.name, None

        if not sale.luumos_aftership_order_id:
            return False, _(
                "Sale order %s has no AfterShip order ID. Sync the order to AfterShip first."
            ) % sale.name, None

        # As in the wizard path above.
        self._luumos_aftership_stamp_order_items_for_return(sale, instance)

        # Build return_items from done move lines
        return_items = []
        missing = self.env["sale.order.line"]
        seen_so_line_ids = set()
        for move in self.move_ids.filtered(lambda m: m.state == "done"):
            product = move.product_id
            original_line = sale.order_line.filtered(
                lambda l: l.product_id == product and l.product_uom_qty > 0
                and l.id not in seen_so_line_ids
            )
            if not original_line:
                continue
            original_line = original_line[0]
            seen_so_line_ids.add(original_line.id)
            qty = int(sum(
                ml.qty_done for ml in self.move_line_ids
                if ml.product_id == product and ml.qty_done > 0
            ))
            if qty <= 0:
                continue
            if not original_line.luumos_aftership_order_item_id:
                # Naming it would cost the whole return.
                missing |= original_line
                continue
            return_items.append({
                "external_order_item_id": str(original_line.id),
                "intended_return_quantity": qty,
                "return_reason": "Other",
                "resolution": "refund",
            })

        if missing:
            return self._luumos_aftership_return_items_mismatch_failure(sale, missing)

        if not return_items:
            return False, _("No return items could be built from picking %s moves.") % self.name, None

        base = self._luumos_aftership_returns_api_base().rstrip("/")
        headers = self._luumos_aftership_returns_headers()
        url = f"{base}/returns"
        payload = {
            "order": {
                "external_id": str(sale.id),
                "store": {
                    "platform": "automizely-private",
                    "external_id": instance.store_id,
                },
            },
            "return_items": return_items,
            # Same routing-rule dance as the wizard path — see
            # `_luumos_aftership_post_return_with_method_fallback`, which retries
            # with `retailer_label` when AfterShip refuses this one.
            "return_method": {
                "type": "customer_courier",
                "refund_destination": "original_payment",
            },
            "resolution": "refund",
            "refund_destination": "original_payment",
        }

        try:
            response, payload = self._luumos_aftership_post_return_with_method_fallback(
                url, payload, headers, "return_create_unannounced")
        except Exception as exc:
            return False, str(exc), None

        if response.status_code >= 400:
            self._luumos_aftership_log(
                level="error",
                operation="return_create_unannounced",
                message=f"HTTP {response.status_code}: {response.text}",
                status_code=response.status_code,
                request_payload=json.dumps(payload),
                response_body=response.text,
                http_method="POST",
                url=url,
            )
            return False, f"HTTP {response.status_code}: {response.text}", None

        try:
            data = response.json() or {}
        except ValueError:
            data = {}

        return_data = data.get("data") or {}
        return_id = return_data.get("id")
        if not return_id:
            return False, _("No return ID in AfterShip response."), None

        created_at = self._as_to_utc_naive(return_data.get("created_at"))
        self.write({
            "luumos_aftership_return_id": str(return_id),
            "luumos_aftership_return_status": return_data.get("approval_status") or "submitted",
            "luumos_aftership_return_payload": json.dumps(data),
            "luumos_aftership_return_rma_number": return_data.get("rma_number") or False,
            "luumos_aftership_return_created_at": created_at or False,
            "luumos_aftership_return_country": (return_data.get("order") or {}).get("country_region") or return_data.get("country_region") or False,
            "luumos_aftership_return_order_ref": (return_data.get("order") or {}).get("order_number") or False,
            "luumos_aftership_return_instance_id": instance.id,
            "luumos_aftership_return_last_sync_date": fields.Datetime.now(),
        })
        self._luumos_aftership_log(
            level="info",
            operation="return_create_unannounced",
            message="unannounced return created in AfterShip.",
            status_code=response.status_code,
            request_payload=json.dumps(payload),
            response_body=response.text,
            http_method="POST",
            url=url,
        )

        # Approve
        ok, message, status = self._luumos_aftership_api_approve_return()
        if not ok:
            return False, _("Return created but approve failed: %s") % message, "submitted"
        if status:
            self.luumos_aftership_return_status = status

        # Receive items
        ok, message, status = self._luumos_aftership_api_receive_items()
        if not ok:
            return False, _("Return approved but receive-items failed: %s") % message, "approved"

        # The unannounced path finishes with receive-items — bump last-sync
        # so the Returns list column reflects this multi-step end-to-end.
        self.luumos_aftership_return_last_sync_date = fields.Datetime.now()
        return True, None, status or "received"

    def _luumos_aftership_enqueue_unannounced_return_sync(self):
        """Enqueue an luumos_aftership_sync_unannounced action for this unannounced return."""
        self.ensure_one()
        now = fields.Datetime.now()
        queue = self.env["luumos.aftership.return.data.queue"].create({
            "name": f"Unannounced Return Sync {now:%Y-%m-%d %H:%M:%S}",
            "state": "draft",
        })
        self.env["luumos.aftership.return.data.queue.line"].create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_picking_id": self.id,
            "luumos_aftership_action": "luumos_aftership_sync_unannounced",
        })

    def _luumos_aftership_return_data(self):
        if not self.luumos_aftership_return_payload:
            return {}
        try:
            payload = json.loads(self.luumos_aftership_return_payload or "{}")
        except ValueError:
            return {}
        data = payload.get("data") or payload
        if isinstance(data, dict) and data.get("data"):
            data = data.get("data") or data
        return data if isinstance(data, dict) else {}

    def _luumos_aftership_receive_items_payload(self, return_data):
        return_items = return_data.get("return_items") or []
        if not return_items:
            return []

        # Build lookup maps from done moves (not move_lines to avoid double-counting).
        # Key: str(SO line ID) — for wizard returns
        # Key: SKU or luumos_aftership_variant_id — for synced returns
        sol_qty_map = {}
        sku_qty_map = {}
        variant_qty_map = {}
        for move in self.move_ids.filtered(lambda m: m.state == "done"):
            product = move.product_id
            # Odoo 18 removed stock.move.quantity_done — use stock.move.quantity,
            # which on a done move represents the actually-moved quantity.
            qty = int(math.ceil(move.quantity)) if move.quantity else 0
            if qty <= 0:
                continue
            if move.sale_line_id:
                key = str(move.sale_line_id.id)
                sol_qty_map[key] = sol_qty_map.get(key, 0) + qty
            sku = (product.default_code or "").strip()
            if sku:
                sku_qty_map[sku] = sku_qty_map.get(sku, 0) + qty
            variant_key = str(product.luumos_aftership_variant_id or product.id)
            variant_qty_map[variant_key] = variant_qty_map.get(variant_key, 0) + qty

        result = []
        for item in return_items:
            # Prefer AfterShip's internal item ID; fall back to external variants.
            item_id = item.get("id") or item.get("external_id") or item.get("external_order_item_id")
            if not item_id:
                continue

            intended = int(item.get("intended_return_quantity") or 0)

            # Match quantity: SO line ID first (wizard), then SKU, then variant.
            ext_sol_id = str(item.get("external_order_item_id") or "")
            sku = (item.get("sku") or "").strip()
            variant_id = str(item.get("external_variant_id") or item.get("product_variant_id") or "")

            qty = None
            if ext_sol_id and ext_sol_id in sol_qty_map:
                qty = sol_qty_map[ext_sol_id]
            elif sku and sku in sku_qty_map:
                qty = sku_qty_map[sku]
            elif variant_id and variant_id in variant_qty_map:
                qty = variant_qty_map[variant_id]

            # Fall back to intended_return_quantity if no move match found.
            if qty is None:
                qty = intended

            # Safety cap: never exceed what was declared in the return.
            if intended:
                qty = min(qty, intended)

            if qty <= 0:
                continue

            result.append({"external_id": str(item_id), "quantity": qty})

        return result




class AccountMove(models.Model):
    """Resolve AfterShip returns once the credit note is refunded.

    Two triggers, one per setup:

    * Odoo alone (no sales-channel bridge): the credit note of an AfterShip
      return becomes paid (`_invoice_paid_hook`). The returns it covers are
      resolved in AfterShip.
    * With a shop bridge: the bridge names the credit-note field its
      platform's refund id lands in (``_luumos_aftership_refund_id_fields``).
      When that field goes from empty to set, AfterShip's resolve is queued
      for every done AfterShip return picking on the linked sale order, and
      payment alone no longer triggers it for the credit notes the bridge
      claims (``_luumos_aftership_awaits_external_refund``).
    """
    _inherit = "account.move"

    def write(self, vals):
        # Snapshot which credit notes are about to get their refund id
        # (empty -> set) BEFORE super().write to catch the transition; enqueue
        # AFTER, so the queue line sees the refund id already written.
        triggers = self.browse()
        if any(vals.get(f) for f in self._luumos_aftership_refund_id_fields()):
            triggers = self.filtered(
                lambda m: m.move_type == "out_refund"
                and not m._luumos_aftership_external_refund_ref()
            )
        res = super().write(vals)
        for move in triggers:
            # One credit note usually maps to one sale order, but N-to-N is
            # handled by walking all of them.
            for order in move.line_ids.sale_line_ids.order_id:
                move._luumos_aftership_enqueue_resolve(order.picking_ids)
        return res

    def _invoice_paid_hook(self):
        res = super()._invoice_paid_hook()
        for move in self.filtered(
                lambda m: m.move_type == "out_refund"
                and not m.luumos_aftership_is_exchange_credit_note
                # A bridge decides when these are refunded (its refund id).
                and not m._luumos_aftership_awaits_external_refund()):
            # Only the returns this credit note pays for: a second, unpaid
            # return on the same order must stay open.
            move._luumos_aftership_enqueue_resolve(
                move.line_ids.sale_line_ids.luumos_aftership_return_picking_id)
        return res

    def _luumos_aftership_enqueue_resolve(self, pickings):
        """Queue AfterShip's resolve for the done, unresolved returns in ``pickings``."""
        self.ensure_one()
        # Skip returns AfterShip already considers terminal, so later writes
        # to the same credit note do not re-enqueue a pointless resolve.
        candidates = pickings.filtered(
            lambda p: (
                p.luumos_aftership_return_id
                and p.state == "done"
                and (p.luumos_aftership_return_status or "").lower()
                not in AFTERSHIP_TERMINAL_RETURN_STATUSES
            )
        )
        for picking in candidates:
            try:
                picking._luumos_aftership_enqueue_return_action("resolve")
            except Exception:
                _logger.exception(
                    "AfterShip: failed to enqueue resolve for picking %s "
                    "after credit note %s was refunded.",
                    picking.name, self.name,
                )

    def _luumos_aftership_refund_id_fields(self):
        """Extension point: credit-note fields that hold the shop's refund id.

        Empty by default, and then a paid credit note resolves its returns.
        A shop bridge names the field its platform writes when the refund is
        made: from then on that write queues AfterShip's resolve.
        """
        return ()

    def _luumos_aftership_awaits_external_refund(self):
        """Extension point: is this credit note refunded by a sales channel?

        True when one of ``_luumos_aftership_refund_id_fields()`` will carry
        the refund id, so the write of that field resolves the returns and
        payment alone does not. The default answers for every credit note
        alike; a bridge narrows it to the orders its channel refunds, so the
        credit notes of other channels still resolve when paid.
        """
        self.ensure_one()
        return bool(self._luumos_aftership_refund_id_fields())

    def _luumos_aftership_external_refund_ref(self):
        """The shop's refund id on this credit note, or False."""
        self.ensure_one()
        for name in self._luumos_aftership_refund_id_fields():
            if name in self._fields and self[name]:
                return self[name]
        return False

    def _luumos_aftership_is_external_refund_proven(self):
        """Extension point: is this posted credit note proven refunded?

        True by default: in Odoo a posted credit note with a reconciled
        payment is the refund. A shop bridge can require its platform's
        refund id as well.
        """
        self.ensure_one()
        return True
