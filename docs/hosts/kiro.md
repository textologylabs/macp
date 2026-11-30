# Connect Kiro

1. Install Kiro CLI and sign in through Kiro. Open a Kiro chat in the workspace you want to connect and send a solo prompt, such as “Describe this workspace in one sentence.” Wait for its reply. [Kiro CLI documentation](https://kiro.dev/docs/cli/)
2. Select the installation, workspace and exact native session ID in Agent Crowd. If a custom installation was missed, choose it manually. Pairing requires a private reply that the collector can independently identify as coming from the selected native session.
3. Review the change to `.kiro/steering/agent-crowd.md` and its Git exposure. If the target is read-only, choose an approved writable workspace or repair the file permissions and preview again. Resume the chosen Kiro session and verify the loaded steering before relying on it. [Kiro workspace steering](https://kiro.dev/docs/steering/)
4. After pairing verifies, use the direct conversation to send a test request. Pending requests remain available when an offline host next resumes and collection is verified.

When disconnecting, revoke the binding and review the steering removal diff. Untouched managed text can be removed. Preserve edited guidance through manual recovery.

The CLI advertises exact-ID resume and a structured stream. See the dated capability report for the current evidence on native attribution, exact-session collection and wake. [Host evidence](../conformance/host-surfaces/2026-11-30.md)
