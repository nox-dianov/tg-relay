# tg-relay

Telegram <-> Notion relay.

## Execution stays disabled pending review

The script now requires RELAY_ENABLED=true **and** an explicit numeric TG_CHAT_ID.
Missing credentials or an ambiguous target such as @channel stop execution before
any API request. TG_CHAT_ID is both the sole incoming chat allowlist and the outgoing
destination. The Telegram bot must have one designated polling consumer and one
designated sender for this queue.

The existing workflow file is unchanged and does not provide RELAY_ENABLED.
This patch does not enable or dispatch the workflow. Enabling execution later
requires a separate review of the bot/chat identity, existing senders or webhook,
credentials, Notion capacity, and the explicit workflow environment configuration.

## Durable records and recovery

No existing database properties, pages, or content are deleted or migrated.
The current input status and output select schemas remain compatible.
New relay metadata is stored in JSON code blocks inside the existing pages,
identified by "nox_relay": 1. Do not delete or edit these records to clear an error.

- Incoming messages are deduplicated by (chat_id, message_id) and each processed
  update_id. A new page includes its receipt in the same create request. Full
  source text is retained in the receipt; the existing text property remains a
  1,900-character preview. Edits append a revision to the same page, preserving
  original properties and human changes.
- A legacy row with the same TG ID but no chat receipt is ambiguous and stops the
  batch. An operator must identify its source before any migration; the relay does
  not guess that it came from the configured chat.
- The getUpdates offset is advanced only after all permitted source records in
  the batch have confirmed durable writes. A failed or uncertain write stops the
  batch without acknowledging it; re-reading the stored receipts avoids creating
  the same page again.
- An outgoing attempt record is saved before sendMessage. A confirmed Telegram
  response is saved as a receipt with its message ID, chat ID, text hash and attempt
  ID before the page is marked Отправлено. Both records are bound to that Notion
  page's ID. Every existing outgoing record must match the current page before
  status repair or sending. A copied page, missing page ID, or conflicting identity
  stops processing for manual review without sending or changing its status.
  The sent counter counts only new confirmed sends with saved receipts.
- If the Telegram outcome or receipt write is uncertain, the attempt remains and
  an automatic resend is blocked, even if somebody changes the status back to
  К отправке. Review the actual Telegram conversation and record the confirmed
  outcome before resuming; never clear the guard blindly. If a valid receipt
  already exists but the final status write failed, the status can be repaired
  without sending again.
- A Telegram API receipt proves API acceptance, not that a person read the message.
  There is no claim of exactly-once delivery across independent senders. Workflow
  concurrency serializes this repository's runs; it does not lock another service
  using the same bot or Notion queue.

Polling errors fail the run and prevent outgoing processing. Send failures do not
increase the sent counter. Diagnostics contain operation/status information, not
tokens, request URLs, or message text. There is no HTTP server or health endpoint.

## Bounded API access

Requests have a 10-second timeout. Only safe reads and idempotent update
acknowledgments retry, at most three attempts. A Retry-After longer than the bounded
wait budget stops the run instead of retrying early. Non-idempotent page creation,
block appends and message sends are never retried blindly.

An outgoing batch is limited to 20 queued pages. Each input/block read is bounded
to ten pages; reaching the bound fails closed rather than assuming a complete
read. Outgoing text longer than 4,096 characters is blocked before sending and
must be split deliberately. Existing Notion workspace limits still apply. The patch adds no dependencies
or paid services and does not establish that the current workspace plan is sufficient.

## Read-only connection check

Run `python3 -B relay.py --check` with the existing credentials in the runner's
environment. This route does not require `RELAY_ENABLED`; ordinary execution
remains disabled without it. It calls only Telegram `getMe`/`getWebhookInfo` and
retrieves the two existing Notion database schemas with GET. It never polls or
acknowledges Telegram updates, sends messages, writes Notion records, or changes
a webhook. A dedicated client rejects all other API methods on this route.

The JSON result contains check booleans, bounded HTTP status diagnostics and a
bot-ID fingerprint. It does not print tokens, the webhook URL, bot usernames,
database titles or message bodies. Schema checks verify the property types and
required status options used by this relay. API access alone does not establish
Notion write permission or remaining workspace capacity.

Exit 0 means these read checks passed. Exit 1 means a credential, configuration,
schema or API check failed. Exit 3 means the reads passed but a webhook is already
configured; leave that webhook intact and identify its owner before considering
polling. All results retain `production_ready=false`: a read-only check does not
prove target access, single-consumer ownership or message delivery.

The separate `relay-check.yml` workflow runs offline tests before this check.
It has read-only repository permissions, no schedule, and no production enable
flag. Its push trigger is restricted to the reviewed repair branch and relevant
files; `workflow_dispatch` permits a later explicit diagnostic run. Credentials
are exposed only to the read-check step, not the tests. The production
`relay.yml` workflow is unchanged. No uploaded artifacts or external logging
service is configured.

## Offline verification

Run from the repository root:

    python3 -m unittest discover -s tests -v

The tests use only an in-memory fake API and mocked transport. A network guard
rejects unintended requests. They cover disabled execution, chat scope, durable
acknowledgment order, partial/uncertain writes, composite deduplication, legacy
ambiguity, revisions, uncertain sending, receipt-based recovery, truthful failure
status, copied-page identity, and bounded retry behavior. They do not prove live
Telegram delivery.
