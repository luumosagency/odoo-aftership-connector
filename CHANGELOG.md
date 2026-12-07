# Changelog

## 20.0.1.0.0 (unreleased)

First public version of the AfterShip Connector by Luumos for Odoo 20.
Same features as 18.0.1.0.0.

## 19.0.1.0.0 (unreleased)

First public version of the AfterShip Connector by Luumos for Odoo 19.
Same features as 18.0.1.0.0.

## 18.0.1.0.0 (unreleased)

First public version of the AfterShip Connector by Luumos.

- Tracking: deliveries registered in AfterShip, carriers excludable, status
  and carrier checkpoints in the chatter, delivery-exception tasks.
- Orders, products and stock sent to AfterShip's commerce API.
- AfterShip Returns: return pickings and negative order lines from the
  returns portal, approve / refuse / receive from Odoo, credit notes on
  receipt, AfterShip resolved when the credit note is paid.
- Exchanges with a held replacement delivery and offsetting documents.
- Return fee and exchange discount products, exchange price source,
  Odoo-only returns.
- Create Return wizard for returns and exchanges.
- Queues with retries, API call log, alerts, cron watchdog.
- Webhooks verified with HMAC-SHA256 and refused without a secret.
- Extension points (`_luumos_aftership_*`) for sales channels and
  warehouses; see EXTENDING.md.
- `aftership_shopify_by_luumos`: bridge to Shopify Connector by Luumos.
  AfterShip returns become Shopify returns (with the shopper's reason mapped
  to Shopify's), refused returns are cancelled in Shopify, Shopify's refund
  resolves the AfterShip return, exchanges reach Shopify as exchanges priced
  for the shopper's market, and the order workflow does not invoice lines an
  open return owns.
