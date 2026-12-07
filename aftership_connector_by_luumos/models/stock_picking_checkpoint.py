# -*- coding: utf-8 -*-
"""The carrier's own event list in the delivery chatter, and a Customer Care
task for every delivery exception.

AfterShip's shipment timeline is the only place that carries the carrier's
wording: "The shipment has arrived at the parcel center", "Due to an address
error, the shipment could not be delivered. The address will be checked."
The coarse tag alone (`luumos_aftership_last_status`) lets the status note say
"In Transit → Exception" but never *why*, and nothing would tell customer care
that an exception had happened at all — somebody would have to be looking at
AfterShip at the right moment.

Every new checkpoint is posted on the delivery as an internal note by the
AfterShip partner, exactly like the status notes, so the transfer carries the
whole history. Checkpoints tagged `Exception` additionally open one Customer
Care task linked to the sales order.

Two things shape the implementation:

* **Checkpoints have no stable id.** AfterShip replays the FULL history on
  every webhook (a tracking with ten events sends all ten, ten times), so the
  dedup key is a fingerprint over the fields the carrier fills in, kept in
  `luumos_aftership_checkpoint_digest`.
* **Nothing is back-filled.** The first time a delivery is seen, only
  checkpoints from the last `AFTERSHIP_CHECKPOINT_BACKFILL_HOURS` are posted
  and the older ones are recorded as already-seen. Without that, installing
  the module would dump the entire history of every in-flight delivery into
  the chatter at once, and open a task for every exception that had already
  been dealt with weeks ago.
"""
import hashlib
import json
import logging
from datetime import datetime, timedelta

from dateutil import parser
from markupsafe import Markup

from odoo import models, fields, api, _

from .stock_picking import AFTERSHIP_STATUS_LABELS

_logger = logging.getLogger(__name__)


# Checkpoints older than this are silently recorded as seen the first time a
# delivery is synced, instead of being posted. See the module docstring.
AFTERSHIP_CHECKPOINT_BACKFILL_HOURS = 24

# How many fingerprints to keep per delivery. A parcel carries ten to twenty
# checkpoints over its life, so this never truncates in practice; it only
# stops a pathological tracking from growing the column without bound.
AFTERSHIP_CHECKPOINT_DIGEST_SIZE = 80

# Tags that open a Customer Care task. `AttemptFail` ("Failed Attempt") is
# deliberately NOT here: a missed doorbell resolves itself on the next round,
# so only real exceptions open a task.
AFTERSHIP_EXCEPTION_TAGS = ("Exception",)

# Task states that mean "this one is finished, open a new task".
AFTERSHIP_TASK_CLOSED_STATES = ("1_done", "1_canceled")


