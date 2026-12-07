# -*- coding: utf-8 -*-
from odoo import api, fields, models


class AccountMove(models.Model):
    _inherit = "account.move"

    luumos_aftership_document_kind = fields.Selection(
        [("return", "Return"), ("exchange", "Exchange")],
        string="AfterShip Document",
        readonly=True,
        copy=False,
        index=True,
        help="Set on the documents an AfterShip return raises. Return: the "
             "credit note of a refund return. Exchange: the credit note and "
             "the replacement invoice of an exchange, which offset each other. "
             "Both are ordinary credit notes and invoices, so this field is "
             "what keeps returned and exchanged volume apart in reporting.",
    )
    luumos_aftership_is_exchange_credit_note = fields.Boolean(
        string="Exchange Credit Note",
        compute="_compute_luumos_aftership_is_exchange_credit_note",
        help="Set on the credit note raised for the returned goods of an "
             "AfterShip exchange. An exchange is an even swap: the shopper is "
             "owed nothing, so this credit note must never be paid out as a "
             "refund. It is offset by the invoice for the replacement instead.",
    )

    @api.depends(
        "move_type",
        "invoice_line_ids.sale_line_ids.luumos_aftership_return_picking_id.luumos_aftership_is_exchange",
    )
    def _compute_luumos_aftership_is_exchange_credit_note(self):
        for move in self:
            move.luumos_aftership_is_exchange_credit_note = bool(
                move.move_type == "out_refund"
                and move.invoice_line_ids.sale_line_ids
                .luumos_aftership_return_picking_id
                .filtered("luumos_aftership_is_exchange")
            )

    def _luumos_aftership_tag_document(self, kind):
        """Extension point: mark a document the return flow raised.

        ``kind`` is "return" or "exchange". The default writes
        ``luumos_aftership_document_kind``; override it to add your own reporting
        tags as well.
        """
        self.write({"luumos_aftership_document_kind": kind})
