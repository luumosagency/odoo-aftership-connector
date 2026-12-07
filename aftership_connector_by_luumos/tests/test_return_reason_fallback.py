# -*- coding: utf-8 -*-
"""The return reason is stored as AfterShip sends it.

AfterShip sends whatever wording a reason has in the returns portal. The
return line keeps it verbatim, so a reason the shop added or reworded later
can never drop the return.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install', 'luumos_aftership_return_reason')
class TestReturnReasonFallback(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.partner = cls.env['res.partner'].create({'name': 'Reason Buyer'})
        cls.product = cls.env['product.product'].create({
            'name': 'Canvas Sneaker', 'type': 'consu', 'list_price': 110.0,
        })

    def _return_lines(self, reason):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'price_unit': 110.0,
            })],
        })
        order.create_return_order_lines([(self.product, 1, reason)])
        return order.order_line.filtered(lambda l: l.product_uom_qty < 0)

    def test_a_reason_is_stored_as_sent(self):
        negatives = self._return_lines('Width too wide')
        self.assertTrue(negatives, 'the return lines are created')
        self.assertEqual(
            set(negatives.mapped('luumos_aftership_return_reason')), {'Width too wide'})

    def test_any_wording_is_accepted(self):
        for reason in ('Colour looks different online', 'Size too small'):
            negatives = self._return_lines(reason)
            self.assertEqual(
                set(negatives.mapped('luumos_aftership_return_reason')), {reason})

    def test_surrounding_spaces_are_trimmed(self):
        negatives = self._return_lines('  Arrived damaged ')
        self.assertEqual(
            set(negatives.mapped('luumos_aftership_return_reason')), {'Arrived damaged'})

    def test_no_reason_stays_empty(self):
        negatives = self._return_lines(False)
        self.assertTrue(negatives, 'a return without a reason is created')
        self.assertEqual(set(negatives.mapped('luumos_aftership_return_reason')), {False})

    def test_the_line_names_the_line_it_is_credited_from(self):
        negatives = self._return_lines('Size too small')
        positive = negatives.order_id.order_line.filtered(
            lambda l: l.product_uom_qty > 0)
        self.assertEqual(negatives.luumos_aftership_return_origin_line_id, positive)
