# 0055 - Bind Browser Hand-off to the Active Chat Task

## Status

Accepted.

## Context

Sign-in and verification sometimes require human input. The assistant needs to continue in the same authenticated browser after that step.

## Decision

The runtime owns sandboxed browser contexts scoped to the authorized principal and chat. Each hand-off binds one context to the active chat task and a unique hand-off ID. The assistant cannot act on the browser while it is waiting for human input or under human control. Private viewer requests require chat authority and the current hand-off identity.

Returning control requires settled input and a check for pending credentials. **Return control** resumes the waiting task. **Return with instructions** starts a replacement task in the same browser context.

## Consequences

Chat can replay hand-off status while the runtime is live. Browser state expires after inactivity and does not survive a runtime restart. Viewer frames and input stay outside model context and telemetry. After an uncertain browser action, the assistant inspects the current page before attempting another write.
