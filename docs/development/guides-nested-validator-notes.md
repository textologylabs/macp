# Nested guide validation

A native guide step may include a nonempty `children` list. Root steps are level one. Each list can contain up to 32 steps, and a plan can contain up to three levels and 256 steps in total. Each drill step needs its own quoted source passage. The service validates and binds that passage at every level. Posting, reading, previewing a source and opening a step discussion check the relevant source access. The existing message byte limit still applies.

The native authoring parser continues to require two drill roots. The wire format and client can also read a legacy flat drill with one anchored step. A nested drill requires two roots. The JSON schemas check list shape, depth and drill anchors. The service also counts all steps and checks that each ID occurs exactly once in the entire plan. The existing guided-conversation capability carries the optional field.

A revision carries the complete ordered tree. Authors can add, remove, reorder or move children. The service preserves the supplied IDs and sibling order and checks uniqueness within each revision. It does not infer that two steps in different revisions represent the same work. Authors should reuse the ID of a surviving step so the client can retain coverage and notes. The client reconciles progress and reopens affected parent steps.

The history and inbox page schemas embed their own message definitions. Their nested step definitions match the standalone message and message-post schemas. The contract package advances to `3.0.0-preview.4` so a client can select the corrected response schemas by version. The negotiated wire version stays at 3.0.
