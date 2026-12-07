# -*- coding: utf-8 -*-
"""Watchdog tick race.

Every AfterShip queue cron writes the tick. Written outside the savepoint, two
crons writing it together would abort the loser's whole transaction. The tick
is written inside the savepoint and a lost race is skipped with an INFO line.
"""
from unittest.mock import patch

from psycopg2 import errors

from odoo.tests import TransactionCase, tagged

from ..models.luumos_aftership_cron_health import AFTERSHIP_WATCHDOG_LAST_TICK_PARAM

OLD_TICK = '2020-01-01 00:00:00'
LOGGER = 'odoo.addons.aftership_connector_by_luumos.models.luumos_aftership_cron_health'


@tagged('post_install', '-at_install')
class TestAftershipWatchdogTickRace(TransactionCase):

    def setUp(self):
        super().setUp()
        self.Param = self.env['ir.config_parameter'].sudo()
        self.Param.set_param(AFTERSHIP_WATCHDOG_LAST_TICK_PARAM, OLD_TICK)
        self.Connector = self.env['luumos.aftership.connector']

    def test_a_lost_race_is_skipped_quietly_and_leaves_the_cursor_usable(self):
        with patch.object(type(self.Connector), '_luumos_aftership_check_queue_cron_health',
                          side_effect=errors.SerializationFailure()), \
                self.assertLogs(LOGGER, level='INFO') as logs:
            self.assertFalse(self.Connector._luumos_aftership_watchdog_tick())
        self.assertFalse([r for r in logs.records if r.levelname == 'ERROR'])
        # The tick stamp rolled back with the savepoint: it was written inside it.
        self.assertEqual(self.Param.get_param(AFTERSHIP_WATCHDOG_LAST_TICK_PARAM), OLD_TICK)
        self.env.cr.execute('SELECT 1')

    def test_a_normal_tick_stamps_and_runs_the_check(self):
        with patch.object(type(self.Connector), '_luumos_aftership_check_queue_cron_health',
                          return_value=None) as check:
            self.assertTrue(self.Connector._luumos_aftership_watchdog_tick())
        check.assert_called_once()
        self.assertNotEqual(self.Param.get_param(AFTERSHIP_WATCHDOG_LAST_TICK_PARAM), OLD_TICK)
