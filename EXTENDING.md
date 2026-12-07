# Extending the AfterShip Connector

The core module `aftership_connector_by_luumos` works on plain Odoo: tracking,
delivery checkpoints, delivery-exception tasks, and AfterShip Returns turned
into return pickings, credit notes and exchanges. Everything that depends on
*where* an order was sold (a web shop, a marketplace, a point of sale) or on
*who* ships it (a warehouse or 3PL) goes through extension points.

An extension point is one of the methods listed below: it has a safe
default, and the core works unchanged when nothing overrides it. Like every
method of the module it starts with `_luumos_aftership_`, so a bridge never
collides with methods of Odoo or of other connectors; only the methods listed
here are meant to be overridden. Override one in your own module with
`_inherit` and call `super()` when you want to keep the default as a fallback:

```python
from odoo import models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def _luumos_aftership_order_lang(self):
        return self.my_channel_lang or super()._luumos_aftership_order_lang()
```

The module `aftership_shopify_by_luumos` in this repository is a complete
example: it connects the core to
[Shopify Connector by Luumos](https://github.com/luumosagency/odoo-shopify-connector).

## Orders and tracking

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_aftership_order_lang()` | `sale.order` | the customer's language | send the language the order was placed in (tracking page and notifications) |
| `_luumos_aftership_out_of_scope_reason()` | `sale.order` | `False` | keep orders of a channel out of AfterShip; return a sentence saying why |
| `_luumos_aftership_is_counter_sale()` | `stock.picking` | `False` | mark point-of-sale deliveries; a counter sale without a carrier is not tracked |
| `_luumos_aftership_exception_task_vals(vals, checkpoint)` | `stock.picking` | `vals` unchanged | add your own fields to a new delivery-exception task |
| `_luumos_aftership_derive_state()` | `res.partner` | empty recordset | derive a missing state (for example from the zip code) |
| `_luumos_aftership_product_url()` | `product.template` | `False` | send the product's storefront link |

## Returns

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_aftership_find_order_for_return(order_data, order_id, order_name)` | `sale.order` (model method) | match the AfterShip order id, then the order name | find the order by your channel's own reference |
| `_luumos_aftership_can_return_without_rma()` | `sale.order` | the instance's *Odoo-only Returns* option | allow the Create Return wizard on orders never synced to AfterShip |
| `_luumos_aftership_return_allocation(line, qty, consumed)` | `sale.order` | `[(line, qty)]` | credit a return from another line (for example a free replacement) |
| `_luumos_aftership_return_line_vals(credit_line, qty, reason)` | `sale.order` | `{}` | add values to each negative return line |
| `_luumos_aftership_adjacent_service_lines(all_lines, line)` | `sale.order` | `[]` | link per-item service lines (a discount line) to a product line; returns credit them and exchanges price with them |
| `_luumos_aftership_return_fee_product()` | `sale.order` | the instance's *Return Fee Product* | choose the fee product per order |
| `_luumos_aftership_after_return_registered(new_lines, fee)` | `stock.picking` | nothing | announce a new return to a sales channel |
| `_luumos_aftership_after_return_refused()` | `stock.picking` | nothing | cancel the return on a sales channel after it was refused |
| `_luumos_aftership_own_return_label()` | `stock.picking` | `(False, False)` | supply the tracking number and carrier of a return label you printed |
| `_luumos_aftership_is_unannounced_return()` | `stock.picking` | `False` | recognise a return that arrived without an RMA; it is then created in AfterShip, approved and received |
| `_luumos_aftership_externally_declined()` | `stock.picking` | `False` | show a return as "Not Refundable" when the shop declined it |

## Credit notes and refunds

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_aftership_after_credit_note(credit_note)` | `stock.picking` | nothing | start the refund on a sales channel once the credit note of a refund return is posted |
| `_luumos_aftership_tag_document(kind)` | `account.move` | writes `luumos_aftership_document_kind` | add your own reporting tags to return and exchange documents |
| `_luumos_aftership_refund_id_fields()` | `account.move` | `()` | name the credit-note field your channel writes its refund id to; that write then resolves the AfterShip return (instead of the payment) |
| `_luumos_aftership_awaits_external_refund()` | `account.move` | `True` once a refund-id field is named | limit the refund-id rule to the credit notes your channel refunds; the others keep resolving when paid |
| `_luumos_aftership_is_external_refund_proven()` | `account.move` | `True` | require your channel's refund before a return shows "Refunded" |

Without a bridge, a credit note that becomes **paid** resolves the AfterShip
returns it covers. Once `_luumos_aftership_refund_id_fields()` names a field,
only the write of that field does, for every credit note for which
`_luumos_aftership_awaits_external_refund()` answers `True`.

## Exchanges

| Method | Model | Default | Override it to |
|---|---|---|---|
| `_luumos_aftership_exchange_market_price(product)` | `sale.order` | `(None, reason)` | price the replacement as the shopper sees it in their market |
| `_luumos_aftership_discount_product()` | `sale.order` | the instance's *Exchange Discount Product* | choose the discount product per order |
| `_luumos_aftership_exchange_return_received()` | `stock.picking` | nothing | create the exchange on a sales channel once the returned goods are back |

The exchange price follows the instance's *Exchange Price Source*: a
pricelist rule first, then `_luumos_aftership_exchange_market_price()`, then
the product price converted to the order currency.

## Invoicing while a return is open

An open AfterShip return or exchange owns the invoicing of its lines until
its credit note and exchange invoice exist. If your integration invoices
orders automatically, skip that step while
`order._luumos_aftership_return_flow_owns_invoicing()` answers `True`.

## Guidelines

- Keep overrides fast and free of network calls inside warehouse validation
  (`after_return_registered`, `after_credit_note`, `exchange_return_received`).
  Write a queue line and let a cron do the work.
- Never raise from these hooks for a recoverable problem: the return is
  already booked. Log it and post a note on the picking.
- Return the documented types. `None` and `False` are not interchangeable
  where a recordset is expected.
