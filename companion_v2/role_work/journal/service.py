"""Trusted owner journal storage; these methods grant no audience permission.

Only current, unrevoked inputs are available to consumers. Subjective writing is
never published as a factual SourceRecord or written to a relationship account.
"""

from collections import deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from functools import lru_cache
import json
from threading import get_ident
from zoneinfo import ZoneInfo

from companion_v2.execution.models import TaskError, digest, encode, require, stamp
from companion_v2.foundation.refs import OperationRef, RoleOwnerRef, VersionRef, normalize_utc
from companion_v2.role_work.ledger import PersistentRoleLifeLedger
from companion_v2.sources.dependencies import (
    active_validation_batch,
    prefetch_sources_in_batch,
    source_dep_inserts_disjoint,
    unguarded_dependency_bounds,
    validation_batch,
)
from companion_v2.sources.governance import owner_required
from companion_v2.sources.repositories import SourceRepository
from companion_v2.storage.models import OperationState
from companion_v2.storage.read_cache import RevisionReadCache, mutate_table
from companion_v2.storage.repositories import OperationRepository

from . import codec
from .models import (DerivativeRecord, JournalEntry, JournalHead, JournalKey, JournalKind, JournalOrigin,
                     JournalReceipt, JournalRef, JournalState, local_day, revision)


_JOURNAL_READ_TABLES = frozenset({
    "role_journals",
    "role_journal_derivatives",
    mutate_table("sources"),
    mutate_table("source_dependencies"),
    "role_activities",
    "identity_policy_metadata",
    "identity_bindings",
    "identity_grants",
    "role_bindings",
    "object_policy_metadata",
    "subject_access_tiers",
    "access_objects",
    "object_access_shares",
})

_WRITER_JOURNAL_TABLES = _JOURNAL_READ_TABLES | frozenset({
    "runtime_metadata",
    "source_dependencies",
})


def _decode_entry(payload):
    return codec.entry_from_row({"content_json": payload})


@dataclass(frozen=True)
class _ValidatedJournalCacheEntry:
    entry: JournalEntry
    validated_at: datetime
    min_expires_at: datetime | None
    owners: frozenset[str]
    local_date_bounds: tuple[tuple[str, str], ...]
    source_keys: frozenset[tuple[str, str, int]]
    runtime_metadata_epoch: int
    source_deps_epoch: int


def _merge_min_expires(current: datetime | None, candidate: datetime | None) -> datetime | None:
    if candidate is None:
        return current
    if current is None or candidate < current:
        return candidate
    return current


def _merge_local_date(bounds: dict[str, str], tz_name: str, local_date: str) -> None:
    existing = bounds.get(tz_name)
    if existing is None or local_date > existing:
        bounds[tz_name] = local_date


def _is_cache_entry_valid(
    cached: _ValidatedJournalCacheEntry,
    at: datetime,
    runtime,
    *,
    scope,
    batch=None,
) -> bool:
    if at < cached.validated_at:
        return False
    if cached.min_expires_at is not None and at >= cached.min_expires_at:
        return False
    guards = getattr(runtime, "_source_owner_guards", None)
    if guards and any(owner in guards for owner in cached.owners):
        return False
    if scope is not None:
        for tz_name, max_local_date in cached.local_date_bounds:
            if max_local_date > at.astimezone(ZoneInfo(tz_name)).date().isoformat():
                return False
    if cached.source_keys and not source_dep_inserts_disjoint(
        runtime, cached.source_deps_epoch, cached.source_keys
    ):
        return False
    if cached.owners:
        epochs = getattr(runtime, "_table_write_epochs", None)
        meta_epoch = epochs.get("runtime_metadata", 0) if isinstance(epochs, dict) else -1
        if meta_epoch != cached.runtime_metadata_epoch:
            req_cache = batch.owner_required if batch is not None else None
            conn = batch.connection if batch is not None else None
            for owner in cached.owners:
                if owner_required(runtime, owner, cache=req_cache, connection=conn) is not None:
                    return False
    return True


