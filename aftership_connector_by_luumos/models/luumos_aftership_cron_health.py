# -*- coding: utf-8 -*-
"""Notice when a queue cron stops advancing, and stop it hanging.

A queue cron can freeze without being deactivated: `active` stays True and the
other queue crons keep running every minute, so nothing looks wrong from
outside. Its queue lines pile up in `draft`, every one with
`luumos_aftership_attempt_count = 0`: never attempted, never failed, so no failure
alert can fire. Nothing is pushed to AfterShip until the workers are recycled.

Two defences, because they cover different halves of the problem:

* `_luumos_aftership_check_queue_cron_health` notices a stall that has already
  happened and says so, whatever caused it.
* `luumos_aftership_apply_statement_timeout` stops the most likely cause. Every
  AfterShip HTTP call in this module carries an explicit timeout, so such a
  hang is almost certainly a Postgres lock wait inside the per-line cursor:
  Postgres applies no `statement_timeout` by default, so an UPDATE blocked on
  a row another transaction holds waits forever. The worker keeps the
  `ir_cron` row locked, the scheduler quietly skips the job every minute
  ("skipping locked job"), and only a worker restart frees it.
"""
import json
import logging

from odoo import _, api, fields, models
from odoo.service.model import PG_CONCURRENCY_EXCEPTIONS_TO_RETRY

_logger = logging.getLogger(__name__)

# The six per-minute queue crons. The auto-delete cron is deliberately absent:
# it is inactive, runs every 5 hours, and stalling it harms nobody.
AFTERSHIP_WATCHED_CRON_XMLIDS = (
    "aftership_connector_by_luumos.ir_cron_luumos_aftership_process_product_queue",
    "aftership_connector_by_luumos.ir_cron_luumos_aftership_process_stock_queue",
    "aftership_connector_by_luumos.ir_cron_luumos_aftership_process_delivery_queue",
    "aftership_connector_by_luumos.ir_cron_luumos_aftership_process_order_queue",
    "aftership_connector_by_luumos.ir_cron_luumos_aftership_process_return_queue",
    "aftership_connector_by_luumos.ir_cron_luumos_aftership_process_tracking_queue",
)

# How many of its own intervals a cron may miss before it counts as stalled.
# 15 × 1 minute = 15 minutes for the per-minute queue crons, and it scales by
# itself if an interval is ever changed.
AFTERSHIP_WATCHDOG_INTERVALS_PARAM = "aftership_connector_by_luumos.cron_watchdog_intervals"
AFTERSHIP_WATCHDOG_INTERVALS_DEFAULT = 15

# Floor under the computed threshold, so a fast cron can never be called
# stalled over a blip — a worker restart or a slow batch legitimately costs a
# few minutes.
AFTERSHIP_WATCHDOG_MIN_SECONDS = 600

# Which stall each cron has already been alerted for: {cron_id: lastcall}.
# Keyed on the frozen `lastcall` so one incident produces one notification,
# while a *second, later* freeze of the same cron still alerts.
AFTERSHIP_WATCHDOG_STATE_PARAM = "aftership_connector_by_luumos.cron_watchdog_alerted"

# How many consecutive failed runs make a cron an incident.
# Odoo zeroes `failure_count` on the first successful run, so any non-zero
# value is live. Five is a couple of minutes on a per-minute cron — long
# enough to ride out a blip, short enough to catch a real outage early.
AFTERSHIP_WATCHDOG_FAILURES_PARAM = "aftership_connector_by_luumos.cron_watchdog_failures"
AFTERSHIP_WATCHDOG_FAILURES_DEFAULT = 5

# Throttle for the piggy-backed check (see `_luumos_aftership_watchdog_tick`).
AFTERSHIP_WATCHDOG_LAST_TICK_PARAM = "aftership_connector_by_luumos.cron_watchdog_last_tick"

# Ceiling on any single statement inside queue processing. Generous next to
# real work — the longest legitimate queue statement is far under a second —
# and decisive next to a lock wait that would otherwise never end.
AFTERSHIP_STATEMENT_TIMEOUT_PARAM = "aftership_connector_by_luumos.queue_statement_timeout_ms"
AFTERSHIP_STATEMENT_TIMEOUT_DEFAULT = 60000

_INTERVAL_SECONDS = {
    "minutes": 60,
    "hours": 3600,
    "days": 86400,
    "weeks": 604800,
    "months": 2592000,
}


def _int_param(env, key, default):
    """Read an int `ir.config_parameter`, falling back loudly, never raising."""
    raw = env["ir.config_parameter"].sudo().get_param(key, default)
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        _logger.warning(
            "%s is %r, which is not a whole number — falling back to %s.",
            key, raw, default,
        )
        return int(default)


