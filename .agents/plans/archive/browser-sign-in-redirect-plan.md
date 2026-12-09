# Preserve authentication when a sign-in redirect interrupts inspection

The browser handoff should preserve an authenticated context while the site finishes navigating. The first agent inspection can overlap a committed top-level redirect that destroys Chromium's isolated observation world. A real Chromium scenario with a controlled HTTP site reproduces AssistantMD treating the stale observation as a broken browser, closing the context and opening a fresh signed-out browser on the next navigation.

- Use the main frame's committed document identity to distinguish an inspection interrupted by navigation from an inspection failure on an unchanged page.
- Invalidate the interrupted observation and retry the read once within its existing deadline. If the second inspection also encounters a confirmed document change, report that another read is needed and retain the context. Keep current cleanup for unconfirmed failures and leave submissions and navigations out of the retry.
- Rerun the same regression via the private viewer and interactive browser tool. Check that the first agent read and the following authenticated navigation use the same browser and page, and that the form submitted once. Run focused handoff, popup, lifecycle, action and fault scenarios and check the admission registry. The controlled site does not establish the behavior of any reported live site.
- Documentation review covers `docs/tools/browser.md`. Its current handoff and lifetime contract already covers this fix. If a docs change becomes necessary, present the affected files and draft in chat and obtain explicit approval before editing.

The baseline scenario failed with a fresh browser ID and a signed-out server response. The run is `validation/runs/pytest_20261208_204123_a597301a87`. The focused verification in `validation/runs/pytest_20261208_204424_c66326cefa` passed the regression, ordinary and revised chat handoffs, and two navigation fault scenarios. Chromium reused the authenticated browser and page before closing at application teardown.

The broader browser backend run passed 70 scenarios and the Chromium handoff UI run passed eight scenarios after preloading the tokenizer cache as CI does. Their reports are in `validation/runs/pytest_20261208_204252_b8a98221bf` and `validation/runs/pytest_20261208_204403_7c00d5ae3d`.
