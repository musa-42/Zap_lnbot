# Changelog — Zap Wallet Bot

## v3.6 (2026-11-27)

Production sync: zap_wallet_bot_v33.py replaces zap_wallet_bot_v32.py (removed
from the repo; git history keeps it).

- v33 data-dir layout: new zap_paths.py is the single source of truth for the
  data directory (ZAP_DATA_DIR from the process environment, else the working
  directory) — bot DB, P2P DB, escrow wallet/seed and .env all live there; a
  startup guard refuses to run against an empty data dir (a fresh install
  bypasses it with ZAP_ALLOW_EMPTY_DATA_DIR=1)
- Fix: pasted invoices that carry a `lightning:` prefix no longer fail at
  payment preparation
- P2P: «📢 کانال سفارش‌ها» button on the P2P home and the market opens the
  orders channel; the link is overridable via P2P_CHANNEL_LINK
- P2P: order wizard asks 4-6 interactions instead of 9; fixed price is digits
  only, stored with its currency word
- P2P: one plain word per term in the trade window and market; the room head
  names your role («نقش تو: خریدار»); shorter reputation line («کاربر جدید»,
  «{trades} معامله موفق»); the room panel shows the counterparty's reputation
  at take time
- P2P: report button available from the lock on; timers shown in hours and
  minutes; one star row; the close button follows the rating («رد کردن») and
  one close shuts the trade window for both parties
- P2P: admin cards name the parties; channel cards carry the full rate spec;
  an order's price shows in the order's currency, never the reader's
- P2P fixes: «تومان تومان» and dead button names removed, one ✅ on the deposit
  instruction, done-card wording per owner, take mark names the taker's role
- Home/menu: four-row main menu with P2P next to Convert and currency on top
  of Settings; home card numbers bolded; short «🤝 Trade» and convert labels
- Tokens: held conversions self-heal via a boot pass + 60s evidence-only
  sweeper; the conversion evaluator recognizes the RECEIVE+TOKEN(USDB)+AMM and
  RECEIVE+AMM settlement shapes
- Send/receive: conclusive rejections fail with the reason instead of
  "still processing"; the payment recheck probes the send status when the
  invoice is at hand; LNURL-pay amount-range errors are localized; BOLT11
  invoice creation passes the SDK 0.28 preimage arg
- Security: /debug answers only the owner / P2P admins; generic err_internal_short
  instead of raw exception text; send-password lockout escalates 15 min → 24 h;
  per-user token bucket (12/20s budget) in front of the SDK read lookups
- Security: user-controlled text rendered inert — invoice memos in history
  rows, zap/tip display names, P2P audit reasons, trade-chat relay (plain
  text), ff.io order log; forwarded fiat-proof photos are flagged
- Security: forged P2P callback payloads can no longer kill the dispatcher
  (internal errors reported, not no_action); p2p:ocancel is status-guarded
  against a check-then-act race; temp DB snapshots are 0600, exclusive and
  always removed (umask 0077 at startup)

## v3.5 (2026-11-20)

- Live-rate order/trade cards show the actual fiat price (flag + amount +
  currency-code line) instead of a free-text echo
- Simplified lock-stage trade cards
- Done-trade announcements posted to the list channel, with a boot backfill
  sweep for posts missed while the bot was down
- Fix: stale wizard step no longer hijacks chats with an active trade
  (active-trade chat precedence)
- Token conversion re-checks the destination balance right before holding,
  plus a /token_audit consistency review
- Fix: history entries show correct token amount and ticker
- USDB dollar balance shown on the home card
- New sats ⇄ USDB convert section
- Auto USDB top-up for USDT/USCD sends and withdrawals
- Max-send estimate now includes the USDB balance
- FA typography conventions: sats word next to numbers, «به» instead of bidi
  arrows, label-newline-value cards, spaced home card, trailing flag

## v3.4 (2026-11-18)

- Trade fees (0.5% seller fee) auto-sent to the owner wallet on settlement,
  reusing the admin fee-send machinery (atomic claim, payment-id bind,
  conflict invalidation); ambiguous outcomes hold with an admin alert
- Owner fee-due notice on trade settlement
- «🔒 بستن اتاق» (close-room) button on the completed-trade rating prompt —
  one-way per-party chat-off, no reopen
- P2P admin panel trimmed to actionable sections (disputes/cases and fees);
  informational-only sections removed
- Fix: NameError in deposit notification from the «ساتوشی» i18n pass, plus a
  scope audit for bare names at call sites

## v3.3 (2026-11-10)

- Complete Persian (FA) localization: payment summary/success, reports and
  /zap flow texts translated (owner-sanctioned, texts only — logic untouched);
  «ساتوشی» adopted as the sats unit term and amount formatters made
  language-aware (`sats_unit` key)
- Duplicate-invoice (AlreadyExists) handling made conclusive: the payment
  gate auto-releases after the unknown-outcome window instead of sticking
- /zap primary-username mention resolution: multi-username vector with a
  clickable fallback link
- P2P admin panel UX pass: attention header, per-case cards, stage badges
- Python fixes: missed i18n call sites migrated; ffio test pins updated for
  the i18n migration

