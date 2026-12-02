"""Project-scoped delivery leases and operator recovery."""
from __future__ import annotations

import time

from . import notify, observe
from .config import Settings
from .ledger import Store
from .project import delivery_target
from .util import MiyabiError, check_notifier, now_iso, ok, short_id

LEASE_SECONDS = 300
BATCH_SIZE = 4
OUTCOMES = {"delivered", "uncertain", "retry", "failed"}


def _store(settings: Settings) -> Store:
    store = Store(settings)
    if store.database is None:
        raise MiyabiError("ledger_migration_required", "project notification delivery requires the SQLite ledger")
    return store


def _items(store: Store, notifier: str) -> list[dict]:
    return [item for item in notify._all(store) if item.get("receiver_id") and item["notifier"] == notifier]


def _open(item: dict) -> bool:
    return item["status"] in {"open", "fired", "delivered", "failed"}


def targets(settings: Settings, notifier: str) -> dict:
    store = _store(settings)
    items = _items(store, check_notifier(notifier))
    return ok(notifier=notifier, notifications=[
        {"id": item["id"], "name": item.get("name"), "project_dir": str(store.project_dir),
         "receiver_id": item["receiver_id"], "status": item["status"], "deliver": item["deliver"]}
        for item in items if _open(item)
    ], errors=[])


def _claim_messages(store: Store, notifier: str, *, lease: bool) -> dict:
    messages, known, closed, acknowledged = [], {}, {}, []
    current_time = time.time()
    more = False
    with store.transaction():
        for item in _items(store, notifier):
            if not _open(item):
                closed[item["id"]] = {"status": item["status"], "at": notify._closed_at(item),
                                      "receiver_id": item["receiver_id"]}
                if item["status"] == "acknowledged":
                    acknowledged.extend(m["msg_id"] for m in item["outbox"] if m["kind"] == "final")
                continue
            known[item["id"]] = item["deliver"]
            if not lease:
                continue
            changed = False
            for message in item["outbox"]:
                if message["kind"] != "final" and message["status"] != "pending":
                    continue
                if max(message.get("lease_until", 0), message.get("next_attempt", 0)) > current_time:
                    continue
                if len(messages) == BATCH_SIZE:
                    more = True
                    break
                message.update(attempt_id=short_id(16), lease_until=current_time + LEASE_SECONDS,
                               attempts=message["attempts"] + 1)
                messages.append({"notification_id": item["id"], "project_dir": str(store.project_dir),
                                 "receiver_id": item["receiver_id"], "deliver": item["deliver"],
                                 "msg_id": message["msg_id"], "message": message["message"],
                                 "attempt_id": message["attempt_id"]})
                changed = True
            if changed:
                store.write_object(notify._path(store.state, item["id"]), item)
    return ok(notifier=notifier, messages=messages, acknowledged=acknowledged, open_count=len(known), more=more,
              targets=known, closed=closed, errors=[], observed_at=now_iso(),
              poll_seconds=notify.poll_seconds(store.settings))


def poll(settings: Settings, notifier: str, caller: str | None = None, *, interval: int | None = None,
         instance: str | None = None, exiting: str | None = None) -> dict:
    store = _store(settings)
    check_notifier(notifier)
    if not exiting:
        items = [item for item in _items(store, notifier) if item["status"] == "open"]
        jobs = list(dict.fromkeys(job_id for item in items for job_id in item["jobs"]))
        records, _ = observe.refresh_jobs(store, jobs, int(settings.config.get("poll_max_age_s", 60))) if jobs else ([], None)
        records_by_id = {record["job_id"]: record for record in records}
        for item in items:
            for kind, reason, summary in notify._evaluate(settings, item, records_by_id):
                notify._queue_message(store, item["id"], kind, reason, summary)
    result = _claim_messages(store, notifier, lease=not exiting)
    if caller:
        with store.transaction():
            beat = store.database.get("notifiers", notifier) or {}
            if exiting:
                if beat.get("instance") == instance:
                    beat["exited"] = {"instance": instance, "reason": exiting, "at": now_iso()}
            else:
                beat = {"notifier": notifier, "caller": caller, "instance": instance, "last_poll": now_iso(),
                        "last_ok": now_iso(), "interval_s": interval}
            if beat:
                store.database.put("notifiers", notifier, beat)
    return result


def report(settings: Settings, notifier: str, msg_id: str, attempt_id: str, outcome: dict) -> dict:
    store = _store(settings)
    check_notifier(notifier)
    status = outcome.get("status") if isinstance(outcome, dict) else None
    if not isinstance(status, str) or status not in OUTCOMES or not attempt_id:
        raise MiyabiError("invalid_arguments", "report requires an attempt_id and a delivery status")
    notification_id = msg_id.rsplit(":", 1)[0]
    if not notify.NOTIFICATION_ID.fullmatch(notification_id):
        raise MiyabiError("invalid_arguments", "invalid message ID")
    with store.transaction():
        path = notify._path(store.state, notification_id)
        item = store.read_object(path)
        if not item or not item.get("receiver_id") or item["notifier"] != notifier:
            raise MiyabiError("not_found", "notification does not belong to this notifier")
        message = next((m for m in item["outbox"] if m["msg_id"] == msg_id), None)
        if message is None:
            raise MiyabiError("not_found", "message does not belong to this notification")
        if not _open(item) or message.get("attempt_id") != attempt_id or not message.get("lease_until"):
            return ok(id=notification_id, status=item["status"], stale=True)
        detail = {key: str(outcome[key])[-500:] for key in ("code", "detail", "stderr") if outcome.get(key)}
        delay = min(1800, max(30, notify.poll_seconds(settings)) * (2 ** min(message["attempts"] - 1, 6)))
        message.update(status=status if message["kind"] == "final" or status != "retry" else "pending",
                       last_outcome={"at": now_iso(), "status": status, **detail},
                       next_attempt=time.time() + delay, lease_until=0)
        store.write_object(path, item)
        return ok(id=notification_id, status=item["status"], next_attempt=message["next_attempt"])


def claim(settings: Settings, notification_id: str, notifier: str, receiver_id: str, deliver: dict,
          *, transfer: bool = False) -> dict:
    """Operator CLI: explicitly name a receiver for an imported or stranded notification."""
    store = _store(settings)
    check_notifier(notifier)
    check_notifier(receiver_id)
    target = delivery_target(deliver)
    if not notify.NOTIFICATION_ID.fullmatch(notification_id):
        raise MiyabiError("invalid_arguments", "claim requires a notification ID")

    def assign(item: dict) -> None:
        if not _open(item):
            raise MiyabiError("invalid_state", "only an open or unacknowledged notification may be claimed")
        if item.get("receiver_id") and not transfer:
            raise MiyabiError("receiver_bound", "use --transfer to explicitly reassign a bound notification")
        item.update(receiver_id=receiver_id, notifier=notifier, deliver=target, ack_token=short_id(24))
        item["history"].append({"at": now_iso(), "status": item["status"], "receiver_id": receiver_id,
                                "action": "transferred" if transfer else "claimed"})
        if item.get("fired"):
            item["status"] = "fired"
        for message in item["outbox"]:
            if message["kind"] == "final":
                fired = item["fired"]
                message.update(message=notify.render(item, fired["reason"], fired["summary"], "final",
                                                     msg_id=message["msg_id"]),
                               status="pending", lease_until=0, next_attempt=0)
            message.pop("attempt_id", None)

    return ok(notification=notify._view(notify._update(store, notification_id, assign)))
