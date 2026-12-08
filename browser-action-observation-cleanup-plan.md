# Keep the browser after acknowledged navigation

The dev funding-history click acknowledged dispatch and produced a main-frame navigation and HTTP 200. The browser stayed connected and reported no page crash. AssistantMD closed it because a second call to dispose of the observation timed out, even though the Chromium action had already disposed of it before dispatch.

- Use the isolated action's recognized result to establish that the JavaScript observer has already been disposed of. Still release the CDP object group and explicitly dispose of the observer when completion is unknown. Keep the existing single-use reference and no-replay contracts.
- Exercise the real interactive browser and a controlled authenticated form. Delay the redundant Chromium disposal reply across its deadline, then check that the action result and authenticated follow-up use the same browser and page and that the form submitted once. Run the same case before and after the change, then cover action, cancellation, and genuine cleanup failures.
- Review `docs/tools/browser.md` before completion. The current lifetime and action contracts already cover this correction. If product documentation needs a change, present the affected files and draft in chat and obtain explicit approval before editing.

The regression failed with a replacement browser in `validation/runs/pytest_20261208_225542_e8328bb052`. With the correction, the same test passed in `validation/runs/pytest_20261208_225614_0164b829c6`. The control for a delayed CDP object-group reply still tested actual context retirement. A separately held server response could still time out group release at this stage. The follow-up navigation-order fix and live retest are recorded in [the session latency plan](browser-session-latency-plan.md).
