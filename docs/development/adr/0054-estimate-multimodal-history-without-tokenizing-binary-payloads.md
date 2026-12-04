# 0054 - Estimate Multimodal History Without Tokenizing Binary Payloads

## Status

Accepted. Complements [ADR 0049](0049-derive-effective-chat-history-from-strategy-pinned-checkpoints.md).

## Context

Chat context estimates drive status displays and compaction decisions. Image-bearing history can contain substantial binary data. Serializing that data into text for tokenization creates large temporary allocations and counts the encoded representation rather than the visual input.

Estimation must work locally across supported providers and remain meaningful when compaction replaces earlier messages. Provider-reported usage describes a particular request and can become stale after history is rewritten.

## Decision

Use one shared estimator for the supplied history in context status and compaction planning. Reuse Pydantic AI harness's public text estimator with the application's text tokenizer, excluding binary payloads from text counting. Add a provider-independent visual allowance for each image occurrence in user prompts, tool returns and generated file parts.

For known dimensions, estimate image tokens as:

```text
min(8192, max(512, ceil(width * height / 512)))
```

Read dimensions from image headers without decoding pixels. Use 4,096 tokens for remote image URLs or unreadable image headers, without fetching remote content. Keep full image validation at admission boundaries separate from estimation.

Estimate the actual supplied history without anchoring on previous response usage. Keep provider-specific counting APIs and model-specific tables out of this local estimator. Count repeated image occurrences separately.

## Consequences

Image estimates depend on dimensions rather than compression or encoded byte length. The allowance is an application budgeting heuristic, not a billing estimate or guaranteed upper bound for every model. Context estimates also omit request details the text estimator does not see, such as separately supplied tool definitions.

Estimation avoids binary serialization and text-tokenization amplification. Loading native history still consumes memory proportional to retained attachments; this decision does not establish a constant-memory history-loading contract.

Canonical storage, model inputs, checkpoint semantics and text-only compaction authoring retain their existing contracts.

## Evidence

An isolated probe with 24 synthetic images totaling approximately 12 MiB crossed a 640 MiB resident-memory ceiling during binary-inclusive status estimation. With this estimator, the same case completed at approximately 368 MiB peak, about 34 MiB above the warmed runtime baseline. The affected production session subsequently loaded successfully; the exact allocation responsible for its original OOM kill was not directly traced.

- `core/utils/history_tokens.py`
- `core/utils/image_validation.py`
- `core/chat/compaction.py`
- `validation/scenarios/integration/core/test_chat_history_compaction.py`
- [Investigation and validation record](../../../image-history-memory-investigation-plan.md)
