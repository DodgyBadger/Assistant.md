# Wait for acknowledged navigation before releasing its observation

The dev history click was acknowledged and Chromium remained connected. AssistantMD timed out waiting for `Runtime.releaseObjectGroup` before the main document responded or committed, then closed the authenticated context.

- Carry the consumed observation's bounded CDP object group through the existing navigation and readiness wait. Release it during the next inspection, handoff, or context cleanup. Keep immediate cleanup when dispatch is uncertain or the action is rejected, and preserve the existing failure handling for a genuinely stalled CDP release.
- Exercise an authenticated navigation whose real HTTP response arrives after the cleanup deadline but within the navigation deadline. The original form submission should occur once and the resulting page and subsequent authenticated read should keep the original browser and page IDs. Run the same case before and after the change, then cover browser action, handoff, write recovery, and cancellation scenarios.
- Review `docs/tools/browser.md` before completion. The current action and lifetime contracts cover this correction. Present any proposed product documentation changes in chat for explicit approval before editing.

The reproduction failed in `validation/runs/pytest_20261208_230101_e3482de111` with the same object-group release timeout and context closure as the dev trace. All 27 targeted scenarios passed in `validation/runs/pytest_20261208_230133_c6193875e5`. The final regression additionally asserted the submitted document URL in `validation/runs/pytest_20261208_230234_f5e493f09b`. Dev reloaded the patch after the failure at the live site.
