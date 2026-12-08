# System database backups

## Outcome and boundaries

System → Misc exposes existing registered system databases, Backup selected and Backup all. Online SQLite snapshots are written under the configured system root's `backups` directory with unique names and restrictive permissions. Requests accept registered database names only; absent databases are not created. Backup all snapshots each database separately and reports individual failures; it is not an atomic snapshot across databases. Existing installation authentication and CSRF middleware protect these routes.

## Implementation and validation

1. Add one real-application API scenario that lists existing canonical databases, snapshots committed WAL content while the source stays open, backs up all listed databases, and rejects arbitrary paths. Run it before implementation: expect a missing-route failure.
2. Implement the backup service with read-only sources, confined source/destination paths, unique private destination files, cleanup on failure, bounded backup time and structured success/failure logging.
3. Add typed API models and synchronous routes (worker-thread execution), then connect the Misc controls with loading, busy and success/error feedback.
4. Rerun the same scenario, inspect cleanup evidence and review boundary handling. Run Python quality gates and JavaScript syntax checks. No presentation text assertions or protected documentation edits are needed.

## Evidence and limits

Validation uses only fixture-owned temporary roots and real application services. Record red/green outcomes and report locations here. No cloud services or production databases are accessed. Browser layout is reviewed directly; API checks establish backup content and path contracts, not rendered UI behavior.

## Completed evidence

- Red: `validation/runs/pytest_20261206_204940_6a418f7ef3/report.md` — the real application returned 404 for the missing list route.
- Green: `validation/runs/pytest_20261206_205126_25c7b3fa6e/report.md` — one scenario passed with setup, call and teardown passed and cleanup completed. It verifies live committed WAL content, registered listing, selected/all results, destination permissions, invalid name rejection, and continued successful backups plus partial-file cleanup when another database is corrupt.
- Backups are retained until manually removed; this feature provides no restore endpoint or automatic retention policy. The configured system root determines their location. UI controls use the existing authenticated fetch and CSRF integration.
- Quality checks passed: `uv run ruff check .`, `uv run black --check .` (845 files), `uv run mypy api core` (325 modules), Node syntax checks for the three changed JavaScript files, and `npm run build:css` (no generated CSS diff). No protected documentation edits are pending. Full deterministic pre-merge profile is deferred to branch hardening.
