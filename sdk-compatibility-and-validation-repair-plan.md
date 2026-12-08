# SDK compatibility and validation repair plan

## Baseline and scope

The full deterministic run on `36383e8` with its frozen lock finished with 664 of 674 backend cases passing and 114 of 126 Chromium cases passing. All 34 Python validation-policy cases, nine npm audit-policy cases, the structural inventory and the CSS build passed. The previous Pydantic AI lock passed all seven SDK-related failing backend cases on the same application source. The run used synthetic fixtures and controlled local providers. It did not establish live provider compatibility.

The baseline reports are in `/tmp/assistantmd-full-validation.YZ96Xz/validation/runs/pytest_20261207_214159_46b175f7dd/report.md` and `/tmp/assistantmd-full-validation.YZ96Xz/validation/runs/pytest_20261207_214222_bf9281375f/report.md`. A separate probe changed only the four exact exception-name expectations and all four provider-error cases passed, including their failure classification and redaction checks. Its report is in `/tmp/assistantmd-sdk-contract-probe.nnOcZr/validation/runs/pytest_20261207_220307_cc885886c5/report.md`.

Work through the items below one at a time. Start with retry compatibility. Keep production data and configuration out of validation and retain the failing baseline for each item. Rerun the affected cases after each change and both complete deterministic profiles against the resulting frozen lock before clearing the branch for a production rebuild.

## 1. Adapt tool retries to the Pydantic AI message contract

### Behavior to preserve