class RoleJournalService:
    def __init__(self, runtime, *, now=None):
        self.runtime = runtime
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.operations = OperationRepository(runtime)
        self.sources = SourceRepository(runtime)
        self.life = PersistentRoleLifeLedger(runtime, now=self.now)
        # Only immutable content crosses snapshots. A rollback can reuse a
        # revision for different text, so key the decoder by the exact payload.
        self._decode_entry = lru_cache(maxsize=64)(_decode_entry)

    def _time(self, observed_at):
        return normalize_utc(self.now() if observed_at is None else observed_at, field="journal operation time")

    def _owner(self, owner):
        if not isinstance(owner, RoleOwnerRef) or owner.installation_id != self.runtime.installation_id:
            raise TaskError("journal_owner_mismatch", "journal owner belongs to another installation")
        return digest(owner)

    def _read_only_batch(self, at):
        depth = int(getattr(self.runtime, "_write_depth", 0) or 0)
        if depth > 0:
            owner_tid = getattr(self.runtime, "_write_owner_thread_id", None)
            if owner_tid is None or owner_tid == get_ident():
                return None
        return active_validation_batch(self.runtime, at)

    def _writer_epoch(self, batch):
        if not getattr(batch.connection, "_tracking_enabled", False):
            return ("changes", batch.connection.total_changes)
        epochs = getattr(self.runtime, "_table_write_epochs", None)
        if not isinstance(epochs, dict):
            return ("changes", batch.connection.total_changes)
        mut_epochs = getattr(self.runtime, "_table_mutation_epochs", None)
        table_sum = 0
        for table in _WRITER_JOURNAL_TABLES:
            if table.endswith(":mutate"):
                base = table[:-7]
                table_sum += mut_epochs.get(base, 0) if mut_epochs is not None else epochs.get(base, 0)
            else:
                table_sum += epochs.get(table, 0)
        return (
            "tables",
            table_sum,
            getattr(self.runtime, "_schema_mutation_epoch", 0),
            getattr(self.runtime, "_transaction_rollback_epoch", 0),
        )

    def _validation_cache(self, batch):
        if batch is None:
            return {}
        if getattr(self.runtime, "_write_owner_thread_id", None) != get_ident():
            return batch.extras
        # A writer can edit the graph without ending its snapshot. Reuse work
        # until a journal/source/governance table changes; unrelated writes
        # (execution tasks, experiences, model calls) keep the cache intact.
        epoch = self._writer_epoch(batch)
        cached = batch.extras.get("role_journal.writer")
        if cached is None or cached[0] != epoch:
            cached = batch.extras["role_journal.writer"] = (epoch, {})
        return cached[1]

    def _read_cache(self) -> RevisionReadCache | None:
        cache = getattr(self.runtime, "_read_cache", None)
        return cache if isinstance(cache, RevisionReadCache) else None

    def _peek_validated_read_cache(
        self,
        read_cache: RevisionReadCache | None,
        key: JournalKey,
        at: datetime,
        *,
        scope,
        recipient,
        batch=None,
    ) -> _ValidatedJournalCacheEntry | None:
        if read_cache is None:
            return None
        ck = ("role_journal.validated", key, scope, recipient)
        hit, cached, token = read_cache.peek(ck, _JOURNAL_READ_TABLES)
        if not hit and token is None:
            hit, cached = read_cache.peek_for_writer(ck, _JOURNAL_READ_TABLES)
        if (
            hit
            and isinstance(cached, _ValidatedJournalCacheEntry)
            and _is_cache_entry_valid(cached, at, self.runtime, scope=scope, batch=batch)
        ):
            return cached
        return None

    def _row(self, key, *, cache=None):
        if not isinstance(key, JournalKey):
            raise ValueError("journal key must be explicit")
        self._owner(key.owner)
        if cache is None:
            return self.runtime.read_one("SELECT * FROM role_journals WHERE entry_key = ?", (digest(key),))
        entry_key = self._entry_key(key, cache)
        rows = cache.setdefault("role_journal.rows", {})
        if entry_key not in rows:
            rows[entry_key] = self.runtime.read_one("SELECT * FROM role_journals WHERE entry_key = ?", (entry_key,))
        return rows[entry_key]

    @staticmethod
    def _entry_key(key, cache):
        digests = cache.setdefault("role_journal.key_digests", {})
        if key not in digests:
            digests[key] = digest(key)
        return digests[key]

    def _prefetch_rows(self, candidates, checked, cache):
        target_cache = cache.setdefault("role_journal.rows", {})
        missing_keys = []
        seen = set()
        inst_id = self.runtime.installation_id
        for candidate in candidates:
            if (not isinstance(candidate, JournalKey)
                    or candidate in checked
                    or candidate.owner.installation_id != inst_id):
                continue
            entry_key = self._entry_key(candidate, cache)
            if entry_key not in target_cache and entry_key not in seen:
                seen.add(entry_key)
                missing_keys.append(entry_key)
        if len(missing_keys) <= 1:
            return
        for start in range(0, len(missing_keys), 200):
            chunk = missing_keys[start:start + 200]
            placeholders = ",".join("?" for _ in chunk)
            rows = self.runtime.read_all(
                f"SELECT * FROM role_journals WHERE entry_key IN ({placeholders})",
                tuple(chunk),
            )
            found = set()
            for row in rows:
                ek = row["entry_key"]
                found.add(ek)
                target_cache[ek] = row
            for ek in chunk:
                if ek not in found:
                    target_cache[ek] = None

    def head(self, key):
        row = self._row(key)
        return codec.head_from_row(row) if row is not None else JournalHead(key, 0, JournalState.ABSENT, None)

    def list_days(self, owner, *, kind, limit=50, after_date=None, include_deleted=False):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("journal page size must be between 1 and 100")
        if not isinstance(kind, JournalKind) or type(include_deleted) is not bool:
            raise ValueError("journal archive query requires an explicit kind and deletion filter")
        if after_date is not None:
            local_day(after_date)
        rows = self.runtime.read_all("""SELECT * FROM role_journals WHERE owner_key = ? AND kind = ?
            AND (? OR state = 'active') AND (? IS NULL OR local_date > ?) ORDER BY local_date LIMIT ?""",
            (self._owner(owner), kind.value, include_deleted, after_date, after_date, limit))
        # Metadata does not imply that the content's source dependencies are still current.
        return tuple(codec.head_from_row(row) for row in rows)

    def _validated(self, key, at, *, expected_revision=None, forbidden=None, scope=None, recipient=None,
                   realign_direct=False):
        return self._validate_roots(
            ((key, expected_revision),),
            at,
            forbidden=forbidden,
            scope=scope,
            recipient=recipient,
            realign_direct=realign_direct,
        )[0]

    def _validate_roots(self, roots, at, *, forbidden=None, scope=None, recipient=None, realign_direct=False):
        if not roots:
            return ()

        def dependency_changed(dependency_key, expected, current):
            details = {}
            if scope is not None:
                details["dependency"] = {
                    "kind": dependency_key.kind.value,
                    "local_date": dependency_key.local_date,
                    "expected_revision": expected,
                    "current_revision": current,
                }
            return TaskError(
                "journal_dependency_changed",
                "journal input revision is no longer current",
                details=details,
            )

        batch = active_validation_batch(self.runtime, at)
        cache = self._validation_cache(batch) if not realign_direct else {}
        # A cycle check is valid only for that precise write target. Always
        # compare each incoming reference to the verified revision.
        cache_key = ("role_journal.validated", scope, recipient, forbidden)
        validated_cache = cache.setdefault(cache_key, {}) if batch is not None and not realign_direct else None
        bounds_key = ("role_journal.validated_bounds", scope, recipient, forbidden)
        bounds_cache = cache.setdefault(bounds_key, {}) if validated_cache is not None else None
        entry_cache = cache.setdefault("role_journal.entries", {})
        can_use_read_cache = forbidden is None and not realign_direct
        read_cache = self._read_cache() if can_use_read_cache else None
        read_cache_token = read_cache.epoch_token(_JOURNAL_READ_TABLES) if read_cache is not None else None
        write_epochs = getattr(self.runtime, "_table_write_epochs", None)
        meta_epoch_start = write_epochs.get("runtime_metadata", 0) if isinstance(write_epochs, dict) else 0
        dep_epoch_start = write_epochs.get("source_dependencies", 0) if isinstance(write_epochs, dict) else 0
        checked = {}
        visited_entries = {}
        newly_visited = {}
        read_cache_hits = set()
        seen_source_checks = set()
        pending_source_checks = []
        walk_owners: set[str] = set()
        walk_min_expires: datetime | None = None
        walk_local_dates: dict[str, str] = {}
        walk_source_keys: set[tuple[str, str, int]] = set()
        all_unguarded = True
        root_key = roots[0][0] if realign_direct and len(roots) == 1 else None
        root_visited = False
        if len(roots) > 1:
            self._prefetch_rows(
                (key for key, _ in roots),
                checked,
                cache,
            )
        pending = deque(roots)
        while pending:
            current, expected = pending.popleft()
            if current == forbidden or (realign_direct and current == root_key and root_visited):
                raise TaskError("journal_dependency_cycle", "journal writing cannot depend on itself indirectly")
            if current in checked:
                if expected is not None and checked[current] != expected:
                    raise dependency_changed(current, expected, checked[current])
                continue
            if validated_cache is not None and current in validated_cache:
                cached_entry = validated_cache[current]
                if expected is not None and cached_entry.reference.revision != expected:
                    raise dependency_changed(current, expected, cached_entry.reference.revision)
                checked[current] = cached_entry.reference.revision
                visited_entries[current] = cached_entry
                if all_unguarded:
                    cached_bounds = bounds_cache.get(current) if bounds_cache is not None else None
                    if cached_bounds is None:
                        all_unguarded = False
                    else:
                        walk_owners.update(cached_bounds.owners)
                        walk_source_keys.update(cached_bounds.source_keys)
                        walk_min_expires = _merge_min_expires(walk_min_expires, cached_bounds.min_expires_at)
                        for tz_name, max_day in cached_bounds.local_date_bounds:
                            _merge_local_date(walk_local_dates, tz_name, max_day)
                continue
            row = self._row(current, cache=cache)
            if row is None or row["state"] != JournalState.ACTIVE.value:
                raise TaskError("journal_unavailable", "journal date is absent or deleted")
            if expected is not None and row["revision"] != expected:
                raise dependency_changed(current, expected, row["revision"])
            if read_cache is not None:
                cached_read_entry = self._peek_validated_read_cache(
                    read_cache, current, at, scope=scope, recipient=recipient, batch=batch
                )
                if cached_read_entry is not None and cached_read_entry.entry.reference.revision == row["revision"]:
                    checked[current] = cached_read_entry.entry.reference.revision
                    visited_entries[current] = cached_read_entry.entry
                    newly_visited[current] = cached_read_entry.entry
                    read_cache_hits.add(current)
                    walk_owners.update(cached_read_entry.owners)
                    walk_source_keys.update(cached_read_entry.source_keys)
                    walk_min_expires = _merge_min_expires(walk_min_expires, cached_read_entry.min_expires_at)
                    for tz_name, max_day in cached_read_entry.local_date_bounds:
                        _merge_local_date(walk_local_dates, tz_name, max_day)
                    continue
            entry_key = row["entry_key"]
            cached_parsed = entry_cache.get(entry_key)
            if cached_parsed is not None and cached_parsed[0] == row["revision"]:
                entry = cached_parsed[1]
            else:
                try:
                    payload = row["content_json"]
                    entry = self._decode_entry(payload) if len(payload) <= 32768 else codec.entry_from_row(row)
                except (AttributeError, KeyError, TypeError, ValueError) as error:
                    raise TaskError("journal_unavailable", "stored journal content could not be decoded") from error
                entry_cache[entry_key] = (row["revision"], entry)
            if scope is not None:
                if entry.draft.context.scope != scope or any(a.scope != scope for a in entry.activity_evidence):
                    raise TaskError("journal_context_mismatch", "journal ancestry belongs to another conversation")
                if (entry.updated_at > at
                        or current.local_date > at.astimezone(ZoneInfo(entry.draft.context.timezone)).date().isoformat()):
                    raise TaskError("journal_not_active", "journal is not available at this time")
                _merge_local_date(walk_local_dates, entry.draft.context.timezone, current.local_date)
            if realign_direct and current == root_key and not root_visited:
                journals = self._current_journal_inputs(entry)
                if journals == entry.draft.journals:
                    raise TaskError("journal_dependencies_already_aligned", "journal already uses current inputs")
                entry = replace(entry, draft=replace(entry.draft, journals=journals))
                root_visited = True
            checked[current] = entry.reference.revision
            visited_entries[current] = entry
            newly_visited[current] = entry
            sources = list(entry.draft.sources)
            source_hashes = {}
            if scope is not None:
                for activity in entry.activity_evidence:
                    if activity.work is not None and activity.work.source is not None:
                        sources.append(activity.work.source)
                        source_hashes[activity.work.source] = activity.work.content_hash
                    if activity.reading is not None:
                        sources.append(activity.reading.source)
                        source_hashes[activity.reading.source] = activity.reading.content_hash
            for source in sources:
                check_key = (source, source_hashes.get(source))
                if check_key not in seen_source_checks:
                    seen_source_checks.add(check_key)
                    pending_source_checks.append(check_key)
            if len(entry.draft.journals) > 1:
                self._prefetch_rows(
                    (ref.key for ref in entry.draft.journals),
                    checked,
                    cache,
                )
            pending.extend((ref.key, ref.revision) for ref in entry.draft.journals)
        if batch is not None and pending_source_checks:
            prefetch_sources_in_batch(
                self.runtime,
                batch,
                [source for source, _ in pending_source_checks],
            )
        for source, expected_hash in pending_source_checks:
            if scope is None:
                require(self.sources.validate_reference(source, observed_at=at))
            else:
                if source.scope != scope:
                    raise TaskError("journal_context_mismatch", "journal source belongs to another conversation")
                require(self.sources.validate_reference_for_audience(source, recipient=recipient, observed_at=at,
                    expected_content_hash=expected_hash))
            if all_unguarded:
                unguarded, src_owners, src_min_expires, src_keys = unguarded_dependency_bounds(
                    self.runtime, source, at
                )
                if not unguarded:
                    all_unguarded = False
                else:
                    walk_owners.update(src_owners)
                    walk_source_keys.update(src_keys)
                    walk_min_expires = _merge_min_expires(walk_min_expires, src_min_expires)
        if (
            validated_cache is not None
            and all_unguarded
            and newly_visited
            and batch is not None
            and batch.active
            and self._validation_cache(batch).get(cache_key) is validated_cache
        ):
            # Publish only after the full graph passes. Each key needs one entry,
            # not a copy of all its ancestors.
            owners_fs = frozenset(walk_owners)
            source_keys_fs = frozenset(walk_source_keys)
            local_date_bounds = tuple(sorted(walk_local_dates.items())) if scope is not None else ()
            validated_cache.update(newly_visited)
            if bounds_cache is not None:
                for visited_key, visited_entry in newly_visited.items():
                    bounds_cache[visited_key] = _ValidatedJournalCacheEntry(
                        visited_entry,
                        at,
                        walk_min_expires,
                        owners_fs,
                        local_date_bounds,
                        source_keys_fs,
                        meta_epoch_start,
                        dep_epoch_start,
                    )
            if read_cache is not None and read_cache_token is not None:
                guards = getattr(self.runtime, "_source_owner_guards", None)
                if not guards or not any(owner in guards for owner in owners_fs):
                    for visited_key, visited_entry in newly_visited.items():
                        if visited_key in read_cache_hits:
                            continue
                        read_cache.store(
                            ("role_journal.validated", visited_key, scope, recipient),
                            _JOURNAL_READ_TABLES,
                            read_cache_token,
                            _ValidatedJournalCacheEntry(
                                visited_entry,
                                at,
                                walk_min_expires,
                                owners_fs,
                                local_date_bounds,
                                source_keys_fs,
                                meta_epoch_start,
                                dep_epoch_start,
                            ),
                        )
        return tuple(visited_entries[key] for key, _ in roots)

    def _current_journal_inputs(self, entry):
        replacements = []
        for original in entry.draft.journals:
            current = self.head(original.key)
            if current.state is not JournalState.ACTIVE:
                raise TaskError("journal_unavailable", "referenced journal is absent or deleted")
            if (current.revision != original.revision
                    and not self._journal_input_history_preserved(original, current, entry.draft.context.scope)):
                raise TaskError("journal_realign_provenance_changed", "referenced journal's original sources could have changed")
            replacements.append(JournalRef(original.key, current.revision))
        return tuple(replacements)

    def _journal_input_history_preserved(self, original, current, scope):
        rows = self.runtime.read_all(
            """SELECT operation_id, json_extract(result_json, '$.action') AS action,
                      json_extract(result_json, '$.head.revision') AS revision
                 FROM role_journal_operations
                WHERE owner_key = ? AND json_extract(result_json, '$.head.key.kind') = ?
                  AND json_extract(result_json, '$.head.key.local_date') = ?
                  AND json_extract(result_json, '$.action') IN ('save', 'delete', 'restore', 'realign_dependencies')
                  AND revision > ? AND revision <= ?
                ORDER BY revision""",
            (self._owner(original.key.owner), original.key.kind.value, original.key.local_date,
             original.revision, current.revision),
        )
        if len(rows) != current.revision - original.revision:
            return False
        for next_revision, row in enumerate(rows, start=original.revision + 1):
            if row["revision"] != next_revision:
                return False
            if row["action"] == "realign_dependencies":
                continue
            # The life management edit uses the original draft and only changes
            # its wording. Other saves can replace the source dependencies.
            command, separator, suffix = row["operation_id"].rpartition(":")
            if row["action"] != "save" or not command or not separator or suffix != "journal":
                return False
            operation = self.operations.get(command)
            if not operation.is_success:
                return False
            receipt = operation.unwrap()
            if (receipt.operation.owner != "role.life.management" or receipt.operation.scope != scope
                    or receipt.state is not OperationState.COMPLETED):
                return False
        return True

    def recent_days(self, owner, *, through_date, limit=8):
        """Latest metadata for bounded writing context; content still needs get()."""
        local_day(through_date)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("recent journal page must be bounded")
        rows = self.runtime.read_all("""SELECT * FROM role_journals WHERE owner_key = ?
            AND state = 'active' AND local_date <= ? ORDER BY local_date DESC, kind LIMIT ?""",
            (self._owner(owner), through_date, limit))
        return tuple(codec.head_from_row(row) for row in rows)

    def get(self, key, *, observed_at=None):
        return self._read_entry(key, self._time(observed_at))

    def get_many(self, refs, *, observed_at=None):
        """Validate and return multiple journal references in one shared graph walk."""
        if not refs:
            return ()
        at = self._time(observed_at)
        pairs = tuple((ref.key, ref.revision) for ref in refs)
        if active_validation_batch(self.runtime, at) is not None:
            return self._validate_roots(pairs, at)
        with self.runtime.read_snapshot(), validation_batch(self.runtime, at):
            return self._validate_roots(pairs, at)

    def get_for_audience(self, key, *, scope, recipient, observed_at=None):
        """Check the entire ancestry's scope and source audience; grants no action permission."""
        return self._read_entry(key, self._time(observed_at), scope=scope, recipient=recipient)

    def _read_entry(self, key, at, *, scope=None, recipient=None):
        if active_validation_batch(self.runtime, at) is not None:
            return self._validated(key, at, scope=scope, recipient=recipient)
        if not isinstance(key, JournalKey):
            raise ValueError("journal key must be explicit")
        self._owner(key.owner)
        cached = self._peek_validated_read_cache(self._read_cache(), key, at, scope=scope, recipient=recipient)
        if cached is not None:
            return cached.entry
        with self.runtime.read_snapshot(), validation_batch(self.runtime, at):
            return self._validated(key, at, scope=scope, recipient=recipient)

    def context_days(self, owner, scope, *, observed_at, limit=32):
        """Recent same-scope metadata; every selected body still requires an authorized read."""
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("journal context page must be bounded")
        if scope.installation_id != owner.installation_id or scope.bot_id != owner.bot_id:
            raise ValueError("journal scope crosses its role owner")
        rows = self.runtime.read_all("""SELECT * FROM role_journals WHERE owner_key = ? AND state = 'active'
            AND json_extract(context_json, '$.scope') = json(?) AND updated_at <= ?
            ORDER BY local_date DESC, kind LIMIT ?""",
            (self._owner(owner), encode(scope), stamp(observed_at), limit))
        batch = self._read_only_batch(observed_at)
        if batch is not None and rows:
            row_cache = batch.extras.setdefault("role_journal.rows", {})
            for row in rows:
                row_cache[row["entry_key"]] = row
        return tuple(codec.head_from_row(row) for row in rows)

    def _reserve(self, context, operation_id, parameters, at):
        operation = OperationRef(operation_id, "role.journal", context.scope, VersionRef(operation_id, 1), operation_id)
        receipt = require(self.operations.reserve(operation, parameter_hash=digest(parameters), observed_at=at))
        if not receipt.replayed:
            return None
        saved = self.runtime.read_one("SELECT result_json FROM role_journal_operations WHERE operation_id = ? AND owner_key = ?",
                                      (operation_id, self._owner(context.key.owner)))
        if saved is None or receipt.state is not OperationState.COMPLETED:
            raise TaskError("journal_operation_incomplete", "original journal operation has no committed result")
        return codec.receipt_from_json(saved["result_json"])

    def _finish(self, connection, receipt, at):
        connection.execute("INSERT INTO role_journal_operations VALUES (?, ?, ?)",
            (receipt.operation_id, self._owner(receipt.head.key.owner), encode(receipt)))
        require(self.operations.transition(receipt.operation_id, expected_state=OperationState.ACCEPTED,
            next_state=OperationState.COMPLETED, observed_at=at))
        return receipt

    def operation_receipt(self, operation_id, *, owner):
        """Read a durable write receipt without exposing journal content."""
        if type(operation_id) is not str or not operation_id or len(operation_id) > 512:
            raise ValueError("journal operation id must be explicit")
        row = self.runtime.read_one(
            "SELECT result_json FROM role_journal_operations WHERE operation_id = ? AND owner_key = ?",
            (operation_id, self._owner(owner)))
        return codec.receipt_from_json(row["result_json"]) if row is not None else None

    def has_operation_receipt(self, operation_id, *, owner):
        """Read whether a durable write receipt exists."""
        return self.operation_receipt(operation_id, owner=owner) is not None

    def save(self, draft, *, expected_revision, operation_id, observed_at=None):
        return self._write(draft.context, draft, "save", expected_revision, operation_id, observed_at)

    def restore(self, draft, *, expected_revision, operation_id, observed_at=None):
        """Explicit owner action with replacement content; automatic save cannot restore a deleted day."""
        return self._write(draft.context, draft, "restore", expected_revision, operation_id, observed_at)

    def delete(self, context, *, expected_revision, operation_id, observed_at=None):
        """Also records a tombstone for a day whose background writer has not committed yet."""
        return self._write(context, None, "delete", expected_revision, operation_id, observed_at)

    def preview_dependency_realign(self, key, *, scope, recipient, observed_at=None):
        """Return the digest of the exact direct input revisions offered for confirmation."""
        if scope is None or recipient is None:
            return None
        at = self._time(observed_at)
        with self.runtime.read_snapshot(), validation_batch(self.runtime, at):
            try:
                candidate = self._validated(key, at, scope=scope, recipient=recipient, realign_direct=True)
            except (TaskError, ValueError):
                return None
        return digest([candidate.reference, candidate.draft.journals])

    def realign_journal_dependencies(self, key, *, scope, recipient, expected_revision, dependency_token,
                                     operation_id, observed_at=None):
        """Advance a journal after explicitly confirming eligible direct input revisions."""
        if scope is None or recipient is None or not isinstance(dependency_token, str) or len(dependency_token) != 64:
            raise ValueError("a scoped dependency confirmation is required")
        revision(expected_revision)
        at = self._time(observed_at)
        entry_key = digest(key)
        with self.runtime.transaction() as connection, validation_batch(self.runtime, at):
            row = self._row(key)
            if row is None:
                raise TaskError("journal_unavailable", "journal is absent")
            context = codec.context(json.loads(row["context_json"]))
            if context.scope != scope:
                raise TaskError("journal_context_mismatch", "journal belongs to another conversation")
            replay = self._reserve(
                context, operation_id, [context, "realign_dependencies", expected_revision, dependency_token, recipient], at,
            )
            if replay is not None:
                return replay
            if row["revision"] != expected_revision:
                raise TaskError("journal_revision_conflict", "journal changed after confirmation")
            candidate = self._validated(
                key, at, expected_revision=expected_revision, scope=scope, recipient=recipient, realign_direct=True,
            )
            if digest([candidate.reference, candidate.draft.journals]) != dependency_token:
                raise TaskError("journal_realign_stale", "referenced journal revisions changed after confirmation")
            updated = JournalHead(key, expected_revision + 1, JournalState.ACTIVE, at)
            content = encode(replace(candidate, reference=JournalRef(key, updated.revision), updated_at=at))
            changed = connection.execute(
                """UPDATE role_journals SET revision = ?, updated_at = ?, content_json = ?
                   WHERE entry_key = ? AND revision = ? AND state = 'active'""",
                (updated.revision, stamp(at), content, entry_key, expected_revision),
            )
            if changed.rowcount != 1:
                raise TaskError("journal_revision_conflict", "journal changed before commit")
            connection.execute("DELETE FROM role_journal_derivatives WHERE entry_key = ?", (entry_key,))
            return self._finish(connection, JournalReceipt(operation_id, "realign_dependencies", updated), at)

    def _write(self, context, draft, action, expected_revision, operation_id, observed_at):
        revision(expected_revision, allow_zero=True)
        key, at = context.key, self._time(observed_at)
        owner_key, entry_key = self._owner(key.owner), digest(key)
        with self.runtime.transaction() as connection, validation_batch(self.runtime, at):
            replay = self._reserve(context, operation_id, [context, codec.draft_parameters(draft), action, expected_revision], at)
            if replay is not None:
                return replay
            row = self._row(key)
            head = codec.head_from_row(row) if row is not None else JournalHead(key, 0, JournalState.ABSENT, None)
            if head.revision != expected_revision:
                raise TaskError("journal_revision_conflict", "journal changed after this operation was prepared")
            if row is not None and codec.context(json.loads(row["context_json"])) != context:
                raise TaskError("journal_context_conflict", "journal date retains its original scope and timezone")
            if head.updated_at is not None and at < head.updated_at:
                raise ValueError("journal update cannot move backwards in time")
            if action == "restore" and head.state is not JournalState.DELETED:
                raise TaskError("journal_not_deleted", "only a deleted day can be restored")
            if action == "save" and head.state is JournalState.DELETED:
                raise TaskError("journal_deleted", "automatic writing cannot reopen a deleted date")
            state = JournalState.DELETED if draft is None else JournalState.ACTIVE
            updated = JournalHead(key, head.revision + 1, state, at)
            content = None
            if draft is not None:
                source_batch = active_validation_batch(self.runtime, at)
                if source_batch is not None and draft.sources:
                    prefetch_sources_in_batch(self.runtime, source_batch, draft.sources)
                for source in draft.sources:
                    require(self.sources.validate_reference(source, observed_at=at))
                if draft.journals:
                    self._validate_roots(
                        tuple((ref.key, ref.revision) for ref in draft.journals),
                        at,
                        forbidden=key,
                    )
                evidence = []
                for ref in draft.activities:
                    activity = self.life.activity(ref.lineage_id, owner=key.owner)
                    if activity.revision != ref.revision:
                        raise TaskError("journal_activity_changed", "activity changed after writing was prepared")
                    if activity.reading is not None and activity.reading.source not in draft.sources:
                        raise TaskError("journal_reading_source_required", "reading activity must retain its original source dependency")
                    evidence.append(activity)
                if action == "save" and draft.origin is JournalOrigin.GENERATED and head.state is JournalState.ACTIVE:
                    # Repeated generation can return the same draft. Check all
                    # dependencies first, then preserve the revision and readers
                    # only when even the captured evidence is unchanged.
                    existing = JournalEntry(JournalRef(key, head.revision), draft, tuple(evidence), head.updated_at)
                    if row["content_json"] == encode(existing):
                        return self._finish(connection, JournalReceipt(operation_id, "unchanged", head), at)
                content = encode(JournalEntry(JournalRef(key, updated.revision), draft, tuple(evidence), at))
            if row is None:
                connection.execute("INSERT INTO role_journals VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (entry_key, owner_key, key.kind.value, key.local_date, updated.revision,
                     state.value, encode(context), stamp(at), content))
            else:
                changed = connection.execute("""UPDATE role_journals SET revision = ?, state = ?, updated_at = ?, content_json = ?
                    WHERE entry_key = ? AND revision = ?""", (updated.revision, state.value, stamp(at), content, entry_key, expected_revision))
                if changed.rowcount != 1:
                    raise TaskError("journal_revision_conflict", "journal changed before commit")
            connection.execute("DELETE FROM role_journal_derivatives WHERE entry_key = ?", (entry_key,))
            return self._finish(connection, JournalReceipt(operation_id, action, updated), at)

    def save_derivatives(self, material, *, expected_revision=0, operation_id, observed_at=None):
        revision(expected_revision, allow_zero=True)
        at, key = self._time(observed_at), material.parent.key
        with self.runtime.transaction() as connection, validation_batch(self.runtime, at):
            row = self._row(key)
            if row is None:
                raise TaskError("journal_unavailable", "derived material needs a committed journal")
            context = codec.context(json.loads(row["context_json"]))
            replay = self._reserve(context, operation_id, [codec.derivative_parameters(material), expected_revision, "derive"], at)
            if replay is not None:
                return replay
            entry = self._validated(key, at, expected_revision=material.parent.revision)
            known = {item.material_id for item in entry.draft.materials}
            if any(identifier not in known for origins in material.fragment_origins for identifier in origins):
                raise TaskError("journal_material_unknown", "fragment refers to material outside its original journal")
            current = connection.execute("SELECT * FROM role_journal_derivatives WHERE entry_key = ?", (digest(key),)).fetchone()
            current_revision = current["revision"] if current is not None else 0
            if current_revision != expected_revision:
                raise TaskError("journal_derivative_conflict", "derived material has already changed")
            if at < entry.updated_at or current is not None and at < codec.derivatives_from_json(current["record_json"]).updated_at:
                raise ValueError("derived material cannot precede its parent or previous revision")
            saved = DerivativeRecord(material, current_revision + 1, at)
            connection.execute("""INSERT INTO role_journal_derivatives VALUES (?, ?, ?, ?)
                ON CONFLICT(entry_key) DO UPDATE SET entry_revision = excluded.entry_revision,
                    revision = excluded.revision, record_json = excluded.record_json""",
                (digest(key), material.parent.revision, saved.revision, encode(saved)))
            return self._finish(connection, JournalReceipt(operation_id, "derive", codec.head_from_row(row), saved.revision), at)

    def derivatives(self, key, *, observed_at=None, _validated_entry=None):
        at = self._time(observed_at)
        with self.runtime.read_snapshot(), validation_batch(self.runtime, at):
            entry = _validated_entry or self._validated(key, at)
            entry_key = digest(key)
            batch = self._read_only_batch(at)
            row = None
            hit = False
            if batch is not None:
                deriv_cache = batch.extras.get("role_journal.derivatives_rows")
                if deriv_cache is not None and entry_key in deriv_cache:
                    row = deriv_cache[entry_key]
                    hit = True
            if not hit:
                row = self.runtime.read_one(
                    "SELECT * FROM role_journal_derivatives WHERE entry_key = ?", (entry_key,)
                )
            if row is None:
                return None
            if row["entry_revision"] != entry.reference.revision:
                details = {}
                if _validated_entry is not None:
                    details["dependency"] = {
                        "kind": key.kind.value,
                        "local_date": key.local_date,
                        "expected_revision": row["entry_revision"],
                        "current_revision": entry.reference.revision,
                    }
                raise TaskError(
                    "journal_dependency_changed",
                    "derived material belongs to an older journal",
                    details=details,
                )
            return codec.derivatives_from_json(row["record_json"])
