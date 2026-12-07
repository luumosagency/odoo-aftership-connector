# -*- coding: utf-8 -*-
import base64
import hmac
import hashlib
import json
import logging

from odoo import http, fields
from odoo.http import request

from ..models.luumos_aftership_return import luumos_aftership_normalise_return_status

_logger = logging.getLogger(__name__)


class AfterShipWebhookController(http.Controller):

    @http.route("/luumos_aftership/webhook", type="http", auth="public", methods=["POST"], csrf=False)
    def luumos_aftership_webhook(self, **kwargs):
        raw = request.httprequest.get_data() or b""
        raw_text = raw.decode("utf-8") if raw else ""
        headers = request.httprequest.headers

        def log_webhook(level, message, status_code=None, picking=None, tracking_number=None, slug=None):
            existing_log = request.env["luumos.aftership.log"].sudo().search([
                ("level", '=', level),
                ("operation", '=', "webhook"),
                ("picking_id", '=', picking.id if picking else False),
                ("tracking_number", '=', tracking_number),
                ("carrier_slug", '=', slug),
                ("http_method", '=', "POST"),
                ("url", '=', "/luumos_aftership/webhook"),
                ("status_code", '=', status_code),
                ("message", '=', message),
                ("request_payload", '=', raw_text)
            ])
            if not existing_log:
                request.env["luumos.aftership.log"].sudo().create({
                    "level": level,
                    "operation": "webhook",
                    "picking_id": picking.id if picking else False,
                    "tracking_number": tracking_number,
                    "carrier_slug": slug,
                    "http_method": "POST",
                    "url": "/luumos_aftership/webhook",
                    "status_code": status_code,
                    "message": message,
                    "request_payload": raw_text,
                })

        # Read webhook secret from system parameters
        secret = (request.env["ir.config_parameter"].sudo().get_param("aftership_connector_by_luumos.webhook_secret") or "").strip()

        # AfterShip signature header
        sig = headers.get("Aftership-Hmac-Sha256") or headers.get("aftership-hmac-sha256") or ""

        # Fail closed: without a secret the signature cannot be checked, and
        # an unsigned call could write tracking data into the database.
        if not secret:
            log_webhook(
                level="error",
                message="Webhook refused: no AfterShip webhook secret is set "
                        "(AfterShip > Configuration > Settings).",
                status_code=403)
            return request.make_response("webhook secret not configured", status=403)

        # Verify signature (AfterShip uses BASE64(HMAC_SHA256(secret, raw_body)))
        if secret:
            if not sig:
                log_webhook(level="error", message="Missing AfterShip signature", status_code=401)
                return request.make_response("missing signature", status=401)

            digest = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
            expected = base64.b64encode(digest).decode("utf-8")

            # Some providers prefix like "sha256=...." (safe to handle)
            if sig.startswith("sha256="):
                sig = sig.split("=", 1)[1].strip()

            if not hmac.compare_digest(expected, sig):
                log_webhook(level="error", message="Invalid AfterShip signature", status_code=401)
                return request.make_response("invalid signature", status=401)

        # Parse JSON payload
        try:
            payload = json.loads(raw_text or "{}")
        except Exception as e:
            log_webhook(level="error", message=f"Invalid JSON payload: {e}", status_code=400)
            return request.make_response("invalid json", status=400)

        # The tracking object arrives in "msg" (older payloads use data.tracking).
        tracking = payload.get("msg") or {}
        if not tracking:
            tracking = (payload.get("data") or {}).get("tracking") or {}

        tracking_id = tracking.get("id")
        slug = tracking.get("slug")
        tracking_number = tracking.get("tracking_number")
        tag = tracking.get("tag")
        updated_at = tracking.get("updated_at")

        Picking = request.env["stock.picking"].sudo()
        picking = False

        # 1) Match by AfterShip tracking ID
        if tracking_id:
            picking = Picking.search([("luumos_aftership_tracking_id", "=", tracking_id)], limit=1)

        # 2) Fallback only if already synced in Odoo
        if (not picking) and tracking_number and slug:
            picking = Picking.search([
                ("carrier_tracking_ref", "=", tracking_number),
                ("carrier_id.luumos_aftership_slug", "=", slug),
                ("luumos_aftership_created", "=", True),
            ], limit=1)

        if not picking:
            log_webhook(
                level="error",
                message="Webhook did not match any picking",
                tracking_number=tracking_number,
                slug=slug,
                status_code=200,
            )
            return request.make_response("ok", status=200)

        # Convert updated_at to UTC-naive
        last_update = picking._as_to_utc_naive(updated_at) if updated_at else fields.Datetime.now()

        vals = {
            "luumos_aftership_last_update_date": last_update,
            "luumos_aftership_last_status": tag or False,
            "luumos_aftership_last_error": False,
        }

        # set arrival date from shipment_delivery_date or Delivered checkpoint
        delivery_dt = picking._luumos_aftership_extract_delivery_dt(tracking)
        if delivery_dt:
            # set if empty or correct previous wrong value
            if (not picking.luumos_aftership_arrival_date) or (picking.luumos_aftership_arrival_date != delivery_dt):
                vals["luumos_aftership_arrival_date"] = delivery_dt

        picking.write(vals)

        # The tag write above says *what* the status is; the
        # checkpoints say what the carrier actually reported, and open a
        # Customer Care task when one of them is an exception. Never lets a
        # chatter problem fail the webhook — AfterShip retries on non-200.
        picking._luumos_aftership_sync_checkpoint_notes(tracking)

        log_webhook(
            level="info",
            message="Webhook processed",
            picking=picking,
            tracking_number=tracking_number,
            slug=slug,
            status_code=200,
        )

        return request.make_response("ok", status=200)

    def _luumos_aftership_apply_return_status_change(self, data_payload, modified, log_webhook):
        """Mirror an AfterShip return status change onto the return picking.

        Without this feed, the local status would only change when Odoo itself
        calls approve / receive / resolve, so anything changed on AfterShip's
        side (e.g. a return resolved in the AfterShip admin) would never reach
        Odoo and the mirror would drift. AfterShip reports these changes as a
        map of CHANGED FIELDS rather than as a named event.
        """
        return_data = data_payload
        if return_data.get("data"):
            return_data = return_data.get("data") or return_data
        return_id = return_data.get("id")
        status = modified.get("approval_status")
        if not return_id:
            log_webhook(
                level="warning",
                message=f"Return status webhook without a return id (status {status})",
                status_code=200,
            )
            return request.make_response("missing return id", status=200)

        picking = request.env["stock.picking"].sudo().search(
            [("luumos_aftership_return_id", "=", return_id)], limit=1,
        )
        if not picking:
            # Not a return this database knows (or the submitted webhook has
            # not created it yet).
            log_webhook(
                level="info",
                message=f"Return status webhook for unknown return {return_id} ({status})",
                status_code=200,
            )
            return request.make_response("unknown return", status=200)

        # Normalise through the same choke point the API helpers use
        # so no value outside AfterShip's vocabulary can ever be stored.
        picking.write({
            "luumos_aftership_return_status": luumos_aftership_normalise_return_status(status),
            "luumos_aftership_return_last_sync_date": fields.Datetime.now(),
        })
        log_webhook(
            level="info",
            message=f"Return status set to '{status}' from AfterShip webhook",
            status_code=200,
            picking=picking,
        )
        return request.make_response("ok", status=200)

    # The AfterShip Returns events that carry the shopper's
    # return shipment. `return.shipment.provided` fires the moment a merchant
    # label is generated or uploaded, one per label;
    # `return.shipments.provided` follows once every label exists;
    # `return.shipment.recorded` when the shopper keys in their own tracking;
    # `return.shipment.updated` on every tracking-status change. The `data`
    # object is the full Return snapshot, `shipments[]` included, so the same
    # stamp the arrival-time validation runs can run here — before the parcel
    # is in the building. Both spellings of the prefix are accepted because
    # the submitted event already arrives as `return.submitted` and
    # `returns.submitted`.
    RETURN_SHIPMENT_EVENTS = (
        "return.shipment.provided", "return.shipments.provided",
        "return.shipment.recorded", "return.shipment.updated",
        "returns.shipment.provided", "returns.shipments.provided",
        "returns.shipment.recorded", "returns.shipment.updated",
    )

    def _luumos_aftership_apply_return_shipment(self, data_payload, event_name, log_webhook):
        """Stamp the return transfer with the label's tracking.

        Routes the event to the return picking by AfterShip return id and
        hands the snapshot to `_luumos_aftership_stamp_return_shipment`, which writes
        `carrier_tracking_ref` / `carrier_id` and never overwrites a number the
        transfer already carries — so the four events above may all arrive for
        one return and only the first with a number does anything.
        """
        return_data = data_payload if isinstance(data_payload, dict) else {}
        if return_data.get("data"):
            return_data = return_data.get("data") or return_data
        return_id = return_data.get("id")
        if not return_id:
            log_webhook(
                level="warning",
                message=f"Return shipment webhook {event_name} without a return id",
                status_code=200,
            )
            return request.make_response("missing return id", status=200)

        picking = request.env["stock.picking"].sudo().search(
            [("luumos_aftership_return_id", "=", return_id)], limit=1)
        if not picking:
            log_webhook(
                level="info",
                message=(
                    f"Return shipment webhook {event_name}: no return transfer "
                    f"for AfterShip return {return_id} — nothing to stamp"
                ),
                status_code=200,
            )
            return request.make_response("no picking", status=200)

        slug, tracking_number, tracking_status = \
            picking._luumos_aftership_return_shipment_from_payload(return_data)
        if not tracking_number:
            log_webhook(
                level="info",
                message=(
                    f"Return shipment webhook {event_name} on {picking.name}: "
                    f"no tracking number in shipments[] yet"
                ),
                status_code=200,
                picking=picking,
            )
            return request.make_response("no tracking", status=200)

        written = picking._luumos_aftership_stamp_return_shipment(return_data)
        log_webhook(
            level="info",
            message=(
                f"Return shipment webhook {event_name} on {picking.name}: "
                f"tracking {tracking_number} ({slug or 'no slug'}"
                f"{', ' + tracking_status if tracking_status else ''}) "
                f"{'stamped' if written else 'already present — kept'}"
            ),
            status_code=200,
            picking=picking,
        )
        return request.make_response("ok", status=200)

    @http.route("/luumos_aftership/webhook/returns", type="http", auth="public", methods=["POST"], csrf=False)
    def luumos_aftership_returns_webhook(self, **kwargs):
        raw = request.httprequest.get_data() or b""
        raw_text = raw.decode("utf-8") if raw else ""
        headers = request.httprequest.headers

        def log_webhook(level, message, status_code=None, picking=None):
            existing_log = request.env["luumos.aftership.log"].sudo().search([
                ("level", '=', level),
                ("operation", '=', "return_webhook"),
                ("picking_id", '=', picking.id if picking else False),
                ("http_method", '=', "POST"),
                ("url", '=', "/luumos_aftership/webhook/returns"),
                ("status_code", '=', status_code),
                ("message", '=', message),
                ("request_payload", '=', raw_text)
            ])
            if not existing_log:
                request.env["luumos.aftership.log"].sudo().create({
                    "level": level,
                    "operation": "return_webhook",
                    "picking_id": picking.id if picking else False,
                    "http_method": "POST",
                    "url": "/luumos_aftership/webhook/returns",
                    "status_code": status_code,
                    "message": message,
                    "request_payload": raw_text,
                })

        secret = (request.env["ir.config_parameter"].sudo()
                  .get_param("aftership_connector_by_luumos.returns_submitted_webhook_secret") or "").strip()

        sig = headers.get("as-signature-hmac-sha256") or headers.get("As-Signature-Hmac-Sha256") or ""

        # Fail closed, as on the tracking webhook.
        if not secret:
            log_webhook(
                level="error",
                message="Returns webhook refused: no AfterShip Returns webhook "
                        "secret is set (AfterShip > Configuration > Settings).",
                status_code=403)
            return request.make_response("webhook secret not configured", status=403)

        if secret:
            if not sig:
                log_webhook(level="error", message="Missing AfterShip signature", status_code=401)
                return request.make_response("missing signature", status=401)

            digest = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).digest()
            expected = base64.b64encode(digest).decode("utf-8")

            if sig.startswith("sha256="):
                sig = sig.split("=", 1)[1].strip()

            if not hmac.compare_digest(expected, sig):
                log_webhook(level="error", message="Invalid AfterShip signature", status_code=401)
                return request.make_response("invalid signature", status=401)

        try:
            payload = json.loads(raw_text or "{}")
        except Exception as e:
            log_webhook(level="error", message=f"Invalid JSON payload: {e}", status_code=400)
            return request.make_response("invalid json", status=400)

        data_payload = payload.get("data") or {}
        event_codes = data_payload.get("event_codes") or []
        if isinstance(event_codes, list):
            event_code = event_codes[0] if event_codes else ""
        else:
            event_code = event_codes

        # AfterShip does not send an event NAME for a status
        # change — it sends a `modified` MAP of the fields that changed and
        # their new values, e.g. {'approval_status': 'done', 'resolved_at': …}.
        # Handle it before the event-name dispatch, which would otherwise
        # ignore every status change and leave the local mirror stale.
        modified = payload.get("modified")
        modified = modified if isinstance(modified, dict) else {}
        if modified.get("approval_status"):
            return self._luumos_aftership_apply_return_status_change(
                data_payload, modified, log_webhook,
            )

        # `modified` is a map of changed fields, never an event name, so it
        # must not take part in this chain: being a truthy dict it would win
        # the `or`, get blanked by the isinstance guard below, and hide the
        # real name in `payload["event"]`. It is handled above (the
        # approval_status branch).
        event_name = (
            payload.get("event")
            or payload.get("code")
            or data_payload.get("event")
            or event_code
            or ""
        )
        if not isinstance(event_name, str):
            event_name = ""
        if event_name in self.RETURN_SHIPMENT_EVENTS:
            return self._luumos_aftership_apply_return_shipment(
                data_payload, event_name, log_webhook,
            )
        if event_name not in ("return.submitted", "returns.submitted"):
            # Log WHAT was ignored, not just that something was: the
            # top-level keys and a truncated body, so an unhandled event type
            # can be identified from the log.
            keys = sorted(payload.keys()) if isinstance(payload, dict) else []
            modified_keys = sorted(modified.keys()) if modified else []
            snippet = (raw_text or "")[:2000]
            log_webhook(
                level="info",
                message=(
                    f"Ignored return webhook event: {event_name or 'unknown'} "
                    f"| payload keys: {keys} | modified keys: {modified_keys} "
                    f"| body: {snippet}"
                ),
                status_code=200,
            )
            return request.make_response("ignored", status=200)

        # The logic that turns a return body into an Odoo return lives on
        # stock.picking rather than here, so the webhook is not the only way a
        # shopper-filed return can reach Odoo: the webhook URL is configured by
        # hand in the AfterShip admin, and if it stops reaching this database
        # returns would be lost silently. The importer and the per-order
        # "AfterShip: Sync Return" action replay the exact same path.
        picking, _created, note = request.env["stock.picking"].sudo()\
            ._luumos_aftership_apply_return_submitted(
                data_payload, raw_text=raw_text, log=log_webhook,
            )
        if not picking:
            return request.make_response(note or "ok", status=200)
        return request.make_response("ok", status=200)