Pydantic AI 2.79 represents a tool-bound retry as `ToolReturnPart(outcome="retried")` and model-only retry feedback as `RetryFeedbackPart`. It translates serialized `retry-prompt` parts when reading them. A named retry replies to its own tool invocation and permits a corrected subsequent call, while contributing zero completed returns. Model-only feedback carries no invocation identity. Missing and wrong tool identities must remain diagnosable and must not validate an unsafe fork or compaction boundary. See [the Pydantic AI message reference](https://pydantic.dev/docs/ai/api/pydantic-ai/messages/) and the repository's [fork lineage](docs/development/adr/0048-fork-canonical-chat-prefixes-with-checkpoint-lineage.md) and [effective history](docs/development/adr/0049-derive-effective-chat-history-from-strategy-pinned-checkpoints.md) decisions.

### Refactor

1. Make [tool history](core/chat/tool_history.py) the owner of the in-memory distinction between an ordinary custom-tool return, a tool retry, and feedback that answers no tool call. Use the SDK retry predicate or the typed outcome where it fits, with explicit support for legacy named retry objects at compatibility boundaries. Reuse the reply classification in invocation extraction, reply-only grouping, and any duplicate part filters in [the store](core/chat/chat_store.py) and [the chat API](api/services/chat_sessions.py) where their native-tool behavior also fits.
2. Update the shared SQLite protocol projection in [the chat store](core/chat/chat_store.py) to carry retry semantics for both a named legacy `retry-prompt` and a `tool-return` with outcome `retried`. Let the fork-point and history-structure queries consume that flag through the existing protocol state. Preserve the metadata-only path and require matching decisions and issue codes between SQLite and in-memory replay.
3. Use the same meaning for live tool events and delegate progress in [chat task execution](core/chat/task_execution.py), [delegate execution](core/tools/delegate.py) and [tool-result classification](core/tools/failures.py). Keep the SDK outcome available as a diagnostic and preserve the existing failed-attempt status and delegate invalid count where a retry previously produced them. Audit [authoring exchange assembly](core/authoring/helpers/history/retrieve.py), [searchable message projection](core/utils/messages.py) and [compaction rendering](core/chat/compaction.py) so feedback stays associated with the right invocation and is never represented as a successful result or a human instruction.
4. Preserve valid historical messages and checkpoint origins across legacy and current representations without an eager database rewrite. A probe found that a legacy named retry with an explicit empty call ID generates a fresh ID on each SDK decode. That changes its integrity diagnostic from missing ID to orphan and makes both repeated and native-versus-metadata fingerprints unstable. Evaluate a narrow stored-message normalization before SDK validation for that malformed case, preserving an explicit invalid identity and leaving the raw record intact. Cover native replay, metadata reads and checkpoint fingerprints via the shared decoding boundary in [image storage](core/chat/image_storage.py). Verify that the repair does not open image BLOBs for metadata reads. The same probe confirmed that a valid legacy retry and its current representation already produce stable native and metadata fingerprints.

### Acceptance and sequence

Use the existing [actual tool retry](validation/scenarios/integration/core/test_tool_history_integrity.py), [fork protocol](validation/scenarios/integration/core/test_fork_lineage_protocol.py), [manual compaction integrity](validation/scenarios/integration/core/test_manual_compaction_tool_integrity.py) and [image ownership](validation/scenarios/integration/core/test_chat_image_storage.py) scenarios. Extend the smallest existing cases to cover modern and genuinely serialized legacy rows. Preserve the behavior that fork copies the exact raw prefix, then compare decoded semantic identity in places where the SDK intentionally translates the old class. For malformed history, verify stable missing-ID diagnostics, rejected unsafe boundaries, unchanged canonical rows and no new checkpoint. For live execution, verify that a real retried attempt is reported as a retry, followed by a successful second attempt, with one completed return overall. Verify that model-only feedback cannot close a pending call. Keep the provider double and actual application runtime.

The captured red cases counted two completed returns instead of one, compared a decoded retry to the deprecated class, and produced different generated IDs on repeated reads of the same malformed retry. The isolated probe also showed that a wrong-name current retry consumes the pending call in memory even though it reports a mismatch, and that live result classification currently returns `completed` for `retried`. Before implementation, promote the material gaps to semantic assertions and record red evidence on the frozen branch. Run those same assertions after the repair, then validate compaction, authoring, delegate progress, and image replay together with the Python quality gate. Record evidence locations and update the admission hashes for changed scenario sources.

### Implementation evidence

The expanded retry and fork cases reproduced three failures on the frozen baseline in `validation/runs/pytest_20261207_221530_1cebd67203/report.md`. The repaired run passed 11 core cases in `validation/runs/pytest_20261207_221802_64e1f6bb24/report.md`. Another eight replay, image admission, compaction, and delegate audit cases passed in `validation/runs/pytest_20261207_222016_dcc81d00e4/report.md`, and the rendered tool-result case passed in `validation/runs/pytest_20261207_222016_a1d8d6f807/report.md`. The standalone read probe verified equal metadata, native and review-list decoding for a malformed legacy retry, stable fingerprints, and a settled unsuccessful delegate audit entry for the current tool outcome. Legacy invocation IDs are preserved during decoding, and the original stored JSON is left intact. The structural inventory and 34 validation-policy checks passed.

The final storage and compaction rerun passed in `validation/runs/pytest_20261207_222117_ab82c57bbc/report.md`. Ruff, Black, MyPy and the diff check passed. The full pre-merge profiles remain pending the remaining items.

## 2. Update provider-error expectations

Update the four identified compaction, stream logging, billing, and session-map scenarios to assert stable failure status, provider classification, HTTP status, retryability where applicable, task correlation, and redaction. Preserve the specific SDK type as a diagnostic where needed. The disposable probe established that the current application preserves the tested failure semantics when Pydantic reports `ModelRequestRejectedError`. Keep this separate from retry behavior.

All four scenarios passed against the frozen lock in `validation/runs/pytest_20261208_154150_8e9821970a/report.md`. The assertions now check provider rejection semantics and diagnostic consistency across surfaces while allowing the SDK to report its concrete exception type. Production code and failure behavior were unchanged. Structural inventory, all 34 policy checks, Ruff, Black, and the diff check passed.

## 3. Update migration scenarios for image storage

Three tests stop because their expected migration list ends at 10. Verify they include version 11, `add_owned_image_storage`, and exercise the promised backup, recovery, and startup behavior after the version assertion. Retain the old-schema fixtures. Verify the migration is idempotent and preserves the canonical transcript. Make any application repair based on that behavior evidence.

The three scenarios now expect version 11. The oldest-schema fixture includes a legacy inline image. It verified exact replay bytes, unchanged canonical rows, and empty managed image tables after startup and repeat schema initialization. Existing backup, retirement, and interrupted-migration recovery assertions all ran through. Eight focused scenarios passed in `validation/runs/pytest_20261208_161724_93caa64bc1/report.md`. Structural inventory, 34 policy checks, Ruff, Black, and the diff check passed. The migration required no production change.

## 4. Update browser settings scenarios for the unlimited default

Eight browser scenarios still expect `browser_max_calls_per_turn` to default to four. The branch intentionally uses zero to mean unlimited. Use explicit initial settings where the test is about draft preservation or a stale response, and assert the current default where it is about restoring defaults. Keep the save, reload, cancellation and reset expectations.

The eight affected scenarios and the rest of the configuration file passed on Chromium, 21 cases in `validation/runs/pytest_20261208_162359_a45728b40b/report.md`. The failed-save case uses an explicit saved override and the pending-editor reset case delays a read containing a different saved value. Reset assertions use the current unlimited value. Structural inventory, 34 policy checks, Ruff, Black, and the diff check passed. The updates were limited to validation and this plan.

## 5. Diagnose browser synchronization failures

Two workspace cases and one saved-prompt case timed out waiting for `networkidle`. Both workspace cases reproduced on a targeted current-lock rerun, and one workspace case plus the saved-prompt case reproduced under the old lock. Check which specific response or client transition needs to settle for each assertion. Preserve the gated response ordering and the actual stale-write or stale-selection invariant when replacing broad readiness waits. Separately reproduce the direct-revise handoff reopen failure near the session reload, which passed on a targeted rerun. Use the retained browser trace and task events to distinguish a stale claim from a timing issue.

The workspace checks now wait for the delayed PATCH to finish. The same-session case first verifies that the newer save updated the explorer. Removing the stale-response guard in a disposable checkout made both checks fail because the old path overwrote the current one. The saved-prompt check waits for the scoped availability cue before delaying the menu read. All three passed on the unchanged UI in `validation/runs/pytest_20261208_171028_18cd9df3e0/report.md`.

The same run reproduced the handoff defect with replay delivery deliberately delayed. The reload restored a usable viewer, then replay closed it when it replaced the temporary chat message. The repaired renderer transfers the existing viewer and its opener to the streamed chat message only for the same active handoff identity.

The directed repro passed after the repair in `validation/runs/pytest_20261208_171236_6f1f03275b/report.md`. The three full browser files passed all 18 cases, including proxied handback, revise, stop, end, and sign-in popup behavior, in `validation/runs/pytest_20261208_171205_818d12c401/report.md`. Structural inventory, 34 policy checks, Ruff, Black, JavaScript syntax, and the diff check passed.

## 6. Clear the CI guards

Review the two flagged filesystem calls in the system database backup service against the vault mutation guard. Keep the backup path under the system root and use a narrow system-storage abstraction or guard exemption consistent with existing conventions. Review the image-maintenance service's two raw task coordinator reads against the principal routing guard. Preserve system-wide exclusion where physical database maintenance needs it and principal-scoped access where applicable. Resolve the eight root notes rejected by the workflow allowlist at merge preparation, including this plan. Keep protected documentation moves subject to approval.

## Documentation and exit

Review the tool and architecture documents after the retry contract is implemented. Present any proposed changes under `docs/`, to the README or to the release notes for explicit approval before editing. Archive the plan at merge preparation. The completion record should identify the exact tested commit and lock, list any unresolved or external-only checks, and link both full deterministic reports.
