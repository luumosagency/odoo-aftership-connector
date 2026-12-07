# -*- coding: utf-8 -*-
import json
import logging
import time
from contextlib import contextmanager

import requests

from odoo import api, fields, models

_logger = logging.getLogger(__name__)


@contextmanager
def luumos_aftership_isolated_env(env):
    """An Environment on a cursor of its own, committed when the block exits.

    For writes that must survive whatever happens to the caller's
    transaction: the record of an HTTP call that already went out, an alert
    about a failure that is about to be rolled back. A crash inside the block
    rolls back only the block. Under HttpCase test mode the registry hands out
    a test cursor here, so tests stay inside their own transaction.
    """
    with env.registry.cursor() as cr:
        if not env.registry.in_test_mode():
            # The caller is blocked until this block returns, so a wait on a
            # row the caller itself holds would never end — PostgreSQL cannot
            # see a deadlock that runs through Python. Give up instead.
            cr.execute("SET LOCAL lock_timeout = '5s'")
        yield api.Environment(cr, env.uid, env.context)


# Truncation cap per payload field. Anything beyond this gets the suffix below.
# Keeps row size bounded while still letting humans inspect realistic payloads.
_PAYLOAD_TRUNCATE_AT = 65536  # 64 KB
_PAYLOAD_TRUNCATE_SUFFIX = "\n\n[... truncated by luumos.aftership.execution.log at 64 KB ...]"


def _luumos_aftership_truncate_payload(value):
    """Trim payload strings to a sensible max so the log row stays small."""
    if not value:
        return value
    if len(value) <= _PAYLOAD_TRUNCATE_AT:
        return value
    return value[:_PAYLOAD_TRUNCATE_AT] + _PAYLOAD_TRUNCATE_SUFFIX


class AftershipExecutionLog(models.Model):
    _name = "luumos.aftership.execution.log"
    _description = "AfterShip Execution Log"
    _order = "id desc"
    _rec_name = "endpoint"

    http_method = fields.Char(string="Method", readonly=True)
    endpoint = fields.Char(string="Endpoint", readonly=True, index=True)
    operation = fields.Selection([
        ("tracking", "Tracking"),
        ("return", "Return"),
        ("order", "Order"),
        ("product", "Product"),
        ("stock", "Stock"),
        ("fulfillment", "Fulfillment"),
        ("other", "Other"),
    ], string="Operation", readonly=True, index=True)
    status_code = fields.Integer(string="Status Code", readonly=True)
    success = fields.Boolean(string="Success", readonly=True, index=True)
    duration_ms = fields.Integer(string="Duration (ms)", readonly=True)
    message = fields.Char(string="Summary", readonly=True)
    request_payload = fields.Text(
        string="Request Payload",
        readonly=True,
        help="JSON body sent in the request (truncated at 64 KB). Subject to the "
             "Execution Log retention period configured in Settings → AfterShip.",
    )
    response_body = fields.Text(
        string="Response Body",
        readonly=True,
        help="Raw response body from AfterShip (truncated at 64 KB). Subject to the "
             "Execution Log retention period configured in Settings → AfterShip.",
    )

    @api.model
    def _operation_from_endpoint(self, endpoint):
        url = (endpoint or "").lower()
        if "/trackings" in url:
            return "tracking"
        if "/returns" in url:
            return "return"
        if "/fulfillments" in url:
            return "fulfillment"
        if "/variants" in url or "/products" in url:
            return "product"
        if "/orders" in url:
            return "order"
        if "/stock" in url:
            return "stock"
        return "other"

    @api.model
    def _record_call(self, method, endpoint, status_code, duration_ms,
                     message=None, request_payload=None, response_body=None,
                     expected_codes=()):
        """Create an execution log entry for a single AfterShip API call. Never raises.

        `expected_codes` lists non-2xx statuses that are a normal
        ANSWER rather than a failure, so they are recorded as successful calls.
        The order pre-check is the motivating case: it asks "does this order
        already exist?" and a 404 means "no, go ahead and create it" — the
        expected answer. Every new order produces one, so recording them as
        failures would bury real errors under healthy traffic in the Failed
        filter.
        """
        expected = status_code in (expected_codes or ())
        vals = {
            "http_method": (method or "").upper(),
            "endpoint": endpoint,
            "operation": self._operation_from_endpoint(endpoint),
            "status_code": status_code or 0,
            "success": bool(status_code and 200 <= status_code < 400) or expected,
            "duration_ms": duration_ms or 0,
            "message": (message or "")[:255],
            "request_payload": _luumos_aftership_truncate_payload(request_payload),
            "response_body": _luumos_aftership_truncate_payload(response_body),
        }
        # On its own cursor. The call has already gone out and
        # cannot be taken back, so its row must not vanish when the caller's
        # transaction rolls back (e.g. a wizard that raises after the call),
        # or the call would look as if it never happened. One central change
        # covers every `_http_call` site.
        try:
            with luumos_aftership_isolated_env(self.env) as env:
                env[self._name].sudo().create(vals)
            return
        except Exception:
            _logger.warning(
                "AfterShip execution log: could not write %s %s on its own "
                "cursor; writing it in the caller's transaction instead.",
                vals["http_method"], endpoint, exc_info=True)
        try:
            with self.env.cr.savepoint():
                self.sudo().create(vals)
        except Exception:
            # Logging must never break the actual sync
            pass

    @api.model
    def _http_call(self, method, url, **kwargs):
        """Central wrapper around requests that records an execution log entry.

        Signature-compatible with requests.<method>(url, **kwargs). Returns the
        requests.Response on success and re-raises on transport errors, exactly
        like a direct requests call would.

        Captures the request body (from ``json=`` or ``data=`` kwargs) and the
        response body and persists both on the execution log row for later
        verification / debugging. Headers are NOT logged because they carry the
        AfterShip API key.

        pass ``expected_codes=(404,)`` (or any tuple) when a
        non-2xx status is a normal ANSWER rather than a failure — the row is
        then recorded as a successful call so it stays out of the Failed
        filter. It is popped here and never reaches ``requests``.
        """
        expected_codes = tuple(kwargs.pop("expected_codes", ()) or ())
        start = time.monotonic()

        # Capture request body before sending. kwargs['json'] is dumped back to a
        # string so the stored copy is independent of the dict handed to
        # ``requests`` (which may mutate or reuse it).
        request_body = None
        if "json" in kwargs and kwargs["json"] is not None:
            try:
                request_body = json.dumps(kwargs["json"], ensure_ascii=False)
            except (TypeError, ValueError):
                request_body = str(kwargs["json"])
        elif "data" in kwargs and kwargs["data"] is not None:
            try:
                request_body = (
                    kwargs["data"]
                    if isinstance(kwargs["data"], str)
                    else json.dumps(kwargs["data"], ensure_ascii=False)
                )
            except (TypeError, ValueError):
                request_body = str(kwargs["data"])

        try:
            response = requests.request(method, url, **kwargs)
        except Exception as exc:
            duration_ms = int((time.monotonic() - start) * 1000)
            self._record_call(
                method, url, 0, duration_ms, str(exc),
                request_payload=request_body, response_body=None,
            )
            raise
        duration_ms = int((time.monotonic() - start) * 1000)
        if response.ok or response.status_code in expected_codes:
            summary = ""
        else:
            summary = response.text or response.reason or ""
        self._record_call(
            method, url, response.status_code, duration_ms, summary,
            request_payload=request_body,
            response_body=response.text,
            expected_codes=expected_codes,
        )
        return response
