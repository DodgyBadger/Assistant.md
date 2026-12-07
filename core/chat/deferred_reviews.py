"""Durable storage for chat inline review requests backed by deferred tools."""

from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter
from pydantic_ai import (
    DeferredToolRequests,
    DeferredToolResults,
    ToolApproved,
    ToolDenied,
)
from pydantic_ai.messages import (
    ModelMessage,
    ModelRequest,
    ToolCallPart,
    ToolReturnPart,
)

from core.chat.image_storage import (
    ImageOwner,
    decode_messages,
    encode_messages,
    inspect_message,
)
from core.database import connect_sqlite_from_system_db
from core.identity import LOCAL_USER_PRINCIPAL_ID
from core.logger import UnifiedLogger
from core.runtime.execution_tasks import get_current_execution_task
from core.utils.hash import hash_file_bytes
from core.vault_state.file_mutations import FileStateRestore, VaultMutationRejected
from core.vault_state.path_deletion import deletion_sources, prepare_vault_deletion
from core.vault_state.pathing import (
    normalize_vault_relative_path,
    resolve_vault_relative_path,
)

from .chat_store import ChatStore
from .schema import DB_NAME, ensure_chat_sessions_schema
from .tool_history import analyze_tool_history

logger = UnifiedLogger(tag="chat-deferred-reviews")

_DEFERRED_TOOL_REQUESTS_ADAPTER = TypeAdapter(DeferredToolRequests)
_DEFERRED_TOOL_RESULTS_ADAPTER = TypeAdapter(DeferredToolResults)


class DeferredReviewError(ValueError):
    """Raised when a deferred review cannot be used."""

    def __init__(
        self, code: str, message: str, *, details: dict[str, Any] | None = None
    ):
        super().__init__(message)
        self.code = code
        self.details = details or {}


@dataclass(frozen=True)
class StoredDeferredReview:
    """One persisted inline review request created from deferred tool calls."""

    artifact_ref: str
    session_id: str
    vault_name: str
    originating_task_id: str
    status: str
    requests: DeferredToolRequests
    resume_messages: list[ModelMessage]
    resume_config: dict[str, Any]
    review_context: dict[str, Any]
    created_at: str
    submitted_at: str | None = None
    resumed_task_id: str | None = None
    result_json: str | None = None
    error_json: str | None = None

    @property
    def review_count(self) -> int:
        """Return the number of deferred review calls in this request."""
        return len(self.requests.approvals) + len(self.requests.calls)


def create_deferred_review(
    *,
    vault_name: str,
    session_id: str,
    originating_task_id: str,
    requests: DeferredToolRequests,
    resume_messages: list[ModelMessage],
    resume_config: dict[str, Any],
    review_context: dict[str, Any] | None = None,
    connection: sqlite3.Connection | None = None,
    log_created: bool = True,
) -> StoredDeferredReview:
    """Persist one pending deferred review request and return it."""
    artifact_ref = f"deferred-review-{uuid.uuid4().hex}"
    requests_json = _DEFERRED_TOOL_REQUESTS_ADAPTER.dump_json(requests).decode("utf-8")
    resume_config_json = json.dumps(resume_config, ensure_ascii=False, sort_keys=True)
    review_context_json = json.dumps(
        review_context or {}, ensure_ascii=False, sort_keys=True
    )

    if connection is None:
        ensure_chat_sessions_schema()
    conn = connection or connect_sqlite_from_system_db(DB_NAME)
    owns_connection = connection is None
    conn.row_factory = _dict_row_factory
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute(
            """
            INSERT INTO chat_sessions (session_id, vault_name, owner_principal_id)
            VALUES (?, ?, ?)
            ON CONFLICT(session_id, vault_name)
            DO UPDATE SET last_activity_at = CURRENT_TIMESTAMP
            """,
            (session_id, vault_name, LOCAL_USER_PRINCIPAL_ID),
        )
        resume_messages_json = encode_messages(
            conn,
            ImageOwner(vault_name, session_id, "review", artifact_ref),
            resume_messages,
        )
        conn.execute(
            """
            INSERT INTO chat_deferred_reviews (
                artifact_ref,
                session_id,
                vault_name,
                originating_task_id,
                status,
                requests_json,
                resume_messages_json,
                resume_config_json,
                review_context_json
            ) VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)
            """,
            (
                artifact_ref,
                session_id,
                vault_name,
                originating_task_id,
                requests_json,
                resume_messages_json,
                resume_config_json,
                review_context_json,
            ),
        )
        row = conn.execute(
            """
            SELECT artifact_ref, session_id, vault_name, originating_task_id,
                   status, requests_json, '[]' AS resume_messages_json,
                   resume_config_json, result_json, created_at, submitted_at,
                   resumed_task_id, error_json, review_context_json
            FROM chat_deferred_reviews
            WHERE artifact_ref = ?
            """,
            (artifact_ref,),
        ).fetchone()
        review = replace(
            _review_from_row(row, include_resume_messages=False),
            resume_messages=list(resume_messages),
        )
        if owns_connection:
            conn.commit()
    finally:
        if owns_connection:
            conn.close()

    if log_created:
        log_deferred_review_created(review)
    return review


