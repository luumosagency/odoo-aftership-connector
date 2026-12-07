-- Runs only on a neutralized copy (test/dev databases, odoo-bin
-- neutralize), never on production. Keeps a production copy from talking
-- to AfterShip with production credentials.

DELETE FROM ir_config_parameter
 WHERE key IN ('aftership_connector_by_luumos.api_key',
               'aftership_connector_by_luumos.webhook_secret',
               'aftership_connector_by_luumos.returns_submitted_webhook_secret');

-- Stop this module's scheduled jobs. A later module update can switch
-- some back on; the blanked credentials above keep them from reaching anything.
UPDATE ir_cron
   SET active = false
 WHERE id IN (SELECT res_id FROM ir_model_data
              WHERE model = 'ir.cron' AND module = 'aftership_connector_by_luumos');
