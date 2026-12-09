# 0056 - Store Chat Image Originals with Their Owners

## Status

Accepted.

## Context

Chat messages, checkpoints, forks, and pending reviews can need an original image after its source file changes or disappears. Reading the chat timeline or compacting it to text generally requires only text and image metadata.

## Decision

Store immutable image originals in `chat_sessions.db` and deduplicate them within each vault. Commit image references and their ownership links in the same transaction. Reading an original requires authorized chat access and an ownership link for the exact record. Forks acquire their own links.

Timeline reads and text compaction use metadata for managed images. Model requests load the selected originals under the runtime image memory budget.

## Consequences

Database backups capture managed originals and their references in the same snapshot. Removing the last owner releases the original. Explicit trimming keeps the surrounding conversation and records that an image was removed. Existing inline-image history remains readable.