def luumos_aftership_apply_statement_timeout(cr, env):
    """Bound every statement on `cr` for the current transaction.

    `SET LOCAL` rather than `SET`: these cursors are handed back to a pool, and
    a session-level timeout would silently leak onto whatever ran next.

    Interpolated, not parametrised, because Postgres does not accept bind
    parameters in `SET` — the value is forced through `int()` first, so there
    is nothing to inject.
    """
    timeout_ms = _int_param(
        env, AFTERSHIP_STATEMENT_TIMEOUT_PARAM, AFTERSHIP_STATEMENT_TIMEOUT_DEFAULT)
    if timeout_ms <= 0:
        # An explicit escape hatch for a one-off long migration or backfill.
        return
    try:
        cr.execute("SET LOCAL statement_timeout = %d" % timeout_ms)
    except Exception:
        # Never let a hardening measure be the thing that breaks the cron.
        _logger.exception("Could not set statement_timeout on the queue cursor.")


class AftershipConnector(models.Model):
    _inherit = "luumos.aftership.connector"

    @api.model
    def _luumos_aftership_cron_stall_threshold(self, cron):
        """Seconds of silence after which `cron` counts as stalled."""
        seconds = _INTERVAL_SECONDS.get(cron.interval_type, 60) * max(
            cron.interval_number or 1, 1)
        intervals = max(_int_param(
            self.env,
            AFTERSHIP_WATCHDOG_INTERVALS_PARAM,
            AFTERSHIP_WATCHDOG_INTERVALS_DEFAULT,
        ), 2)
        return max(seconds * intervals, AFTERSHIP_WATCHDOG_MIN_SECONDS)

    @api.model
    def _luumos_aftership_check_queue_cron_health(self):
        """Alert on any watched queue cron that is active but not advancing.

        Deliberately reads `lastcall` and not the queue backlog: a stalled cron
        leaves lines that were *never attempted*, so backlog size alone cannot
        tell "the cron is dead" from "the cron is busy". `lastcall` can.

        A second question is asked as well, because `lastcall` only catches
        a cron that stopped *running*. A cron that runs on time and raises
        every time keeps `lastcall` perfectly fresh while doing nothing at
        all, and leaves the same never-attempted backlog. `failure_count`
        catches that half.
        """
        params = self.env["ir.config_parameter"].sudo()
        try:
            alerted = json.loads(params.get_param(AFTERSHIP_WATCHDOG_STATE_PARAM) or "{}")
        except ValueError:
            alerted = {}
        if not isinstance(alerted, dict):
            alerted = {}

        now = fields.Datetime.now()
        still_alerted = {}
        for xmlid in AFTERSHIP_WATCHED_CRON_XMLIDS:
            # sudo: the piggy-backed tick can run under whatever user the
            # queue cron is set to, and ir.cron is admin-only to read.
            cron = self.env.ref(xmlid, raise_if_not_found=False)
            if not cron:
                continue
            cron = cron.sudo()
            key = str(cron.id)
            previous = alerted.get(key)
            if not cron.active:
                # Switched off on purpose is not a stall. Drop any standing
                # incident so re-enabling it starts from a clean slate.
                continue
            # A cron that has never run has no `lastcall` — a fresh install or
            # a cron only just added. Nothing to compare against yet.
            if not cron.lastcall:
                continue

            # Running-but-failing. Checked before the stall
            # branch below, which would `continue` straight past it — a
            # failing cron's `lastcall` is always current, so without this
            # check a cron raising on every run would read healthy for as
            # long as it kept failing.
            fail_key = "%s:failures" % cron.id
            failures = cron.failure_count or 0
            fail_threshold = _int_param(
                self.env,
                AFTERSHIP_WATCHDOG_FAILURES_PARAM,
                AFTERSHIP_WATCHDOG_FAILURES_DEFAULT,
            )
            if failures >= fail_threshold:
                still_alerted[fail_key] = failures
                if not alerted.get(fail_key):
                    _logger.error(
                        "AfterShip watchdog: %s has failed %s consecutive "
                        "run(s). It is still being scheduled, so its lastcall "
                        "looks healthy, but it is not processing anything.",
                        cron.name, failures)
                    self.env["luumos.aftership.log"].sudo().create({
                        "level": "error",
                        "operation": "cron_watchdog",
                        "message": _(
                            "%(cron)s has failed %(failures)s consecutive run(s).\n\n"
                            "It is still scheduled and its last call is current, so "
                            "the stall check cannot see it — but every run raises, so "
                            "queue lines accumulate without ever being attempted "
                            "(note empty, attempt count 0) and no per-line failure "
                            "alert can fire either.\n\n"
                            "Read the traceback in the server log for this cron; the "
                            "queue itself is healthy and will drain once the run "
                            "stops raising."
                        ) % {"cron": cron.name, "failures": failures},
                    })
            elif alerted.get(fail_key):
                _logger.info(
                    "AfterShip watchdog: %s is completing again.", cron.name)
                self.env["luumos.aftership.log"].sudo().create({
                    "level": "info",
                    "operation": "cron_watchdog",
                    "message": _(
                        "%(cron)s is completing again — its failure count is back "
                        "to zero. Whatever the queue accumulated while it was "
                        "raising will drain on the next few runs."
                    ) % {"cron": cron.name},
                })

            silent_for = (now - cron.lastcall).total_seconds()
            threshold = self._luumos_aftership_cron_stall_threshold(cron)
            if silent_for < threshold:
                if previous:
                    _logger.info(
                        "AfterShip watchdog: %s is advancing again (last call "
                        "%s).", cron.name, cron.lastcall)
                    self.env["luumos.aftership.log"].sudo().create({
                        "level": "info",
                        "operation": "cron_watchdog",
                        "message": _(
                            "%(cron)s is advancing again — last call %(lastcall)s. "
                            "Anything the queue accumulated while it was stalled "
                            "will drain on the next few runs."
                        ) % {"cron": cron.name, "lastcall": cron.lastcall},
                    })
                continue

            # Still stalled. Keep the incident open either way, so recovery is
            # reported once, but only alert the first time this stall is seen.
            still_alerted[key] = fields.Datetime.to_string(cron.lastcall)
            if previous == still_alerted[key]:
                continue
            minutes = int(silent_for // 60)
            _logger.error(
                "AfterShip watchdog: %s has not advanced for %s minute(s) "
                "(lastcall %s, threshold %s min). Queue lines are piling up "
                "unattempted.", cron.name, minutes, cron.lastcall,
                int(threshold // 60))
            self.env["luumos.aftership.log"].sudo().create({
                "level": "error",
                "operation": "cron_watchdog",
                "message": _(
                    "%(cron)s is enabled but has not run for %(minutes)s minute(s) "
                    "(last call %(lastcall)s; it should run every "
                    "%(interval)s %(unit)s).\n\n"
                    "Queue lines are accumulating without ever being attempted, "
                    "so no other alert can fire for them. The usual cause is a "
                    "worker hung holding the cron's row lock: the scheduler "
                    "skips the job silently every minute, and only recycling "
                    "the workers frees it.\n\n"
                    "Check for a long-running query on this database; "
                    "restarting the Odoo workers clears it."
                ) % {
                    "cron": cron.name,
                    "minutes": minutes,
                    "lastcall": cron.lastcall,
                    "interval": cron.interval_number,
                    "unit": cron.interval_type,
                },
            })

        params.set_param(AFTERSHIP_WATCHDOG_STATE_PARAM, json.dumps(still_alerted))
        return True

    @api.model
    def _luumos_aftership_watchdog_tick(self):
        """Throttled check, called from each queue cron as it does its work.

        The watchdog has to survive being the frozen thing. Its own cron can
        hang exactly like any other, so every healthy queue cron also carries
        the check — if one cron stalls the other five report it, and if the
        watchdog's own cron stalls the queue crons report that.

        Costs one `ir.config_parameter` read per cron tick in the common case;
        the real work runs at most once per stall threshold.
        """
        params = self.env["ir.config_parameter"].sudo()
        now = fields.Datetime.now()
        last_tick = params.get_param(AFTERSHIP_WATCHDOG_LAST_TICK_PARAM)
        if last_tick:
            try:
                elapsed = (now - fields.Datetime.to_datetime(last_tick)).total_seconds()
            except (TypeError, ValueError):
                elapsed = None
            if elapsed is not None and elapsed < AFTERSHIP_WATCHDOG_MIN_SECONDS:
                return False
        # The savepoint below flushes on entry, outside its own protection.
        # Flush the caller's pending writes first, so a conflict on THEM is
        # raised to the caller and never charged to the watchdog.
        self.env.flush_all()
        try:
            # A watchdog that can break the cron it rides on is worse than no
            # watchdog: swallow everything and keep the queue draining. The tick
            # stamp is written INSIDE the savepoint: every queue cron writes
            # that one parameter, and two crons writing it together would abort
            # the loser's whole transaction.
            with self.env.cr.savepoint():
                params.set_param(
                    AFTERSHIP_WATCHDOG_LAST_TICK_PARAM, fields.Datetime.to_string(now))
                self._luumos_aftership_check_queue_cron_health()
        except PG_CONCURRENCY_EXCEPTIONS_TO_RETRY:
            # Another queue cron wrote the tick first: it runs the check, this
            # one skips it. Normal, not an error.
            _logger.info("AfterShip watchdog tick taken by a concurrent cron; skipped.")
            return False
        except Exception:
            _logger.exception("AfterShip watchdog tick failed; queue run continues.")
        return True
