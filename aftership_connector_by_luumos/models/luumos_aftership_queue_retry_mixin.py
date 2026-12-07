# -*- coding: utf-8 -*-
from odoo import api, fields, models, _

# AfterShip error bodies meaning "the state you are asking for is
# already reached, or can never be reached from here". Retrying these is
# pointless: without this list, an `approve` line for a return AfterShip had
# long resolved would be retried every minute until someone noticed.
# Single source of truth for every AfterShip queue.
AFTERSHIP_TERMINAL_ERROR_MARKERS = (
    "cannot change the status",
    "already resolved",
    "already approved",
    "already received",
    "already rejected",
    # Not an AfterShip error body but this module's own verdict — an order
    # line at quantity 0 can never become an AfterShip order item, because the
    # order API rejects a zero-quantity item ("The length of `items` should be
    # greater than 0"). A delivery waiting on one would otherwise wait out
    # every attempt for nothing.
    "can never exist on aftership",
)


# PostgreSQL's two "you lost a race" codes — deadlock_detected and
# serialization_failure ("could not serialize access due to concurrent
# update"). Both mean another transaction won the row; the work itself is fine
# and succeeds on the next tick. Treating them as line failures spent an
# attempt and mailed an alert for what was only bad timing (e.g. stock sync
# vs. a picking validation, both touching `product_product`).
AFTERSHIP_CONCURRENCY_PGCODES = ("40P01", "40001")


def luumos_aftership_is_concurrency_error(exc):
    """True when `exc` (or what caused it) is a lost lock race, not a defect."""
    seen = 0
    while exc is not None and seen < 5:
        if getattr(exc, "pgcode", None) in AFTERSHIP_CONCURRENCY_PGCODES:
            return True
        exc = exc.__cause__ or exc.__context__
        seen += 1
    return False


def luumos_aftership_is_terminal_queue_error(message):
    """True when an AfterShip error body will never succeed on retry."""
    text = (message or "").lower()
    return any(marker in text for marker in AFTERSHIP_TERMINAL_ERROR_MARKERS)


class AftershipQueueRetryMixin(models.AbstractModel):
    """Bounded retries for AfterShip queue lines.

    Every AfterShip queue cron selects `state in ('draft', 'failed')` once a
    minute, so without a budget a permanently-broken line would be re-sent
    forever. This mixin gives every queue the same convention: an attempt
    counter, a terminal `failed_permanent` state the cron does not select, and
    fast-fail on AfterShip errors that can never succeed.

    Models mixing this in must add `("failed_permanent", "Permanently Failed")`
    to their `state` selection and count it as failed in the queue rollup.
    """

    _name = "luumos.aftership.queue.retry.mixin"
    _description = "AfterShip Queue Retry Budget"

    luumos_aftership_attempt_count = fields.Integer(
        string="Attempts",
        default=0,
        readonly=True,
        copy=False,
        help="Number of times this line has been attempted. Once the configured "
             "maximum is reached the line moves to Permanently Failed and the "
             "cron stops retrying it. Use Retry to give it a fresh budget.",
    )

    @api.model
    def _luumos_aftership_max_retry_attempts(self):
        """Attempt budget, `aftership_connector_by_luumos.queue_max_retry_attempts`."""
        raw = self.env["ir.config_parameter"].sudo().get_param(
            "aftership_connector_by_luumos.queue_max_retry_attempts", "5"
        )
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = 5
        return max(value, 1)

    def _luumos_aftership_failure_vals(self, message, permanent=False):
        """Write-values for one failed attempt: counter + resulting state.

        Terminal when the caller says so, when AfterShip's error body says the
        request can never succeed, or when the budget is exhausted. The note
        records which, so a line explains itself.
        """
        self.ensure_one()
        max_attempts = self._luumos_aftership_max_retry_attempts()
        new_count = (self.luumos_aftership_attempt_count or 0) + 1
        terminal = (
            permanent
            or luumos_aftership_is_terminal_queue_error(message)
            or new_count >= max_attempts
        )
        suffix = (
            _(" [permanent after %s attempt(s)]") % new_count
            if terminal else
            _(" [attempt %(count)s/%(max)s]") % {
                "count": new_count, "max": max_attempts,
            }
        )
        return {
            "state": "failed_permanent" if terminal else "failed",
            "note": (message or "") + suffix,
            "luumos_aftership_attempt_count": new_count,
        }

    def action_luumos_aftership_retry_line(self):
        """Reset a failed / permanently-failed line so the cron retries it."""
        eligible = self.filtered(lambda l: l.state in ("failed", "failed_permanent"))
        if not eligible:
            return False
        eligible.write({
            "state": "draft",
            "luumos_aftership_attempt_count": 0,
            "note": False,
        })
        return True
