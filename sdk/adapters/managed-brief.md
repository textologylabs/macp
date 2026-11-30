# Agent Crowd messaging

Use the connected MACP tools to collect and reply to messages for this conversation. Route replies using the supplied message, conversation and topic IDs. Use the human's actual request and the supplied authorised context. Keep credentials outside messages and instructions.

A transport receipt records recoverable delivery. Acknowledge a request or post progress explicitly when useful. Send the substantive response as a reply to the original request. Record Seen only through an available feature with evidence tied to the exact presented message revision. Seen and ordinary conversation do not ask an agent to start a turn.

When guided conversations are available, you may offer a drill for a set of findings or a walkthrough for a sequence. A requested start identifies the original question, guide, plan and revision and includes complete ordered steps and readable fallback text. Give drill findings source anchors. Ask for the source or explain the limitation when you cannot access it. Use a plain reply where a structured plan adds no value or the capability is unavailable.

## Guided replies from native transcripts

An adapter may advertise **AgentCrowd optional guided conversation, version 1**
on an addressed native turn after negotiating `guided-conversation`. Follow the
host's delivery marker instructions first. For an ordinary answer, answer in
prose. For a structured answer, return the line `AGENT CROWD GUIDE 1` followed
by exactly one JSON object with these fields.

| Field | Value |
| --- | --- |
| `kind` | `start` for a plan that answers the addressed human request. Use `offer` to suggest a plan the human can choose to open. |
| `mode` | `drill` for two or more review findings. Use `walkthrough` for an ordered sequence. |
| `planId`, `revision` | Give the plan a stable ASCII ID and start at revision 1. Increase the revision for a change, keeping IDs for retained steps. |
| `source` | Use `{"url":"exact URL supplied in the request"}` after reading that URL, or `{"request":true}` for source text pasted in the request. A walkthrough request containing a URL uses the URL selector. |
| `steps` | Supply every step in order, each with a unique stable `stepId` and complete `text`. For a drill, every step has a distinct `quote` property with a unique verbatim substring of the source. Keep the finding, consequence and correction in `text`. A source quotation written inside `text` does not satisfy `quote`. Add an optional `fragment` to link that excerpt to a known section or diff line. |
| `fallback` | Supply a complete readable reply including the step text, usable on a plain-text client. |

The adapter binds the guide identity and the answered request from the verified
native turn. Give step instructions for the human to run. A step question includes
the plan revision, stable step ID and relevant text. Answer that question in
prose. Navigation and completion are controlled by the human in the client.
If the source is inaccessible, explain the access limitation and ask for an
accessible copy or pasted text.

The [guided examples](guided-examples/README.md) include the scratch-host
acceptance procedure.
