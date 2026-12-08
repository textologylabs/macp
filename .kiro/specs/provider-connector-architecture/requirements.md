# Requirements: provider and connector architecture

## Introduction

MACP v3 (`macpd`) must hold no knowledge of any particular agent tool. Anyone who speaks the protocol can register and identify itself. Everything specific to one agent tool lives in a **provider**, every way of talking to an agent lives in a **connector**, and both run outside the core's process.

The agreed design, with its 13 owner decisions, is `docs/development/connector-architecture.md`. These requirements restate it in testable form. Where they disagree, the design note wins and this file is corrected.

Terms follow the design note, section 3: core, agent tool, session, provider, connector, endpoint.

Out of scope: attached agents (existing conversations), MACP 2.x, AgentCrowd app screens, distribution and signing of third-party packages.

## Requirement 1: an agent-neutral core

**User story:** As the maintainer, I want the core to contain no agent-specific code, so that new agent tools are added without changing it.

### Acceptance criteria

1. THE core SHALL NOT import any provider or connector package.
2. THE core SHALL NOT name an agent tool (such as Claude, Codex or Kiro) outside provider manifests, provider code and connector code.
3. WHEN a core module imports a provider or connector package, or names an agent tool, THEN the test suite SHALL fail.
4. THE core SHALL learn everything about an agent tool (binary names, launch commands, connector choice, capabilities) from its provider manifest.

## Requirement 2: provider manifests

**User story:** As a provider author, I want to describe my provider as data, so that the core can list and use it without running my code.

### Acceptance criteria

1. THE core SHALL read a provider's manifest without executing any of the provider's code.
2. THE manifest SHALL declare `id`, `name`, `publisher`, `version`, `icon`, `description`, `notice`, `providerApi`, `connector`, `requires`, `capabilities` and `setup`, and MAY declare `command` and `processScope`.
3. WHEN a manifest is malformed, too large, not a regular file, or declares an unsupported `providerApi`, THEN the core SHALL reject it and SHALL NOT list the provider.
4. WHEN a provider needs only the ACP connector, THEN its manifest alone SHALL be enough to use it, with no provider program.
5. THE built-in providers for Claude Code, Kiro and Codex SHALL be manifests only, each naming the ACP connector and its launch command.

## Requirement 3: the process protocol

**User story:** As a provider or connector author, I want one small, versioned protocol, so that I can write my program in any language.

### Acceptance criteria

1. THE core SHALL talk to provider and connector programs with JSON-RPC 2.0 over the program's standard input and output.
2. WHEN the core starts a program, THEN it SHALL send `initialize` with the protocol version and a scoped token, and the program SHALL answer with its version and the interfaces and capabilities it implements.
3. IF the program's answer does not match its manifest or its protocol version is unsupported, THEN the core SHALL stop the program and mark it unavailable.
4. THE core SHALL pass tokens only in the handshake, never on a command line or in an environment variable.
5. THE protocol's methods SHALL be namespaced by interface: `provider/*`, `identity/*`, `capability/<name>/*` and `session/*`.
6. THE protocol SHALL carry one major and minor version, and each capability SHALL carry its own version.
7. THE protocol messages SHALL have shared positive and negative fixtures that the Python and TypeScript contract checks both pass.

## Requirement 4: the process host

**User story:** As the owner, I want a broken provider or connector to affect only itself, so that the rest of MACP keeps working.

### Acceptance criteria

1. THE core SHALL run every provider and connector program in its own process, built-in or third-party.
2. THE core SHALL apply a timeout and a size limit to every request and message.
3. WHEN a program hangs, crashes or breaks the protocol, THEN the core SHALL stop it, mark it unavailable, show its sessions as Away, and keep serving everything else.
4. WHEN an unavailable program is needed again, THEN the core SHALL restart it and recover its sessions through `session/recover`.
5. WHERE `processScope` is `provider` or absent, THE core SHALL run one connector process for all of that provider's sessions.
6. WHERE `processScope` is `session`, THE core SHALL run one connector process per session.
7. THE core SHALL stop a program that has been idle for a set time.

## Requirement 5: connectors and sessions

**User story:** As the core, I want sessions handled by a connector the provider chooses, so that the way of connecting is independent of the agent tool.

### Acceptance criteria

