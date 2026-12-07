# -*- coding: utf-8 -*-
import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)


def _luumos_aftership_product_returnable_qty(order, product):
    """Units of `product` on `order` delivered and not yet returned.

    Delivered is summed over every positive line of the product (a paid line
    and a free [Replacement] both count). Returned is the live sum of the
    negative lines, cross-checked against the stored qty_returned (which can
    go stale after raw-SQL repairs): the higher one wins, so a stale
    value can never re-open a fully returned product.
    """
    positives = order.order_line.filtered(
        lambda l: l.product_id == product and l.product_uom_qty > 0)
    delivered = sum(positives.mapped("qty_delivered"))
    returned = sum(
        -l.product_uom_qty
        for l in order.order_line
        if l.product_id == product and l.product_uom_qty < 0
    )
    stored = max(positives.mapped("qty_returned") or [0.0])
    return delivered - max(returned, stored)


class AftershipReturnWizard(models.TransientModel):
    _name = "luumos.aftership.return.wizard"
    _description = "AfterShip Create Return Wizard"

    sale_order_id = fields.Many2one("sale.order", required=True, readonly=True)
    line_ids = fields.One2many("luumos.aftership.return.wizard.line", "wizard_id", string="Products")
    # The wizard is the second way an exchange
    # reaches Odoo — customer care keys the swap for a shopper (e.g. on the
    # phone).
    # AfterShip's Returns API cannot file an exchange of any kind, so the
    # exchange is built here in full and no AfterShip RMA exists for it.
    is_exchange = fields.Boolean(compute="_compute_is_exchange")
    exchange_release_mode = fields.Selection(
        [
            ("instance", "Use the connector setting"),
            ("on_receipt", "Hold until the return is received"),
            ("manual", "Hold until released manually"),
            ("immediate", "Ship now"),
        ],
        string="Replacement Release",
        default="instance",
        required=True,
        help="When the replacement delivery may ship. The connector setting "
             "is the default used for portal exchanges; the override applies "
             "to this exchange only.",
    )

    @api.depends("line_ids.exchange_product_id", "line_ids.qty_to_return")
    def _compute_is_exchange(self):
        for wizard in self:
            wizard.is_exchange = any(
                l.exchange_product_id and l.qty_to_return > 0 for l in wizard.line_ids
            )

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        order_id = self.env.context.get("active_id")
        if not order_id:
            return res
        order = self.env["sale.order"].browse(order_id)
        res["sale_order_id"] = order.id

        seen = set()
        lines = []
        for line in order.order_line:
            if line.product_uom_qty <= 0:
                continue
            if line.product_id.id in seen:
                continue
            if line.product_id.type == "service":
                continue
            if line.qty_delivered <= 0:
                continue
            # Don't even OFFER products that are already fully
            # returned. Counted per PRODUCT, not per line: negative
            # lines and the stored qty_returned are per product, so a paid
            # line plus a free [Replacement] of the same product with one
            # return would show "delivered 1, returned 1" on BOTH lines and
            # the wizard would offer nothing, although one unit is still out.
            remaining = _luumos_aftership_product_returnable_qty(order, line.product_id)
            if remaining <= 0:
                continue
            seen.add(line.product_id.id)
            # To Return defaults to 0 — the operator explicitly types what
            # comes back rather than confirming a prefilled quantity.
            # action_approve skips 0-qty lines and caps entered values at the
            # remaining returnable quantity.
            lines.append((0, 0, {
                "sale_order_line_id": line.id,
                "qty_to_return": 0,
            }))
        res["line_ids"] = lines
        return res

    # ------------------------------------------------------------------
    # Exchange checks
    # ------------------------------------------------------------------
    def _luumos_aftership_open_exchange_pickings(self):
        """Incoming exchange pickings on this order that are not finished."""
        self.ensure_one()
        return self.sale_order_id.picking_ids.filtered(
            lambda p: p.picking_type_code == "incoming"
            and p.luumos_aftership_is_exchange
            and p.state not in ("done", "cancel")
        )

    def _luumos_aftership_check_exchange_lines(self, active_lines):
        """Refuse anything the receipt-time money flow could not resolve.

        `active_lines` are the wizard lines with a return quantity. The rules
        mirror what a portal exchange guarantees by construction:

        - all or nothing per run: a refund line and an exchange line on ONE
          return picking would make the credit note refund-shaped for the
          refund part while the exchange part expects an even swap; the
          money-wins rule would then park the exchange as "pending refund"
          and auto-resolve would refuse. Two wizard runs give two pickings.
        - same Return Group Tag, checked here and not only by the view
          domain, so an API or Studio bypass cannot pair across groups.
        - never the returned variant itself: that is a re-ship, not a swap.
        - one exchange in flight per order (one RMA, one picking).
        """
        with_exchange = active_lines.filtered("exchange_product_id")
        if not with_exchange:
            return False
        without = active_lines - with_exchange
        if without:
            raise UserError(_(
                "Mix of refund and exchange: %s would be refunded while %s is "
                "exchanged. A return is either a refund or an exchange — "
                "create the refund and the exchange in two separate runs of "
                "this wizard."
            ) % (
                ", ".join(without.mapped("product_id.display_name")),
                ", ".join(with_exchange.mapped("product_id.display_name")),
            ))
        for wline in with_exchange:
            returned = wline.product_id
            replacement = wline.exchange_product_id
            tag = (returned.product_tmpl_id.luumos_aftership_return_group_tag or "").strip()
            rep_tag = (replacement.product_tmpl_id.luumos_aftership_return_group_tag or "").strip()
            if not tag:
                raise UserError(_(
                    "%s has no Return Group Tag, so no exchange product can "
                    "be offered for it. Set the tag on the product template "
                    "or process this line as a refund."
                ) % returned.display_name)
            if tag != rep_tag:
                raise UserError(_(
                    "%s (group %s) cannot be exchanged for %s (group %s): "
                    "only products of the same Return Group Tag exchange "
                    "evenly."
                ) % (returned.display_name, tag,
                     replacement.display_name, rep_tag or "-"))
            if replacement == returned:
                raise UserError(_(
                    "%s cannot be exchanged for itself. Choose another "
                    "variant or product of the same group."
                ) % returned.display_name)
        open_exchanges = self._luumos_aftership_open_exchange_pickings()
        if open_exchanges:
            raise UserError(_(
                "This order already has an exchange in progress (%s). Finish "
                "or cancel it before creating another one."
            ) % ", ".join(open_exchanges.mapped("name")))
        return True

    def action_approve(self):
        self.ensure_one()
        pairs = []
        exchange_by_product = {}
        active_lines = self.env["luumos.aftership.return.wizard.line"]
        for wline in self.line_ids:
            if wline.qty_to_return <= 0:
                continue
            sol = wline.sale_order_line_id
            if not sol or sol.qty_delivered <= 0:
                continue
            # Cap at what is still returnable for the PRODUCT: delivered
            # minus returned over all its lines.
            # create_return_order_lines then picks the line(s) to credit.
            remaining = max(
                _luumos_aftership_product_returnable_qty(sol.order_id, sol.product_id), 0.0)
            remaining -= sum(q for p, q, r in pairs if p == sol.product_id)
            if remaining <= 0:
                continue
            qty = min(wline.qty_to_return, remaining)
            if qty <= 0:
                continue
            reason = wline.return_reason_id.name if wline.return_reason_id else False
            pairs.append((sol.product_id, qty, reason))
            active_lines |= wline
            if wline.exchange_product_id:
                exchange_by_product[sol.product_id.id] = wline.exchange_product_id

        if not pairs:
            raise UserError(_("Please set a return quantity for at least one delivered product."))

        is_exchange = self._luumos_aftership_check_exchange_lines(active_lines)

        order = self.sale_order_id
        new_lines = order.with_context(luumos_aftership_return_own_picking=True).create_return_order_lines(
            [(p, q, r) for p, q, r in pairs])
        if not new_lines:
            # Create_return_order_lines dedups against lines
            # already negated by earlier returns — if every selected item
            # got skipped there, nothing sensible can happen downstream.
            # Raise so the wizard closes with a clear message instead of
            # silently "succeeding" with no effect.
            raise UserError(_(
                "Nothing was created — the selected items appear to have "
                "been returned already. Check the existing return "
                "transfers on this order."
            ))

        # Find the auto-created return picking and enqueue it to AfterShip
        new_picking = order._luumos_aftership_find_new_return_picking(new_lines)
        if not new_picking:
            # Never skip silently here: the wizard would close as if
            # successful, leaving an orphan negative line + procurement
            # picking with NO AfterShip return, no link and no error. Raising
            # a UserError rolls back the entire attempt, so nothing
            # half-created is left behind.
            raise UserError(_(
                "The return picking could not be located after creating the "
                "return lines. Everything has been rolled back — nothing was "
                "sent to AfterShip. Please try again; if this persists, "
                "check the order's incoming transfers."
            ))

        # Link SO lines to the return picking so credit note creation can find them
        new_lines.write({"luumos_aftership_return_picking_id": new_picking.id})

        # Procurement auto-creates the return picking with origin inherited
        # from the source picking name on warehouse setups where the
        # procurement group does not prefix returns. Match the convention
        # used by the webhook path: origin = "Return of <sale_order.name>".
        new_picking.origin = f"Return of {order.name}"

        # Store reason map on picking so the API call can use it
        reason_map = {str(p.id): r for p, _qty, r in pairs if r}
        if reason_map:
            new_picking.luumos_aftership_wizard_return_reasons = json.dumps(reason_map)

        # Build the exchange half. The negative lines just
        # created carry luumos_aftership_return_origin_line_id -> the original line, which is
        # where the paid price lives; the replacement quantity follows the
        # negative line, so a return capped by create_return_order_lines
        # never ships more replacements than items coming back.
        exchange_deliveries = self.env["stock.picking"]
        release_mode = None
        if is_exchange:
            specs = []
            for neg in new_lines:
                if neg.product_uom_qty >= 0 or not neg.luumos_aftership_return_origin_line_id:
                    continue
                replacement = exchange_by_product.get(neg.product_id.id)
                if not replacement:
                    continue
                specs.append((replacement, -neg.product_uom_qty, neg.luumos_aftership_return_origin_line_id))
            override = None if self.exchange_release_mode == "instance" else self.exchange_release_mode
            exchange_lines, exchange_deliveries, release_mode = \
                new_picking._luumos_aftership_build_exchange(specs, release_mode=override)
            if not exchange_lines:
                raise UserError(_(
                    "The return lines were created but no replacement line "
                    "could be built. Everything has been rolled back."
                ))
            if not exchange_deliveries:
                raise UserError(_(
                    "Replacement lines were created on %s but Odoo generated "
                    "no outgoing delivery for them — check the warehouse "
                    "route. Everything has been rolled back."
                ) % order.name)

        # Orders that never reached AfterShip (a counter sale, a pickingless
        # import) have no delivery to track. For those, skip the AfterShip
        # call; negative lines, the auto-created return picking and the
        # credit-note flow are identical. An exchange is never filed in
        # AfterShip either: the Returns API only creates refund-resolution
        # RMAs, and a refund-shaped RMA on an even swap would trip every
        # money guard downstream.
        synced_aftership = bool(order.luumos_aftership_order_id) and not is_exchange
        if synced_aftership:
            # Call AfterShip directly — immediate feedback, no queue needed.
            # NB: destructure to `_status` (not `_`). A bare `_` here would
            # shadow the module-level translation function `_` for the WHOLE
            # `action_approve` scope — Python decides variable scope
            # syntactically, so every earlier `_(...)` call in this method
            # would then raise UnboundLocalError before this line ever runs.
            ok, message, _status = new_picking._luumos_aftership_api_create_wizard_return()
            if not ok:
                raise UserError(message or _("Failed to create return in AfterShip."))
        elif not order.luumos_aftership_order_id \
                and not order._luumos_aftership_can_return_without_rma():
            raise UserError(_(
                "This order is not synced to AfterShip, so there is no RMA to "
                "create the return against. Sync the order first, or allow "
                "Odoo-only returns on the AfterShip connector."
            ))
        created_in = _("AfterShip and Odoo") if synced_aftership else _("Odoo")

        if is_exchange:
            note = _(
                "Exchange created from the Create Return wizard by %s: %s. Replacement delivery %s, release mode %s. "
                "No AfterShip RMA exists for this exchange — the shopper "
                "receives no AfterShip emails, so send the return "
                "instructions yourself."
            ) % (
                self.env.user.name,
                "; ".join(
                    "%s → %s" % (l.product_id.display_name,
                                 l.exchange_product_id.display_name)
                    for l in active_lines
                ),
                ", ".join(exchange_deliveries.mapped("name")),
                release_mode,
            )
            new_picking.message_post(body=note)
            order.message_post(body=note)

        # Let integrations announce the return (a sales channel, for
        # example). Savepointed: the return already exists in Odoo (and in
        # AfterShip), so a failure here is reported, never raised.
        sync_warning = None
        try:
            with self.env.cr.savepoint():
                new_picking._luumos_aftership_after_return_registered(new_lines, 0.0)
        except Exception as exc:
            _logger.exception(
                "AfterShip return wizard: follow-up sync failed for picking "
                "%s (return created OK in %s).", new_picking.name, created_in)
            sync_warning = str(exc)
            new_picking.message_post(body=_(
                "The follow-up sync failed after the return was created in "
                "%(where)s. Error: %(error)s"
            ) % {"where": created_in, "error": sync_warning})

        if sync_warning:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Exchange Created") if is_exchange else _("Return Created"),
                    "message": _(
                        "%s created in %s. The follow-up sync failed; check "
                        "the picking's chatter."
                    ) % (_("Exchange") if is_exchange else _("Return"), created_in),
                    "type": "warning",
                    "sticky": True,
                    "next": {"type": "ir.actions.act_window_close"},
                },
            }
        if is_exchange:
            return {
                "type": "ir.actions.client",
                "tag": "display_notification",
                "params": {
                    "title": _("Exchange Created"),
                    "message": _(
                        "Return %s and replacement delivery %s created in Odoo. "
                        "No AfterShip RMA — send the return instructions to "
                        "the customer."
                    ) % (new_picking.name, ", ".join(exchange_deliveries.mapped("name"))),
                    "type": "success",
                    "sticky": True,
                    "next": {"type": "ir.actions.act_window_close"},
                },
            }
        return {"type": "ir.actions.act_window_close"}


