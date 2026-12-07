# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.tests import TransactionCase

ORDER_GID = "gid://shopify/Order/5550001001"


class BridgeCase(TransactionCase):
    """A Shopify store that sends returns to Shopify, and one Shopify order."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.wh = cls.env.ref("stock.warehouse0")
        cls.instance = cls.env["luumos.shopify.instance"].create({
            "name": "Bridge Test Shop",
            "company_id": cls.env.company.id,
            "luumos_shopify_shop_domain": "bridge-test.myshopify.com",
            "luumos_shopify_currency_code": cls.env.company.currency_id.name,
        })
        cls.instance.write({
            "state": "active",
            "luumos_shopify_return_sync_outbound": True,
        })
        cls.partner = cls.env["res.partner"].create({"name": "Return Buyer"})
        cls.product = cls.env["product.product"].create({
            "name": "Trail Runner 42", "type": "consu", "is_storable": True,
            "list_price": 120.0, "invoice_policy": "order",
        })
        cls.env["stock.quant"]._update_available_quantity(
            cls.product, cls.wh.lot_stock_id, 10)
        cls.Picking = type(cls.env["stock.picking"])

    def setUp(self):
        super().setUp()
        self.enqueued = []
        patchers = [
            patch.object(
                self.Picking, "_luumos_aftership_enqueue_return_action",
                lambda picking, action: self.enqueued.append((picking, action))),
            patch.object(
                self.Picking, "_luumos_aftership_receive_return_items", lambda picking: True),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def _order(self, shopify=True, qty=1, price=120.0):
        vals = {
            "partner_id": self.partner.id,
            "warehouse_id": self.wh.id,
            "order_line": [(0, 0, {
                "product_id": self.product.id,
                "product_uom_qty": qty,
                "price_unit": price,
            })],
        }
        if shopify:
            vals.update({
                "luumos_shopify_instance_id": self.instance.id,
                "luumos_shopify_external_id": ORDER_GID,
                "luumos_shopify_order_number": "#1001",
            })
        return self.env["sale.order"].create(vals)

    def _delivered(self, order):
        order.action_confirm()
        delivery = order.picking_ids
        delivery.action_assign()
        delivery.move_ids.write({"quantity": delivery.move_ids.product_uom_qty, "picked": True})
        delivery.button_validate()
        return delivery

    def _received_return(self, order, rma="RMA0001", reason="Size too small"):
        """An AfterShip return of one unit, received. Returns (picking, credit note)."""
        new_lines = order.with_context(
            luumos_aftership_return_own_picking=True,
        ).create_return_order_lines([(self.product, 1, reason)])
        picking = order._luumos_aftership_find_new_return_picking(new_lines)
        picking.write({"luumos_aftership_return_id": rma, "luumos_aftership_return_rma_number": rma})
        new_lines.write({"luumos_aftership_return_picking_id": picking.id})
        picking.action_assign()
        picking.move_ids.write({"quantity": 1, "picked": True})
        picking.button_validate()
        credit_note = order.invoice_ids.filtered(lambda m: m.move_type == "out_refund")
        return picking, credit_note

    def _pay(self, move):
        self.env["account.payment.register"].with_context(
            active_model="account.move", active_ids=move.ids,
        ).create({})._create_payments()