## v3.2.1 (2026-11-09)

- Evidence-gated automatic escrow settlement: a payout/refund trade settles
  only when its bound payment id has a journaled `escrow_events` row that is
  COMPLETED, conflict-free and exactly the expected amount; the check and the
  stage claim run in one atomic transaction, and any doubt keeps the trade
  held with an admin notice (fail-closed, never a guess)
- Boot/sweep recovery: trades stuck in a settle stage with a bound payout or
  refund id are re-reconciled automatically on startup and on sweep
- P2P audit posts fall back to the running bot's backup channel constant when
  `BACKUP_CHANNEL_ID` env is unset (previously failed with 'invalid Peer');
  logs-only when no channel is configured at all

## v3.2 (2026-11-09)

Production sync: zap_wallet_bot_v32.py replaces zap_wallet_bot_v31.py
(removed from the repo; git history keeps it). test_tokens_async.py removed
(it loaded a runtime .env at import; the offline suite covers the flows).

### Security & funds-safety
- Wallet recovery is verify-first: a replacement mnemonic must load a wallet
  before any old wallet/seed/DB state is touched
- `_admin_alert`: best-effort owner DM on held funds / critical failures
- P2P rating IDOR fixed — ratings only count actual trade counterparties
- HTML-escaping of user-controlled text in public channel posts (P2P cards)
- Guarded stage writes: P2P trade stage transitions validated before persist
- FFIO credentials read from env only (FFIO_API_KEY / FFIO_API_SECRET /
  FFIO_REFCODE); the public copy ships empty defaults
- Tokens: zero-amount guards + cross-chain settlement evidence check
- MoonPay SDK 0.27 API fix (buy-bitcoin link)
- Per-user payment locks — no concurrent sends per user
- Hang protection: timeouts wrap read-only SDK calls (`sdk_read`)
- Payment status recheck edits the user's message in place instead of showing
  a hold wall-of-text

### Refactor
- 27-item audit-driven refactor: dead code removal, god-handler decomposition,
  shared constants
- ~200 user-facing strings migrated to zap_i18n
- Golden tests pin money math, UI construction, handler dispatch

### UI/UX
- Full Persian (fa) localization across the bot
- Unified buttons and wording; readable P2P order cards
- Error messages include next steps; thousand separators on amounts

### Tests
- 616+ offline regression tests (no network, no production DB)

### Config keys (env)
- Required for the ff.io exchange feature: FFIO_API_KEY, FFIO_API_SECRET
- New: P2P_LIST_CHANNEL (P2P order-listing channel), P2P_ESCROW_SEED_PATH
  (default: beside zap_p2p.py)
- Unchanged: TELEGRAM_BOT_TOKEN, TELEGRAM_API_ID, TELEGRAM_API_HASH,
  BREEZ_API_KEY, BACKUP_CHANNEL_ID, P2P_TEST_USERS, DONATE_USER_ID

### Public copy
- Private values removed from the public sources: owner/channel ids, ff.io
  credentials, personal Lightning address — set via env/.env instead

## v3.1 — 2026-10-31 (production sync)

Sync of the live production source (zap_wallet_bot_v31.py + P2P module).

### P2P exchange (zap_p2p.py)
- Room redesign: role-based conversational texts, new price/rate layout, removed deposit bar
- Timeout texts made role-aware (fa/en); order auto-reposted to listing channel after timeout
- Admin panel: dispute release/refund buttons with admin guard, chat history table (chat_msgs)
- Ban/unban rework: two-step confirm (900s), self-ban guard, unban notification
- Premium via button flow (_prem_buttons), "market" button naming
- Float rate fixed: order's own fiat_code at take time (bot_fiat_rate_for)
- Spark address cache per uid + prewarm at lock, fee charged in background
- Slow SDK calls moved off the event loop (offloop) — fixes UI freezes
- SQLite backup every 30 min via backup API (WAL-safe) sent to backup channel
- Auto-remove "pinned" note on unpin

### Core wallet (zap_wallet_bot_v31.py)
- Removed 8 dead functions (rating_line, cached_rate, edit_or_send, hash_send_password,
  is_notifications_enabled, chain_display, matching_chain, is_rtl)
- Backup channel id moved to env (BACKUP_CHANNEL_ID)

### i18n (zap_i18n.py)
- Deduplicated dictionaries (keep-first per key), EN dictionary repaired
- 3 fa/en text bugs fixed

### Security review (2026-10-31)
- No secrets in source; all credentials via env/.env
- Admin-guarded money flows (admin_release / admin_refund)
- Parameterized SQL everywhere; no injection paths
- Private identifiers scrubbed from this public copy (user ids, channel ids, invites,
  personal LN address) — set them via env/.env

### Config keys (env)
- TELEGRAM_BOT_TOKEN, TELEGRAM_API_ID, TELEGRAM_API_HASH, BREEZ_API_KEY
- P2P_TEST_USERS, BACKUP_CHANNEL_ID, DONATE_USER_ID, GAME_WALLET_USER_ID
