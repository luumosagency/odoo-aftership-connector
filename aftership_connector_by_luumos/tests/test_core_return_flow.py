# -*- coding: utf-8 -*-
"""A return end to end on plain Odoo, with no sales-channel bridge.

AfterShip return -> negative lines on their own return picking -> goods
received -> credit note (marked "return") -> credit note paid -> AfterShip
resolve queued. For the credit notes a bridge refunds, payment alone no
longer resolves: the bridge's refund does.
"""
from unittest.mock import patch

from odoo.tests import TransactionCase, tagged

from ..models.luumos_aftership_return import AccountMove as CoreMove


@tagged('post_install', '-at_install', 'luumos_aftership_core_return_flow')
class TestCoreReturnFlow(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.wh = cls.env.ref('stock.warehouse0')
        cls.partner = cls.env['res.partner'].create({'name': 'Return Buyer'})
        cls.product = cls.env['product.product'].create({
            'name': 'Trail Runner 42', 'type': 'consu', 'is_storable': True,
            'list_price': 120.0, 'invoice_policy': 'order',
        })
        cls.env['stock.quant']._update_available_quantity(
            cls.product, cls.wh.lot_stock_id, 5)
        cls.Picking = type(cls.env['stock.picking'])

    def setUp(self):
        super().setUp()
        self.enqueued = []
        enqueue = patch.object(
            self.Picking, '_luumos_aftership_enqueue_return_action',
            lambda picking, action: self.enqueued.append((picking, action)))
        receive = patch.object(
            self.Picking, '_luumos_aftership_receive_return_items', lambda picking: True)
        for patcher in (enqueue, receive):
            patcher.start()
            self.addCleanup(patcher.stop)

    def _received_return(self, rma='RMA0001'):
        order = self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'warehouse_id': self.wh.id,
            'order_line': [(0, 0, {
                'product_id': self.product.id,
                'product_uom_qty': 1,
                'price_unit': 120.0,
            })],
        })
        order.action_confirm()
        delivery = order.picking_ids
        delivery.action_assign()
        delivery.move_ids.write({'quantity': 1, 'picked': True})
        delivery.button_validate()

        new_lines = order.with_context(
            luumos_aftership_return_own_picking=True,
        ).create_return_order_lines([(self.product, 1, 'Too big')])
        picking = order._luumos_aftership_find_new_return_picking(new_lines)
        picking.write({'luumos_aftership_return_id': rma, 'luumos_aftership_return_rma_number': rma})
        new_lines.write({'luumos_aftership_return_picking_id': picking.id})
        picking.action_assign()
        picking.move_ids.write({'quantity': 1, 'picked': True})
        picking.button_validate()
        credit_note = order.invoice_ids.filtered(lambda m: m.move_type == 'out_refund')
        return order, picking, credit_note

    def _pay(self, move):
        self.env['account.payment.register'].with_context(
            active_model='account.move', active_ids=move.ids,
        ).create({})._create_payments()

    def test_receiving_the_return_posts_a_credit_note_marked_return(self):
        _order, picking, credit_note = self._received_return()
        self.assertEqual(picking.state, 'done')
        self.assertEqual(len(credit_note), 1)
        self.assertEqual(credit_note.state, 'posted')
        self.assertEqual(credit_note.luumos_aftership_document_kind, 'return')
        self.assertAlmostEqual(credit_note.amount_untaxed, 120.0, places=2)

    def test_paying_the_credit_note_resolves_the_return(self):
        _order, picking, credit_note = self._received_return()
        self.assertFalse(self.enqueued, 'nothing is resolved before the refund')
        self._pay(credit_note)
        self.assertIn(credit_note.payment_state, ('paid', 'in_payment'))
        self.assertIn((picking, 'resolve'), self.enqueued)

    def test_a_credit_note_a_bridge_refunds_is_not_resolved_by_payment(self):
        _order, _picking, credit_note = self._received_return()
        with patch.object(
                type(self.env['account.move']), '_luumos_aftership_awaits_external_refund',
                lambda move: True):
            self._pay(credit_note)
        self.assertFalse(
            [action for _p, action in self.enqueued if action == 'resolve'])

    def test_naming_a_refund_field_makes_every_credit_note_await_it(self):
        # The core default, called directly: an installed bridge narrows it.
        _order, _picking, credit_note = self._received_return()
        Move = type(self.env['account.move'])
        with patch.object(Move, '_luumos_aftership_refund_id_fields', lambda move: ()):
            self.assertFalse(CoreMove._luumos_aftership_awaits_external_refund(credit_note))
        with patch.object(Move, '_luumos_aftership_refund_id_fields', lambda move: ('ref',)):
            self.assertTrue(CoreMove._luumos_aftership_awaits_external_refund(credit_note))

    def test_the_credit_note_hook_runs_once_per_refund_return(self):
        calls = []
        with patch.object(
                self.Picking, '_luumos_aftership_after_credit_note',
                lambda picking, credit_note: calls.append((picking, credit_note))):
            _order, picking, credit_note = self._received_return()
        self.assertEqual(calls, [(picking, credit_note)])

    def test_the_return_registered_hook_is_a_no_op_by_default(self):
        _order, picking, _credit_note = self._received_return()
        self.assertIsNone(
            picking._luumos_aftership_after_return_registered(
                self.env['sale.order.line'], 0.0))
