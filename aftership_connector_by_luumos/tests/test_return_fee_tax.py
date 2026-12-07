# -*- coding: utf-8 -*-
"""The return fee is gross, so it carries ONE included tax.

AfterShip's `cost_of_return` is what the shopper is charged. An OSS fiscal
position can map the fee product's tax to BOTH an included and an excluded
destination tax (e.g. `AT VAT 20% included` and `AT VAT 20% excluded`). Odoo's
own tax compute would then put both on the line, booking 8.95 as 10.44 and
refunding the shopper 1.49 short.
"""
from odoo.tests import TransactionCase, tagged


@tagged('post_install', '-at_install', 'luumos_aftership_return_fee_tax')
class TestAftershipReturnFeeTax(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        company = cls.env.company
        Tax = cls.env['account.tax']
        cls.tax_source = Tax.create({
            'name': 'TEST source 8.1% included', 'amount': 8.1, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'price_include_override': 'tax_included',
            'company_id': company.id,
        })
        cls.tax_at_incl = Tax.create({
            'name': 'TEST AT 20% included', 'amount': 20.0, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'price_include_override': 'tax_included',
            'company_id': company.id,
        })
        cls.tax_at_excl = Tax.create({
            'name': 'TEST AT 20% excluded', 'amount': 20.0, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'price_include_override': 'tax_excluded',
            'company_id': company.id,
        })
        cls.tax_zero_excl = Tax.create({
            'name': 'TEST 0% EX', 'amount': 0.0, 'amount_type': 'percent',
            'type_tax_use': 'sale', 'price_include_override': 'tax_excluded',
            'company_id': company.id,
        })
        cls.fee_product = cls.env['product.product'].create({
            'name': 'Return Fee Product', 'type': 'service',
            'taxes_id': [(6, 0, cls.tax_source.ids)],
        })
        cls.partner = cls.env['res.partner'].create({'name': 'Test Customer'})

    def _order(self, fiscal_position=None):
        return self.env['sale.order'].create({
            'partner_id': self.partner.id,
            'fiscal_position_id': fiscal_position.id if fiscal_position else False,
        })

    def _position(self, name, dest_taxes):
        # Odoo 19: a destination tax names the taxes it replaces.
        for dest in dest_taxes:
            dest.original_tax_ids = [(4, self.tax_source.id)]
        return self.env['account.fiscal.position'].create({
            'name': name,
            'tax_ids': [(6, 0, [dest.id for dest in dest_taxes])],
        })

    def _fee_taxes(self, order):
        picking = self.env['stock.picking'].new({})
        return picking._luumos_aftership_return_fee_taxes(order, self.fee_product)

    def test_the_austrian_double_mapping_keeps_only_the_included_tax(self):
        """One source tax, two destination rows."""
        position = self._position(
            'OSS B2C Oesterreich', [self.tax_at_incl, self.tax_at_excl])
        taxes = self._fee_taxes(self._order(position))
        self.assertEqual(taxes, self.tax_at_incl)

    def test_a_clean_position_is_left_alone(self):
        position = self._position('OSS B2C Deutschland', [self.tax_at_incl])
        self.assertEqual(
            self._fee_taxes(self._order(position)), self.tax_at_incl)

    def test_a_tax_excluded_mapping_is_kept_when_that_is_all_there_is(self):
        """Import/Export maps the fee to 0% EX — that one must survive."""
        position = self._position('Import/Export', [self.tax_zero_excl])
        self.assertEqual(
            self._fee_taxes(self._order(position)), self.tax_zero_excl)

    def test_without_a_fiscal_position_the_product_tax_is_used(self):
        self.assertEqual(self._fee_taxes(self._order()), self.tax_source)

    def test_the_booked_fee_line_totals_the_cost_of_return(self):
        """8.95 gross stays 8.95 on the order, not 10.44."""
        order = self._order(self._position(
            'OSS B2C Oesterreich', [self.tax_at_incl, self.tax_at_excl]))
        line = self.env['sale.order.line'].create({
            'order_id': order.id,
            'product_id': self.fee_product.id,
            'product_uom_qty': 1,
            'price_unit': 8.95,
            'tax_ids': [(6, 0, self._fee_taxes(order).ids)],
        })
        self.assertAlmostEqual(line.price_total, 8.95, places=2)
