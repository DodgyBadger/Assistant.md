# Image history memory investigation

Scope: measure backend memory during session reopening and context-status calculation using synthetic valid images and temporary SQLite stores. Do not change runtime behavior, production state, history retention or text-only compaction authoring. Follow ADR 0049: canonical history remains durable, while effective model context derives from checkpoints.

Use a disposable probe outside the scenario suite. Seed protocol-complete image-bearing turns through ChatStore, then measure raw/effective history retrieval, UI session-detail serialization and compaction-status calculation independently in fresh processes. Exercise uncompact sessions and a real persisted recovery-card checkpoint retaining one recent turn. Include a bounded timeline request to distinguish full detail from paged display. Use the actual runtime/API services, not substituted implementations; report setup and external-service limits explicitly. No model or OCR calls are needed.

Increase the synthetic history gradually. Record encoded image bytes, SQLite size, startup/baseline resident memory, peak resident memory, incremental peak, elapsed time and response size. Parent supervision caps each child at 640 MiB resident memory and 45 seconds; a child address-space headroom limit also prevents uncontrolled allocation. Run one worker at a time and stop escalating any path at its first limit. A limit hit is controlled evidence, not a required crash or proof of the production allocation. Keep all fixture files, logs and intermediate output in a temporary directory, and record durable results here.

Acceptance: identify which real path causes memory amplification, distinguish active/effective history from canonical/display history after compaction, and use measurements to recommend the smallest follow-up. No permanent stress-test suite is warranted for this investigation. If a fix is selected later, plan one meaningful targeted regression and rerun the same measurements.

Documentation review: assess whether the findings require product documentation. Present any exact protected-file draft for explicit approval before editing; otherwise leave product documentation unchanged and keep the investigation record in this root-level plan.

## Measurement method and scope

Measured against production code at 5f7e326 with no runtime-code edits. The disposable runner is /tmp/assistantmd_image_memory_probe.py; logs and JSON measurements are under /tmp/assistantmd-image-memory-results. Each child starts the real isolated validation runtime, creates a vault and owned session, and seeds four protocol-complete native messages per image through ChatStore.add_messages. The image is carried in the multipart user content accompanying a file_read tool return, matching the attachment mechanism. Deterministic random RGB pixels encoded as valid 768-by-768 JPEGs at quality 90 produce roughly 529 KB per image. Different images are used within each history; matching counts across paths use matching bytes. No production images, secrets, databases or roots are used.

Each path runs in a fresh process, with fixture generation and a warmed tokenizer excluded from operation timing. Resident baseline is approximately 334 MiB. Most measurements reset the Linux resident high-water mark immediately before the operation; the first three small-sample measurements retain the process high-water mark, with setup peaks below operation peaks. Peak measurements are upper bounds for allocations attributable to the selected operation, not a byte-level allocation trace. The parent samples RSS every 20 ms, terminates a child exceeding 640 MiB and cleans its temporary storage after exit. Address-space headroom is capped at 512 MiB above the warmed process. A small sampling overshoot is possible. Setup and operations have separate 45-second timeouts.

The API measurements call the real service entry points with local execution authority and serialize their Pydantic response models. They do not measure ASGI transport, browser rendering, concurrent requests or live model inference. Compaction is represented by a persisted native checkpoint, without invoking an author model; the recovery-card fixture keeps a summary and one recent image-bearing turn. This tests history projection after a checkpoint, not summary quality or compaction execution memory. A first pilot failed during setup because settings were initialized before the explicit validation configuration; another pilot had an incorrect result-field lookup. Neither is included as behavioral or memory evidence; the recorded main run uses correctly seeded isolated settings and the public result field.

## Findings and follow-up

Opening a chat requests both session detail and compaction status (static/js/chat-sessions.js). get_compaction_status loads effective native history and calls estimate_history_tokens, which serializes complete native messages to JSON, joins them and runs cl100k_base over the result. Encoded image payloads therefore become a large text-token stream. One approximately 529 KB JPEG produces about 503,000 estimated history tokens in this probe. That number is an artifact of tokenizing image encoding, not an estimate of the provider's actual visual token use.

The status path exhibits the largest measured amplification. With 24 images totaling 12,702,966 encoded bytes, the supervisor stopped status calculation at 645 MiB resident memory, above the 640 MiB ceiling; this was controlled SIGTERM, not a host or container OOM. The same fixture's session-detail path completed at about 386 MiB peak and returned 34,181 bytes of JSON. This establishes a backend amplification defect independent of sending a large history response to the browser. It does not establish that the exact production kill occurred at this allocation, and no attempt was made to consume the production 2 GiB limit.

Recommended first fix: replace binary-inclusive JSON tokenization with image-aware estimation that preserves textual content and accounts for visual inputs without turning their encoded bytes into text. Preserve tool-protocol and compaction boundaries. Continue to keep compaction authoring text-only. Choose the image-budget policy explicitly; do not silently pretend images have no context cost. A later optimization can estimate from stored text/attachment metadata without hydrating all binary payloads; the displayed-history path can likewise avoid decoding attachments it will not return. Do not start a storage migration, delete canonical images or redesign the browser UI based on this evidence alone. Validate the selected fix with one focused contract scenario and these same disposable memory measurements rather than adding a permanent stress suite.

Documentation review outcome: no product documentation change is needed for an investigation that changes no runtime contract. This root record captures the evidence; protected documentation remains unchanged. Implementation of the recommended fix is a separate next slice.

## Main-run results

All 40 independent samples completed under supervision: 39 operations returned successfully and the 24-image uncompact status calculation was stopped at the resident ceiling. No timeout or address-space failure occurred in this run. Figures below are peak additional resident memory above the warmed per-process baseline, in MiB; times exclude startup and fixture generation.

