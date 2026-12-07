# -*- coding: utf-8 -*-
import logging
from odoo import api, fields, models, _
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

class SaleOrder(models.Model):
    _inherit = "sale.order"

    luumos_aftership_order_id = fields.Char(string="AfterShip Order ID", readonly=True, copy=False)
    luumos_aftership_initial_order_sync_date = fields.Datetime(
        string="Initial Sync",
        readonly=True,
    )
    luumos_aftership_last_order_sync_date = fields.Datetime(
        string="Last Sync",
        readonly=True,
    )
    has_pickingless_delivery = fields.Boolean(
        compute="_compute_has_pickingless_delivery",
    )

    def _luumos_aftership_order_lang(self):
        """Extension point: the language AfterShip uses for this order.

        Drives the tracking page and notification language. The default is
        the customer's language; override it when your sales channel stores
        the language the order was placed in.
        """
        self.ensure_one()
        return self.partner_id.lang or False

    def _luumos_aftership_known_return_reason(self, reason):
        """The return reason as stored on the return line.

        ``sale.order.line.luumos_aftership_return_reason`` is free text: AfterShip
        sends whatever wording the reason has in the return portal, and the
        line keeps it verbatim. Empty reasons stay empty.
        """
        return (reason or "").strip() or False

    def _compute_has_pickingless_delivery(self):
        # Orders delivered without a picking (a point-of-sale or pre-fulfilled
        # import books done stock moves with no picking) have no delivery
        # order, so the Create Return button keys on these moves instead of
        # luumos_aftership_order_id.
        for order in self:
            order.has_pickingless_delivery = bool(
                order.order_line.move_ids.filtered(
                    lambda m: m.state == "done" and not m.picking_id
                )
            )

    def action_confirm(self):
        res = super().action_confirm()
        if self.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.auto_sync_orders"):
            self.with_context(luumos_aftership_auto_sync=True).action_luumos_aftership_order_sync()
        return res

    # ------------------------------------------------------------------
    # One place that answers "may this order reach AfterShip?"
    # ------------------------------------------------------------------

    @api.model
    def _luumos_aftership_find_order_for_return(self, order_data, order_id, order_name):
        """Extension point: the sale order an AfterShip return belongs to.

        ``order_data`` is the ``order`` object of the AfterShip return
        payload, ``order_id`` its order id and ``order_name`` its order
        number. The default matches the AfterShip order id, then the order
        name. Override it when your sales channel stores its own order
        reference, and fall back to ``super()``.
        """
        if not order_id and not order_name:
            return self.browse()
        domain = []
        if order_id:
            domain.append(("luumos_aftership_order_id", "=", order_id))
        if order_name:
            domain.append(("name", "=", order_name))
        if len(domain) == 2:
            domain = ["|"] + domain
        return self.search(domain, limit=1)

    def _luumos_aftership_out_of_scope_reason(self):
        """Extension point: why this order must never reach AfterShip.

        Return a human-readable reason, or False when the order may be
        synced. Override it to keep orders of another sales channel (a
        marketplace, a point of sale) out of AfterShip. The default
        returns False.
        """
        self.ensure_one()
        return False

    def _luumos_aftership_sync_blocked_reason(self, instance=None):
        """Why this order must never reach AfterShip, or False if it may.

        `action_luumos_aftership_order_sync` already honours the instance's order
        prefix filter, so an order outside it never gets an
        `luumos_aftership_order_id`. The return side asks the same question here:
        without it, a return would build an RMA request against an order
        AfterShip has never seen and burn its retries into
        `failed_permanent`.

        Returns a human-readable reason so the caller can close the work as
        done-with-an-explanation rather than as a failure. An order that
        already carries an `luumos_aftership_order_id` is always in scope: it is
        live over there whatever the filter says today.
        """
        self.ensure_one()
        if self.luumos_aftership_order_id:
            return False
        reason = self._luumos_aftership_out_of_scope_reason()
        if reason:
            return reason
        if instance is None:
            instance = self.env["luumos.aftership.connector"].search(
                [("store_id", "!=", False)], limit=1)
        if instance and not instance._luumos_aftership_order_matches_prefix_filter(self.name):
            return _(
                "Sale order %(order)s is outside the AfterShip order prefix "
                "filter (%(filter)s), so it is never synced to AfterShip and "
                "cannot carry an RMA. The return is handled in Odoo alone.",
                order=self.name,
                filter=instance.luumos_aftership_order_prefix_filter,
            )
        return False

    def action_luumos_aftership_order_sync(self):
        if not self:
            return False

        instance = self.env["luumos.aftership.connector"].search([("store_id", "!=", False)], limit=1)
        if not instance:
            if self.env.context.get("luumos_aftership_auto_sync"):
                return False
            raise UserError(_("No AfterShip instance with a Store ID found."))

        queue_model = self.env["luumos.aftership.order.data.queue"]
        line_model = self.env["luumos.aftership.order.data.queue.line"]
        now_dt = fields.Datetime.now()

        orders = self.filtered(lambda o: instance._luumos_aftership_order_matches_prefix_filter(o.name))
        if not orders:
            if self.env.context.get("luumos_aftership_auto_sync"):
                return False
            raise UserError(_("No orders match the configured prefix filter."))

        order_ids = orders.ids
        # Dedup against failed lines too, not only draft ones.
        # Checking `draft` alone would mean that once a line failed, the next
        # enqueue creates a second one, and the order ends up with two
        # permanently-failed lines for one problem.
        # The parent-queue state is ignored for the same reason as in the
        # queue crons: a queue closed as `done` while lines were still being
        # appended would make its own lines invisible here.
        existing_lines = line_model.search([
            ("luumos_aftership_instance_id", "=", instance.id),
            ("state", "in", ["draft", "failed", "failed_permanent"]),
            ("luumos_aftership_order_id", "in", order_ids),
        ])
        existing_order_ids = set(existing_lines.mapped("luumos_aftership_order_id").ids)
        order_ids = [order_id for order_id in order_ids if order_id not in existing_order_ids]
        if not order_ids:
            return False

        for index, chunk in enumerate(
            [order_ids[i:i + 50] for i in range(0, len(order_ids), 50)],
            start=1,
        ):
            queue = queue_model.create({
                "name": f"Order Sync {now_dt:%Y-%m-%d %H:%M:%S} #{index}",
                "luumos_aftership_instance_id": instance.id,
                "state": "draft",
            })
            line_model.create([{
                "luumos_aftership_queue_id": queue.id,
                "luumos_aftership_instance_id": instance.id,
                "luumos_aftership_order_id": order_id,
            } for order_id in chunk])

        # Manual-trigger cascade: when an operator clicks the gear-menu
        # "AfterShip: Sync Order" action, also enqueue delivery sync and
        # tracking POST for every related outgoing picking. The intent of
        # a manual sync is "make AfterShip reflect this order's whole
        # current state", not just the metadata row.
        #
        # Skipped on the auto-sync path (sale.order.action_confirm) because
        # the per-picking auto-hooks (auto_sync_deliveries / auto_sync_tracking)
        # already handle deliveries / tracking on their own lifecycle events.
        # Cascading here would be redundant and could override an admin's
        # explicit choice to disable delivery sync.
        #
        # Dedup is handled by the downstream methods themselves
        # (_luumos_aftership_enqueue_delivery_status and _luumos_aftership_enqueue_tracking
        # both skip pickings that already have a draft queue line), so
        # re-running the action on the same orders is a no-op.
        delivery_queued = 0
        tracking_queued = 0
        if not self.env.context.get("luumos_aftership_auto_sync"):
            outgoing_pickings = orders.mapped("picking_ids").filtered(
                lambda p: p.picking_type_code == "outgoing" and p.state != "cancel"
            )
            if outgoing_pickings:
                outgoing_pickings.action_luumos_aftership_sync_delivery()
                outgoing_pickings._luumos_aftership_enqueue_tracking()
                delivery_queued = len(outgoing_pickings)
                tracking_queued = len(outgoing_pickings.filtered(
                    lambda p: p.carrier_id and p.carrier_tracking_ref
                ))

        if self.env.context.get("luumos_aftership_auto_sync"):
            return False

        message = _("Order sync queued for %d order(s).") % len(orders)
        if delivery_queued:
            message += _(
                " Cascade: enqueued delivery sync for %d outgoing picking(s)"
            ) % delivery_queued
            if tracking_queued:
                message += _(
                    " and tracking POST for %d of them"
                ) % tracking_queued
            message += "."

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("AfterShip"),
                "message": message,
                "type": "success",
                "sticky": False,
            },
        }

    def action_luumos_aftership_sync_return(self):
        """Action menu → "AfterShip: Sync Return".

        Pulls any return AfterShip holds for these orders that this database
        is missing. The inbound webhook is the only path a shopper-filed
        return normally takes, and it is a single manually-configured URL: if
        the database's hostname changes (a rebuilt test database, for
        example), nothing re-registers it, so returns go missing with no
        error anywhere. This is the manual recovery — run it on the order and
        the return appears as if the webhook had delivered it.

        Safe to re-run: already-imported RMAs are skipped, not duplicated.
        """
        if not self:
            return False
        Picking = self.env["stock.picking"].sudo()
        totals = {"scanned": 0, "imported": 0, "skipped": 0, "failed": 0}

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

        for order in self:
            counts = Picking._luumos_aftership_import_returns(
                order_name=order.name, log=log,
            )
            for key in totals:
                totals[key] += counts.get(key, 0)

        if totals["imported"]:
            message = _(
                "%(imported)s return(s) imported from AfterShip. "
                "%(skipped)s already present, %(failed)s failed."
            ) % totals
            kind = "success"
        elif totals["failed"]:
            message = _(
                "No return imported — %(failed)s call(s) failed. "
                "See the AfterShip log for the reason."
            ) % totals
            kind = "danger"
        elif totals["scanned"]:
            message = _("Nothing to import — all %(scanned)s AfterShip "
                        "return(s) are already in Odoo.") % totals
            kind = "info"
        else:
            message = _("AfterShip holds no return for this order.")
            kind = "warning"
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("AfterShip"),
                "message": message,
                "type": kind,
                "sticky": False,
            },
        }

    def action_luumos_aftership_create_return(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Create Return"),
            "res_model": "luumos.aftership.return.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"active_id": self.id},
        }

    def _luumos_aftership_find_new_return_picking(self, new_lines):
        """The incoming return picking procurement just created for `new_lines`.

        Shared by the webhook and the wizard, so the lookup lives in one
        place. The recordset on `picking_ids` is refreshed on purpose: the
        caller has just created the negative lines, and the procurement
        picking they spawned is not in the cached recordset yet.

        Returns an empty recordset when nothing matches — the callers decide
        whether that is a log line (webhook) or a rollback (wizard).
        """
        self.ensure_one()
        new_line_ids = set(new_lines.ids)
        if not new_line_ids:
            return self.env["stock.picking"]
        self.invalidate_recordset(["picking_ids"])
        return self.picking_ids.filtered(
            lambda p: p.picking_type_code == "incoming"
            and p.state not in ("done", "cancel")
            and any(m.sale_line_id.id in new_line_ids for m in p.move_ids)
        ).sorted("id", reverse=True)[:1]

    # ------------------------------------------------------------------
    # The return ownership window.
    #
    # An AfterShip return or exchange raises its own accounting documents:
    # the credit note when the returned goods arrive and, for an exchange,
    # the invoice when the replacement ships. Both are keyed off
    # `qty_to_invoice` on the lines that carry the picking tag. Anything
    # else that invoices those lines first (an automatic invoicing workflow
    # of a sales channel, for example) drives that quantity to zero and the
    # tagged documents are never raised.
    #
    # The order is therefore OWNED by the return flow while it has tagged
    # lines still waiting for their document. Integrations that invoice
    # automatically ask `_luumos_aftership_return_flow_owns_invoicing()` and stand
    # down inside the window. The window closes by itself: raising the
    # documents zeroes `qty_to_invoice` on every tagged line.
    # ------------------------------------------------------------------

    def _luumos_aftership_open_document_lines(self):
        """Lines whose accounting document the return flow still owes.

        A line is pending while it carries a return or exchange picking tag
        whose picking is alive and it still has quantity to invoice. The
        credit note and the exchange invoice each consume that quantity, so
        this set is empty exactly when the return flow has finished with the
        order.
        """
        self.ensure_one()

        def pending(line):
            if not line.qty_to_invoice:
                return False
            for picking in (line.luumos_aftership_return_picking_id,
                            line.luumos_aftership_exchange_return_picking_id):
                if picking and picking.state != "cancel":
                    return True
            return False

        return self.order_line.filtered(pending)

    def _luumos_aftership_return_flow_owns_invoicing(self, what="invoicing"):
        """True while an open AfterShip return or exchange owns invoicing.

        Call it from any automatic invoicing step and skip the step when it
        answers True. ``what`` names the caller in the log line.
        """
        self.ensure_one()
        pending = self._luumos_aftership_open_document_lines()
        if not pending:
            return False
        _logger.info(
            "%s skipped on %s: %s line(s) belong to an open AfterShip "
            "return/exchange and are invoiced by the return flow (the credit "
            "note when the goods arrive, the exchange invoice when the "
            "replacement ships).",
            what, self.name, len(pending))
        return True

    # ------------------------------------------------------------------
    # Exchange pricing
    # ------------------------------------------------------------------

    def _luumos_aftership_adjacent_service_lines(self, all_order_lines, order_line):
        """Extension point: the service lines that belong to ``order_line``.

        Some sales channels record a per-item discount as its own service
        line next to the product line. Returns mirror these lines as credits
        and exchanges read them to know what was paid, so both paths use this
        one rule. The default links no service lines to a product line.
        """
        return []

    def _luumos_aftership_exchange_paid_per_unit(self, all_order_lines, replaced_line):
        """What the shopper actually paid, per unit, for `replaced_line`.

        `price_unit` is that figure only when the discount was folded into
        it. When a sales channel records the discount as its own service line
        next to the product (`_luumos_aftership_adjacent_service_lines`),
        `price_unit` is the undiscounted price and the service lines are
        added in, so an even swap never bills the shopper the discount.
        """
        price_unit = replaced_line.price_unit
        orig_qty = replaced_line.product_uom_qty or 1.0
        for svc_line in self._luumos_aftership_adjacent_service_lines(
                all_order_lines, replaced_line):
            price_unit += svc_line.price_unit / orig_qty
        if price_unit < 0:
            _logger.warning(
                "Exchange on %s: adjacent service lines priced what was paid "
                "for %s at %.2f, below zero. Using the line's own price_unit "
                "%.2f; check that order's discount lines.",
                self.name, replaced_line.product_id.display_name,
                price_unit, replaced_line.price_unit)
            return replaced_line.price_unit
        return price_unit

    def _luumos_aftership_exchange_market_price(self, product):
        """Extension point: today's price of ``product`` in this order's market.

        Return ``(price, reason)``: a float in the order currency, or
        ``(None, reason)`` with a sentence saying why no price is available.
        Override it in a sales-channel integration that knows the price the
        shopper sees (market or country prices). The default has no answer.
        """
        self.ensure_one()
        return None, "no sales channel prices exchanges for this order"

    def _luumos_aftership_discount_product(self):
        """Extension point: the service product for exchange discount lines.

        The default is the Exchange Discount Product of the AfterShip
        connector.
        """
        self.ensure_one()
        instance = self.env["luumos.aftership.connector"].search(
            [("store_id", "!=", False)], limit=1)
        return instance.luumos_aftership_discount_product_id

    def _luumos_aftership_can_return_without_rma(self):
        """Extension point: may the Create Return wizard work in Odoo only?

        Called for orders that were never synced to AfterShip. True lets
        the wizard create the return picking, the negative lines and later
        the credit note without an AfterShip RMA. The default follows the
        "Odoo-only Returns" option of the AfterShip connector.
        """
        self.ensure_one()
        instance = self.env["luumos.aftership.connector"].search(
            [("store_id", "!=", False)], limit=1)
        return bool(instance.luumos_aftership_allow_odoo_only_returns)

    def _luumos_aftership_return_fee_product(self):
        """Extension point: the service product for return fee lines.

        The default is the Return Fee Product of the AfterShip connector.
        """
        self.ensure_one()
        instance = self.env["luumos.aftership.connector"].search(
            [("store_id", "!=", False)], limit=1)
        return instance.luumos_aftership_return_fee_product_id

    def _luumos_aftership_exchange_list_price(self, product, quantity):
        """Today's list price of `product` for this order.

        With the price source "Pricelist rule, then the sales channel" (the
        default), a pricelist rule for the product wins. Without one, a
        pricelist would silently fall back to the product's base price
        converted at the day's rate, which can be far from what the store
        sells at in that currency, so the sales channel is asked first
        (`_luumos_aftership_exchange_market_price`). The conversion stays as
        the last resort, with a warning naming the order so the line can be
        corrected before the return is received.

        With "Pricelist only", the pricelist price is used, rule or not.
        """
        date = self.date_order or fields.Datetime.now()
        pricelist = self.pricelist_id
        instance = self.env["luumos.aftership.connector"].search(
            [("store_id", "!=", False)], limit=1)
        source = instance.luumos_aftership_exchange_price_source or "pricelist_channel"
        reason = ""
        if source == "pricelist_channel":
            if pricelist:
                price, rule_id = pricelist._compute_price_rule(
                    product, quantity or 1.0, uom=product.uom_id, date=date,
                )[product.id]
                if rule_id:
                    return self._luumos_aftership_to_order_currency(price, pricelist)
            market_price, reason = self._luumos_aftership_exchange_market_price(product)
            if market_price is not None:
                return market_price

        if pricelist:
            price = self._luumos_aftership_to_order_currency(
                pricelist._get_product_price(
                    product, quantity or 1.0, uom=product.uom_id, date=date),
                pricelist)
        else:
            price = product.lst_price
        if source == "pricelist_channel":
            _logger.warning(
                "Exchange on %s: pricelist %s has no rule for %s and no sales "
                "channel could price it (%s). Falling back to %.2f %s, a "
                "conversion of the product's base price; correct the "
                "replacement line before the return is received.",
                self.name, pricelist.display_name if pricelist else "-",
                product.display_name, reason, price, self.currency_id.name)
        return price

    def _luumos_aftership_to_order_currency(self, price, pricelist):
        """`price`, expressed in the pricelist currency, in the order currency.

        Rounded to the order currency, so a converted fallback never lands on
        the sale order line with float noise.
        """
        if pricelist.currency_id and self.currency_id \
                and pricelist.currency_id != self.currency_id:
            price = pricelist.currency_id._convert(
                price, self.currency_id, self.company_id,
                self.date_order or fields.Date.today())
        if self.currency_id:
            return self.currency_id.round(price)
        return round(price, 2)

    def create_exchange_order_lines(self, exchange_specs):
        """Create the replacement lines of an AfterShip exchange.

        exchange_specs: list of (replacement_product, quantity, replaced_line),
        where `replaced_line` is the ORIGINAL positive sale.order.line the
        shopper is swapping out of.

        An exchange is an even swap: AfterShip reports a refund and checkout
        total of 0.00 and nothing is collected, so the shopper pays for the
        replacement exactly what they paid for the item it replaces. Two
        lines say so, with the discount reported, never folded into a net
        price:

            replacement product   at today's list price        165.00
            discount product      list - paid, negative         -20.00

        `paid` is the replaced line's `price_unit` plus its adjacent service
        lines (see `_luumos_aftership_exchange_paid_per_unit`), so the exchange
        invoice (list + discount) equals what the credit note returns and the
        two offset exactly.

        When the list price has DROPPED below what was paid there is no
        discount line and the replacement goes out at list: the shopper is
        not charged more than the price of the day, and the pair leaves a
        small residual credit in their favour (no refund is issued on an
        exchange).

        Both lines are returned so the caller tags both with the exchange
        picking. Shipping and handling lines are not duplicated: they were
        charged once for the order and a swap does not charge them again.
        """
        self.ensure_one()
        SaleLine = self.env["sale.order.line"]
        all_order_lines = list(self.order_line)
        max_seq = max((l.sequence for l in all_order_lines), default=10)
        discount_product = self._luumos_aftership_discount_product()

        all_vals = []
        for product, quantity, replaced_line in exchange_specs:
            quantity = int(quantity)
            if quantity <= 0 or not product or not replaced_line:
                continue
            list_price = self._luumos_aftership_exchange_list_price(product, quantity)
            paid = self._luumos_aftership_exchange_paid_per_unit(all_order_lines, replaced_line)
            discount_per_unit = round(list_price - paid, 2)
            max_seq += 1
            all_vals.append({
                "product_id": product.id,
                "order_id": self.id,
                "company_id": self.company_id.id,
                "product_uom_id": product.uom_id.id,
                "price_unit": list_price,
                "product_uom_qty": quantity,
                "tax_ids": replaced_line.tax_ids.ids,
                "analytic_distribution": replaced_line.analytic_distribution,
                "sequence": max_seq,
            })
            if discount_per_unit > 0 and discount_product:
                max_seq += 1
                all_vals.append({
                    "name": _("Discount for %s") % (product.name or product.display_name),
                    "product_id": discount_product.id,
                    "order_id": self.id,
                    "company_id": self.company_id.id,
                    "product_uom_id": discount_product.uom_id.id,
                    "price_unit": -discount_per_unit * quantity,
                    "product_uom_qty": 1,
                    "tax_ids": replaced_line.tax_ids.ids,
                    "analytic_distribution": replaced_line.analytic_distribution,
                    "sequence": max_seq,
                })
            elif discount_per_unit > 0:
                _logger.error(
                    "Exchange on %s: no exchange discount product is "
                    "configured, so the %.2f per-unit difference between list "
                    "%.2f and paid %.2f could not be recorded. The replacement "
                    "goes out at list price; set the Exchange Discount Product "
                    "on the AfterShip connector and add the discount line by "
                    "hand.",
                    self.name, discount_per_unit, list_price, paid)
            elif discount_per_unit < 0:
                _logger.info(
                    "Exchange on %s: %s lists at %.2f today, below the %.2f "
                    "paid. Priced at list, no discount line; the credit note "
                    "leaves %.2f in the shopper's favour. No refund is issued "
                    "on an exchange.",
                    self.name, product.display_name, list_price, paid,
                    -discount_per_unit * quantity)

        if not all_vals:
            return SaleLine
        return SaleLine.create(all_vals)

    def _luumos_aftership_return_allocation(self, order_line, quantity, consumed):
        """Extension point: which lines a returned quantity is credited from.

        ``order_line`` is the positive line the goods shipped on; return a
        list of ``(credit_line, qty)`` pairs. Override it when another line
        should take the credit, for example a free replacement standing in
        for a paid line. ``consumed`` is a dict (line id -> qty) shared across
        one return, to keep two items of one return from being credited from
        the same unit. The default credits ``order_line`` itself.
        """
        return [(order_line, quantity)]

    def _luumos_aftership_return_line_vals(self, credit_line, qty, reason):
        """Extension point: extra values for a negative return line.

        Called for each product line and each mirrored service line of a
        return, with the line it is credited from. Return a dict merged into
        the line's values, for example to tell a sales-channel integration
        which original line the return belongs to. The default adds nothing.
        """
        return {}

    def create_return_order_lines(self, product_qty_pairs):
        """Create negative SO lines for a return.

        product_qty_pairs: list of (product.product, quantity, reason) tuples
        Returns: created sale.order.line records (product + service lines)

        After each product line, mirrors the adjacent service lines of the
        credited line (`_luumos_aftership_adjacent_service_lines`) with
        proportionally scaled prices. Remaining quantity is tracked per
        positive line, so a partly returned line stays returnable.
        """
        self.ensure_one()
        all_order_lines = list(self.order_line)
        SaleLine = self.env["sale.order.line"]
        max_seq = max((l.sequence for l in all_order_lines), default=10)

        # Track REMAINING QUANTITY per positive line, not "this line is used
        # up": a customer who bought two and returns them one at a time must
        # still be able to return the second. Quantities are consumed
        # oldest-positive-line-first, the same way the wizard and
        # qty_returned reason about the order.
        remaining_by_line = {
            pos.id: pos.product_uom_qty
            for pos in all_order_lines if pos.product_uom_qty > 0
        }
        for line in self.order_line:
            if line.product_uom_qty >= 0:
                continue
            to_consume = -line.product_uom_qty
            for pos in all_order_lines:
                if to_consume <= 0:
                    break
                if pos.product_id != line.product_id or pos.product_uom_qty <= 0:
                    continue
                take = min(to_consume, remaining_by_line.get(pos.id, 0.0))
                if take <= 0:
                    continue
                remaining_by_line[pos.id] -= take
                to_consume -= take

        all_vals = []
        # Capacity allocated within this call (line id -> qty), shared with
        # `_luumos_aftership_return_allocation`.
        consumed = {}
        for product, quantity, ret_reason in product_qty_pairs:
            ret_reason = self._luumos_aftership_known_return_reason(ret_reason)
            quantity = int(quantity)
            if quantity <= 0:
                continue

            # Match to a positive SO line that still has units to return.
            candidates = [
                l for l in all_order_lines
                if l.product_id == product
                and l.product_uom_qty > 0
                and remaining_by_line.get(l.id, 0.0) > 0
            ]
            order_line = candidates[0] if candidates else None
            if not order_line:
                continue

            # Never negate more than is still returnable on that line.
            quantity = int(min(quantity, remaining_by_line[order_line.id]))
            if quantity <= 0:
                continue
            remaining_by_line[order_line.id] -= quantity

            allocations = self._luumos_aftership_return_allocation(
                order_line, quantity, consumed)
            for credit_line, qty in allocations:
                qty = int(qty)
                if qty <= 0:
                    continue
                orig_qty = credit_line.product_uom_qty

                # --- product line ---
                max_seq += 1
                all_vals.append({
                    "product_id": product.id,
                    "order_id": self.id,
                    "company_id": self.company_id.id,
                    "product_uom_id": product.uom_id.id,
                    "price_unit": credit_line.price_unit,
                    "product_uom_qty": -qty,
                    "tax_ids": credit_line.tax_ids.ids,
                    "analytic_distribution": credit_line.analytic_distribution,
                    "sequence": max_seq,
                    "luumos_aftership_return_origin_line_id": credit_line.id,
                    "luumos_aftership_return_reason": ret_reason,
                    **self._luumos_aftership_return_line_vals(
                        credit_line, qty, ret_reason),
                })

                # --- mirrored service lines ---
                # Same adjacency rule the exchange path prices with, so a
                # credit note and its exchange invoice never disagree about
                # which service lines belong to a product line.
                for svc_line in self._luumos_aftership_adjacent_service_lines(
                        all_order_lines, credit_line):
                    scaled_price = (
                        (svc_line.price_unit / orig_qty * qty)
                        if orig_qty != 0
                        else 0
                    )
                    max_seq += 1
                    all_vals.append({
                        "name": svc_line.name,
                        "product_id": svc_line.product_id.id,
                        "order_id": self.id,
                        "tax_ids": svc_line.tax_ids.ids,
                        "analytic_distribution": svc_line.analytic_distribution,
                        "product_uom_qty": -1,
                        "price_unit": scaled_price,
                        "sequence": max_seq,
                        "luumos_aftership_return_origin_line_id": svc_line.id,
                        "luumos_aftership_return_reason": ret_reason,
                        **self._luumos_aftership_return_line_vals(
                            svc_line, 1, ret_reason),
                    })

        if not all_vals:
            return SaleLine
        return SaleLine.create(all_vals)


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    qty_returned = fields.Float(
        string="Returned",
        digits="Product Unit of Measure",
        compute="_compute_qty_returned",
        store=True,
        help="Quantity of this product on this sale order that has been returned. "
             "Computed from negative-qty SO lines on the same order, same product "
             "— matches the source of truth used by the AfterShip return wizard and "
             "the return webhook. Stays 0 on the negative (return) lines themselves.",
    )

    @api.depends(
        "product_id",
        "product_uom_qty",
        "order_id.order_line.product_id",
        "order_id.order_line.product_uom_qty",
    )
    def _compute_qty_returned(self):
        for line in self:
            # Negative (return) lines themselves report 0 — the count belongs
            # on the original positive line.
            if not line.product_id or line.product_uom_qty <= 0:
                line.qty_returned = 0.0
                continue
            line.qty_returned = sum(
                -other.product_uom_qty
                for other in line.order_id.order_line
                if other.product_id == line.product_id
                and other.product_uom_qty < 0
            )

