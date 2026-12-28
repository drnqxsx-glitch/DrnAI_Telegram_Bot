# DrnAI Shared Core 4.1.40

## Changes
- Fix KayaAI catalog synchronization when a stale pagination URL (for example, `/models/page/12`) returns HTTP 404.
- Treat 404 as an absent page only for pagination URLs; catalog-root failures and all other HTTP errors still fail the sync.
- Count only successfully fetched catalog pages.
- Remove the hard-coded requirement that exactly 12 pages must exist; retain the advertised-card coverage check and the allowlist for billable models.
- Follow discovered pagination links up to page 30 so catalog growth beyond the previously observed 12 pages is supported.
- Preserve the previous pricing snapshot whenever catalog coverage or pricing validation fails.

## Validation
- Add offline regression tests for pagination-only 404 handling, root-page 404 rejection, and non-404 failures.
- CI compile and shell syntax checks passed; all tests in `tests/test_core.py` passed.
- The full suite remains red because 7 existing assertions/errors in `tests/test_subscriptions.py` fail; that file and its related subscription logic were not changed by this patch.

## Versions
- Telegram Bot release: 4.1.36 (unchanged)
- Shared AI Core: 4.1.40
- Backend API: 5.3.4 (unchanged)
