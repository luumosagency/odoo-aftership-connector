# -*- coding: utf-8 -*-
"""AfterShip work contending on shared rows.

Three faces of one problem: an execution-log row rolled back with the work
that made the call, Discuss/email alerts that poisoned the cron transaction,
and lost lock races on `product_product` that were booked as line failures
(an attempt spent, an alert mailed) although the next tick succeeds.
"""
import uuid
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..models.luumos_aftership_queue_retry_mixin import luumos_aftership_is_concurrency_error


class _Deadlock(Exception):
    pgcode = "40P01"


class _Serialization(Exception):
    pgcode = "40001"


@tagged("post_install", "-at_install", "luumos_aftership_concurrency")
class TestAftershipConcurrencyClassifier(TransactionCase):

    def test_lock_races_are_recognised(self):
        self.assertTrue(luumos_aftership_is_concurrency_error(_Deadlock()))
        self.assertTrue(luumos_aftership_is_concurrency_error(_Serialization()))

    def test_a_wrapped_lock_race_is_recognised(self):
        try:
            try:
                raise _Deadlock()
            except _Deadlock as inner:
                raise RuntimeError("cron step failed") from inner
        except RuntimeError as outer:
            self.assertTrue(luumos_aftership_is_concurrency_error(outer))

    def test_ordinary_errors_are_not(self):
        self.assertFalse(luumos_aftership_is_concurrency_error(ValueError("boom")))
        self.assertFalse(luumos_aftership_is_concurrency_error(None))


@tagged("post_install", "-at_install", "luumos_aftership_concurrency")
class TestAftershipExecutionLogSurvivesRollback(TransactionCase):

    def test_the_row_outlives_the_callers_rollback(self):
        endpoint = "https://api.aftership.com/test/%s" % uuid.uuid4().hex
        with self.assertRaises(RuntimeError):
            with self.env.cr.savepoint():
                self.env["luumos.aftership.execution.log"]._record_call(
                    "POST", endpoint, 201, 12, request_payload='{"a": 1}',
                    response_body='{"ok": true}')
                raise RuntimeError("the wizard raises after the call")
        # Read from a third cursor: the row was committed on its own.
        with self.registry.cursor() as cr:
            cr.execute("SELECT http_method, status_code, request_payload "
                       "FROM luumos_aftership_execution_log WHERE endpoint = %s",
                       (endpoint,))
            rows = cr.fetchall()
            cr.execute("DELETE FROM luumos_aftership_execution_log WHERE endpoint = %s",
                       (endpoint,))
        self.assertEqual(rows, [("POST", 201, '{"a": 1}')])


@tagged("post_install", "-at_install", "luumos_aftership_concurrency")
class TestAftershipStockLockRace(TransactionCase):

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("aftership_connector_by_luumos.api_key", "k")
        self.instance = self.env["luumos.aftership.connector"].create({
            "name": "Test instance",
            "store_id": "store-1",
        })
        template = self.env["product.template"].create({
            "name": "Race Shoe", "type": "consu", "list_price": 100.0,
        })
        template.luumos_aftership_template_id = "tmpl-race"
        self.product = template.product_variant_ids[0]
        self.product.write({"default_code": "race_shoe",
                            "luumos_aftership_variant_id": "var-race"})
        queue = self.env["luumos.aftership.stock.data.queue"].create({
            "luumos_aftership_instance_id": self.instance.id,
        })
        self.line = self.env["luumos.aftership.stock.data.queue.line"].create({
            "luumos_aftership_queue_id": queue.id,
            "luumos_aftership_instance_id": self.instance.id,
            "luumos_aftership_product_id": self.product.id,
        })

    def _run_raising(self, exc):
        Queue = type(self.env["luumos.aftership.stock.data.queue"])

        def boom(*args, **kwargs):
            raise exc

        logs_before = self.env["luumos.aftership.log"].search_count([])
        with patch.object(Queue, "_luumos_aftership_compute_free_qty", boom):
            self.line._process_luumos_aftership_stock_queue_lines(manual=True)
        return self.env["luumos.aftership.log"].search_count([]) - logs_before

    def test_a_lost_race_spends_nothing_and_mails_nothing(self):
        new_logs = self._run_raising(_Deadlock("deadlock detected"))
        self.assertEqual(self.line.state, "draft")
        self.assertEqual(self.line.luumos_aftership_attempt_count, 0)
        self.assertEqual(new_logs, 0)

    def test_a_real_error_is_still_a_failure(self):
        new_logs = self._run_raising(ValueError("broken product"))
        self.assertEqual(self.line.state, "failed")
        self.assertEqual(self.line.luumos_aftership_attempt_count, 1)
        self.assertEqual(new_logs, 1)