def log_deferred_review_created(review: StoredDeferredReview) -> None:
    """Log deferred-review creation only after its owning transaction commits."""
    logger.info(
        "chat_deferred_review_created",
        data={
            "event": "chat_deferred_review_created",
            "status": review.status,
            "task_id": review.originating_task_id,
            "artifact_ref": review.artifact_ref,
            "vault_name": review.vault_name,
            "session_id": review.session_id,
            "originating_task_id": review.originating_task_id,
            "review_count": review.review_count,
            "tool_names": _tool_names(review.requests),
        },
    )


def get_deferred_review(
    *,
    vault_name: str,
    session_id: str,
    artifact_ref: str,
    include_resume_messages: bool = True,
) -> StoredDeferredReview | None:
    """Return one deferred review request, if it belongs to the chat session."""
    ensure_chat_sessions_schema()
    conn = connect_sqlite_from_system_db(DB_NAME)
    conn.row_factory = _dict_row_factory
    resume_column = (
        "resume_messages_json"
        if include_resume_messages
        else "'[]' AS resume_messages_json"
    )
    try:
        conn.execute("BEGIN")
        row = conn.execute(
            f"""
            SELECT artifact_ref, session_id, vault_name, originating_task_id,
                   status, requests_json, {resume_column},
                   resume_config_json, result_json, created_at, submitted_at,
                   resumed_task_id, error_json, review_context_json
            FROM chat_deferred_reviews
            WHERE artifact_ref = ? AND session_id = ? AND vault_name = ?
            """,
            (artifact_ref, session_id, vault_name),
        ).fetchone()
        return (
            None
            if row is None
            else _review_from_row(
                row, connection=conn, include_resume_messages=include_resume_messages
            )
        )
    finally:
        conn.close()


def deferred_review_image_bytes(
    *, vault_name: str, session_id: str, artifact_ref: str
) -> int:
    """Count owned resume image occurrences without opening converted originals."""
    conn = connect_sqlite_from_system_db(DB_NAME)
    try:
        conn.execute("BEGIN")
        row = conn.execute(
            "SELECT resume_messages_json FROM chat_deferred_reviews WHERE vault_name=? AND session_id=? AND artifact_ref=? AND status='resuming'",
            (vault_name, session_id, artifact_ref),
        ).fetchone()
        if row is None:
            raise DeferredReviewError(
                "DeferredReviewStateConflict",
                "The review is no longer available for resumption.",
            )
        payloads = json.loads(row[0])
        if not isinstance(payloads, list):
            raise ValueError("Invalid deferred review transcript")
        owner = ImageOwner(vault_name, session_id, "review", artifact_ref)
        return sum(
            inspect_message(conn, owner, json.dumps(payload)).image_bytes
            for payload in payloads
        )
    finally:
        conn.close()


