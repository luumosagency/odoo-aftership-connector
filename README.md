# AfterShip Connector for Odoo, by Luumos

An open-source connector between **Odoo 18, 19 and 20** and **AfterShip**:
shipment tracking, delivery checkpoints, and AfterShip Returns turned into Odoo return
pickings, credit notes and exchanges.

<p><picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/banner-dark.png">
  <img src="docs/banner-light.png" alt="AfterShip, connected to Odoo by Luumos" width="100%">
</picture></p>

Switching from another AfterShip integration while your shop keeps shipping,
or need it adapted to your business? See [Work with Luumos](#work-with-luumos).

> **Status: pre-release.** The code is being prepared for its first tagged
> release. Until that tag exists, expect breaking changes and do not install it
> on a production database.

## Versions

The connector is available for Odoo 18, 19 and 20, with the same features.
Each Odoo version has its own branch. You are on the branch for **Odoo 19**.

| Odoo | Branch | Python | PostgreSQL |
|------|--------|--------|------------|
| 18.0 | [`18.0`](https://github.com/luumosagency/odoo-aftership-connector/tree/18.0) | 3.10 to 3.14 | 12 or newer |
| 19.0 | [`19.0`](https://github.com/luumosagency/odoo-aftership-connector/tree/19.0) | 3.10 to 3.14 | 13 or newer |
| 20.0 | [`20.0`](https://github.com/luumosagency/odoo-aftership-connector/tree/20.0) | 3.12 to 3.14 | 16 or newer |

Python and PostgreSQL versions are those Odoo itself requires.

## What it does

- **Tracking:** every validated delivery with a carrier and a tracking number
  is registered in AfterShip. Carriers can be excluded per carrier (for
  example labels that never carry a number).
- **Delivery status in Odoo:** the AfterShip status shows on the delivery and
  the sale order. Each status change and each carrier checkpoint lands in the
  chatter as an internal note, oldest first, without duplicates.
- **Delivery exceptions:** a delivery exception opens one task in the project
  you choose, assigned to the people you choose. Later exceptions on the same
  parcel add to that task.
- **Orders, products and stock:** sale orders, products and stock levels are
  sent to AfterShip's commerce API, so its returns portal knows what was sold.
- **AfterShip Returns:** a return submitted in the portal becomes negative sale
  order lines and an incoming return picking in Odoo. Approve, refuse and
  receive from Odoo; receiving the goods posts the credit note, and paying the
  credit note marks the return refunded in AfterShip.
- **Exchanges:** the replacement delivery is created at once and held until
  the returned item is back (or released by hand, or immediately, as you
  choose). The credit note and the replacement invoice offset each other.
- **Return fees and reasons:** the return fee AfterShip reports is booked on
  the product you choose, with the right tax. The shopper's reason is kept on
  every return line.
- **Create returns from Odoo:** a wizard on the sale order raises a return or
  an exchange, in AfterShip and Odoo or in Odoo only.
- **Reliability:**
  - every sync goes through a queue with retries and a permanent-failure state;
  - webhooks are verified (HMAC-SHA256) and refused without a secret;
  - each API call is logged, and failures alert the people you choose by
    e-mail or in Discuss;
  - a watchdog notices queue crons that stopped running.

## Requirements

- Odoo 19.0 (Community or Enterprise) with Sales, Inventory, Invoicing and
  Project
- Python package `pycountry`
- An AfterShip account with Tracking, and AfterShip Returns for the return
  features

## Installation

```bash
pip install pycountry
# add this repository to your Odoo addons path, then:
odoo-bin -d <database> -i aftership_connector_by_luumos
```

Then, in Odoo:

1. **AfterShip > Configuration > Settings:** enter your AfterShip API key and
   the webhook secrets.
2. **AfterShip > Configuration > Instances:** create an instance, choose its
   pricelist and press **Create Store**. Odoo creates the store in AfterShip
   and fills in its store ID. Then set up return rules, return reasons, the
   return fee product and the exchange options.
3. Back in the settings, switch on what should run by itself: **Auto Sync
   Tracking**, **Orders**, **Deliveries**, **Stock** and **Returns**. All of
   them are off after installation.
4. In AfterShip, point the tracking webhook to
   `https://<your-odoo>/luumos_aftership/webhook` and the returns webhook to
   `https://<your-odoo>/luumos_aftership/webhook/returns`.

## With Shopify

Install [Shopify Connector by Luumos](https://github.com/luumosagency/odoo-shopify-connector)
as well, and the bridge `aftership_shopify_by_luumos` from this repository
installs with it. On a Shopify order it:

- finds the order of an AfterShip return by its Shopify order id or name;
- creates the return in Shopify when the goods are received, with the
  shopper's reason mapped to Shopify's return reasons (map your own portal
  reasons under the instance's Return Reasons) and their wording as the note;
- cancels the Shopify return when you refuse the AfterShip return;
- creates exchanges in Shopify as exchanges, priced for the shopper's market,
  and never refunds the credit note of an exchange;
- resolves the AfterShip return once Shopify has refunded it;
- sends the product's online-store link to AfterShip;
- keeps the Shopify order workflow from invoicing lines an open return owns.

Turn on **Send Returns to Shopify** on the Shopify store for returns to reach
Shopify. Orders from your other channels keep the plain Odoo behaviour.

## Extending

Sales channels (web shops, marketplaces, point of sale) and warehouses (3PL)
connect through extension points with safe defaults. See
[EXTENDING.md](EXTENDING.md). The module `aftership_shopify_by_luumos` is a
complete example.

## Work with Luumos

The connector is free and stays free. When you want the people who built it at
your side, talk to us directly.

### Switching integrations in a running business

Your shop keeps shipping while you move. Open returns, refunds and exchanges
stay consistent between AfterShip and Odoo, and nothing is booked twice. We
plan the switch with you, rehearse it on a copy of your database, run the
cutover and stay with you through the first weeks live.

### Customization

Bridges to your sales channels, warehouse (3PL) and carriers, your own return
rules, reports, or a process only your business has. Built on the connector's
extension points, so your changes survive updates. Support retainers are
available.

### Looking for a partner

Need an implementation partner for Odoo and AfterShip, or are you an Odoo
partner or agency who wants to offer this connector to your clients? We work
with you on projects, as a second line behind your support team, or hand in
hand on the whole rollout.

**Contact:** Franco Steiner, [franco@luumos.ch](mailto:franco@luumos.ch),
[luumos.ch](https://luumos.ch)

## Contributing

Issues and pull requests are welcome. Please run the module's test suite before
opening a pull request.

## License

[LGPL-3.0](LICENSE). Copyright Luumos Agency by Franco Steiner.