| Images | Encoded MiB | History load | Detail + JSON | Timeline + JSON | Status | Status seconds | Estimated tokens |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | 0.50 | 4.8 | 5.8 | 10.9 | 12.0 | 0.303 | 503136 |
| 4 | 2.02 | 10.6 | 13.1 | 19.1 | 56.0 | 0.797 | 2014058 |
| 12 | 6.06 | 19.6 | 27.4 | 29.5 | 164.2 | 2.050 | 6040871 |
| 24 | 12.11 | 34.0 | 52.0 | 41.4 | stopped after +311.0 | not completed | not completed |

After the recovery-card checkpoint retains only one recent turn:

| Original images | Raw history load MiB | Effective history load MiB | Detail + JSON MiB | Timeline + JSON MiB | Status MiB | Status seconds |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 4.5 | 6.9 | 7.3 | 10.2 | 13.6 | 0.305 |
| 4 | 10.1 | 7.0 | 8.3 | 17.8 | 12.7 | 0.298 |
| 12 | 19.4 | 6.9 | 14.2 | 31.3 | 13.6 | 0.288 |
| 24 | 33.9 | 6.9 | 21.9 | 41.0 | 13.6 | 0.317 |

The recovery-card detail response remains small, but its additional memory still increases from about 7 MiB to 22 MiB with canonical-history size, despite only five effective messages. Source inspection shows get_tool_call_declaration_counts scanning JSON parts across the session. The probe did not separately attribute that residual cost, so do not claim display work is completely independent of compacted canonical history. Paged timeline retrieval intentionally continues to expose canonical messages and retains its own bounded-page cost.

## Session-map cross-check

Two additional serial measurements use the existing native map-checkpoint fixture (validation/support/browser/browser_sessions.py:map_checkpoint) with a source-grounded synthetic trajectory covering all but the final turn. This uses a real persisted session-map checkpoint and retained canonical suffix, without claiming to test inference or map authorship. Logs are under /tmp/assistantmd-image-memory-map. Both operations completed successfully.

| Path | Original images | Effective retained images | Additional peak MiB | Seconds | JSON response bytes |
| --- | --- | --- | --- | --- | --- |
| detail | 24 | 1 | 41.1 | 0.305 | 15007 |
| status | 24 | 1 | 11.3 | 0.311 | 475 |

The map session detail returns a 40-row canonical page; its cost follows that page rather than the one-image effective suffix. Status calculation follows the effective suffix and remains small. This supports retaining current checkpoint semantics and text-only compaction authoring. It also narrows the prior hypothesis: compaction status does not necessarily load all original images after successful compaction, because ChatStore.get_history defaults to effective history. The dangerous measured expansion occurs when image-bearing effective history is serialized and tokenized. Explicit canonical retrieval remains a separate image-loading path.

Disposition: investigation complete; no permanent scenarios, production code changes or protected documentation edits were added. Preserve the existing validated image-refusal patch. Next implementation slice should address binary-inclusive context estimation, with the exact production OOM allocation still unproven. Product documentation review is complete for this investigation because no runtime contract changed.

## Framework research and proposed estimation policy

Installed versions are pydantic-ai 2.59.0 and pydantic-ai-harness 0.59.0. The public pydantic_ai_harness.compaction exports estimate_token_count, estimate_context_tokens and estimate_message_tokens. The first extracts text from native messages, supports a supplied tokenizer and excludes binary user-prompt attachments; tool-return files become identifier references. A synthetic isolated helper probe (not an application scenario) grew a BinaryContent payload from 1 KiB to 1 MiB: multipart text estimates remained four tokens, while tool text estimates were 12 and 11 tokens because file identifiers changed. No provider request or image decoder was invoked in that probe. This is a usable existing text-estimation building block without adding a dependency or upgrading packages.

estimate_context_tokens anchors on the last response's reported input/output usage and estimates later text. This is useful across providers for a continuing unchanged history, but its source explicitly warns that rewriting the earlier history leaves the anchor describing the pre-rewrite request until a new real response. A synthetic probe preserved a 4,020-token anchor even after replacing the earlier prompt with a short summary. Do not blindly substitute this function in compaction candidate planning or checkpoint status; stale usage can defeat the purpose of estimating a reduced history. Its no-usage and post-anchor text estimates do not add a generic image allowance.

Model.count_tokens exists but is optional, normally calls a provider endpoint and is not universally supported. Official usage documentation lists Anthropic, Google, Bedrock Converse and OpenAI Responses. It is not the recommended dependency for a local session-status read. Sources: https://pydantic.dev/docs/ai/api/models/base/ ; https://pydantic.dev/docs/ai/api/pydantic-ai/usage/ ; https://pydantic.dev/docs/ai/harness/compaction/ .

Recommendation for discussion, not implemented or approved policy: reuse the public harness text estimator with the existing text tokenizer and add one provider-independent image allowance. Base that allowance on pixel dimensions read from image headers, without decoding pixels or revalidating the image. Compressed byte length is a poor proxy: compression can change file size without changing visual resolution, while providers use dimensions, resizing, patches/tiles and detail settings (https://developers.openai.com/api/docs/guides/images-vision ; https://platform.claude.com/docs/en/build-with-claude/vision). A simple proposed heuristic is clamp(ceil(width * height / 512), 512, 8192) tokens per image, giving 512 for 512-by-512, 2,048 for 1024-by-1024 and 8,192 for 2048-by-2048. These constants are an application budgeting approximation, not a provider formula, calibrated measurement or guaranteed upper bound across models. Unknown dimensions need a documented fixed fallback without fetching remote images. Keep one shared estimator for status and compaction planning, without provider-specific branches or stale usage anchors. No runtime changes are part of this research record; review the proposed policy with the user before the implementation slice.