def get_pending_deferred_review(
    *, vault_name: str, session_id: str, include_resume_messages: bool = True
) -> StoredDeferredReview | None:
    """Return the active pending review for a session, if one exists."""
    ensure_chat_sessions_schema()
    conn = connect_sqlite_from_system_db(DB_NAME)
    conn.row_factory = _dict_row_factory
    resume_column = (
        "resume_messages_json"
        if include_resume_messages
        else "'[]' AS resume_messages_json"
    )
    try:
        conn.execute("BEGIN")
        row = conn.execute(
            f"""
            SELECT artifact_ref, session_id, vault_name, originating_task_id,
                   status, requests_json, {resume_column},
                   resume_config_json, result_json, created_at, submitted_at,
                   resumed_task_id, error_json, review_context_json
            FROM chat_deferred_reviews
            WHERE session_id = ? AND vault_name = ? AND status = 'pending'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            (session_id, vault_name),
        ).fetchone()
        return (
            None
            if row is None
            else _review_from_row(
                row, connection=conn, include_resume_messages=include_resume_messages
            )
        )
    finally:
        conn.close()


def mark_deferred_review_submitted(
    *,
    vault_name: str,
    session_id: str,
    artifact_ref: str,
    results: DeferredToolResults,
    resumed_task_id: str,
    review_context: dict[str, Any] | None = None,
) -> StoredDeferredReview:
    """Atomically claim a pending review before starting its resume task."""
    result_json = _DEFERRED_TOOL_RESULTS_ADAPTER.dump_json(results).decode("utf-8")
    ensure_chat_sessions_schema()
    conn = connect_sqlite_from_system_db(DB_NAME)
    conn.row_factory = _dict_row_factory
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        cursor = conn.execute(
            """
            UPDATE chat_deferred_reviews
            SET status = 'resuming',
                result_json = ?,
                submitted_at = CURRENT_TIMESTAMP,
                resumed_task_id = ?,
                review_context_json = COALESCE(?, review_context_json)
            WHERE artifact_ref = ? AND session_id = ? AND vault_name = ?
              AND status = 'pending'
            """,
            (
                result_json,
                resumed_task_id or None,
                (
                    json.dumps(review_context, ensure_ascii=False, sort_keys=True)
                    if review_context is not None
                    else None
                ),
                artifact_ref,
                session_id,
                vault_name,
            ),
        )
        if cursor.rowcount != 1:
            existing = conn.execute(
                """
                SELECT artifact_ref, session_id, vault_name, originating_task_id,
                       status, requests_json, '[]' AS resume_messages_json,
                       resume_config_json, result_json, created_at, submitted_at,
                       resumed_task_id, error_json, review_context_json
                FROM chat_deferred_reviews
                WHERE artifact_ref = ? AND session_id = ? AND vault_name = ?
                """,
                (artifact_ref, session_id, vault_name),
            ).fetchone()
            if existing is None:
                raise DeferredReviewError(
                    "DeferredReviewNotFound",
                    "Deferred review request was not found for this chat session.",
                    details={
                        "artifact_ref": artifact_ref,
                        "session_id": session_id,
                        "vault_name": vault_name,
                    },
                )
            raise DeferredReviewError(
                "DeferredReviewAlreadySubmitted",
                "Deferred review request has already been submitted.",
                details={
                    "artifact_ref": artifact_ref,
                    "status": str(existing["status"]),
                    "resumed_task_id": existing.get("resumed_task_id"),
                },
            )
        row = conn.execute(
            """
            SELECT artifact_ref, session_id, vault_name, originating_task_id,
                   status, requests_json, '[]' AS resume_messages_json,
                   resume_config_json, result_json, created_at, submitted_at,
                   resumed_task_id, error_json, review_context_json
            FROM chat_deferred_reviews
            WHERE artifact_ref = ? AND session_id = ? AND vault_name = ?
            """,
            (artifact_ref, session_id, vault_name),
        ).fetchone()
        conn.commit()
    finally:
        conn.close()
    review = _review_from_row(row, include_resume_messages=False)
    logger.info(
        "chat_deferred_review_claimed",
        data={
            "event": "chat_deferred_review_claimed",
            "status": review.status,
            "originating_task_id": review.originating_task_id,
            "resumed_task_id": review.resumed_task_id,
            "task_id": review.resumed_task_id,
            "artifact_ref": artifact_ref,
            "vault_name": vault_name,
            "session_id": session_id,
        },
    )
    return review


def attach_deferred_review_task(
    *, vault_name: str, session_id: str, artifact_ref: str, resumed_task_id: str
) -> StoredDeferredReview:
    """Attach the created resume task to an atomically claimed review."""
    return _update_deferred_review_state(
        vault_name=vault_name,
        session_id=session_id,
        artifact_ref=artifact_ref,
        expected_statuses=("resuming", "completed", "failed", "cancelled"),
        status="resuming",
        resumed_task_id=resumed_task_id,
        preserve_status=True,
    )


def mark_deferred_review_terminal(
    *,
    vault_name: str,
    session_id: str,
    artifact_ref: str,
    status: str,
    error: dict[str, Any] | None = None,
) -> StoredDeferredReview:
    """Atomically settle a review and any calls abandoned by its resume task."""
    if status not in {"completed", "failed", "cancelled"}:
        raise ValueError(f"Invalid deferred review terminal status: {status}")
    store = ChatStore()
    closed_call_count = 0
    with store.transaction() as connection:
        review = _update_deferred_review_state(
            vault_name=vault_name,
            session_id=session_id,
            artifact_ref=artifact_ref,
            expected_statuses=("resuming",),
            status=status,
            error=error,
            connection=connection,
        )
        if status in {"cancelled", "failed"}:
            history = [
                item.message
                for item in store.get_stored_messages(
                    session_id, vault_name, connection=connection, metadata_only=True
                )
            ]
            replies = _interrupted_review_replies(history, review)
            if replies:
                store.add_messages(
                    session_id,
                    vault_name,
                    [ModelRequest(parts=list(replies))],
                    connection=connection,
                )
                closed_call_count = len(replies)
    if closed_call_count:
        logger.add_sink("validation").info(
            "chat_deferred_review_history_closed",
            data={
                "event": "chat_deferred_review_history_closed",
                "task_id": review.resumed_task_id,
                "originating_task_id": review.originating_task_id,
                "resumed_task_id": review.resumed_task_id,
                "artifact_ref": artifact_ref,
                "vault_name": vault_name,
                "session_id": session_id,
                "status": status,
                "closed_call_count": closed_call_count,
            },
        )
    logger.info(
        "chat_deferred_review_terminal",
        data={
            "event": "chat_deferred_review_terminal",
            "task_id": review.resumed_task_id,
            "originating_task_id": review.originating_task_id,
            "resumed_task_id": review.resumed_task_id,
            "artifact_ref": artifact_ref,
            "vault_name": vault_name,
            "session_id": session_id,
            "status": status,
            "error_type": str((error or {}).get("error_type") or ""),
            "reason": f"review_resume_{status}",
            "error": (
                (
                    "The resumed review failed; inspect the correlated execution task."
                    if review.resumed_task_id
                    else "Review resume failed before its task was linked; inspect the review and preceding API failure."
                )
                if status == "failed"
                else None
            ),
        },
    )
    return review


def reopen_deferred_review_after_admission_refusal(
    *,
    vault_name: str,
    session_id: str,
    artifact_ref: str,
    task_id: str,
    pending_review_context: dict[str, Any],
    reason: str,
) -> None:
    """Release this task's claim before any reviewed tool could execute."""
    with ChatStore().transaction() as conn:
        cursor = conn.execute(
            """
            UPDATE chat_deferred_reviews
            SET status='pending', result_json=NULL, submitted_at=NULL,
                resumed_task_id=NULL, error_json=NULL, review_context_json=?
            WHERE vault_name=? AND session_id=? AND artifact_ref=?
              AND status='resuming' AND resumed_task_id=?
            """,
            (
                json.dumps(pending_review_context, ensure_ascii=False, sort_keys=True),
                vault_name,
                session_id,
                artifact_ref,
                task_id,
            ),
        )
        if cursor.rowcount != 1:
            raise DeferredReviewError(
                "DeferredReviewStateConflict",
                "The resume task no longer owns the review claim.",
                details={"artifact_ref": artifact_ref},
            )
    logger.info(
        "chat_deferred_review_reopened",
        data={
            "event": "chat_deferred_review_reopened",
            "status": "pending",
            "task_id": task_id,
            "artifact_ref": artifact_ref,
            "vault_name": vault_name,
            "session_id": session_id,
            "reason": reason,
        },
    )


def _interrupted_review_replies(
    history: list[ModelMessage], review: StoredDeferredReview
) -> list[ToolReturnPart]:
    """Close only this review's unanswered calls, without asserting tool effects."""
    integrity = analyze_tool_history(history)
    calls = {
        identity: call
        for call in [*review.requests.approvals, *review.requests.calls]
        # Portable stored responses may omit OpenAI's provider-item suffix.
        for identity in {call.tool_call_id, call.tool_call_id.split("|", 1)[0]}
    }
    replies: list[ToolReturnPart] = []
    for issue in integrity.issues:
        call = calls.get(issue.tool_call_id)
        if issue.code != "orphan_tool_call" or call is None:
            raise DeferredReviewError(
                "DeferredReviewHistoryConflict",
                "Interrupted review history contains unrelated tool protocol damage.",
                details={"artifact_ref": review.artifact_ref, "issue_code": issue.code},
            )
        replies.append(
            ToolReturnPart(
                tool_name=call.tool_name,
                tool_call_id=issue.tool_call_id,
                outcome="interrupted",
                content=(
                    f"The inline-review resume was {review.status} before a tool result "
                    "was durably recorded. Execution may have begun; this is not a success "
                    "result. Check current files or external state before retrying the operation."
                ),
            )
        )
    if (
        replies
        and not analyze_tool_history([*history, ModelRequest(parts=list(replies))]).ok
    ):
        raise DeferredReviewError(
            "DeferredReviewHistoryConflict",
            "Interrupted review calls are not at a safe tool-reply boundary.",
            details={"artifact_ref": review.artifact_ref},
        )
    return replies


def has_pending_deferred_review(*, vault_name: str, session_id: str) -> bool:
    """Return whether a session is paused on an unresolved deferred review."""
    ensure_chat_sessions_schema()
    conn = connect_sqlite_from_system_db(DB_NAME)
    try:
        row = conn.execute(
            """
            SELECT 1 FROM chat_deferred_reviews
            WHERE vault_name = ? AND session_id = ? AND status IN ('pending', 'resuming')
            LIMIT 1
            """,
            (vault_name, session_id),
        ).fetchone()
    finally:
        conn.close()
    return row is not None


def capture_deferred_review_context(
    *, vault_path: str, requests: DeferredToolRequests
) -> dict[str, Any]:
    """Capture review-time file facts for destructive existing-file operations."""
    snapshots: dict[str, dict[str, Any]] = {}
    deletions: dict[str, dict[str, Any]] = {}
    copies: dict[str, list[dict[str, Any]]] = {}
    for call in requests.approvals:
        args = call.args_as_dict()
        operation = str(args.get("operation") or "").strip().lower()
        if call.tool_name != "file_write" or operation not in {
            "write",
            "move",
            "copy",
            "delete",
        }:
            continue
        if operation == "write" and not bool(args.get("overwrite")):
            continue
        if operation == "delete":
            selection = prepare_vault_deletion(
                vault_path=Path(vault_path),
                sources=deletion_sources(
                    path=args.get("path", ""), paths=args.get("paths")
                ),
            )
            deletions[str(call.tool_call_id)] = {
                "fingerprint": selection.fingerprint,
                "targets": selection.target_info(),
            }
            continue
        if operation == "copy":
            copies[str(call.tool_call_id)] = [
                _capture_file_snapshot(vault_path, str(args.get(key) or ""))
                for key in ("path", "destination")
            ]
            continue
        path = normalize_vault_relative_path(str(args.get("path") or ""))
        if not path:
            continue
        snapshots[str(call.tool_call_id)] = _capture_file_snapshot(vault_path, path)
    return {
        "file_write_snapshots": snapshots,
        "file_delete_snapshots": deletions,
        "file_copy_snapshots": copies,
    }


def _capture_file_snapshot(vault_path: str, path: str) -> dict[str, Any]:
    normalized = normalize_vault_relative_path(path)
    root = Path(vault_path).resolve()
    full_path = resolve_vault_relative_path(
        vault_path=root, path=path.replace("\\", "/").strip()
    )
    return {
        "path": normalized,
        "resolved_path": full_path.relative_to(root).as_posix(),
        "exists": full_path.exists(),
        "sha256": (
            hash_file_bytes(full_path, length=None) if full_path.is_file() else None
        ),
    }


def _review_for_tool_call(tool_call_id: str | None) -> StoredDeferredReview | None:
    """Read review state only for the actual approved call being resumed."""
    task = get_current_execution_task()
    if task is None or not tool_call_id:
        return None
    reference = task.metadata.get("deferred_review_artifact_ref")
    if not reference:
        return None
    review = get_deferred_review(
        vault_name=str(task.metadata.get("vault") or ""),
        session_id=str(task.metadata.get("session_id") or ""),
        artifact_ref=str(reference),
        include_resume_messages=False,
    )
    if review is None:
        raise VaultMutationRejected(
            "review_unavailable",
            "The file-operation review is unavailable. Request a new review.",
        )
    if not any(
        str(call.tool_call_id) == tool_call_id for call in review.requests.approvals
    ):
        return None
    return review


def _copy_snapshots(
    review: StoredDeferredReview, tool_call_id: str
) -> tuple[dict[str, Any], dict[str, Any]]:
    copies = review.review_context.get("file_copy_snapshots")
    snapshots = copies.get(tool_call_id) if isinstance(copies, dict) else None
    if (
        not isinstance(snapshots, list)
        or len(snapshots) != 2
        or any(
            not isinstance(snapshot, dict)
            or not isinstance(snapshot.get("path"), str)
            or not isinstance(snapshot.get("resolved_path"), str)
            or not isinstance(snapshot.get("exists"), bool)
            or (
                snapshot.get("sha256") is not None
                and not isinstance(snapshot.get("sha256"), str)
            )
            for snapshot in snapshots
        )
    ):
        raise VaultMutationRejected(
            "review_snapshot_missing",
            "The copy review lacks complete file states. Request a new review.",
        )
    return snapshots[0], snapshots[1]


def prepare_approved_review_context(
    *,
    review: StoredDeferredReview,
    approvals: dict[str, bool | ToolApproved | ToolDenied],
    vault_path: str,
) -> dict[str, Any]:
    """Bind source state and the user's effective destination at submission."""
    context = dict(review.review_context)
    copies = dict(context.get("file_copy_snapshots") or {})
    for call in review.requests.approvals:
        call_id = str(call.tool_call_id)
        approval = approvals.get(call_id)
        args = call.args_as_dict()
        if (
            approval is None
            or approval is False
            or isinstance(approval, ToolDenied)
            or call.tool_name != "file_write"
            or str(args.get("operation") or "").strip().lower() != "copy"
        ):
            continue
        source, destination = _copy_snapshots(review, call_id)
        effective = (
            approval.override_args
            if isinstance(approval, ToolApproved) and approval.override_args is not None
            else args
        )
        chosen = effective.get("destination", "")
        if not isinstance(chosen, str):
            raise VaultMutationRejected(
                "invalid_path", "Copy destination must be a vault-relative filename."
            )
        if chosen != args.get("destination", ""):
            selected = _capture_file_snapshot(vault_path, chosen)
            destination = (
                {**destination, "path": selected["path"]}
                if selected["resolved_path"] == destination["resolved_path"]
                else selected
            )
        copies[call_id] = [source, destination]
    context["file_copy_snapshots"] = copies
    return context


def reviewed_copy_states(
    tool_call_id: str | None,
) -> tuple[FileStateRestore, ...] | None:
    review = _review_for_tool_call(tool_call_id)
    if review is None:
        return None
    return tuple(
        FileStateRestore(
            path=snapshot["resolved_path"],
            expected_exists=snapshot["exists"],
            expected_sha256=snapshot["sha256"],
        )
        for snapshot in _copy_snapshots(review, str(tool_call_id))
    )


def reviewed_deletion_fingerprint(tool_call_id: str | None) -> str | None:
    """Bind an approved deletion to its review-time tree, also at execution."""
    review = _review_for_tool_call(tool_call_id)
    if review is None:
        return None
    snapshot = review.review_context.get("file_delete_snapshots", {}).get(tool_call_id)
    if not isinstance(snapshot, dict) or not isinstance(
        snapshot.get("fingerprint"), str
    ):
        raise VaultMutationRejected(
            "review_snapshot_missing",
            "The deletion review lacks a complete target snapshot. Request a new review.",
        )
    fingerprint = snapshot.get("fingerprint")
    if not isinstance(fingerprint, str):
        raise VaultMutationRejected(
            "review_snapshot_missing", "Request a new deletion review."
        )
    return fingerprint


def deferred_deletion_targets(
    review: StoredDeferredReview, tool_call_id: str | None
) -> list[dict[str, str]] | None:
    snapshot = review.review_context.get("file_delete_snapshots", {}).get(
        str(tool_call_id)
    )
    return snapshot.get("targets") if isinstance(snapshot, dict) else None


def deferred_review_conflicts(
    *, review: StoredDeferredReview, approved_call_ids: set[str], vault_path: str
) -> list[dict[str, Any]]:
    """Return reviewed targets that changed after the review was created."""
    logger.set_sinks(["validation"]).info(
        "Deferred review file validation started",
        data={
            "event": "chat_deferred_review_validation_started",
            "status": "running",
            "vault_name": review.vault_name,
            "session_id": review.session_id,
            "artifact_ref": review.artifact_ref,
            "approved_call_count": len(approved_call_ids),
        },
    )
    snapshots = review.review_context.get("file_write_snapshots") or {}
    conflicts: list[dict[str, Any]] = []
    deletions = review.review_context.get("file_delete_snapshots") or {}
    for call in review.requests.approvals:
        call_id = str(call.tool_call_id)
        if call_id not in approved_call_ids or call_id not in deletions:
            continue
        args = call.args_as_dict()
        try:
            selection = prepare_vault_deletion(
                vault_path=Path(vault_path),
                sources=deletion_sources(
                    path=args.get("path", ""), paths=args.get("paths")
                ),
            )
            changed = selection.fingerprint != deletions[call_id]["fingerprint"]
        except (VaultMutationRejected, ValueError, OSError):
            changed = True
        if changed:
            conflicts.append(
                {"tool_call_id": call_id, "reason": "deletion_selection_changed"}
            )
    copy_snapshots = review.review_context.get("file_copy_snapshots") or {}
    targets = [
        (call_id, snapshot)
        for call_id in approved_call_ids
        for snapshot in [snapshots.get(call_id), *copy_snapshots.get(call_id, [])]
        if isinstance(snapshot, dict)
    ]
    for tool_call_id, snapshot in targets:
        path = str(snapshot.get("path") or "")
        full_path = resolve_vault_relative_path(
            vault_path=vault_path,
            path=path,
            markdown_only=False,
        )
        exists = full_path.exists()
        actual_sha256 = (
            hash_file_bytes(full_path, length=None) if full_path.is_file() else None
        )
        resolved_path = full_path.relative_to(Path(vault_path).resolve()).as_posix()
        if (
            exists != bool(snapshot.get("exists"))
            or actual_sha256 != snapshot.get("sha256")
            or snapshot.get("resolved_path", resolved_path) != resolved_path
        ):
            conflicts.append(
                {
                    "tool_call_id": tool_call_id,
                    "path": path,
                    "expected_sha256": snapshot.get("sha256"),
                    "actual_sha256": actual_sha256,
                    "expected_exists": bool(snapshot.get("exists")),
                    "actual_exists": exists,
                }
            )
    return conflicts


def _update_deferred_review_state(
    *,
    vault_name: str,
    session_id: str,
    artifact_ref: str,
    expected_statuses: tuple[str, ...],
    status: str,
    resumed_task_id: str | None = None,
    error: dict[str, Any] | None = None,
    preserve_status: bool = False,
    connection: sqlite3.Connection | None = None,
) -> StoredDeferredReview:
    if connection is None:
        ensure_chat_sessions_schema()
    conn = connection or connect_sqlite_from_system_db(DB_NAME)
    previous_row_factory = conn.row_factory
    conn.row_factory = _dict_row_factory
    try:
        placeholders = ", ".join("?" for _ in expected_statuses)
        cursor = conn.execute(
            f"""
            UPDATE chat_deferred_reviews
            SET status = CASE WHEN ? THEN status ELSE ? END,
                resumed_task_id = COALESCE(?, resumed_task_id),
                error_json = CASE WHEN ? THEN error_json ELSE ? END
            WHERE artifact_ref = ? AND session_id = ? AND vault_name = ?
              AND status IN ({placeholders})
            """,
            (
                preserve_status,
                status,
                resumed_task_id,
                preserve_status,
                (
                    json.dumps(error, ensure_ascii=False, sort_keys=True)
                    if error
                    else None
                ),
                artifact_ref,
                session_id,
                vault_name,
                *expected_statuses,
            ),
        )
        if cursor.rowcount != 1:
            raise DeferredReviewError(
                "DeferredReviewStateConflict",
                "Deferred review state changed before it could be updated.",
                details={"artifact_ref": artifact_ref, "status": status},
            )
        row = conn.execute(
            """
            SELECT artifact_ref, session_id, vault_name, originating_task_id,
                   status, requests_json, '[]' AS resume_messages_json,
                   resume_config_json, result_json, created_at, submitted_at,
                   resumed_task_id, error_json, review_context_json
            FROM chat_deferred_reviews
            WHERE artifact_ref = ? AND session_id = ? AND vault_name = ?
            """,
            (artifact_ref, session_id, vault_name),
        ).fetchone()
        review = _review_from_row(row, connection=conn, include_resume_messages=False)
        if connection is None:
            conn.commit()
    finally:
        conn.row_factory = previous_row_factory
        if connection is None:
            conn.close()
    return review


def summarize_deferred_review(review: StoredDeferredReview) -> dict[str, Any]:
    """Return compact JSON-safe data suitable for chat task events."""
    approvals = [
        {
            **_tool_call_summary(call),
            "deletion_targets": deferred_deletion_targets(review, call.tool_call_id),
        }
        for call in review.requests.approvals
    ]
    calls = [_tool_call_summary(call) for call in review.requests.calls]
    return {
        "artifact_ref": review.artifact_ref,
        "artifact_kind": "deferred_tool_review",
        "status": review.status,
        "review_count": review.review_count,
        "approvals": approvals,
        "calls": calls,
    }


def _review_from_row(
    row: dict[str, Any],
    *,
    connection: sqlite3.Connection | None = None,
    include_resume_messages: bool = True,
) -> StoredDeferredReview:
    if include_resume_messages and connection is None:
        raise RuntimeError("Review hydration requires the owning read snapshot")
    try:
        requests = _DEFERRED_TOOL_REQUESTS_ADAPTER.validate_json(row["requests_json"])
        resume_messages = (
            decode_messages(
                connection,
                ImageOwner(
                    str(row["vault_name"]),
                    str(row["session_id"]),
                    "review",
                    str(row["artifact_ref"]),
                ),
                row["resume_messages_json"],
            )
            if include_resume_messages and connection is not None
            else []
        )
        resume_config = _loads_resume_config(row.get("resume_config_json"))
        review_context = _loads_resume_config(row.get("review_context_json"))
    except Exception as exc:  # noqa: BLE001
        logger.warning(
            "Failed to deserialize deferred review",
            data={
                "artifact_ref": row.get("artifact_ref"),
                "error_type": type(exc).__name__,
                "error": str(exc),
            },
        )
        raise
    return StoredDeferredReview(
        artifact_ref=str(row["artifact_ref"]),
        session_id=str(row["session_id"]),
        vault_name=str(row["vault_name"]),
        originating_task_id=str(row["originating_task_id"]),
        status=str(row["status"]),
        requests=requests,
        resume_messages=list(resume_messages),
        resume_config=resume_config,
        review_context=review_context,
        result_json=row.get("result_json"),
        created_at=str(row["created_at"]),
        submitted_at=row.get("submitted_at"),
        resumed_task_id=row.get("resumed_task_id"),
        error_json=row.get("error_json"),
    )


def _tool_call_summary(call: ToolCallPart) -> dict[str, Any]:
    args = call.args
    if isinstance(args, str):
        try:
            parsed_args = json.loads(args)
        except json.JSONDecodeError:
            parsed_args = args
    else:
        parsed_args = args
    return {
        "tool_call_id": call.tool_call_id,
        "tool_name": call.tool_name,
        "args": parsed_args,
    }


def _loads_resume_config(value: Any) -> dict[str, Any]:
    if value in (None, ""):
        return {}
    try:
        loaded = json.loads(str(value))
    except json.JSONDecodeError:
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _tool_names(requests: DeferredToolRequests) -> list[str]:
    names = {
        call.tool_name
        for call in [*requests.approvals, *requests.calls]
        if call.tool_name
    }
    return sorted(names)


def _dict_row_factory(cursor: sqlite3.Cursor, row: sqlite3.Row) -> dict[str, Any]:
    return {column[0]: row[index] for index, column in enumerate(cursor.description)}
