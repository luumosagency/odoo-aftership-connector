# -*- coding: utf-8 -*-
"""Two AfterShip returns on one order must not share a picking.

A refund and an exchange raised a few minutes apart: without the guard, the
second return's move joins the first return's open picking, and stamping the
second RMA overwrites the first, so the first RMA has no picking left.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install', 'luumos_aftership_return_own_picking')
class TestReturnOwnPicking(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.wh = cls.env.ref('stock.warehouse0')
        cls.partner = cls.env['res.partner'].create({'name': 'Two Returns'})
        cls.fuego = cls.env['product.product'].create({
            'name': 'Test Shoe 42', 'type': 'consu', 'is_storable': True,
            'list_price': 135.0,
        })
        cls.smove = cls.env['product.product'].create({
            'name': 'Test Shoe 38', 'type': 'consu', 'is_storable': True,
            'list_price': 115.0,
        })
        for product in (cls.fuego, cls.smove):
            cls.env['stock.quant']._update_available_quantity(
                product, cls.wh.lot_stock_id, 5)

    def _shipped_order(self):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [(0, 0, {
                'product_id': product.id,
                'product_uom_qty': 1,
                'price_unit': product.list_price,
            }) for product in (self.fuego, self.smove)],
        })
        order.action_confirm()
        for delivery in order.picking_ids:
            delivery.action_assign()
            delivery.move_ids.write({'quantity': 1, 'picked': True})
            delivery.button_validate()
        return order

    def _returns(self, order):
        order.invalidate_recordset(['picking_ids'])
        return order.picking_ids.filtered(
            lambda p: p.picking_type_code == 'incoming')

    def _raise_return(self, order, product, rma, ctx=True):
        target = order.with_context(luumos_aftership_return_own_picking=True) if ctx else order
        new_lines = target.create_return_order_lines([(product, 1, 'Size too small')])
        picking = order._luumos_aftership_find_new_return_picking(new_lines)
        picking.write({'luumos_aftership_return_id': rma, 'luumos_aftership_return_rma_number': rma})
        return picking

    def test_a_second_return_gets_its_own_picking(self):
        order = self._shipped_order()
        first = self._raise_return(order, self.fuego, 'TESTRMA1')
        second = self._raise_return(order, self.smove, 'TESTRMA2')
        self.assertNotEqual(first, second)
        self.assertEqual(len(self._returns(order)), 2)
        self.assertEqual(first.luumos_aftership_return_id, 'TESTRMA1',
                         'the first RMA keeps its picking')
        self.assertEqual(first.move_ids.product_id, self.fuego)
        self.assertEqual(second.move_ids.product_id, self.smove)

    def test_without_the_flag_procurement_merges_as_before(self):
        order = self._shipped_order()
        first = self._raise_return(order, self.fuego, 'TESTRMA1', ctx=False)
        order.create_return_order_lines([(self.smove, 1, 'Size too small')])
        self.assertEqual(len(self._returns(order)), 1)
        self.assertEqual(set(first.move_ids.product_id.ids),
                         {self.fuego.id, self.smove.id})
