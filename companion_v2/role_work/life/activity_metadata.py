"""Bounded read-only activity metadata for one currently authorized audience."""

import json

from companion_v2.sources.dependencies import active_validation_batch, prefetch_sources_in_batch, validation_batch


def _receipts(runtime, activities, window):
    from companion_v2.conversation.native_tool_results import PREFIX

    keys = {PREFIX + a.work.request_id for a in activities
            if a.work and a.work.kind == "reading" and a.work.request_id.startswith("native-tool-")}
    if not keys:
        return {}
    placeholders = ",".join("?" for _ in keys)
    rows = runtime.read_all(f"""
        SELECT key, json_extract(value, '$.arguments_json') AS args
        FROM runtime_metadata WHERE key IN ({placeholders}) AND json_valid(value)
            AND json_extract(value, '$.origin_key') = ?
            AND json_extract(value, '$.action') = 'role.bookshelf.start'
            AND json_extract(value, '$.state') = 'succeeded'
        """, (*keys, window))
    result = {}
    for row in rows:
        try:
            args = json.loads(row["args"])
        except (TypeError, ValueError):
            continue
        if isinstance(args, dict):
            result[row["key"][len(PREFIX):]] = args
    return result


def _provenance(activity, receipts):
    """Dispatch receipts prove the tool ran. The two source labels remain model reports."""
    work = activity.work
    if work is not None:
        request = work.request_id
        if request.startswith("life-command-"):
            return "user", "user" if work.kind == "reading" else "unknown", "user_command"
        if ((work.kind == "sleep" and request.startswith(("daily-sleep-", "daily-nap-")))
                or (work.kind == "reading" and request.startswith("scheduled-read-"))):
            return "system", "unknown", "system_dispatch"
        args = receipts.get(request)
        if args and args.get("activity_id") == activity.activity_id:
            def label(key):
                value = args.get(key)
                return value if value in ("user", "role") else "unknown"

            scheduled, selected = label("schedule_source"), label("selection_source")
            if (scheduled, selected) != ("unknown", "unknown"):
                return scheduled, selected, "model_report"
    return "unknown", "unknown", "unknown"


def activity_metadata(reader, context, limit):
    at = reader.tasks.now()
    with validation_batch(reader.runtime, at):
        reader.authorize(context, at)
        owner = reader.owner(context)
        activities = reader.life.context_activities(owner, context.scope, observed_at=at, limit=limit)
        rows = []
        for activity in activities[:limit]:
            if activity.owner != owner or activity.scope != context.scope or activity.updated_at > at:
                continue
            if activity.work and activity.work.context_key != context.key:
                continue
            evidence = activity.reading or activity.work
            if evidence and evidence.source and evidence.source.scope != context.scope:
                continue
            rows.append((activity, evidence))
        batch = active_validation_batch(reader.runtime, at)
        prefetch_sources_in_batch(reader.runtime, batch,
                                  (e.source for _, e in rows if e and e.source))
        receipts = _receipts(reader.runtime, (a for a, _ in rows), context.key)
        items = []
        for activity, evidence in rows:
            source = evidence.source if evidence else None
            withdrawn = False
            if source:
                check = reader.journal.sources.validate_reference_for_audience(
                    source, recipient=context.actor.subject, observed_at=at,
                    expected_content_hash=evidence.content_hash,
                )
                if check.failure and check.failure.code != "source_revoked":
                    continue
                withdrawn = not check.is_success
            kind = activity.work.kind if activity.work else "reading" if activity.reading else "unknown"
            schedule, selection, provenance = _provenance(activity, receipts)
            items.append({
                "activity_id": activity.activity_id, "revision": activity.revision,
                "started_at": activity.started_at.isoformat(), "updated_at": activity.updated_at.isoformat(),
                "kind": "video_watch" if activity.is_video_watch else kind, "state": activity.state.value,
                "schedule_source": schedule, "selection_source": selection, "source_evidence": provenance,
                "source_id": source.source_id if source and not withdrawn else None, "withdrawn": withdrawn,
            })
    return items