class AftershipReturnWizardLine(models.TransientModel):
    _name = "luumos.aftership.return.wizard.line"
    _description = "AfterShip Return Wizard Line"

    wizard_id = fields.Many2one("luumos.aftership.return.wizard", required=True, ondelete="cascade")
    sale_order_line_id = fields.Many2one("sale.order.line", string="Order Line", ondelete="cascade")
    product_id = fields.Many2one(
        "product.product", string="Product",
        related="sale_order_line_id.product_id", store=True,
    )
    qty_ordered = fields.Float(
        string="Ordered", digits="Product Unit of Measure",
        related="sale_order_line_id.product_uom_qty", store=True,
    )
    qty_delivered = fields.Float(
        string="Delivered", digits="Product Unit of Measure",
        related="sale_order_line_id.qty_delivered", store=True,
    )
    qty_returned = fields.Float(
        string="Returned", digits="Product Unit of Measure",
        related="sale_order_line_id.qty_returned", store=True,
    )
    qty_to_return = fields.Float(string="To Return", digits="Product Unit of Measure")
    return_reason_id = fields.Many2one("luumos.aftership.return.reason", string="Return Reason")

    # Exchange half of the wizard.
    return_group_tag = fields.Char(
        string="Group",
        related="product_id.product_tmpl_id.luumos_aftership_return_group_tag",
        help="Return Group Tag of the returned product. Only products with "
             "the same tag can be chosen as the exchange — the tag is the "
             "price group, which is what makes the swap even.",
    )
    # Two-step picker — model first, then the variant (size).
    exchange_tmpl_id = fields.Many2one(
        "product.template",
        string="Exchange for",
        help="Leave empty for a refund. Choose a model of the same Return "
             "Group Tag to turn this line into an exchange, then pick the "
             "variant. The return is booked as today and a replacement "
             "delivery is created on hold.",
    )
    exchange_product_id = fields.Many2one(
        "product.product",
        string="Variant",
        help="The exact variant the shopper gets. Filled automatically when "
             "the chosen model has a single variant.",
    )
    exchange_attribute_value_ids = fields.Many2many(
        "product.template.attribute.value",
        string="Attributes",
        related="exchange_product_id.product_template_attribute_value_ids",
        help="Attribute values (size, colour, ...) of the chosen variant.",
    )
    exchange_free_qty = fields.Float(
        string="Free",
        digits="Product Unit of Measure",
        compute="_compute_exchange_info",
        help="Free stock of the exchange product in the order's warehouse. "
             "Zero does not block — the replacement waits for stock.",
    )
    currency_id = fields.Many2one(
        "res.currency", related="wizard_id.sale_order_id.currency_id",
    )
    exchange_price_unit = fields.Monetary(
        string="List Price",
        currency_field="currency_id",
        compute="_compute_exchange_info",
        help="Today's list price the replacement line will carry. The "
             "discount line brings the shopper's cost to what they paid.",
    )

    @api.depends("exchange_product_id", "qty_to_return", "wizard_id.sale_order_id")
    def _compute_exchange_info(self):
        for line in self:
            product = line.exchange_product_id
            order = line.wizard_id.sale_order_id
            if not product or not order:
                line.exchange_free_qty = 0.0
                line.exchange_price_unit = 0.0
                continue
            ctx_product = product
            if order.warehouse_id:
                ctx_product = product.with_context(warehouse_id=order.warehouse_id.id)
            line.exchange_free_qty = ctx_product.free_qty
            # Informational only. For an order in a foreign currency the price
            # may come from the sales channel; never let that lookup break the
            # wizard.
            try:
                line.exchange_price_unit = order._luumos_aftership_exchange_list_price(
                    product, line.qty_to_return or 1.0
                )
            except Exception:
                _logger.exception(
                    "Return wizard: could not price %s on %s for display",
                    product.display_name, order.name,
                )
                line.exchange_price_unit = 0.0

    @api.onchange("exchange_tmpl_id")
    def _onchange_exchange_tmpl_id(self):
        """Model picked: drop a variant of another model, auto-pick a lone one."""
        for line in self:
            tmpl = line.exchange_tmpl_id
            if not tmpl:
                line.exchange_product_id = False
                continue
            if line.exchange_product_id.product_tmpl_id != tmpl:
                line.exchange_product_id = False
            if not line.exchange_product_id:
                candidates = tmpl.product_variant_ids.filtered(
                    lambda v: v.active and v != line.product_id
                )
                if len(candidates) == 1:
                    line.exchange_product_id = candidates

    @api.onchange("exchange_product_id")
    def _onchange_exchange_product_id(self):
        """Guard the pairing at input time; action_approve re-checks it."""
        for line in self:
            if not line.exchange_product_id:
                continue
            if line.exchange_product_id.product_tmpl_id != line.exchange_tmpl_id:
                line.exchange_tmpl_id = line.exchange_product_id.product_tmpl_id
            tag = (line.product_id.product_tmpl_id.luumos_aftership_return_group_tag or "").strip()
            rep_tag = (line.exchange_product_id.product_tmpl_id.luumos_aftership_return_group_tag or "").strip()
            if not tag or tag != rep_tag or line.exchange_product_id == line.product_id:
                line.exchange_product_id = False
                line.exchange_tmpl_id = False
                return {"warning": {
                    "title": _("Not exchangeable"),
                    "message": _(
                        "Only a different product with the same Return Group "
                        "Tag can be chosen as the exchange."
                    ),
                }}