class StockPicking(models.Model):
    _inherit = "stock.picking"

    luumos_aftership_checkpoint_digest = fields.Text(
        string="AfterShip Checkpoint Digest",
        copy=False,
        readonly=True,
        help="Fingerprints of the AfterShip checkpoints already posted in the "
             "chatter. Technical field — clearing it makes the next sync treat "
             "the delivery as new.",
    )
    luumos_aftership_exception_task_id = fields.Many2one(
        "project.task",
        string="Delivery Exception Task",
        copy=False,
        readonly=True,
        ondelete="set null",
        help="The Customer Care task opened for the last delivery exception on "
             "this transfer.",
    )

    # ------------------------------------------------------------------
    # Checkpoint notes
    # ------------------------------------------------------------------

    @api.model
    def _luumos_aftership_checkpoint_fingerprint(self, checkpoint):
        """Stable key for one checkpoint, since AfterShip gives it no id."""
        raw = "|".join(
            str(checkpoint.get(key) or "")
            for key in ("checkpoint_time", "tag", "subtag", "message", "location")
        )
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]

    def _luumos_aftership_read_checkpoint_digest(self):
        self.ensure_one()
        try:
            stored = json.loads(self.luumos_aftership_checkpoint_digest or "[]")
        except (TypeError, ValueError):
            return []
        return [str(x) for x in stored] if isinstance(stored, list) else []

    @api.model
    def _luumos_aftership_checkpoint_datetime(self, checkpoint):
        """UTC-naive time of a checkpoint, for ordering and the backfill cut."""
        for key in ("checkpoint_time", "created_at"):
            raw = checkpoint.get(key)
            if not raw:
                continue
            try:
                return self._as_to_utc_naive(raw)
            except (ValueError, TypeError, parser.ParserError):
                continue
        return None

    @api.model
    def _luumos_aftership_checkpoint_time_label(self, checkpoint):
        """The carrier's own local time, the way the AfterShip timeline shows it."""
        raw = checkpoint.get("checkpoint_time") or checkpoint.get("created_at")
        if not raw:
            return ""
        try:
            return parser.isoparse(raw).strftime("%d.%m.%Y %H:%M")
        except (ValueError, TypeError):
            return ""

    def _luumos_aftership_checkpoint_note_body(self, checkpoint):
        self.ensure_one()
        tag = checkpoint.get("tag") or ""
        label = AFTERSHIP_STATUS_LABELS.get(tag, tag) or _("Update")
        # The carrier repeats itself: `subtag_message` is very often the status
        # label again, and `message` the only line that carries real detail.
        detail = (checkpoint.get("message")
                  or checkpoint.get("subtag_message") or "").strip()
        if detail.casefold() == label.casefold():
            detail = ""
        meta = " · ".join(part for part in (
            (checkpoint.get("location") or "").strip(),
            self._luumos_aftership_checkpoint_time_label(checkpoint),
        ) if part)
        return Markup("<p><b>%s</b></p><p><b>%s</b>%s</p>%s") % (
            _("Checkpoint:"),
            label,
            Markup(" — %s") % detail if detail else "",
            Markup("<p class='text-muted'>%s</p>") % meta if meta else "",
        )

    def _luumos_aftership_note_author(self):
        return self.env.ref(
            "aftership_connector_by_luumos.res_partner_aftership",
            raise_if_not_found=False,
        ) or self.env.ref("base.partner_root", raise_if_not_found=False)

    def _luumos_aftership_sync_checkpoint_notes(self, tracking):
        """Post every checkpoint of `tracking` that is not in the digest yet.

        Called from all three paths that hold a fresh tracking payload: the
        tracking webhook, the Fetch Status call and the response to this
        module's own tracking creation. A chatter failure must never cost the caller its
        status write, so everything here is swallowed and logged.
        """
        self.ensure_one()
        if self.env.context.get("luumos_aftership_no_status_note"):
            return
        checkpoints = (tracking or {}).get("checkpoints")
        if not checkpoints or not isinstance(checkpoints, list):
            return
        try:
            self._luumos_aftership_post_checkpoint_notes(checkpoints)
        except Exception:
            _logger.exception(
                "AfterShip: could not log checkpoints on %s", self.name)

    def _luumos_aftership_post_checkpoint_notes(self, checkpoints):
        self.ensure_one()
        seen = self._luumos_aftership_read_checkpoint_digest()
        known = set(seen)
        fresh = []
        for checkpoint in sorted(
            checkpoints,
            key=lambda cp: self._luumos_aftership_checkpoint_datetime(cp) or datetime.min,
        ):
            if not isinstance(checkpoint, dict):
                continue
            fingerprint = self._luumos_aftership_checkpoint_fingerprint(checkpoint)
            if fingerprint in known:
                continue
            known.add(fingerprint)
            fresh.append((checkpoint, fingerprint))
        if not fresh:
            return

        if seen:
            to_post = fresh
        else:
            # First sight of this delivery — post only what is recent enough to
            # still be actionable, record the rest as seen. See the docstring.
            cutoff = fields.Datetime.now() - timedelta(
                hours=AFTERSHIP_CHECKPOINT_BACKFILL_HOURS)
            to_post = [
                (cp, fp) for cp, fp in fresh
                if (self._luumos_aftership_checkpoint_datetime(cp) or datetime.min) >= cutoff
            ]

        author = self._luumos_aftership_note_author()
        with self.env.cr.savepoint():
            for checkpoint, _fingerprint in to_post:
                self.sudo().message_post(
                    body=self._luumos_aftership_checkpoint_note_body(checkpoint),
                    message_type="comment",
                    subtype_xmlid="mail.mt_note",
                    author_id=author.id if author else False,
                )
            digest = (seen + [fp for _cp, fp in fresh])[
                -AFTERSHIP_CHECKPOINT_DIGEST_SIZE:]
            self.sudo().with_context(luumos_aftership_no_status_note=True).write(
                {"luumos_aftership_checkpoint_digest": json.dumps(digest)})

        # Outside the savepoint above: a task that cannot be created must not
        # roll back the notes, or the next webhook would post them all again.
        for checkpoint, _fingerprint in to_post:
            if (checkpoint.get("tag") or "") in AFTERSHIP_EXCEPTION_TAGS:
                self._luumos_aftership_handle_exception_checkpoint(checkpoint)

    # ------------------------------------------------------------------
    # Delivery exception → Customer Care task
    # ------------------------------------------------------------------

    def _luumos_aftership_exception_task_config(self):
        """(project, assignees, stage, tag) from the settings, project first.

        An empty project is the off switch: no project configured, no tasks.
        """
        params = self.env["ir.config_parameter"].sudo()

        def _ids(key):
            raw = (params.get_param(key) or "").strip()
            return [int(x) for x in raw.split(",") if x.strip().isdigit()]

        project_ids = _ids("aftership_connector_by_luumos.exception_project_id")
        project = self.env["project.project"].sudo().browse(project_ids[:1]).exists()
        if not project:
            return project, self.env["res.users"], self.env["project.task.type"], \
                self.env["project.tags"]

        users = self.env["res.users"].sudo().browse(
            _ids("aftership_connector_by_luumos.exception_user_ids")).exists()
        stage = self.env["project.task.type"].sudo().browse(
            _ids("aftership_connector_by_luumos.exception_stage_id")[:1]).exists()
        if stage and project not in stage.project_ids:
            stage = self.env["project.task.type"]
        if not stage:
            stage = self.env["project.task.type"].sudo().search(
                [("project_ids", "=", project.id), ("fold", "=", False)],
                order="sequence asc, id asc", limit=1)
        tag = self.env.ref(
            "aftership_connector_by_luumos.tag_delivery_exception",
            raise_if_not_found=False,
        ) or self.env["project.tags"]
        return project, users, stage, tag

    def _luumos_aftership_handle_exception_checkpoint(self, checkpoint):
        self.ensure_one()
        try:
            with self.env.cr.savepoint():
                self._luumos_aftership_open_exception_task(checkpoint)
        except Exception:
            _logger.exception(
                "AfterShip: could not open a delivery-exception task for %s",
                self.name)

    def _luumos_aftership_exception_task_description(self, checkpoint):
        self.ensure_one()
        rows = [
            (_("Delivery"), self.name),
            (_("Sales order"), self.sale_id.name or ""),
            (_("Customer"), self.partner_id.display_name or ""),
            (_("Carrier"), self.carrier_id.display_name or ""),
            (_("Tracking number"), self.carrier_tracking_ref or ""),
            (_("Reported at"), self._luumos_aftership_checkpoint_time_label(checkpoint)),
            (_("Location"), (checkpoint.get("location") or "").strip()),
        ]
        table = Markup("").join(
            Markup("<tr><td><b>%s</b></td><td>%s</td></tr>") % (label, value)
            for label, value in rows if value
        )
        return Markup(
            "<p>AfterShip reported a delivery exception:</p>"
            "<blockquote>%s</blockquote>"
            "<table>%s</table>"
            "<p>Please check with the carrier and the customer what happened, "
            "and close this task once the parcel is on its way again or the "
            "order has been settled.</p>"
        ) % (
            (checkpoint.get("message")
             or checkpoint.get("subtag_message")
             or _("No detail given.")).strip(),
            table,
        )

    def _luumos_aftership_exception_task_vals(self, vals, checkpoint):
        """Extension point: adjust the values of a new delivery-exception task.

        ``vals`` is the dict passed to ``project.task.create``; return it,
        changed or not. Override it to link the task to your own fields (an
        order reference on the task, a team, a priority). The default returns
        ``vals`` unchanged.
        """
        self.ensure_one()
        return vals

    def _luumos_aftership_open_exception_task(self, checkpoint):
        """One open task per delivery; later exceptions land in its chatter."""
        self.ensure_one()
        project, users, stage, tag = self._luumos_aftership_exception_task_config()
        if not project:
            _logger.warning(
                "AfterShip: delivery exception on %s but no exception "
                "project is configured "
                "(aftership_connector_by_luumos.exception_project_id) — "
                "no task was opened.", self.name)
            return self.env["project.task"]

        task = self.luumos_aftership_exception_task_id.sudo().exists()
        if task and task.state not in AFTERSHIP_TASK_CLOSED_STATES:
            task.message_post(
                body=self._luumos_aftership_checkpoint_note_body(checkpoint),
                message_type="comment",
                subtype_xmlid="mail.mt_note",
                author_id=(self._luumos_aftership_note_author() or
                           self.env["res.partner"]).id or False,
            )
            return task

        reason = (checkpoint.get("message")
                  or checkpoint.get("subtag_message")
                  or _("Delivery exception")).strip()
        if len(reason) > 90:
            reason = reason[:87].rstrip() + "…"
        vals = {
            "name": _("Exception: %s") % reason,
            "project_id": project.id,
            "description": self._luumos_aftership_exception_task_description(checkpoint),
            "user_ids": [(6, 0, users.ids)],
            "partner_id": self.partner_id.id or False,
        }
        if stage:
            vals["stage_id"] = stage.id
        if tag:
            vals["tag_ids"] = [(4, tag.id)]
        vals = self._luumos_aftership_exception_task_vals(vals, checkpoint)
        task = self.env["project.task"].sudo().create(vals)
        if task.sale_line_id:
            # `sale_timesheet` guesses a billable order line for every task
            # that has a customer (_get_last_sol_of_customer). A delivery
            # exception is not billable work, and the guess lands on whatever
            # service line that customer bought last (a shipping or discount
            # line, for example). Clear it instead of showing nonsense.
            task.sale_line_id = False
        self.sudo().with_context(luumos_aftership_no_status_note=True).write(
            {"luumos_aftership_exception_task_id": task.id})
        return task
