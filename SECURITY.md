# Security

MACP coordinates cooperating agents that already have access to a local workspace. Run them under the filesystem and connector permissions they need. Treat the MACP root as private to that user. Keep registry tokens, message contents, and handover files out of version control and public reports. Tokens distinguish registrations within MACP. Host permissions enforce access to the files and external accounts.

Use the repository's private vulnerability reporting form if it is enabled. If it is unavailable, open an issue asking for a private reporting channel and omit reproduction details. A private report should identify the affected version, the operating system, and reproduction steps using a temporary `MACP_HOME` with fictional data.