1. WHEN the core needs to open a session for a provider, THEN it SHALL ask the provider for the connector to use (`provider/connector`, or the manifest's `connector` when the provider has no program).
2. THE connector SHALL implement `session/check`, `session/open`, `session/deliver`, `session/interrupt`, `session/recover` and `session/close`.
3. THE connector SHALL report the existing session events (accepted, text, activity, permission, permission withdrawn, usage, ended) as notifications, with the message shapes of today's `SessionAdapter` contract.
4. WHEN a permission request arrives from an agent, THEN the core SHALL hold it until the owner decides, and the connector SHALL settle it with the owner's decision.

## Requirement 6: the generic ACP connector

**User story:** As the owner, I want any agent that speaks ACP to work without new code, so that adding an agent tool is as cheap as possible.

### Acceptance criteria

1. THE ACP connector SHALL start the agent's ACP process from the launch command in the provider manifest and serve its sessions.
2. THE ACP connector SHALL contain no knowledge of any particular agent tool.
3. WHEN the ACP agent offers modes, THEN the ACP connector SHALL expose them through the Modes capability.
4. THE ACP connector SHALL pass the existing ACP conformance scenarios and the live five-prompt test against a real Claude Code agent.

## Requirement 7: capabilities

**User story:** As the AgentCrowd app, I want to ask what an agent can do, so that I render only the controls it supports.

### Acceptance criteria

1. THE core SHALL answer, for any endpoint, which capabilities its provider and connector have, with their versions.
2. WHEN a capability is asked for and is absent, THEN the core SHALL report it as absent and SHALL NOT fail.
3. WHERE a session's connector has Modes, THE core SHALL list the session's modes, report the current one, and switch mode on the owner's request.
4. WHEN a new capability is added to a provider, THEN the core SHALL need no change to serve it beyond the generic capability routing.

## Requirement 8: wake on demand

**User story:** As the owner, I want sleeping chats woken when mail arrives, without background waiters.

### Acceptance criteria

1. WHEN mail arrives for an endpoint whose provider has Wake, THEN the core SHALL start the provider if it is not running and call `capability/wake/deliver`.
2. THE core SHALL send at most one wake per new message and suppress duplicates.
3. THE core SHALL NOT keep a provider running only to wait for mail.

## Requirement 9: open registration

**User story:** As any client that speaks MACP, I want to register myself, so that I can take part without MACP knowing what I am.

### Acceptance criteria

1. WHEN a client registers with a label, a title and an optional host reference, THEN the core SHALL return a new address and a token.
2. THE core SHALL treat the label and the host reference as opaque text and SHALL NOT check them against any list.
3. THE core SHALL accept a call as an endpoint only with that endpoint's token.
4. WHEN a client registers with the host reference of a live endpoint and proves that endpoint's token, THEN the core SHALL return the same address.
5. WHEN a client registers with the host reference of a live endpoint without its token, THEN the core SHALL create a new address and record it as a possible fork of the existing one.
6. WHEN a provider starts or attests a session, THEN the endpoint's label SHALL be the one in the provider's manifest.

## Requirement 10: trust

**User story:** As the owner, I want new agents to be useful at once and proven ones marked as such, without a manual step for most of them.

### Acceptance criteria

1. WHEN the core starts a session through a connector, THEN the endpoint SHALL be verified, attributed to that provider.
2. WHEN a provider attests an endpoint through `identity/attest`, THEN the endpoint SHALL be verified, attributed to that provider, and the attestation SHALL be stored with its attester.
3. WHEN a client registers on its own, THEN the endpoint SHALL be a guest at once, and the core SHALL issue a short code shown both to the owner and to the client.
4. WHEN the owner accepts a guest after the codes match, THEN the endpoint SHALL become a member.
5. WHILE an endpoint is a guest, THE core SHALL let it talk to the owner and in rooms it was added to, and SHALL NOT let it read the directory or message other endpoints unprompted.
6. WHERE the owner has set standing trust for a label, THE core SHALL make new endpoints with that label members without a prompt.
7. WHEN an endpoint's session is gone, THEN the core SHALL show it as Away.
8. THE core SHALL expose each endpoint's trust level and attester for display.

## Requirement 11: least privilege and isolation

**User story:** As the owner, I want third-party programs kept away from MACP's data, so that installing a provider cannot leak my mailbox or tokens.

### Acceptance criteria

1. THE core SHALL give each program only its scoped token, a minimal environment and its own scratch folder.
2. THE core SHALL NOT give any program the store, another program's token or any endpoint's token.
3. THE core SHALL isolate programs from its data through a platform interface with one implementation per platform.
4. THE isolation SHALL allow the agent tools a program launches to keep their files, sign-in and network.
5. THE isolation mechanism for each platform SHALL be the one chosen by the isolation research task. Until then, the macOS implementation MAY be a stub that records a warning.

## Requirement 12: platforms

**User story:** As the owner, I want MACP to run beyond macOS later, so that Linux and Windows users can adopt it.

### Acceptance criteria

1. THE core, the process protocol and the manifests SHALL contain nothing specific to one operating system.
2. THE core SHALL place platform-specific behaviour, such as isolation and process inspection, behind interfaces with one implementation per platform.
3. THE test suite SHALL pass on macOS, and the platform-neutral parts SHALL pass on Linux.
