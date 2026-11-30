# Guided replies on a connected host

The native host receives the original ordinary-language request and the guide
format only for an eligible delivery. The following examples use illustrative
sources. A live host needs its own access to the actual source.

## Requested URL walkthrough

For “Walk me through installing the local preview from https://example.org/preview-guide” after reading the source:

```text
AGENT CROWD GUIDE 1
{"kind":"start","mode":"walkthrough","planId":"local-preview-install","revision":1,"source":{"url":"https://example.org/preview-guide"},"steps":[{"stepId":"install","text":"Install the package shown in the Prerequisites section."},{"stepId":"verify","text":"Open the local preview and verify the sample conversation loads."}],"fallback":"Install the package shown in the Prerequisites section. Then open the local preview and verify the sample conversation loads. Source: https://example.org/preview-guide"}
```

The URL is bound as a reference in the topic. The adapter does not fetch, store
or claim a local copy of the page. The user can copy the validated reference
from the Lens.

## Requested merge-request review

For “Review https://example.org/merge_requests/12” after reading the diff and finding two distinct issues:

```text
AGENT CROWD GUIDE 1
{"kind":"start","mode":"drill","planId":"review-12","revision":1,"source":{"url":"https://example.org/merge_requests/12"},"steps":[{"stepId":"cursor-write","text":"Commit the cursor after the write succeeds so a failed write can be retried.","quote":"save_cursor(position)","fragment":"L12"},{"stepId":"retry-lock","text":"Release the lock while waiting to retry so unrelated requests can continue.","quote":"time.sleep(backoff)","fragment":"L34"}],"fallback":"1. Commit the cursor after the write succeeds so a failed write can be retried. 2. Release the lock while waiting to retry so unrelated requests can continue. See https://example.org/merge_requests/12."}
```

The adapter binds the exact excerpts supplied by the verified agent and their
locations in the topic. The excerpts are attributed to that guide. For a pasted
diff, use `{"request":true}` and quote a unique passage from the original text.
For an unsolicited offer use `"kind":"offer"`; the human chooses when to start.
For a revised plan retain the plan ID and the IDs of retained steps and use a
larger revision.

A single finding or clean review remains an ordinary reply. For an inaccessible
source, a suitable answer is “I can’t read this source from the connected session.
Could you share an accessible link or paste the relevant text?”

## AC16 scratch-host evidence

1. Connect a disposable conversation in AgentCrowd through its normal pairing
   flow. Use the selected host’s existing access. Keep transcript identifiers,
   local paths, delivery markers, and credentials out of the evidence.
2. In an empty DM to that agent, send “Walk me through [the task] from [actual
   accessible guide URL]” as the first message. Use Copy prompt and paste it
   into the exact paired host conversation, or select Resume agent when that
   delivery action is available and authorized. Let the agent read the actual
   guide and answer. Record the human request, agent-authored structured result,
   agent identity (redacted), source URL (redacted if private), and opening
   step in the Lens. Use an ordinary message to ask about step one, then move to
   step two before collecting its reply. Verify that step two stays selected and
   the reply appears when step one is reopened. Reload and verify the cursor and
   the absence of new host turns during navigation.
3. In a disposable room or direct conversation, send “Review [actual accessible
   merge-request URL]” without the word “drill.” Address the selected guide.
   Record the verified response with distinct findings and their source anchors.
   Cover the findings out of order, then revisit them. Verify that a plain clean
   or single-finding review leaves the Lens at its current position.
4. Repeat with a source the host cannot access. Verify that the transcript
   contains a plain request for access or pasted text. Verify replay and
   unsupported structured-capability fallback with the fixture tests. Record
   actual host/version, result and any failure separately from fixture evidence.
