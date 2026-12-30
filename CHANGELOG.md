# Changelog

## [0.3.0] - 2026-10-26

### Changed
- The Claude Code plugin asks for the webhook URL and key as `userConfig` (the key is `sensitive: true`) and sends through a bundled local MCP server. Plugin commands do not read `~/.grok-bridge/bots.env`.
- Directory listing name is "Grok Bot Task Inbox". `name` stays `grok-bot-bridge`.
- Added `.claude-plugin/icon.png` and pointed `plugin.json` `icon` at it.

Running `grok_bridge.py` by itself still uses `~/.grok-bridge/bots.env`.

## [Unreleased]

### Fixed
- Block sends and harvests on damaged or unreadable ledgers. Separate complete rows missing a final newline and serialize writers across ledger aliases.
- Flush and sync a `PENDING` reservation before posting. Unresolved reservations block retries and remain eligible for reply collection. Sync the ledger directory on creation where supported.
- Disable webhook redirects. Treat HTTP 3xx, 408 and 5xx as `UNKNOWN` even on legacy `FAILED` rows. Flag `FAILED` with HTTP 2xx as ledger damage.
- Reject hard-linked ledgers and require the shared `sent.lock` for all posts and reply writes.
- Reject duplicate JSON keys, invalid job IDs, unknown statuses, non-finite numbers and unpaired surrogates in ledger rows.
- Return MCP errors for malformed JSON, non-object requests and invalid tool arguments.

### Changed
- `status` returns structured errors and distinct exit codes for missing or invalid IDs (1) and ledger problems (2).

### Added
- `list` shows the latest row per job in first-seen order.
- Claude Code plugin at the repo root: `/send-to-grok-bot` and `/grok-bot-results`.
- `setup`: create `~/.grok-bridge/bots.env` (mode 600) when missing, and print `READY` or `NEED_WEBHOOK` without the webhook URL or key.
- Receiver drafts in `templates/grok-bot/` (English and Chinese).
- Launch drafts in `docs/launch/` (product page, X posts, directory submission notes).
- Ready-made Grok Bot template with the inbox routine built in: https://x.ai/bot/nnPi-WVku_162DIxfqZ3Z

## [0.1.0] - 2026-10-25

### Added
- `send`: post `{job_id, task}` to a Grok Bot webhook routine, at most once per job id; timeouts recorded as `UNKNOWN`, never retried.
- `harvest`: collect `BRIDGE_RESULT <job_id>` replies from the Grok Bot macOS app's local chat copies into `results/<job_id>.md`.
- `status`: latest ledger row for a job.
- Setup prompt (English and Chinese) that makes the Bot create its own webhook routine.
