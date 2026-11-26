"""P2P exchange section for Zap_lnBot (public or P2P_TEST_USERS allowlist).

Design (owner-approved v3):
- Escrow: dedicated wallet, seed at <data dir>/.p2p_escrow_seed (chmod 600),
  storage <data dir>/.p2p_escrow. Seller locks sats+fee with a zero-fee internal spark
  send; release pays the buyer's in-bot wallet directly; fee (0.5%) sweeps to
  the owner (DONATE_USER_ID). All wallet plumbing reuses the bot's own
  get_wallet/prepare_payment/send_payment/create_invoice — no duplicate code.
- Arrival detection: the escrow wallet's OWN SDK event listener
  (PAYMENT_SUCCEEDED), same mechanism as the bot's user notifications, plus a
  one-shot scan after restart for events missed while the bot was down.
- UI built fresh for this section (no reuse of past P2P UIs): P2P home,
  market carousel, 3-step order wizard, ONE live trade-room message per party
  with a 3-node status bar and a single contextual action, anonymous in-room
  chat. Short numeric order ids (#12). Every money action is two-tap.
- Data: separate p2p.db (WAL). Bot DB untouched. Timeouts ride the bot's
  existing cleanup_pending_zaps sweeper via p2p.sweep().
- Agreement gate: first entry shows TOS; buyer responsibility for manual
  price review is explicit. Stored once per user.
"""

import asyncio
import functools
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime

from breez_sdk_spark import EventListener
from html import escape as _h

import zap_paths


async def offloop(coro):
    """Run a slow wallet/escrow SDK coroutine on a worker-thread loop so
    the main loop (buttons, chat) never freezes during sends."""
    loop = asyncio.new_event_loop()
    try:
        return await asyncio.get_running_loop().run_in_executor(
            None, lambda: loop.run_until_complete(coro))
    finally:
        loop.close()

# v33: all three resolve from the single data dir (zap_paths); names unchanged
DB_PATH = zap_paths.P2P_DB_PATH
ESCROW_SEED_PATH = zap_paths.ESCROW_SEED_PATH
ESCROW_STORAGE_DIR = zap_paths.ESCROW_STORAGE_DIR

FEE_BPS = 50                      # 0.5% — seller pays
LOCK_WAIT_SECS = 30 * 60          # taken, seller never locked -> back to market
FIAT_TIMEOUT_SECS = 2 * 3600      # locked, buyer silent -> warning
RELEASE_TIMEOUT_SECS = 24 * 3600  # fiat confirmed, seller silent -> auto dispute

# trade stages
ST_LOCKING = 'locking'
ST_LOCKED = 'locked'
ST_FIAT = 'fiat_sent'
ST_PAYOUT = 'payout'
ST_REFUND = 'refunding'
ST_DONE = 'done'
ST_INVALIDATED = 'invalidated'
ST_REFUNDED = 'refunded'
ST_DISPUTED = 'disputed'
ST_CANCELED = 'canceled'

_db_lock = threading.RLock()
_db = None
_escrow = None
_escrow_lock = asyncio.Lock()
_last_panel = {}   # uid -> (chat_id, msg_id) last buttoned p2p panel
P2P_LIST_CHANNEL = int(os.getenv('P2P_LIST_CHANNEL', '0') or 0)   # «Zap P2P list» public order channel (0 → listings disabled)
P2P_CHANNEL_LINK = 'https://t.me/YourChannel'   # your channel's public link (or set P2P_CHANNEL_LINK in .env)
_mem_wiz = {}       # in-process fallback
_db_wiz_ready = False


def _wiz_table():
    global _db_wiz_ready
    try:
        _exec("CREATE TABLE IF NOT EXISTS wiz (uid INTEGER PRIMARY KEY, data TEXT)")
        _db_wiz_ready = True
    except Exception:
        _db_wiz_ready = False
    return _db_wiz_ready


class _WizShelf(dict):
    """dict wrapper persisted to p2p.db so restarts don't kill in-progress orders."""

    def __getitem__(self, k):
        if k in _mem_wiz:
            return _mem_wiz[k]      # live object — mutations persist in-process
        if _wiz_table():
            row = _rows('SELECT data FROM wiz WHERE uid=?', (k,))
            if row:
                v = json.loads(row[0]['data'])
                _mem_wiz[k] = v     # adopt as live object for this process
                return v
        return _mem_wiz.get(k)

    def __setitem__(self, k, v):
        _mem_wiz[k] = v
        # string keys (dsp:/adm: short-lived states) stay in-process only —
        # the wiz table's uid column is INTEGER and rejects them
        if _wiz_table() and isinstance(k, int):
            _exec('INSERT INTO wiz (uid, data) VALUES (?, ?) '
                  'ON CONFLICT(uid) DO UPDATE SET data=excluded.data',
                  (k, json.dumps(v)))

    def __delitem__(self, k):
        _mem_wiz.pop(k, None)
        if _wiz_table():
            _exec('DELETE FROM wiz WHERE uid=?', (k,))

    def get(self, k, default=None):
        try:
            return self.__getitem__(k)
        except KeyError:
            return default

    def pop(self, k, default=None):
        v = self.get(k, default)
        if v is not None or k in self:
            self.__delitem__(k)
        return v

    def __contains__(self, k):
        return self.get(k) is not None

    def keys(self):
        base = list(_mem_wiz.keys())
        if _wiz_table():
            base += [r['uid'] for r in _rows('SELECT uid FROM wiz')]
        return list(dict.fromkeys(base))


_wiz = _WizShelf()


# ==================== storage ====================

def _connect():
    global _db
    if _db is None:
        _db = sqlite3.connect(DB_PATH, check_same_thread=False,
                              isolation_level=None)
        _db.row_factory = sqlite3.Row
        _db.execute('PRAGMA journal_mode=WAL')
        _db.execute('PRAGMA busy_timeout=5000')
    return _db


def init_db():
    with _db_lock:
        db = _connect()
        db.executescript('''
CREATE TABLE IF NOT EXISTS agreed (
    uid INTEGER PRIMARY KEY, at REAL);
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    side TEXT, maker INTEGER, sats INTEGER,
    price TEXT, method TEXT,
    status TEXT DEFAULT 'open',
    created REAL, taken_at REAL, ttl_secs REAL, fiat_code TEXT);
CREATE TABLE IF NOT EXISTS trades (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id INTEGER, buyer INTEGER, seller INTEGER,
    sats INTEGER, fee INTEGER, price TEXT, method TEXT,
    stage TEXT, created REAL, updated REAL,
    lock_started REAL, fiat_at REAL, warned INTEGER DEFAULT 0,
    cancel_seller INTEGER DEFAULT 0, cancel_buyer INTEGER DEFAULT 0,
    panels TEXT DEFAULT '{}',
    payout_id TEXT, payout_tries INTEGER DEFAULT 0,
    refund_id TEXT, refund_tries INTEGER DEFAULT 0,
    fee_paid INTEGER DEFAULT 0, fee_tries INTEGER DEFAULT 0, fee_safe INTEGER DEFAULT 0,
    dispute_reason TEXT,
    chat_open INTEGER DEFAULT 0, chat_off_seller INTEGER DEFAULT 0,
    chat_off_buyer INTEGER DEFAULT 0, premium REAL,
    lock_sent INTEGER DEFAULT 0, lock_pay_id TEXT, escrow_verified INTEGER DEFAULT 0,
    safety_version INTEGER DEFAULT 0, locked_at REAL, lock_amount INTEGER);
''')
        db.executescript('''
CREATE TABLE IF NOT EXISTS ratings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trade_id INTEGER, rater INTEGER, ratee INTEGER, stars INTEGER, at REAL);
CREATE TABLE IF NOT EXISTS banned (
    uid INTEGER PRIMARY KEY, reason TEXT, at REAL);
CREATE TABLE IF NOT EXISTS p2p_admins (
    uid INTEGER PRIMARY KEY, added_by INTEGER, at REAL);
CREATE TABLE IF NOT EXISTS chat_msgs (
    id INTEGER PRIMARY KEY AUTOINCREMENT, tid INTEGER, uid INTEGER, text TEXT, at REAL,
    fwd INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS escrow_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT, payment_id TEXT UNIQUE,
    direction TEXT NOT NULL, amount TEXT NOT NULL, status TEXT NOT NULL,
    conflict INTEGER NOT NULL DEFAULT 0, first_seen REAL NOT NULL, last_seen REAL NOT NULL,
    reviewed_by INTEGER, reviewed_at REAL, review_note TEXT);
CREATE TABLE IF NOT EXISTS escrow_observations (
    event_id INTEGER NOT NULL, direction TEXT NOT NULL, amount TEXT NOT NULL,
    status TEXT NOT NULL, observed_at REAL NOT NULL,
    UNIQUE(event_id,direction,amount,status));
CREATE TABLE IF NOT EXISTS escrow_alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT, event_id INTEGER NOT NULL,
    direction TEXT NOT NULL, amount TEXT NOT NULL, status TEXT NOT NULL,
    sent_at REAL, UNIQUE(event_id,direction,amount,status));
CREATE TABLE IF NOT EXISTS escrow_reviews (
    event_id INTEGER NOT NULL, uid INTEGER NOT NULL, reviewed_at REAL NOT NULL,
    note TEXT NOT NULL, UNIQUE(event_id,reviewed_at));
CREATE TABLE IF NOT EXISTS escrow_adjudications (
    id INTEGER PRIMARY KEY, trade_id INTEGER NOT NULL, kind TEXT NOT NULL,
    event_id INTEGER NOT NULL UNIQUE, payment_id TEXT NOT NULL UNIQUE,
    direction TEXT NOT NULL, amount TEXT NOT NULL, status TEXT NOT NULL,
    admin_uid INTEGER NOT NULL, adjudicated_at REAL NOT NULL,
    UNIQUE(trade_id,kind));
CREATE TABLE IF NOT EXISTS escrow_admin_actions (
    id INTEGER PRIMARY KEY, trade_id INTEGER NOT NULL, kind TEXT NOT NULL,
    admin_uid INTEGER NOT NULL, acted_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS escrow_fee_attempts (
    trade_id INTEGER PRIMARY KEY, admin_uid INTEGER NOT NULL, claimed_at REAL NOT NULL,
    amount INTEGER NOT NULL, payment_id TEXT, bound_at REAL);
CREATE TABLE IF NOT EXISTS escrow_confirmations (
    nonce TEXT PRIMARY KEY, uid INTEGER NOT NULL, trade_id INTEGER NOT NULL,
    action TEXT NOT NULL, expires REAL NOT NULL, consumed_at REAL);
CREATE TABLE IF NOT EXISTS escrow_trade_notices (
    trade_id INTEGER NOT NULL, kind TEXT NOT NULL, target TEXT NOT NULL,
    sent_at REAL, PRIMARY KEY(trade_id,kind,target));
CREATE TABLE IF NOT EXISTS channel_done (
    trade_id INTEGER PRIMARY KEY, posted_at REAL NOT NULL);
''')
        # Import previous reviews and unresolved alerts without losing history.
        db.execute("INSERT OR IGNORE INTO escrow_reviews SELECT id,reviewed_by,reviewed_at,review_note FROM escrow_events WHERE reviewed_by IS NOT NULL AND reviewed_at IS NOT NULL AND review_note IS NOT NULL")
        db.execute("INSERT OR IGNORE INTO escrow_alerts(event_id,direction,amount,status) SELECT o.event_id,o.direction,o.amount,o.status FROM escrow_observations o JOIN escrow_events e ON e.id=o.event_id WHERE (o.direction='RECEIVE' AND o.status='COMPLETED') OR o.status IN ('FAILED','ID_REUSED') OR e.conflict=1")
        cols = {r[1] for r in db.execute('PRAGMA table_info(orders)').fetchall()}
        if 'ttl_secs' not in cols:
            db.execute('ALTER TABLE orders ADD COLUMN ttl_secs REAL')
        ocols2 = {r[1] for r in db.execute('PRAGMA table_info(orders)').fetchall()}
        for col, typ in (('price_mode', 'TEXT'), ('fiat_amount', 'REAL'),
                         ('premium', 'REAL'), ('channel_msg', 'INTEGER'),
                         ('fiat_code', 'TEXT')):
            if col not in ocols2:
                db.execute(f'ALTER TABLE orders ADD COLUMN {col} {typ}')
        tcols = {r[1] for r in db.execute('PRAGMA table_info(trades)').fetchall()}
        for col in ('chat_open', 'chat_off_seller', 'chat_off_buyer'):
            if col not in tcols:
                db.execute(f'ALTER TABLE trades ADD COLUMN {col} INTEGER DEFAULT 0')
        for col, typ in (('fiat_final', 'REAL'), ('rate_used', 'REAL'),
                         ('premium', 'REAL'),
                         ('lock_sent', 'INTEGER DEFAULT 0'), ('lock_pay_id', 'TEXT'),
                         ('fee_safe', 'INTEGER DEFAULT 0'), ('escrow_verified', 'INTEGER DEFAULT 0'),
                         ('safety_version', 'INTEGER DEFAULT 0'), ('locked_at', 'REAL'),
                         ('lock_amount', 'INTEGER')):
            if col not in tcols:
                db.execute(f'ALTER TABLE trades ADD COLUMN {col} {typ}')
        # v33 security: forwarded-photo flag on stored trade-chat rows (additive)
        ccols = {r[1] for r in db.execute('PRAGMA table_info(chat_msgs)').fetchall()}
        if 'fwd' not in ccols:
            db.execute('ALTER TABLE chat_msgs ADD COLUMN fwd INTEGER DEFAULT 0')
        # Old locking rows may have sent money before lock_sent existed.  The
        # version is explicit on creation, so a crash/restart cannot reclassify
        # a new trade as old; repeating this migration is harmless.
        db.execute("UPDATE trades SET lock_sent=1 WHERE stage=? AND COALESCE(safety_version,0)=0", (ST_LOCKING,))
        db.execute("UPDATE trades SET locked_at=COALESCE(updated,created) WHERE stage=? AND locked_at IS NULL", (ST_LOCKED,))
        # Recover already-conflicted terminal records from older deployments.
        db.execute('BEGIN IMMEDIATE')
        try:
            for event in db.execute('SELECT id FROM escrow_events WHERE conflict=1').fetchall():
                _invalidate_event_trades(db, event['id'])
            db.commit()
        except Exception:
            db.rollback()
            raise


def _rows(sql, args=()):
    with _db_lock:
        cur = _connect().execute(sql, args)
        return [dict(r) for r in cur.fetchall()]


def _one(sql, args=()):
    rows = _rows(sql, args)
    return rows[0] if rows else None


def _exec(sql, args=()):
    with _db_lock:
        db = _connect()
        cur = db.execute(sql, args)
        db.commit()
        return cur


def has_agreed(uid):
    return _one('SELECT 1 FROM agreed WHERE uid=?', (uid,)) is not None


def set_agreed(uid):
    _exec('INSERT OR REPLACE INTO agreed (uid, at) VALUES (?,?)', (uid, time.time()))


# ==================== users / gating ====================

def _bot():
    """The RUNNING bot module.

    The service executes zap_wallet_bot_v33.py as __main__; a plain
    `import zap_wallet_bot_v33` here creates a SECOND module instance with
    cipher_suite=None (seeds fail to decrypt → "invalid word count: 1") and an
    empty active_user_connections. Always resolve the live __main__ first.
    """
    import sys
    m = sys.modules.get('__main__')
    if m is not None and hasattr(m, 'get_wallet'):
        return m
    import zap_wallet_bot_v33
    return zap_wallet_bot_v33


def p2p_public():
    """Public when P2P_TEST_USERS is unset, empty, or 'all'."""
    raw = (os.getenv('P2P_TEST_USERS') or '').strip().lower()
    return raw in ('', 'all')


def test_users():
    raw = os.getenv('P2P_TEST_USERS', '')
    out = set()
    for part in raw.split(','):
        part = part.strip()
        if part.isdigit():
            out.add(int(part))
    return out


def enabled_for(uid):
    if is_banned(uid):
        return False
    if p2p_public():
        return True
    return uid in test_users()


def admin_id():
    try:
        return int(os.getenv('DONATE_USER_ID', '0'))
    except (TypeError, ValueError):
        return 0


def is_p2p_admin(uid):
    """Owner (DONATE_USER_ID) or a user added from the admin panel."""
    if uid and uid == admin_id():
        return True
    try:
        return bool(_one('SELECT uid FROM p2p_admins WHERE uid=?', (uid,)))
    except Exception:
        return False


def p2p_admin_ids():
    ids = [r['uid'] for r in _rows('SELECT uid FROM p2p_admins ORDER BY uid')]
    owner = admin_id()
    if owner and owner not in ids:
        ids.insert(0, owner)
    return ids


def is_banned(uid):
    try:
        return bool(_one('SELECT uid FROM banned WHERE uid=?', (uid,)))
    except Exception:
        return False


def ban_user(uid, reason=''):
    _exec('INSERT OR REPLACE INTO banned (uid, reason, at) VALUES (?,?,?)',
          (uid, (reason or '')[:200], time.time()))


def unban_user(uid):
    _exec('DELETE FROM banned WHERE uid=?', (uid,))


# ==================== texts ====================

TXT = {
 'fa': {
  'event_missing': 'رویداد پیدا نشد.', 'event_detail': 'رویداد #{id}\nشناسه پرداخت: {pid}\n{direction} {amount} · {status}\nتناقض: {conflict}\nمشاهدات:\n{evidence}\nبررسی: {review}\nهویت اثبات نشده؛ بررسی به معنی انتساب یا انتقال وجه نیست.',
  'not_reviewed': 'بررسی نشده', 'record_evidence': 'ثبت مدرک',
  'event_review_prompt': 'مدرک را بدون اطلاعات محرمانه بفرستید. فقط بررسی ثبت می‌شود و پولی جابه‌جا نمی‌شود.',
  'event_review_saved': 'مدرک ثبت شد؛ رویداد بدون انتساب می‌ماند و پولی جابه‌جا نشده.',
  'event_review_failed': 'بررسی ثبت نشد: مدرک خالی، قبلاً بررسی‌شده یا دسترسی نامعتبر.',
  'admin_back': '« پنل', 'cancel_admin': 'انصراف',
  'admin_only': 'فقط ادمین', 'trade_missing': 'معامله پیدا نشد.', 'unknown': 'نامعلوم',
  'hold_detail': 'معامله #{id} · {stage}\nخریدار: {buyer} · فروشنده: {seller}\nشناسه قفل: {lock}\nشناسه پرداخت: {payout}\nشناسه بازگشت: {refund}\nکارمزد: {fee} · تلاش‌ها: {tries} · شناسه: {fee_id}\nنتیجه نامعلوم را نگه دارید؛ نبود شناسه اثبات عدم پرداخت نیست.',
  'send_fee': 'ارسال کارمزد (یک تلاش)',
  'mark_settled_payout': 'ثبت تسویه پرداخت (نیازمند مدرک)',
  'mark_settled_refund': 'ثبت تسویه بازگشت (نیازمند مدرک)',
  'mark_settled_fee': 'ثبت تسویه کارمزد (نیازمند مدرک)',
  'hold_conflict_title': '\n⚠️ مدارک متناقض:\n{lines}',
  'hold_open_case': '⚖️ پرونده اختلاف',
  'confirm_fee_text': 'ارسال یک‌باره {fee} sats کارمزد به مالک را تأیید کنید. نتیجه نامعلوم قابل تکرار نیست.',
  'confirm_fee': 'تأیید ارسال کارمزد', 'confirmation_invalid': 'تأیید نامعتبر یا منقضی است.',
  'legacy_warning': 'معامله قدیمی است. قفل و ارسال‌های قبلی را مستقل بررسی کنید. تأیید ممکن است پول ارسال کند.',
  'legacy_release': 'تأیید پرداخت قدیمی', 'legacy_refund': 'تأیید بازگشت قدیمی',
  'legacy_none': 'عملیات قدیمی موجود نیست.', 'legacy_recorded': 'تأیید ثبت شد؛ وضعیت معامله را بررسی کنید.',
  'admin_check_status': 'ℹ️ p2p #{id}: وضعیت معامله را بررسی کنید؛ پرداخت‌های در انتظار یا نامعلوم نیازمند رسیدگی‌اند.',
  'result_settled': 'تسویه ثبت شد.', 'result_already_settled': 'قبلاً تسویه ثبت شده.', 'result_invalidated': 'معامله به دلیل تناقض نامعتبر شد.',
  'result_insufficient_evidence': 'مدرک کافی نیست.', 'result_not_authorized': 'دسترسی ندارید.', 'result_held': 'متوقف یا قبلاً تلاش شده؛ بررسی لازم است.',
  'admin_panel_btn': '🛡 پنل ادمین',
  'adm_panel_title': '🛡 پنل ادمین P2P\n\n📊 آمار:',
  'adm_st_trades': '• معاوضه‌ها: {trades} (تموم‌شده: {done})',
  'adm_st_users': '• کاربرای معامله‌کننده: {users}',
  'adm_st_fees': '• کارمزدهای جمع‌شده: {fees} sats',
  'adm_st_orders': '• سفارش‌های باز بازار: {orders}',
  'adm_st_disputes': '• اختلاف‌های باز: {disputes}',
  'adm_st_mod': '• بن‌شده‌ها: {banned} · ادمین‌ها: {admins}',
  'adm_attention_title': '🚨 نیازمند رسیدگی:',
  'adm_attn_disputes': '⚖️ {n} اختلاف باز',
  'adm_disputes_btn': '⚖️ اختلاف‌های باز', 'adm_disputes_empty': '✅ اختلاف بازی وجود نداره.',
  'adm_disputes_title': '⚖️ اختلاف‌های باز ({n}):',
  'adm_dispute_card': '#{id} · {sats} sats · {price}\n🛒 {buyer} / 💸 {seller} · ⏳ {age}',
  'adm_loading_case': '⏳ در حال باز کردن پرونده…',
  'age_mins': '{n} دقیقه', 'age_hours': '{n} ساعت', 'age_days': '{n} روز',
  'adm_ban_btn': '🚫 بن کاربر', 'adm_banlist_btn': '📜 بن‌شده‌ها',
  'adm_banlist_title': '🚫 بن‌شده‌ها ({n}):', 'adm_banlist_empty': '🚫 هیچ‌کی بن نشده.',
  'adm_unban_btn': '♻️ رفع بن {target}', 'adm_unban_notify': '♻️ رفع بن شدی — به بخش P2P خوش برگشتی.',
  'adm_ban_notify': '🚫 دسترسی‌ات به بخش P2P مسدود شد.',
  'adm_admins_btn': '👥 ادمین‌های داوری', 'adm_admins_title': '👥 ادمین‌های داوری:',
  'adm_owner_tag': ' (مالک)', 'adm_add_btn': '➕ افزودن ادمین', 'adm_del_btn': '❌ حذف {target}',
  'adm_owner_only': '⛔️ فقط مالک', 'adm_owner_only_add': '⛔️ فقط مالک می‌تونه ادمین اضافه کنه.',
  'adm_add_prompt': '➕ آیدی عددی ادمین جدید رو بفرست:', 'adm_added': '✅ {target} ادمین داوری شد.',
  'adm_added_notify': '🛡 تو ادمین داوری P2P شدی — گزینه‌ی «🛡 پنل ادمین» تو بخش P2P برات فعاله.',
  'adm_banned_target': '⛔️ این کاربر بنه — اول رفع بنش کن بعد ادمینش کن.',
  'adm_ban_prompt': '🚫 آیدی عددی کاربر رو بفرست (دلیل رو هم با فاصله بنویس):\n\nمثال: 123456789 کلاهبردار',
  'adm_invalid_uid': '⚠️ آیدی عددی معتبر نیست. مثال: 123456789',
  'adm_ban_self': '😅 خودت رو نمی‌شه بن کرد.',
  'adm_ban_confirm': '🚫 بن این کاربر رو تأیید می‌کنی؟', 'adm_ban_user': '👤 {target}',
  'adm_ban_reason': '📝 {reason}', 'adm_ban_yes': '✅ بن کن', 'adm_ban_no': '❌ انصراف',
  'adm_ban_active': '\n⚠️ معاوضه‌ی فعال داره: #{id} ({stage})',
  'adm_ban_locking_hint': 'هنوز قفل نشده — می‌تونی لغوش کنی:',
  'adm_ban_money_hint': 'پول تو بازیه — بعد از بن، از پرونده‌ی اختلاف حلش کن.',
  'adm_cx_btn': '🗑 لغو معاوضه #{id}',
  'adm_ban_expired': '⏳ منقضی شد — دوباره از پنل بن کن.',
  'adm_ban_mismatch': '⛔️ ناسازگار — دوباره از پنل بن کن.',
  'adm_cx_done': '✅ معاوضه #{id} لغو شد و سفارش برگشت بازار.',
  'adm_cx_inflight': '⚠️ قفل در جریانه؛ رسیدگی دستی لازم است.',
  'adm_cx_only_locking': '⚠️ فقط معاوضه‌ی قفل‌نشده از پنل لغو می‌شه؛ پول‌دارها از پرونده‌ی اختلاف.',
  'adm_case_missing': 'پرونده پیدا نشد.',
  'adm_case_text': '⚖️ پرونده p2p #{id}{auto}\n\n🛒 خریدار: {buyer}\n\n💸 فروشنده: {seller}\n\n💰 {sats} sats (+{fee} کارمزد)\n🏷 {price}\n⏳ سن: {age}\n📌 مرحله: {stage}{reason}',
  'adm_case_view_text': '⚖️ پرونده #{id}\n\n🛒 خریدار: {buyer}\n💸 فروشنده: {seller}\n\n💰 {sats} sats (+{fee} کارمزد)\n🏷 {price}\n⏳ سن: {age}\n📌 مرحله: {stage}{reason}\n\n{chat}',
  'adm_auto': '\n⏰ خودکار', 'adm_reason': '\n📝 {reason}',
  'adm_stage_locking': 'در حال قفل', 'adm_stage_locked': 'قفل',
  'adm_stage_fiat': 'اعلام واریز', 'adm_stage_disputed': 'اختلاف',
  'adm_stage_payout': 'در حال پرداخت', 'adm_stage_refunding': 'در حال بازگشت',
  'adm_stage_done': 'تمام‌شده', 'adm_stage_refunded': 'برگشت داده شد',
  'adm_stage_canceled': 'لغو شده', 'adm_stage_invalidated': 'نامعتبر',
  'adm_release_btn': '✅ آزادسازی', 'adm_refund_btn': '↩️ برگشت',
  'adm_chat_btn': '💬 خلاصه چت', 'adm_chat_full_btn': '💬 چت کامل', 'adm_case_back': '« پرونده',
  'adm_chat_title': '📋 چت معاوضه #{id} — {n} پیام اخیر:',
  'adm_chat_empty': '💬 بین طرفین پیامی رد و بدل نشده (یا چت خاموش بوده).',
  'adm_chat_seller': '💸 فروشنده', 'adm_chat_buyer': '🛒 خریدار',
  'adm_buyer_unreachable': '⚠️ p2p #{id}: ولت خریدار در دسترس نیست: {err}',
  'adm_seller_unreachable': '⚠️ p2p #{id}: ولت فروشنده در دسترس نیست: {err}',
  'adm_payout_failed': '⚠️ p2p #{id}: پرداخت ادمین ناموفق بود ({err})',
  'adm_refund_failed': '⚠️ p2p #{id}: بازگشت وجه ناموفق بود ({err})',
  'adm_alert_event': '⚠️ p2p: رویداد اسکرو #{event_id} {direction} {amount} {status} برای بررسی متوقف شد؛ انتساب یا بازگشت خودکار انجام نمی‌شود',
  'trade_notice_payout': 'معامله #{id}: پرداخت با بررسی مدیر ثبت شد.',
  'trade_notice_refund': 'معامله #{id}: بازگشت وجه با بررسی مدیر ثبت شد.',
  'trade_notice_invalidated': 'معامله #{id}: مدارک متناقض است؛ نتیجه نامعتبر و نیازمند بررسی است. پرداخت قبلی قابل برگشت خودکار نیست.',
  'trade_notice_settlement_held': 'معامله #{id}: سند تکمیل تسویه ناقص است؛ تسویه خودکار انجام نشد و نیازمند بررسی مدیر است.',
  'trade_notice_fee_due': '✅ معامله #{id} تسویه شد — کارمزد {fee} {unit} برای دریافت آماده‌ست (پنل ادمین › کارمزدها)',


  'home_title': '🤝 معامله ساتوشی',
  'home_body': 'اینجا ساتوشی‌هات رو مستقیم با آدم‌ها معامله می‌کنی — بدون صرافی.\n\n🔑 چطوریه؟\n• فروشنده سفارش میده و ساتوشی‌هاش رو به امانت ربات می‌سپاره\n• خریدار پول رو مستقیم به فروشنده میده (هر روشی که توافق کنید)\n• فروشنده «پول رسید» می‌زنه و ساتوشی‌ها می‌ره ولت خریدار\n\n🛡 اگه به توافق نرسیدید، مدیر بررسی می‌کنه و تصمیم می‌گیره.',
  'home_fee': '💸 کارمزد: فقط ۰.۵٪ — از فروشنده کسر می‌شه',
  'tos_title': '🤝 توافق‌نامه و شرایط استفاده',
  'tos_body': 'قبل از استفاده از این بخش، این شرایط رو بخون و بپذیر:\n\n1️⃣ معامله بین تو و طرف مقابلته. ربات فقط امانتدار ساتوشی‌هاست و ضامن قیمت نیست.\n\n2️⃣ خریدار موظفه قبل از واریز، قیمت این معامله رو خودش دستی بررسی و مقایسه کنه. ربات هیچ نقشی در تعیین قیمت نداره و قیمت ممکنه با بازار فرق داشته باشه.\n\n3️⃣ پرداخت پول بین خودتونه؛ ربات اون رو تأیید یا تضمین نمی‌کنه.\n\n4️⃣ ساتوشی‌ها تا وقتی فروشنده «✅ پول رسید، ساتوشی بده» نزده، نزد ربات امانت می‌مونه.\n\n5️⃣ تو اختلاف، تصمیم نهایی با مدیره.\n\n6️⃣ برای هر معامله‌ی موفق ۰.۵٪ کارمزد از فروشنده کسر می‌شه.',
  'guide_text': '❓ راهنمای معامله\n\n📌 می‌خوای بفروشی؟\n1️⃣ «➕ سفارش جدید» رو بزن — مقدار و قیمت رو بده\n2️⃣ خریدار که پیدا شد، «🔒 سپردن ساتوشی به امانت ربات» رو بزن\n3️⃣ پول رو که دیدی «✅ پول رسید، ساتوشی بده» رو بزن — ساتوشی‌ها میره ولت خریدار\n\n📌 می‌خوای بخری؟\n1️⃣ تو بازار سفارش فروش رو انتخاب کن و «🤝 قبول می‌کنم» رو بزن\n2️⃣ فروشنده که ساتوشی‌ها رو سپرد، روش پرداختش رو ببین و پول رو بده، بعد «✅ پول رو واریز کردم» رو بزن\n3️⃣ با تأیید فروشنده ساتوشی‌ها میاد ولتت\n\n💡 اگه به توافق نرسیدید «⚖️ مشکل دارم» رو بزن؛ مدیر تصمیم می‌گیره.\n💱 برای عوض کردن ارز معامله (تومان، دلار و…) تو منوی اصلی «⚙️ تنظیمات» رو بزن و بعد «💱 ارز پایه».',
  'wiz_what': '➕ سفارش جدید\n\nچه کاری می‌خوای بکنی؟',
  'side_sell_sats': '💸 می‌فروشم — به ساتوشی', 'side_sell_fiat': '💸 می‌فروشم — به {fiat}',
  'side_buy_sats': '🛒 می‌خرم — به ساتوشی', 'side_buy_fiat': '🛒 می‌خرم — به {fiat}',
  'verb_sell': 'بفروشی', 'verb_buy': 'بخری',
  'wiz_amount': '💰 چقدر ساتوشی می‌خوای {verb}؟\n\nفقط عدد بفرست. مثال: 50000',
  'wiz_price': '🏷 همه‌ی {sats} sats رو چند {fiat} {verb}؟\n\nفقط عدد بفرست. مثال: 6500000',
  'wiz_method': '💳 روش پرداخت رو بنویس — مثال: «کارت به کارت — بانک ملی».\nهر نکته‌ای که طرف مقابل باید بدونه هم همین‌جا بنویس.\n\nیا «رد کردن» رو بزن.',
  'method_none': '💳 روش پرداخت: هنوز نوشته نشده (اختیاری)',
  'method_set': '💳 روش پرداخت: {method}',
  'wiz_bad_amount': '⚠️ این عدد رو نشناستم. لطفاً فقط یه عدد ساتوشی بفرست (مثلاً 50000):',
  'wiz_review': '✍️ سفارشت آماده‌ست. یه نگاه بنداز:',
  'publish': '✅ ثبت و انتشار در بازار',
  'published': '✅ سفارشت تو بازار منتشر شد.',
  'order_none': '🎯 هنوز هیچ سفارشی تو بازار نیست.\nاولین نفر باش — «سفارش جدید» بزن.',
  'take_confirm': '🤝 این سفارش رو قبول می‌کنی؟\n\nبا قبول کردن معامله شروع می‌شه:\n• فروشنده باید تا ۳۰ دقیقه ساتوشی‌ها رو به امانت ربات بسپاره\n• بعد نوبت پرداخت و تأییده — تا آخرش همراه باش\n\nادامه می‌دی؟',
  'busy_trade': '🤝 یه معامله‌ی بازی داری!\n\nتا این معامله تموم نشه (یا بسته بشه) نمی‌تونی سفارش جدیدی برداری. از «معامله‌های در جریان» ادامه‌ش بده.',
  'order_gone': '😌 دیر رسیدی — این سفارش همین الان برداشته شد.',
  'my_empty': 'هنوز هیچ سفارشی نساختی.\nبا «➕ سفارش جدید» اولین سفارشت رو بزن.',
  'mine_open': '🟢 تو بازار',
  'mine_taken': '🤝 در حال معامله',
  'mine_done': '✅ انجام شد',
  'mine_canceled': '⛔️ لغو شد',
  'mine_expired': '⏳ مهلتش تموم شد',
  'close_ord_btn': 'بستن سفارش',
  'close_ord_sure': '🔒 این سفارش رو از بازار برمی‌داری؟\n\nدیگه کسی نمی‌تونه برداشتش کنه و پستش هم از کانال حذف می‌شه.\n\nمطمئنی؟',
  'close_ord_yes': '⛔️ آره، ببندش',
  'close_ord_done': '⛔️ سفارشت بسته شد و از بازار برداشته شد.',
  'close_ord_taken': '🤝 این سفارش الان وسط یه معامله‌ست؛ تا معامله تموم بشه نمی‌تونی ببندیش.',
  'you_are_seller': '💸 نقش تو: فروشنده',
  'you_are_buyer': '🛒 نقش تو: خریدار',
  'method_l': '💳 روش پرداخت',
  'st_locking': '⏳ منتظر فروشنده: باید ساتوشی‌ها رو به امانت ربات بسپره.\n\n🔐 تا آخر معامله ساتوشی‌ها نزد ربات می‌مونه و هیچ‌کس نمی‌تونه جابه‌جاشون کنه.\n⏰ اگه تا ۳۰ دقیقه این کار انجام نشه، سفارش خودکار برمی‌گرده بازار.',
  'st_locked': '🔒 ساتوشی‌ها نزد ربات امانته.',
  'locked_buyer': '💳 روش پرداخت رو بالای همین پیام ببین و {amount} رو واریز کن.\nبعدش «پول رو واریز کردم» رو بزن.',
  'locked_buyer_nomethod': '💳 {amount} رو واریز کن — روش پرداخت رو همین‌جا از فروشنده بپرس (اگه چت خاموشه، اول «💬 فعال‌سازی چت» رو بزن).\nبعدش «پول رو واریز کردم» رو بزن.',
  'locked_seller': '💳 روش پرداختت رو اینجا بفرست (اگه چت خاموشه، اول «💬 فعال‌سازی چت» رو بزن).\n💤 وقتی خریدار «پول رو واریز کردم» رو بزنه خبرت می‌کنیم.',
  'fiat_yes': '✅ بله، پرداختم',
  'st_fiat': '💸 خریدار گفت پول رو واریز کرده. منتظر تأیید فروشنده…',
  'st_fiat_buyer': '⏳ منتظر فروشنده بمون؛ به محض تأییدش ساتوشی‌ها می‌ره ولتت.\n⏰ اگه تا ۲۴ ساعت تأیید نکنه، معامله خودکار می‌ره دست مدیر.',
  'fiat_seller': '💰 حسابت رو چک کن: {amount} واقعاً رسیده؟\n\n✅ رسید: «✅ پول رسید، ساتوشی بده» رو بزن.\n⚠️ نرسیده: صبر کن، یا اگه مشکل داری «⚖️ مشکل دارم» رو بزن.',
  'rel_btn': '✅ پول رسید، ساتوشی بده',
  'rel_yes': '✅ بله، ساتوشی‌ها رو بده به خریدار',
  'st_payout': '⏳ دارم ساتوشی‌ها رو می‌فرستم ولت خریدار… چند ثانیه صبر کن.',
  'st_refunding': '⏳ دارم ساتوشی‌ها رو برمی‌گردونم ولت فروشنده… چند ثانیه صبر کن.',
  'st_done': '🎉 معامله تموم شد!\n\n💰 ساتوشی‌ها رفتن ولت خریدار',
  'st_refunded': '↩️ معامله لغو شد — ساتوشی‌ها برگشت ولت فروشنده.',
  'cx_btn': '🔄 لغو معامله',
  'cx_yes': '✅ بله، لغو کن',
  'cx_req': '🔄 طرف مقابل خواسته این معامله لغو بشه.\n\nتا وقتی تو هم «🔄 لغو معامله» رو نزنی هیچ چیزی جابه‌جا نمی‌شه.\nاگه مخالفی هیچ کاری نکن؛ اگه مشکل داری «⚖️ مشکل دارم» رو بزن.',
  'dispute_yes': '⚖️ بله، بفرست برای مدیر',
  'dispute_open': '⚖️ گزارشت رسید به مدیر. تا تصمیم بگیره معامله متوقف می‌مونه.',
  'dispute_not_locked': 'هنوز چیزی به امانت سپرده نشده که بشه گزارش داد. اگه فروشنده معطل می‌کنه، «🔄 لغو معامله» رو بزن.',
  'dispute_note': '⚖️ مشکل رو یه خط بنویس تا مدیر بخونه:\n\n(اگه نمی‌خوای توضیح بدی، فقط یه چیزی بفرست تا گزارش ثبت شه)',
  'lock_fail_bal': '⚠️ موجودیت کافی نیست!\n\nبرای این معامله باید {need} sats داشته باشی (مقدار سفارش + کارمزد ۰.۵٪).\nاول ولتت رو شارژ کن و دوباره امتحان کن.',
  'no_action': '⏳ الان این کار انجام نمی‌شه: یا نوبت تو نیست، یا این دکمه دیگه فعاله نیست. پیام معامله رو دوباره باز کن.',
  'err_internal_short': '⚠️ یه مشکلی پیش اومد. کمی بعد دوباره امتحان کن.',
  'active_title': '🔄 معامله‌های در جریان',
  'ping_fiat': '💸 خریدار زد «پول رو واریز کردم».\nحسابت رو چک کن؛ اگه {amount} رسید، «✅ پول رسید، ساتوشی بده» رو بزن.',
  'cx_solo': '⛔️ معامله لغو شد — هنوز چیزی به امانت سپرده نشده بود. سفارش از بازار برداشته شد.',
  'busy_locking': '⏳ دارم ساتوشی‌ها رو به امانت ربات می‌سپارم… یه چند ثانیه صبر کن.',
  'lock_held': '⚠️ نتیجه سپردن به امانت مشخص نیست یا مهلتش تمام شده؛ دوباره پرداخت نکن. ممکن است دارایی گیر کند و ابزار بررسی امن هنوز آماده نیست. با ادمین تماس بگیر.',
  'lock_amount_note': '🔐 دقیقاً {amt} sats سپرده می‌شه: {amt_main} sats معامله + {fee} sats کارمزد + {uniq} sats که این معامله رو از بقیه جدا می‌کنه.',
  'adm_lock_auto': '✅ p2p: قفل معامله #{id} با مبلغ یکتای {amount} sats به‌صورت خودکار تأیید شد.',
  'fiat_timeout_dispute': '⚖️ مهلت تأیید گذشته؛ گزارش برای بررسی رفت دست مدیر. پول خودکار برنمی‌خورد.',
  'busy_fiating': '⏳ ثبت «پول رو واریز کردم»…',
  'room_close': '🔒 بستن این معامله',
  'room_closed': '🗑 پنجره‌ی این معامله بسته شد. ساتوشی‌ها تو ولتته.',
  'rate_ask': '⭐ این معامله چطور بود؟ به طرف مقابل امتیاز بده (اختیاری):',
  'price_mode': '🏷 قیمت رو چطور حساب کنیم؟',
  'price_fixed': '📌 قیمت ثابت — خودم می‌گم',
  'price_float': '📈 قیمت بازار در همون لحظه (بدون درصد)',
  'price_float_pct': '📈 قیمت بازار + گرون‌تر یا ارزون‌تر (درصد)',
  'wiz_fiat_amount': '💰 چند {fiat} می‌خوای {verb}؟\n\nفقط عدد بفرست. مثال: 5000000',
  'wiz_bad_fiat': '⚠️ عدد معتبر نیست. فقط عدد {fiat} بفرست. مثال: 5000000',
  'wiz_premium': '📈 چند درصد گرون‌تر یا ارزون‌تر از قیمت بازار؟\n\n'
                 '‎+2‎ یعنی ۲٪ گرون‌تر، ‎-1‎ یعنی ۱٪ ارزون‌تر، 0 یعنی دقیقاً قیمت بازار.',
  'wiz_bad_premium': '⚠️ عدد معتبر نیست. مثل ‎+2%‎ یا -1 یا 0 بفرست.',
  'float_no_rate': '⚠️ الان قیمت بازار در دسترس نیست — چند دقیقه بعد دوباره امتحان کن یا قیمت ثابت بذار.',
  'unit_sats_word': 'sats',
  'fixed_resolved': '✅ ثبت شد: {sats} sats در برابر {fiat} تومان ({prem}%)',
  'wiz_sats_price': '🪙 در ازای {fiatamt} {fiat} چند ساتوشی {verb}؟\n\nفقط عدد بفرست. مثال: 50000',
  'wiz_bad_sats': '⚠️ عدد معتبر نیست. فقط عدد ساتوشی بفرست. مثال: 50000',
  'wiz_bad_price': '⚠️ عدد معتبر نیست. فقط عدد بفرست، بدون واحد. مثال: 6500000',
  'own_order_note': '📌 این سفارش مال خودته — از «🧾 سفارش‌های من» مدیریتش کن.',
  'fee_short': 'کارمزد',
  'float_tag': 'قیمت بازار',
  'chat_btn': '💬 فعال‌سازی چت',
  'chat_off_btn': '💬 غیرفعال‌سازی چت',
  'chat_turned_on': '💬 چت فعال شد — پیام‌هات بی‌اسم میره برای طرف مقابل. هر وقت خواستی با «💬 غیرفعال‌سازی چت» ببندش.',
  'chat_turned_off': '🔇 چت قطع شد. هر وقت خواستی دوباره «💬 فعال‌سازی چت» رو بزن.',
  'chat_off_notice': '🔇 چت توسط طرف مقابل غیرفعال شد. هرکدومتون می‌تونید دوباره فعالش کنید.',
  'partner_gone': '⏰ معامله‌ات لغو شد — فروشنده سر وقتش ساتوشی‌ها رو به امانت ربات نسپرد.',
  'order_back_sell': '♻️ معامله به جایی نرسید و سفارشت دوباره برگشت بازار. منتظر خریدار جدید بمون.',
  'order_back_buy': '♻️ معامله به جایی نرسید و سفارشت دوباره برگشت بازار. منتظر فروشنده جدید بمون.',
  'lock_timeout_self': '⏰ معامله لغو شد — تا مهلت ۳۰ دقیقه‌ای ساتوشی‌ها به امانت ربات سپرده نشد.',
  'fiat_warn': '⏰ هشدار: ۲ ساعت از سپرده شدن ساتوشی‌ها می‌گذره و خریدار هنوز «پول رو واریز کردم» نزده.\n\n• خریدار هنوز وقت داره واریز کنه\n• اگه هر دوتون می‌خوایید لغوش کنید، «🔄 لغو معامله» رو بزنید\n• اگه مشکلی پیش اومده، «⚖️ مشکل دارم» رو بزنید',
  'auto_dispute': '⚖️ ۲۴ ساعت گذشت و فروشنده هنوز ساتوشی‌ها رو نداد.\n\nگزارشش خودکار رفت دست مدیر — به‌زودی بررسی می‌کنه و تصمیم می‌گیره.',
  'lock_btn': '🔒 سپردن ساتوشی به امانت ربات',
  'lock_yes': '✅ بله، {amt} sats رو می‌سپارم',
  'fiat_btn': '✅ پول رو واریز کردم',
  'dispute_btn': '⚖️ مشکل دارم',
  'cancel': '❌ لغو',
  'skip': 'رد کردن',
  'market': 'بازار',
  'new_order': '➕ سفارش جدید',
  'my_orders': '🧾 سفارش‌های من',
  'guide': '❓ راهنما',
  'back_p2p': '« معامله',
  'orders_channel': '📢 کانال سفارش‌ها',
  'back_menu': '« منو',
  'take': '🤝 قبول می‌کنم',
  'take_yes': '✅ بله، شروع کن',
  'my_cancel': '❌ لغو',
  'side_sell': '💸 فروش',
  'side_buy': '🛒 خرید',
  'seller': 'فروشنده',
  'buyer': 'خریدار',
  'tos_ok': '✅ می‌پذیرم',
  'room_head': '🤝 معامله #{id} — {role}',
  'room_peer_stats': '👤 طرف مقابل: {stats}',
  'price_l': '🏷 قیمت',
  'amount_l': '💰 مقدار',
  'st_canceled': '⛔️ این معامله لغو شد.',
  # ---- item 23 migrations (fa = today's fa bytes; en follows decision #8) ----
  'dur_m': '{m} دقیقه',
  'dur_h': '{h} ساعت',
  'dur_hm': '{h} ساعت و {m} دقیقه',
  'timer_lock_wait': '⏱ فرصت سپردن ساتوشی‌ها به امانت ربات: {m} دقیقه و {s} ثانیه',
  'timer_lock_expired': '⏰ فرصت سپردن ساتوشی‌ها به امانت ربات تمام شد',
  'timer_locked': '⏱ خریدار {left} فرصت داره پول رو واریز کنه',
  'timer_locked_over': '⏰ زمان واریز گذشته ({gone}) — فروشنده می‌تونه «⚖️ مشکل دارم» رو بزن؛ خودکار چیزی برمی‌گرده',
  'timer_fiat': '⏱ زمان گذشته از «پول رو واریز کردم»: {gone} | فروشنده {left} فرصت داره ساتوشی‌ها رو بده',
  'card_sell': '💸 فروش ساتوشی',
  'card_buy': '🛒 خرید ساتوشی',
  'rate_market': '📈 قیمت بازار ({src_name}){prem_tag}',
  'amount_sats': '🪙 {amount} sats',
  'amount_fiat': '💵 {amount} {fiat} {flag}',
  'chat_relay_msg': '💬 #{tid}\n{text}',
  'fwd_mark': '↩️ فورواردشده',
  'msg_sent': '✅ ارسال شد',
  'msg_fail': '⚠️ ارسال نشد — دوباره امتحان کن',
  'rate_saved': '⭐ ثبت شد',
  'username_nudge': '💡 (اختیاری) اگه تو تلگرام یه username ست کنی، تو گزارش‌های مشکل راحت‌تر شناخته می‌شی.',
  'banned_answer': '🚫 دسترسی‌ات به P2P مسدود شده.',
  'testing_answer': '⚠️ P2P در حال تست است.',
  'expired_channel': '⏳ منقضی شد',
  'expired_notify': '⏳ سفارش #{id} مهلتش تموم شد و از بازار برداشته شد.',
  'refunded_channel': '↩️ برگشت خورد',
  'done_channel': '✅ سفارش #{tid} با موفقیت انجام شد\n\n🪙 {sats} ساتوشی با {fiat} {unit} معامله شد',
  'done_channel_noamt': '🪙 {sats} ساتوشی معامله شد',
  'done_channel_mark': '✅ انجام شد',
  'p2p_btn_active': '({n} در جریان)',
  'p2p_btn': '🤝 معامله',
  'ttl_12h': '12 ساعت',
  'ttl_24h': '24 ساعت',
  'ttl_2d': '2 روز',
  'ttl_btn': '⏱ مهلت سفارش: {label} — برای تغییر بزن',
  # ---- UI/UX pass: card/room literals moved into the pack ----
  'timer_fiat_over': '⏰ زمان تأیید گذشته ({gone}) — فروشنده «✅ پول رسید، ساتوشی بده» رو بزن یا «⚖️ مشکل دارم»',
  'fixed_price_line': '🏷 به قیمت {price} {fiat}',
  'mf_all': 'همه', 'mf_sell': '💸 فروش', 'mf_buy': '🛒 خرید',
  'card_own': '📌 این سفارش مال خودته',
  'take_sell_order': '🤝 ادامه در ربات', 'take_buy_order': '🤝 ادامه در ربات',
  'stats_word': 'معامله',
  'stats_hist': '{trades} معامله موفق',
  'stats_new': 'کاربر جدید',
  'prem_custom': '✍️ دستی',
  'rate_line': '📈 قیمت بازار: {src}{ptag}',
  # live-rate price line: the actual fiat value of the sats, computed at
  # render — label on its own line, then flag + amount + currency code;
  # premium/source live on the 📈 rate line, not here
  'live_price_line': '🏷 قیمت لحظه‌ای:\n{flag} {fiat} {code}',
  'live_price_norate': '🏷 قیمت لحظه‌ای: {sats} sats (نرخ الان در دسترس نیست)',
  # order price line (channel AND in-bot cards, stage C2): the FULL rate spec
  # — source word, signed premium tag and the render-time value in the
  # LISTING's currency on one line (live_price_line stays for the trade room's
  # struck price)
  'rate_src_yadio': 'نرخ yadio.io',
  'channel_rate_line': '📈 {src}{ptag} · 🏷 {flag} {fiat} {code}',
 },
 'en': {
  'event_missing': 'Event not found.', 'event_detail': 'Event #{id}\nPayment ID: {pid}\n{direction} {amount} · {status}\nConflict: {conflict}\nObservations:\n{evidence}\nReview: {review}\nIdentity is not proven. Reviewing does not attribute or move funds.',
  'not_reviewed': 'not reviewed', 'record_evidence': 'Record evidence',
  'event_review_prompt': 'Send an evidence note (no secrets). This records a review only; no attribution or payment.',
  'event_review_saved': 'Evidence recorded. Event remains unassigned; no funds moved.',
  'event_review_failed': 'Review not recorded: missing note, already reviewed, or unauthorized.',
  'admin_back': '« Admin', 'cancel_admin': 'Cancel',
  'admin_only': 'Admins only', 'trade_missing': 'Trade not found.', 'unknown': 'unknown',
  'hold_detail': 'Trade #{id} · {stage}\nBuyer: {buyer} · Seller: {seller}\nLock ID: {lock}\nPayout ID: {payout}\nRefund ID: {refund}\nFee: {fee} · Attempts: {tries} · Fee ID: {fee_id}\nHold unknown outcomes. A missing ID is not proof of non-payment.',
  'send_fee': 'Send fee (one attempt)',
  'confirm_fee_text': 'Confirm ONE fee send of {fee} sats to the owner. Unknown outcomes cannot be retried.',
  'confirm_fee': 'Confirm fee send', 'confirmation_invalid': 'Confirmation invalid or expired.',
  'legacy_warning': 'Legacy trade: independently verify the lock and prior sends. Confirming may send money.',
  'legacy_release': 'Acknowledge legacy payout', 'legacy_refund': 'Acknowledge legacy refund',
  'legacy_none': 'No legacy action available.', 'legacy_recorded': 'Acknowledgement recorded; check the trade status.',
  'admin_check_status': 'ℹ️ p2p #{id}: check the trade status; pending or uncertain payments require reconciliation.',
  'result_settled': 'Settlement recorded.', 'result_already_settled': 'Already settled.', 'result_invalidated': 'Trade invalidated by conflicting evidence.',
  'result_insufficient_evidence': 'Insufficient evidence.', 'result_not_authorized': 'Not authorized.', 'result_held': 'Held or already attempted; investigation required.',
  'admin_panel_btn': '🛡 Admin panel',
  'adm_panel_title': '🛡 P2P admin panel\n\n📊 Stats:',
  'adm_st_trades': '• Trades: {trades} (completed: {done})',
  'adm_st_users': '• Trading users: {users}',
  'adm_st_fees': '• Collected fees: {fees} sats',
  'adm_st_orders': '• Open market orders: {orders}',
  'adm_st_disputes': '• Open disputes: {disputes}',
  'adm_st_mod': '• Banned: {banned} · Admins: {admins}',
  'adm_attention_title': '🚨 Needs attention:',
  'adm_attn_disputes': '⚖️ {n} open dispute(s)',
  'adm_disputes_btn': '⚖️ Open disputes', 'adm_disputes_empty': '✅ No open disputes.',
  'adm_disputes_title': '⚖️ Open disputes ({n}):',
  'adm_dispute_card': '#{id} · {sats} sats · {price}\n🛒 {buyer} / 💸 {seller} · ⏳ {age}',
  'adm_loading_case': '⏳ Opening case…',
  'age_mins': '{n}m', 'age_hours': '{n}h', 'age_days': '{n}d',
  'adm_ban_btn': '🚫 Ban user', 'adm_banlist_btn': '📜 Banned',
  'adm_banlist_title': '🚫 Banned ({n}):', 'adm_banlist_empty': '🚫 Nobody is banned.',
  'adm_unban_btn': '♻️ Unban {target}', 'adm_unban_notify': '♻️ You have been unbanned — welcome back to P2P.',
  'adm_ban_notify': '🚫 Your access to the P2P section has been blocked.',
  'adm_admins_btn': '👥 Adjudication admins', 'adm_admins_title': '👥 Adjudication admins:',
  'adm_owner_tag': ' (owner)', 'adm_add_btn': '➕ Add admin', 'adm_del_btn': '❌ Remove {target}',
  'adm_owner_only': '⛔️ Owner only', 'adm_owner_only_add': '⛔️ Only the owner can add admins.',
  'adm_add_prompt': '➕ Send the numeric ID of the new admin:', 'adm_added': '✅ {target} is now an adjudication admin.',
  'adm_added_notify': '🛡 You are now a P2P adjudication admin — the «🛡 Admin panel» option in the P2P section is enabled for you.',
  'adm_banned_target': '⛔️ This user is banned — unban first, then promote.',
  'adm_ban_prompt': '🚫 Send the user\'s numeric ID (add a reason after a space):\n\nExample: 123456789 scammer',
  'adm_invalid_uid': '⚠️ Not a valid numeric ID. Example: 123456789',
  'adm_ban_self': '😅 You cannot ban yourself.',
  'adm_ban_confirm': '🚫 Confirm banning this user?', 'adm_ban_user': '👤 {target}',
  'adm_ban_reason': '📝 {reason}', 'adm_ban_yes': '✅ Ban', 'adm_ban_no': '❌ Cancel',
  'adm_ban_active': '\n⚠️ Has an active trade: #{id} ({stage})',
  'adm_ban_locking_hint': 'Not locked yet — you can cancel it:',
  'adm_ban_money_hint': 'Funds are in play — after banning, resolve it from the dispute case.',
  'adm_cx_btn': '🗑 Cancel trade #{id}',
  'adm_ban_expired': '⏳ Expired — ban again from the panel.',
  'adm_ban_mismatch': '⛔️ Mismatch — ban again from the panel.',
  'adm_cx_done': '✅ Trade #{id} canceled and the order returned to the market.',
  'adm_cx_inflight': '⚠️ Lock in progress; manual reconciliation required.',
  'adm_cx_only_locking': '⚠️ Only unlocked trades can be canceled from the panel; funded ones go through the dispute case.',
  'adm_case_missing': 'Case not found.',
  'adm_case_text': '⚖️ p2p case #{id}{auto}\n\n🛒 Buyer: {buyer}\n\n💸 Seller: {seller}\n\n💰 {sats} sats (+{fee} fee)\n🏷 {price}\n⏳ Age: {age}\n📌 Stage: {stage}{reason}',
  'adm_case_view_text': '⚖️ Case #{id}\n\n🛒 Buyer: {buyer}\n💸 Seller: {seller}\n\n💰 {sats} sats (+{fee} fee)\n🏷 {price}\n⏳ Age: {age}\n📌 Stage: {stage}{reason}\n\n{chat}',
  'adm_auto': '\n⏰ automatic', 'adm_reason': '\n📝 {reason}',
  'adm_stage_locking': 'locking', 'adm_stage_locked': 'locked',
  'adm_stage_fiat': 'fiat sent', 'adm_stage_disputed': 'disputed',
  'adm_stage_payout': 'paying out', 'adm_stage_refunding': 'refunding',
  'adm_stage_done': 'done', 'adm_stage_refunded': 'refunded',
  'adm_stage_canceled': 'canceled', 'adm_stage_invalidated': 'invalidated',
  'adm_release_btn': '✅ Release', 'adm_refund_btn': '↩️ Refund',
  'adm_chat_btn': '💬 Chat summary', 'adm_chat_full_btn': '💬 Full chat', 'adm_case_back': '« Case',
  'adm_chat_title': '📋 Trade #{id} chat — {n} recent messages:',
  'adm_chat_empty': '💬 No messages were exchanged (or chat was off).',
  'adm_chat_seller': '💸 Seller', 'adm_chat_buyer': '🛒 Buyer',
  'adm_buyer_unreachable': '⚠️ p2p #{id}: buyer wallet unreachable: {err}',
  'adm_seller_unreachable': '⚠️ p2p #{id}: seller wallet unreachable: {err}',
  'adm_payout_failed': '⚠️ p2p #{id}: admin payout failed ({err})',
  'adm_refund_failed': '⚠️ p2p #{id}: refund failed ({err})',
  'adm_alert_event': '⚠️ p2p: escrow event #{event_id} {direction} {amount} {status} held for review; no automatic attribution or refund',
  'mark_settled_payout': 'Mark payout settled (requires evidence)',
  'mark_settled_refund': 'Mark refund settled (requires evidence)',
  'mark_settled_fee': 'Mark fee settled (requires evidence)',
  'hold_conflict_title': '\n⚠️ Conflicting evidence:\n{lines}',
  'hold_open_case': '⚖️ Dispute case',
  'trade_notice_payout': 'Trade #{id}: payout settlement recorded by an administrator.',
  'trade_notice_refund': 'Trade #{id}: refund settlement recorded by an administrator.',
  'trade_notice_invalidated': 'Trade #{id}: conflicting evidence invalidated the outcome; investigation required. A prior payment cannot be automatically reversed.',
  'trade_notice_settlement_held': 'Trade #{id}: settlement evidence incomplete; automatic completion held for admin review.',
  'trade_notice_fee_due': '✅ Trade #{id} settled — a fee of {fee} {unit} is ready to collect (Admin panel › Fees)',
  'home_title': '🤝 P2P Trading',
  'home_body': "Trade your sats directly with people — no exchange.\n\n🔑 How it works\n• The seller posts an order and locks the sats with the bot\n• The buyer pays the seller directly (any method you agree on)\n• The seller confirms and the sats go to the buyer's wallet\n\n🛡 If you cannot agree, the admin reviews and decides.",
  'home_fee': '💸 Fee: 0.5% from the seller',
  'tos_title': '🤝 P2P Trading Terms',
  'tos_body': 'By entering this section you accept:\n\n• The trade is between you and your counterparty; the bot only holds the sats\n• The BUYER must manually review the price and value of this deal — the bot plays NO role in pricing\n• The seller sets the price and it may differ from market\n• The bot is not responsible for fiat payment; proving it is on the two of you\n• Sats stay locked in the bot escrow until the seller taps "Got it — send the sats"\n• In a dispute, the admin decides\n• A 0.5% fee is taken from the seller',
  'guide_text': '❓ Guide\n\n📌 Selling? Post an order, then lock the sats with the bot when a buyer takes it. When the money arrives tap "✅ Got it — send the sats".\n\n📌 Buying? Accept a sell order, wait for the seller to lock, pay using their details, tap "✅ I paid". The sats arrive when the seller confirms.\n\n💡 Problems? Tap "⚖️ Report a problem" — the admin decides.\n💱 To change the currency (toman, USD, …), open "⚙️ Settings" in the main menu and tap "💱 Fiat Currency".',
  'wiz_what': '➕ New order\n\nWhat do you want to do?',
  'side_sell_sats': '💸 Sell — in sats', 'side_sell_fiat': '💸 Sell — in {fiat}',
  'side_buy_sats': '🛒 Buy — in sats', 'side_buy_fiat': '🛒 Buy — in {fiat}',
  'verb_sell': 'sell', 'verb_buy': 'buy',
  'wiz_amount': '💰 How many sats do you want to {verb}?\n\nSend just the number. Example: 50000',
  'wiz_price': '🏷 How many {fiat} for all the {sats} sats you {verb}?\n\nSend just the number. Example: 6500000',
  'wiz_method': '💳 Write the payment method — e.g. "Bank transfer — Melli". Anything the other side should know goes here too.\n\nOr tap Skip.',
  'method_none': '💳 Payment method: not written yet (optional)',
  'method_set': '💳 Payment method: {method}',
  'wiz_bad_amount': '⚠️ Send a valid sats number:',
  'wiz_review': '✍️ Your order:',
  'publish': '✅ Post order',
  'published': '✅ Order posted to the market.',
  'order_none': '🎯 No orders on the market right now.',
  'take_confirm': '🤝 Accept this order?\n\nAccepting starts the trade:\n• The seller has 30 minutes to lock the sats with the bot\n• Then payment and confirmation — stay until the end\n\nContinue?',
  'busy_trade': '🤝 You already have a trade in progress!\n\nFinish (or close) it before taking another order. Continue from "Trades in progress".',
  'order_gone': '⚠️ This order was just taken by someone else.',
  'my_empty': 'No orders yet.',
  'mine_open': 'open',
  'mine_taken': 'in trade',
  'mine_done': 'done',
  'mine_canceled': 'canceled',
  'mine_expired': 'expired',
  'close_ord_btn': 'Close order',
  'close_ord_sure': '🔒 Take this order off the market?\n\nNobody can take it anymore and the channel post is removed.\n\nSure?',
  'close_ord_yes': '⛔️ Yes, close it',
  'close_ord_done': '⛔️ Order closed and removed from the market.',
  'close_ord_taken': "🤝 This order is mid-trade; you can't close it until the trade finishes.",
  'you_are_seller': '💸 You are the seller',
  'you_are_buyer': '🛒 You are the buyer',
  'method_l': '💳 Method',
  'st_locking': '⏳ Waiting for the seller to lock the sats with the bot.\n\n🔐 They stay with the bot until the trade ends — nobody can move them.\n⏰ If nothing happens within 30 minutes, the order returns to the market automatically.',
  'st_locked': '🔒 Sats are locked with the bot.',
  'locked_buyer': '💳 Pay {amount} using the payment details above.\nThen tap "I paid".',
  'locked_buyer_nomethod': '💳 Pay {amount} — ask the seller here for their payment details (if chat is off, tap "💬 Turn chat ON" first).\nThen tap "I paid".',
  'locked_seller': '💳 Send your payment details here (if chat is off, tap "💬 Turn chat ON" first).\n💤 We will ping you when the buyer taps "I paid".',
  'fiat_yes': '✅ Yes, I paid',
  'st_fiat': '💸 The buyer says they paid. Waiting for the seller…',
  'st_fiat_buyer': '⏳ Wait for the seller — the sats reach your wallet the moment they confirm.\n⏰ If they do not confirm within 24 hours, the trade goes to the admin automatically.',
  'fiat_seller': '💰 Check your account: did {amount} really arrive?\n\n✅ Yes: tap "✅ Got it — send the sats".\n⚠️ No: wait, or tap "⚖️ Report a problem".',
  'rel_btn': '✅ Got it — send the sats',
  'rel_yes': '✅ Yes, send the sats to the buyer',
  'st_payout': "⏳ Sending the sats to the buyer's wallet… a few seconds.",
  'st_refunding': "⏳ Sending the sats back to the seller's wallet… a few seconds.",
  'st_done': "🎉 Trade complete!\n\n💰 The sats landed in the buyer's wallet",
  'st_refunded': "↩️ Trade canceled — the sats went back to the seller's wallet.",
  'cx_btn': '🔄 Cancel trade',
  'cx_yes': '✅ Yes, cancel',
  'cx_req': '🔄 The other side asked to cancel this trade.\n\nNothing moves until you also tap "🔄 Cancel trade".\nIf you disagree, do nothing; if there is a problem tap "⚖️ Report a problem".',
  'dispute_yes': '⚖️ Yes, call the admin',
  'dispute_open': '⚖️ Your report went to the admin. The trade stays paused until they decide.',
  'dispute_not_locked': 'Nothing is locked yet, so there is nothing to report. If the seller is stalling, tap "🔄 Cancel trade".',
  'dispute_note': '⚖️ Describe the problem in one line so the admin can read it:\n\n(If you would rather not explain, send anything to file the report.)',
  'lock_fail_bal': '⚠️ Balance is below {need} sats (amount + fee). Top up first.',
  'no_action': '⏳ Not possible right now: it is not your turn, or this button is no longer active. Reopen the trade message.',
  'err_internal_short': '⚠️ Something went wrong. Please try again shortly.',
  'active_title': '🔄 Trades in progress',
  'ping_fiat': '💸 The buyer tapped "I paid".\nCheck your account; if {amount} arrived, tap "✅ Got it — send the sats".',
  'cx_solo': '⛔️ Trade canceled — nothing had been locked yet. The order was removed from the market.',
  'busy_locking': '⏳ Locking the sats with the bot… hang on a few seconds.',
  'lock_held': '⚠️ Lock outcome unknown or deadline passed. Do not pay again; funds may remain stuck because safe reconciliation is not yet available. Contact an admin.',
  'lock_amount_note': '🔐 Exactly {amt} sats will be locked: {amt_main} sats for the trade + {fee} sats fee + {uniq} sats that make this trade unique.',
  'adm_lock_auto': '✅ p2p: trade #{id} lock auto-verified by its unique amount of {amount} sats.',
  'fiat_timeout_dispute': '⚖️ Confirm time is over. The report went to the admin; there is no automatic refund.',
  'busy_fiating': '⏳ Recording your payment…',
  'room_close': '🔒 Close this trade',
  'room_closed': '🗑 This trade window is closed. Your sats are in your wallet.',
  'rate_ask': '⭐ How was this trade? Rate the other side (optional):',
  'price_mode': '🏷 How should the price be set?',
  'price_fixed': "📌 Fixed price — I'll say it",
  'price_float': '📈 Market rate (no percent)',
  'price_float_pct': '📈 Market rate +/− a percent',
  'wiz_fiat_amount': '💰 How many {fiat} do you want to {verb}?\n\nSend just the number. Example: 5000000',
  'wiz_bad_fiat': '⚠️ Not a valid number. Send the {fiat} amount only. Example: 5000000',
  'wiz_premium': '📈 How many percent above or below the market rate?\n\n+2 = 2% more expensive, -1 = 1% cheaper, 0 = exactly market rate.',
  'wiz_bad_premium': '⚠️ Not valid. Send like +2 or -1 or 0.',
  'float_no_rate': '⚠️ Market rate unavailable right now — try again later or use a fixed price.',
  'unit_sats_word': 'sats',
  'fixed_resolved': '✅ Set: {sats} sats for {fiat} ({prem}%)',
  'wiz_sats_price': '🪙 How many sats do you want to {verb} for {fiatamt} {fiat}?\n\nSend just the number. Example: 50000',
  'wiz_bad_sats': '⚠️ Not a valid number. Send the sats amount only. Example: 50000',
  'wiz_bad_price': '⚠️ Not a valid number. Send just the number, without the unit. Example: 6500000',
  'own_order_note': '📌 This is your own order — manage it from “My orders”.',
  'fee_short': 'fee',
  'float_tag': 'Market rate',
  'chat_btn': '💬 Turn chat ON',
  'chat_off_btn': '💬 Turn chat OFF',
  'chat_turned_on': '💬 Chat is ON — your messages go to the counterparty anonymously. Turn it OFF anytime.',
  'chat_turned_off': '🔇 Chat is off. Tap "💬 Turn chat ON" again anytime.',
  'chat_off_notice': '🔇 Chat was turned OFF by the counterparty. Either of you can turn it back ON.',
  'partner_gone': '⚠️ Trade canceled — the seller never locked the sats in time.',
  'order_back_sell': '♻️ The trade fell through and your order is back on the market. Wait for a new buyer.',
  'order_back_buy': '♻️ The trade fell through and your order is back on the market. Wait for a new seller.',
  'lock_timeout_self': '⏰ Trade canceled — the sats were never locked within the time limit.',
  'fiat_warn': '⏰ The buyer hasn\'t tapped "I paid" for 2 hours.\nIf you both agree tap "🔄 Cancel trade", or wait / tap "⚖️ Report a problem".',
  'auto_dispute': '⚖️ 24 hours passed and the seller has not sent the sats yet.\n\nThe report went to the admin automatically — they will review and decide soon.',
  'lock_btn': '🔒 Lock the sats with the bot',
  'lock_yes': '✅ Yes, lock {amt} sats',
  'fiat_btn': '✅ I paid',
  'dispute_btn': '⚖️ Report a problem',
  'cancel': '❌ Cancel',
  'skip': 'Skip',
  'market': 'Market',
  'new_order': '➕ New order',
  'my_orders': '🧾 My orders',
  'guide': '❓ Guide',
  'back_p2p': '« P2P',
  'orders_channel': '📢 Orders channel',
  'back_menu': '« Menu',
  'take': '🤝 Accept',
  'take_yes': '✅ Yes, start',
  'my_cancel': 'Cancel',
  'side_sell': '💸 Sell',
  'side_buy': '🛒 Buy',
  'seller': 'Seller',
  'buyer': 'Buyer',
  'tos_ok': '✅ I accept',
  'room_head': '🤝 Trade #{id} — {role}',
  'room_peer_stats': '👤 Counterparty: {stats}',
  'price_l': '🏷 Price',
  'amount_l': '💰 Amount',
  'st_canceled': '⛔️ Trade canceled.',
  # ---- item 23 migrations (single-literal sites: same bytes in both packs) ----
  'dur_m': '{m}m',
  'dur_h': '{h}h',
  'dur_hm': '{h}h {m}m',
  'timer_lock_wait': '⏱ The seller has {m}m {s}s to lock the sats',
  'timer_lock_expired': '⏰ Time to lock the sats is over',
  'timer_locked': '⏱ The buyer has {left} to pay',
  'timer_locked_over': '⏰ Payment time is over ({gone}) — the seller can tap "⚖️ Report a problem"; nothing is refunded automatically',
  'timer_fiat': '⏱ Time since "I paid": {gone} | The seller has {left} to send the sats',
  'card_sell': '💸 Selling sats',
  'card_buy': '🛒 Buying sats',
  'rate_market': '📈 Market rate ({src_name}){prem_tag}',
  'amount_sats': '🪙 {amount} sats',
  'amount_fiat': '💵 {amount} {fiat} {flag}',
  'chat_relay_msg': '💬 #{tid}\n{text}',
  'fwd_mark': '↩️ forwarded',
  # item 23 migrations — en wording restored in the UI/UX pass (decision #8 lifted)
  'msg_sent': '✅ Sent',
  'msg_fail': '⚠️ Could not send — try again',
  'rate_saved': '⭐ Saved',
  'username_nudge': '💡 (Optional) A Telegram username makes you easier to identify in problem reports.',
  'banned_answer': '🚫 Your access to P2P is banned.',
  'testing_answer': '⚠️ P2P is in testing mode.',
  'expired_channel': '⏳ Expired',
  'expired_notify': '⏳ Order #{id} timed out and was removed from the market.',
  'refunded_channel': '↩️ Refunded',
  'done_channel': '✅ Order #{tid} completed\n\n🪙 {sats} sats traded for {fiat} {unit}',
  'done_channel_noamt': '🪙 {sats} sats traded',
  'done_channel_mark': '✅ Done',
  'p2p_btn_active': '({n} active)',
  'p2p_btn': '🤝 Trade',
  'ttl_12h': '12h',
  'ttl_24h': '24h',
  'ttl_2d': '2 days',
  'ttl_btn': '⏱ Order expires in {label} — tap to change',
  # ---- UI/UX pass: card/room literals moved into the pack ----
  'timer_fiat_over': '⏰ Confirm time is over ({gone}) — tap "✅ Got it — send the sats" or "⚖️ Report a problem"',
  'fixed_price_line': '🏷 At {price} {fiat}',
  'mf_all': 'All', 'mf_sell': '💸 Sell', 'mf_buy': '🛒 Buy',
  'card_own': '📌 This is your own order',
  'take_sell_order': '🤝 Continue in the bot', 'take_buy_order': '🤝 Continue in the bot',
  'stats_word': 'trades',
  'stats_hist': '{trades} successful trades',
  'stats_new': 'New user',
  'prem_custom': '✍️ Custom',
  'rate_line': '📈 Market rate: {src}{ptag}',
  # trade-room price line: the STRUCK price of the sats from the stored fields
  # — label on its own line, then flag + amount + currency code; the premium
  # and source live on the 📈 rate line, not here
  'live_price_line': '🏷 Live price:\n{flag} {fiat} {code}',
  'live_price_norate': '🏷 Live price: {sats} sats (rate unavailable right now)',
  # order price line (channel AND in-bot cards, stage C2): the FULL rate spec
  # — source word, signed premium tag and the render-time value in the
  # LISTING's currency on one line (viewer cards used to keep the two-line
  # live_price_line shape in the viewer's own currency)
  'rate_src_yadio': 'yadio.io',
  'channel_rate_line': '📈 {src}{ptag} · 🏷 {flag} {fiat} {code}',
 },
}


def lang_of(uid):
    try:
        from zap_i18n import get_user_lang
        return 'fa' if get_user_lang(uid) == 'fa' else 'en'
    except Exception:
        return 'en'


def T(uid, key, **kw):
    lang = lang_of(uid)
    txt = TXT.get(lang) or TXT['en']
    s = txt.get(key) or TXT['en'].get(key) or key
    if kw:
        try:
            s = s.format(**kw)
        except Exception:
            pass
    return s


# ==================== helpers ====================

FA_DIGITS = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩', '01234567890123456789')


def parse_sats(text):
    if not text:
        return None
    t = text.strip().translate(FA_DIGITS)
    t = t.replace(',', '').replace('_', '').replace(' ', '')
    if not t.isdigit():
        return None
    n = int(t)
    return n if n > 0 else None


def fmt(n):
    return f'{n:,}'


def fee_for(sats):
    return max(1, (sats * FEE_BPS + 9999) // 10000)  # ceil to >=1 sat


def side_word(uid, side):
    return T(uid, 'side_sell') if side == 'sell' else T(uid, 'side_buy')


def sats_word(uid):
    """Localized bare unit word rendered next to sats amounts (sats in fa
    and en alike — owner amendment 2026-11-20: the unit beside a number is
    «sats» in FA; «ساتوشی» stays away from numbers)."""
    return T(uid, 'unit_sats_word')


def label_val(uid, key, value):
    """Order-card label/value line. EN keeps «label: value» on one line; FA
    (owner 2026-11-20) splits it bidi-safe — the label line ends with ':'
    and the mixed-direction value sits on its own line, so LTR runs inside
    the RTL line can't jumble."""
    if lang_of(uid) == 'fa':
        return f'{T(uid, key)}:\n{value}'
    return f'{T(uid, key)}: {value}'


# ==================== escrow wallet ====================

def _payment_is_sats(payment):
    # Generic amount also represents token base units; token/unknown must not
    # be processed as satoshi escrow payments.
    method = str(getattr(payment, 'method', '')).upper()
    return any(name in method for name in ('SPARK', 'LIGHTNING', 'DEPOSIT', 'WITHDRAW')) and 'TOKEN' not in method and 'TOKEN' not in type(getattr(payment, 'details', None)).__name__.upper()


class EscrowListener(EventListener):
    """Escrow wallet's own SDK listener — PAYMENT_SUCCEEDED (RECEIVE) = a lock
    landed; (SEND) = a payout/refund finished."""

    async def on_event(self, event):
        try:
            if not any(name in type(event).__name__ for name in ('PAYMENT_SUCCEEDED', 'PAYMENT_PENDING', 'PAYMENT_FAILED')):
                return
            payment = getattr(event, 'payment', None)
            if payment is None:
                return
            ptype = getattr(payment, 'payment_type', None)
            amount = getattr(payment, 'amount_sats', getattr(payment, 'amount', 0)) or 0
            pid = getattr(payment, 'id', '')
            status = str(getattr(payment, 'status', ''))
            if not _payment_is_sats(payment):
                return
            logging.info(f'p2p escrow event: {type(event).__name__} {ptype} {amount}s {status}')
            # Persist before scheduling: an early event must survive a restart.
            event_id, changed = record_escrow_event(str(ptype), amount, pid, status)
            b = _bot()
            asyncio.run_coroutine_threadsafe(
                on_escrow_payment(str(ptype), amount, pid, status, (event_id, changed)),
                b.main_event_loop)
        except Exception as e:
            logging.error(f'p2p escrow listener error: {e}')


async def escrow_sdk():
    global _escrow
    async with _escrow_lock:
        if _escrow is not None:
            return _escrow
        if not os.path.exists(ESCROW_SEED_PATH):
            raise RuntimeError('p2p escrow seed missing')
        b = _bot()
        mnemonic = open(ESCROW_SEED_PATH).read().strip()
        seed = b.Seed.MNEMONIC(mnemonic=mnemonic, passphrase=None)
        sdk = await b.connect(request=b.ConnectRequest(
            config=b.config, seed=seed, storage_dir=ESCROW_STORAGE_DIR))
        await sdk.add_event_listener(listener=EscrowListener())
        _escrow = sdk
        logging.info('p2p escrow wallet connected (listener attached)')
        return sdk


async def escrow_address():
    sdk = await escrow_sdk()
    resp = await sdk.receive_payment(request=_bot().ReceivePaymentRequest(
        payment_method=_bot().ReceivePaymentMethod.SPARK_ADDRESS()))
    return resp.payment_request


_spark_addr = {}   # uid -> spark address (static per wallet; skips ~30s re-derive)


async def spark_address_of(uid):
    """Current spark address of a bot user's wallet (for payouts).
    Spark addresses are static/reusable — cache per process."""
    if uid in _spark_addr:
        return _spark_addr[uid]

    async def _impl():
        b = _bot()
        sdk = await b.get_wallet(uid)
        resp = await sdk.receive_payment(request=b.ReceivePaymentRequest(
            payment_method=b.ReceivePaymentMethod.SPARK_ADDRESS()))
        return resp.payment_request

    addr = await offloop(_impl())   # ~30s re-derive: never on the main loop
    if addr:
        _spark_addr[uid] = addr
    return addr


async def send_sats_from_escrow(dest_address, sats, log_tag, gate=None):
    """Zero-fee internal spark send from the escrow wallet. Returns (ok, payment_id, err).
    Runs off-loop — a slow send must never freeze buttons/chat.
    ``gate``: optional callable returning False to abort right before the SDK send
    (e.g. trade invalidated by a conflicting event during preparation)."""
    async def _impl():
        b = _bot()
        sdk = await escrow_sdk()
        prep = await sdk.prepare_send_payment(request=b.PrepareSendPaymentRequest(
            payment_request=b.PaymentRequest.INPUT(input=dest_address),
            amount=int(sats)))
        try:
            if gate is not None and not gate():
                logging.warning(f'p2p escrow send [{log_tag}]: aborted by gate before send')
                return False, '', 'held: invalidated before send'
        except Exception as gate_err:
            logging.error(f'p2p escrow send [{log_tag}] gate check failed: {gate_err}')
            return False, '', 'held: gate check failed'
        resp = await sdk.send_payment(request=b.SendPaymentRequest(prepare_response=prep))
        payment = getattr(resp, 'payment', None)
        pid = getattr(payment, 'id', '') or ''
        status = str(getattr(payment, 'status', ''))
        logging.info(f'p2p escrow send [{log_tag}]: {sats}s -> {status} ({pid})')
        if _event_value(status) == 'COMPLETED':
            return True, pid, None
        if _event_value(status) == 'PENDING':
            return 'PENDING', pid, None
        return False, pid, status
    try:
        return await offloop(_impl())
    except Exception as e:
        logging.error(f'p2p escrow send [{log_tag}] failed: {e}')
        return False, '', str(e)


_fee_tasks = set()   # strong refs: a scheduled fee send is never GC'd mid-flight


async def sweep_fee_to_owner(trade):
    """Owner decision: trade fees AUTO-SEND to the owner wallet at settlement.

    Fire-and-forget entry scheduled by finish_payout; runs the SAME shared
    core as the admin fee button (_send_trade_fee, actor 'auto').  Every
    outcome is terminal and failure-closed — see _auto_send_fee.  Trade-fee
    sends only; the deposit-fee freeze (SDK limitation) is untouched."""
    if not trade:
        return
    tid = trade['id']
    try:
        await _auto_send_fee(tid)
    except Exception as e:
        logging.exception('p2p auto fee send failed for trade %s', tid)
        try:
            await _fee_auto_fallback(tid,
                f'❌ کارمزد معامله #{tid} ارسال نشد: خطای غیرمنتظره ({str(e)[:60]}) — در پنل ادمین › کارمزدها بررسی کن')
        except Exception:
            logging.exception('p2p auto fee fallback alert failed for trade %s', tid)


async def _fee_auto_fallback(tid, text):
    """A fee auto-send did not complete: page the owner directly and queue
    the fee-due notice as the FALLBACK channel (deduplicated by the notices
    primary key; delivery suppresses it for invalidated trades)."""
    _exec('INSERT OR IGNORE INTO escrow_trade_notices(trade_id,kind,target) VALUES (?,?,?)',
          (tid, 'fee_due', 'admin'))
    await notify(_bot().client, admin_id(), text)


async def _auto_send_fee(tid):
    """Outcome matrix of the settlement auto-send (actor 'auto').

    COMPLETED → bind the payment id, mark fee_paid and send the owner one
    quiet success line — no fee-due notice.  A definite SDK failure → the
    fee stays owed (the single attempt is claimed and never retried) with
    a failure alert + fee-due fallback.  Everything ambiguous (PENDING,
    exception, no payment id, invalidated before send) → HOLD: the attempt
    row stays claimed with NO payment-id bind, never auto-retried, admin
    alerted + fee-due fallback.  Deferral is failure — no guessed evidence."""
    status = await _send_trade_fee(tid, 'auto')
    if status[0] == 'not-claimable':
        # Another actor owns the single attempt, or the trade stopped being
        # claimable (e.g. invalidated after settlement) — nothing to do here.
        logging.info('p2p auto fee send skipped for trade %s: not claimable', tid)
        return
    if status[0] == 'no-destination':
        logging.error('p2p auto fee send held for trade %s: owner wallet unreachable', tid)
        await _fee_auto_fallback(tid,
            f'⚠️ کارمزد معامله #{tid} نگه داشته شد: ولت مالک در دسترس نیست — در پنل ادمین › کارمزدها بررسی کن')
        return
    _, ok, pid, err = status
    if ok is True and isinstance(pid, str) and pid.strip():
        _bind_fee_payment(tid, pid)
        cur = _exec('UPDATE trades SET fee_paid=1, updated=? WHERE id=? AND stage=? AND fee_paid=0',
                    (time.time(), tid, ST_DONE))
        if cur.rowcount == 1:
            logging.info(f'p2p fee auto-sent for trade #{tid} pid={pid}')
            await notify(_bot().client, admin_id(), f'✅ کارمزد معامله #{tid} ولت شد')
            return
        # Bind-time conflicting evidence flipped the settled trade — the fee
        # left escrow but the outcome needs manual adjudication.
        await _fee_auto_fallback(tid,
            f'⚠️ کارمزد معامله #{tid} نگه داشته شد: معامله پس از ارسال باطل شد — در پنل ادمین › کارمزدها بررسی کن')
        return
    if ok is False and isinstance(pid, str) and pid.strip():
        # The SDK reported a terminal non-completion: no money moved.
        await _fee_auto_fallback(tid,
            f'❌ کارمزد معامله #{tid} ارسال نشد: {str(err)[:80]} — در پنل ادمین › کارمزدها بررسی کن')
        return
    # PENDING / exception / missing payment id / gate hold: outcome unknown.
    await _fee_auto_fallback(tid,
        f'⚠️ کارمزد معامله #{tid} نگه داشته شد: نتیجه ارسال نامطمئن ({str(err or "PENDING")[:60]}) — در پنل ادمین › کارمزدها بررسی کن')


# ==================== escrow reconciliation ====================
# Attribution of an incoming Spark address payment is unproven (amount, timing,
# intent, or an equal payment ID prove nothing). Receipts are never matched to
# a trade or refunded on guessed evidence — see P2P_RECONCILIATION_BLOCKER.md.

def _event_value(value):
    return str(value or '').upper().rsplit('.', 1)[-1]


def _queue_trade_notices(db, tid, kind):
    for target in ('buyer', 'seller', 'room', 'channel', 'admin'):
        db.execute('INSERT OR IGNORE INTO escrow_trade_notices(trade_id,kind,target) VALUES (?,?,?)', (tid, kind, target))


def _invalidate_event_trades(db, event_id):
    rows = db.execute("SELECT DISTINCT t.id FROM trades t JOIN escrow_events e ON e.id=? LEFT JOIN escrow_adjudications a ON a.trade_id=t.id AND a.event_id=e.id LEFT JOIN escrow_fee_attempts f ON f.trade_id=t.id AND f.payment_id=e.payment_id WHERE t.stage IN (?,?) AND (a.event_id IS NOT NULL OR t.payout_id=e.payment_id OR t.refund_id=e.payment_id OR f.payment_id IS NOT NULL)", (event_id, ST_DONE, ST_REFUNDED)).fetchall()
    for row in rows:
        db.execute('UPDATE trades SET stage=?,fee_safe=0,updated=? WHERE id=?', (ST_INVALIDATED, time.time(), row['id']))
        _queue_trade_notices(db, row['id'], 'invalidated')


def record_escrow_event(ptype, amount, pid, status):
    """Store every distinct observation; unknown IDs never match a trade."""
    direction, status = _event_value(ptype), _event_value(status)
    pid = pid if isinstance(pid, str) and pid.strip() else None
    amount = str(amount)
    now = time.time()
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            previous = db.execute('SELECT * FROM escrow_events WHERE payment_id=?', (pid,)).fetchone() if pid else None
            if previous is None:
                cur = db.execute('INSERT INTO escrow_events (payment_id,direction,amount,status,conflict,first_seen,last_seen) VALUES (?,?,?,?,?,?,?)',
                                 (pid, direction, amount, status, int(pid is None), now, now))
                event_id, changed = cur.lastrowid, True
            else:
                conflict = (previous['direction'] != direction or previous['amount'] != amount or
                            (previous['status'] in ('COMPLETED', 'FAILED') and status in ('COMPLETED', 'FAILED') and previous['status'] != status))
                new_status = previous['status'] if previous['status'] in ('COMPLETED', 'FAILED') else status
                db.execute('UPDATE escrow_events SET status=?, conflict=MAX(conflict,?), last_seen=? WHERE id=?',
                           (new_status, int(conflict), now, previous['id']))
                event_id, changed = previous['id'], bool(conflict and not previous['conflict'])
            observation = db.execute('INSERT OR IGNORE INTO escrow_observations (event_id,direction,amount,status,observed_at) VALUES (?,?,?,?,?)',
                                     (event_id, direction, amount, status, now))
            event = db.execute('SELECT * FROM escrow_events WHERE id=?', (event_id,)).fetchone()
            if observation.rowcount and previous is not None:
                db.execute('UPDATE escrow_events SET reviewed_by=NULL, reviewed_at=NULL, review_note=NULL WHERE id=?', (event_id,))
            # Admin paging is terminal-state-gated: a PENDING receive can still
            # attribute to its unique lock amount (it resolves quietly), and a
            # PENDING send already has the payment-hold UX. Only a terminal
            # unattributed outcome (FAILED, COMPLETED) or an anomalous
            # (conflicting / id-less) observation queues an admin alert; the
            # hold itself is unchanged.
            if observation.rowcount and (status == 'FAILED' or event['conflict'] or pid is None
                                         or (direction == 'RECEIVE' and status == 'COMPLETED')):
                db.execute('INSERT OR IGNORE INTO escrow_alerts(event_id,direction,amount,status) VALUES (?,?,?,?)', (event_id, direction, amount, status))
            if event['conflict'] and pid:
                db.execute('UPDATE trades SET fee_safe=0 WHERE payout_id=?', (pid,))
                _invalidate_event_trades(db, event_id)
            db.commit()
            return event_id, changed
        except Exception:
            db.rollback()
            raise


def review_escrow_event(uid, event_id, note):
    """Record human evidence only; retain every superseded review."""
    if not is_p2p_admin(uid) or not isinstance(note, str) or not note.strip() or len(note) > 1000:
        return False
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            now = time.time()
            cur = db.execute('UPDATE escrow_events SET reviewed_by=?, reviewed_at=?, review_note=? WHERE id=? AND reviewed_by IS NULL', (uid, now, note.strip(), event_id))
            if cur.rowcount:
                db.execute('INSERT INTO escrow_reviews(event_id,uid,reviewed_at,note) VALUES (?,?,?,?)', (event_id, uid, now, note.strip()))
            db.commit()
            return cur.rowcount == 1
        except Exception:
            db.rollback()
            raise


def issue_escrow_confirmation(uid, tid, action):
    nonce = secrets.token_urlsafe(12)
    _exec('INSERT INTO escrow_confirmations(nonce,uid,trade_id,action,expires) VALUES (?,?,?,?,?)',
          (nonce, uid, tid, action, time.time() + 300))
    return nonce


def consume_escrow_confirmation(uid, tid, action, nonce):
    if not nonce or not is_p2p_admin(uid):
        return False
    return _exec('UPDATE escrow_confirmations SET consumed_at=? WHERE nonce=? AND uid=? AND trade_id=? AND action=? AND consumed_at IS NULL AND expires>?',
                 (time.time(), nonce, uid, tid, action, time.time())).rowcount == 1


def admin_adjudicate(uid, tid, kind):
    """An explicit human decision on a bound, conflict-free observation; never sends."""
    if not is_p2p_admin(uid) or kind not in ('payout', 'refund', 'fee'):
        return 'not authorized'
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            previous = db.execute('SELECT 1 FROM escrow_adjudications WHERE trade_id=? AND kind=?', (tid, kind)).fetchone()
            if previous:
                tr_previous = db.execute('SELECT stage FROM trades WHERE id=?', (tid,)).fetchone()
                db.commit()
                return 'invalidated' if tr_previous and tr_previous['stage'] == ST_INVALIDATED else 'already settled'
            tr = db.execute('SELECT * FROM trades WHERE id=?', (tid,)).fetchone()
            if not tr:
                db.commit()
                return 'insufficient evidence'
            if kind == 'fee':
                attempt = db.execute('SELECT * FROM escrow_fee_attempts WHERE trade_id=?', (tid,)).fetchone()
                valid = tr['stage'] == ST_DONE and not tr['fee_paid'] and attempt and attempt['amount'] == tr['fee']
                pid = attempt['payment_id'] if attempt else None
                amount = tr['fee']
            else:
                valid = tr['stage'] in ((ST_PAYOUT, ST_DONE) if kind == 'payout' else (ST_REFUND,))
                pid = tr['payout_id'] if kind == 'payout' else tr['refund_id']
                amount = payout_amount_of(tr) if kind == 'payout' else refund_amount_of(tr)
            event = db.execute('SELECT * FROM escrow_events WHERE payment_id=?', (pid,)).fetchone() if pid else None
            count = db.execute('SELECT (SELECT COUNT(*) FROM trades WHERE payout_id=?) + (SELECT COUNT(*) FROM trades WHERE refund_id=?) + (SELECT COUNT(*) FROM escrow_fee_attempts WHERE payment_id=?)', (pid, pid, pid)).fetchone()[0] if pid else 0
            observation = db.execute("SELECT 1 FROM escrow_observations WHERE event_id=? AND direction='SEND' AND amount=? AND status='COMPLETED'", (event['id'], str(amount))).fetchone() if event else None
            if not (valid and isinstance(pid, str) and pid.strip() and count == 1 and event and not event['conflict'] and event['direction'] == 'SEND' and event['amount'] == str(amount) and event['status'] == 'COMPLETED' and observation):
                db.commit()
                return 'insufficient evidence'
            now = time.time()
            db.execute('INSERT INTO escrow_adjudications(trade_id,kind,event_id,payment_id,direction,amount,status,admin_uid,adjudicated_at) VALUES (?,?,?,?,?,?,?,?,?)', (tid, kind, event['id'], pid, 'SEND', str(amount), 'COMPLETED', uid, now))
            if kind == 'fee':
                db.execute('UPDATE trades SET fee_paid=1,updated=? WHERE id=?', (now, tid))
            else:
                db.execute('UPDATE trades SET stage=?,updated=?,cancel_seller=0,cancel_buyer=0 WHERE id=?', (ST_DONE if kind == 'payout' else ST_REFUNDED, now, tid))
                _queue_trade_notices(db, tid, kind)
            db.commit()
            return 'settled'
        except sqlite3.IntegrityError:
            db.rollback()
            return 'insufficient evidence'
        except Exception:
            db.rollback()
            raise


def _fee_send_still_valid(tid):
    """Gate checked immediately before the SDK fee send: the trade must still be
    done, un-conflicted and hold an unbound fee attempt."""
    try:
        with _db_lock:
            db = _connect()
            db.execute('BEGIN IMMEDIATE')
            try:
                tr = db.execute('SELECT * FROM trades WHERE id=?', (tid,)).fetchone()
                attempt = db.execute('SELECT 1 FROM escrow_fee_attempts WHERE trade_id=? AND payment_id IS NULL', (tid,)).fetchone()
                conflict = db.execute('SELECT 1 FROM escrow_events WHERE payment_id=? AND conflict=1', (tr['payout_id'],)).fetchone() if tr and tr['payout_id'] else None
                ok = bool(tr and tr['stage'] == ST_DONE and attempt and not conflict and not tr['fee_paid'])
                db.commit()
                return ok
            except Exception:
                db.rollback()
                raise
    except Exception as e:
        logging.error(f'p2p fee gate check failed for trade {tid}: {e}')
        return False


def _bind_fee_payment(tid, pid):
    """Bind the fee payment ID; reconcile already-journaled conflicts at bind time
    (events may have arrived between the send and this binding)."""
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            db.execute('UPDATE escrow_fee_attempts SET payment_id=?,bound_at=? WHERE trade_id=? AND payment_id IS NULL',
                       (pid, time.time(), tid))
            ev = db.execute('SELECT * FROM escrow_events WHERE payment_id=?', (pid,)).fetchone()
            if ev and ev['conflict']:
                db.execute('UPDATE trades SET stage=?,fee_safe=0,updated=? WHERE id=? AND stage=?',
                           (ST_INVALIDATED, time.time(), tid, ST_DONE))
                _queue_trade_notices(db, tid, 'invalidated')
            db.commit()
        except Exception:
            db.rollback()
            raise


async def _send_trade_fee(tid, actor):
    """Shared one-shot trade-fee send to the owner wallet — the admin fee
    button and the settlement auto-send both run THIS exact path: resolve
    the destination, atomically validate and claim once, then send through
    the pre-send gate.  ``actor`` is the admin uid or 'auto'; it tags the
    attempt row and the send journal line.  Returns ('sent', ok, pid, err)
    when the send ran, else ('no-destination',) or ('not-claimable',)."""
    # Resolve the destination before the transaction: no asynchronous wallet work
    # may occur between validation/claim and starting the send.
    try:
        owner = admin_id()
        if not owner:
            return ('not-claimable',)
        dest = await spark_address_of(owner)
    except Exception:
        logging.exception('p2p fee destination unavailable for trade %s', tid)
        return ('no-destination',)
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            tr = db.execute('SELECT * FROM trades WHERE id=?', (tid,)).fetchone()
            proof = db.execute("SELECT a.payment_id FROM escrow_adjudications a JOIN escrow_events e ON e.id=a.event_id WHERE a.trade_id=? AND a.kind='payout' AND e.conflict=0 AND e.direction='SEND' AND e.amount=a.amount AND e.status='COMPLETED' AND e.payment_id=a.payment_id AND EXISTS (SELECT 1 FROM escrow_observations o WHERE o.event_id=e.id AND o.direction='SEND' AND o.amount=e.amount AND o.status='COMPLETED')", (tid,)).fetchone()
            if not proof and tr and isinstance(tr['payout_id'], str) and tr['payout_id'].strip():
                # Evidence-gated settlement (finish_payout) carries no
                # adjudication row: its payout is proven the same way the
                # settle transaction proved it — the trade's OWN bound id
                # with a conflict-free journaled COMPLETED SEND of the exact
                # version-aware expected amount and a matching observation.
                ev = db.execute("SELECT e.payment_id, e.amount FROM escrow_events e WHERE e.payment_id=? AND e.conflict=0 AND e.direction='SEND' AND e.status='COMPLETED' AND EXISTS (SELECT 1 FROM escrow_observations o WHERE o.event_id=e.id AND o.direction='SEND' AND o.amount=e.amount AND o.status='COMPLETED')", (tr['payout_id'],)).fetchone()
                try:
                    if ev and int(ev['amount']) == payout_amount_of(tr):
                        proof = ev
                except (TypeError, ValueError):
                    pass
            reuse = db.execute('SELECT (SELECT COUNT(*) FROM trades WHERE payout_id=?) + (SELECT COUNT(*) FROM trades WHERE refund_id=?) + (SELECT COUNT(*) FROM escrow_fee_attempts WHERE payment_id=?)', (proof['payment_id'], proof['payment_id'], proof['payment_id'])).fetchone()[0] if proof else 0
            if not tr or not proof or reuse != 1 or not tr['escrow_verified'] or (tr['safety_version'] or 0) < 1 or tr['stage'] != ST_DONE or tr['payout_id'] != proof['payment_id'] or tr['fee_paid'] or tr['fee_tries'] or not tr['fee'] or tr['fee'] < 0:
                db.commit()
                return ('not-claimable',)
            if db.execute('SELECT 1 FROM escrow_fee_attempts WHERE trade_id=?', (tid,)).fetchone():
                db.commit()
                return ('not-claimable',)
            db.execute('INSERT INTO escrow_fee_attempts(trade_id,admin_uid,claimed_at,amount) VALUES (?,?,?,?)',
                       (tid, 0 if actor == 'auto' else int(actor), time.time(), tr['fee']))
            db.execute('UPDATE trades SET fee_tries=fee_tries+1 WHERE id=?', (tid,))
            db.commit()
        except Exception:
            db.rollback()
            raise
    tag = 'autofee' if actor == 'auto' else 'adminfee'
    ok, pid, err = await send_sats_from_escrow(dest, tr['fee'], f'{tag}#{tid}', gate=lambda: _fee_send_still_valid(tid))
    logging.info(f'p2p fee send [{tag}] trade #{tid} actor={actor}: ok={ok} pid={pid}')
    return ('sent', ok, pid, err)


async def admin_send_fee(client, uid, tid):
    """Admin-button fee send: authorization here, then the SAME shared core
    the settlement auto-send runs (_send_trade_fee).  The send is followed
    by the manual freeze semantics — bind the id and hold for adjudication."""
    if not is_p2p_admin(uid):
        return 'not authorized'
    try:
        status = await _send_trade_fee(tid, uid)
    except Exception:
        logging.exception('p2p fee attempt held for trade %s', tid)
        return 'held: outcome unknown'
    if status[0] == 'no-destination':
        return 'held or no send attempted'
    if status[0] != 'sent':
        return 'held or already attempted'
    _, ok, pid, err = status
    if ok == 'PENDING' or ok is True:
        if isinstance(pid, str) and pid.strip():
            _bind_fee_payment(tid, pid)
            return 'held: adjudicate with completed evidence'
    return 'held: payment ID unavailable or outcome uncertain'


def _complete_escrow_trade(tid, payout):
    """Settle a trade whose bound escrow send provably landed.

    Evidence-gated and fail-closed: the ONLY path to ST_DONE/ST_REFUNDED
    without an admin adjudication is a journaled escrow_events row for the
    trade's OWN bound payment id — direction SEND, status COMPLETED,
    conflict-free, amount exactly the version-aware expected amount.  Every
    check and the stage claim run inside ONE BEGIN IMMEDIATE transaction, so
    a concurrent settle/invalidated transition cannot interleave; a later
    contradictory observation still flips the settled trade to ST_INVALIDATED
    via _invalidate_event_trades.  Any evidence miss rolls back, warns and
    queues one durable admin notice — deferral is failure, never a guess."""
    tr = get_trade(tid)
    if not tr:
        return None
    expected_stage = ST_PAYOUT if payout else ST_REFUND
    column = 'payout_id' if payout else 'refund_id'
    pid = tr.get(column)
    if not isinstance(pid, str) or not pid.strip():
        return None   # nothing proven yet — no send id was ever bound
    expected_amount = payout_amount_of(tr) if payout else refund_amount_of(tr)
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            current = db.execute('SELECT * FROM trades WHERE id=?', (tid,)).fetchone()
            if not current or current['stage'] != expected_stage:
                db.commit()   # someone else settled or invalidated it first
                return None
            ev = db.execute('SELECT direction, amount, status, conflict FROM escrow_events WHERE payment_id=?', (pid,)).fetchone()
            reason = None
            if ev is None:
                reason = 'no journaled event'
            elif ev['direction'] != 'SEND':
                reason = f"direction {ev['direction']}"
            elif ev['status'] != 'COMPLETED':
                reason = f"status {ev['status']}"
            elif ev['conflict']:
                reason = 'conflicting evidence'
            else:
                try:
                    ok_amount = int(ev['amount']) == expected_amount
                except (TypeError, ValueError):
                    ok_amount = False
                if not ok_amount:
                    reason = f"amount {ev['amount']} != {expected_amount}"
            if reason:
                db.rollback()
                logging.warning(f'p2p settlement evidence insufficient #{tid} ({reason})')
                _exec('INSERT OR IGNORE INTO escrow_trade_notices(trade_id,kind,target) VALUES (?,?,?)',
                      (tid, 'settlement_held', 'admin'))
                return None
            cur = db.execute(f'UPDATE trades SET stage=?, updated=?, cancel_seller=0, cancel_buyer=0 '
                             f'WHERE id=? AND stage=? AND {column}=?',
                             (ST_DONE if payout else ST_REFUNDED, time.time(), tid, expected_stage, pid))
            if cur.rowcount != 1:
                db.rollback()
                return None
            db.commit()
        except Exception:
            db.rollback()
            raise
    logging.info(f'p2p trade #{tid} settled ({"payout" if payout else "refund"}) pid={pid}')
    return get_trade(tid)


def _bind_escrow_send(tid, pid, payout):
    """Persist even reused IDs as evidence, but mark them ambiguous atomically."""
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            tr = db.execute('SELECT * FROM trades WHERE id=?', (tid,)).fetchone()
            stage, column = (ST_PAYOUT, 'payout_id') if payout else (ST_REFUND, 'refund_id')
            if not tr or tr['stage'] != stage:
                db.commit()
                return
            db.execute(f'UPDATE trades SET {column}=?, updated=? WHERE id=? AND stage=?',
                       (pid, time.time(), tid, stage))
            if isinstance(pid, str) and pid.strip():
                count = db.execute('SELECT COUNT(*) FROM trades WHERE payout_id=? OR refund_id=?', (pid, pid)).fetchone()[0]
                opposite = tr['refund_id'] if payout else tr['payout_id']
                if count > 1 or opposite == pid:
                    now = time.time()
                    event = db.execute('SELECT id FROM escrow_events WHERE payment_id=?', (pid,)).fetchone()
                    amount = str(payout_amount_of(tr) if payout else refund_amount_of(tr))
                    if event is None:
                        event_id = db.execute('INSERT INTO escrow_events(payment_id,direction,amount,status,conflict,first_seen,last_seen) VALUES (?,?,?,?,1,?,?)',
                                              (pid, 'SEND', amount, 'ID_REUSED', now, now)).lastrowid
                    else:
                        event_id = event['id']
                        db.execute('UPDATE escrow_events SET conflict=1,last_seen=?,reviewed_by=NULL,reviewed_at=NULL,review_note=NULL WHERE id=?', (now, event_id))
                    db.execute('INSERT OR IGNORE INTO escrow_observations(event_id,direction,amount,status,observed_at) VALUES (?,?,?,?,?)',
                               (event_id, 'SEND', amount, 'ID_REUSED', now))
                    db.execute('INSERT OR IGNORE INTO escrow_alerts(event_id,direction,amount,status) VALUES (?,?,?,?)',
                               (event_id, 'SEND', amount, 'ID_REUSED'))
                    db.execute('UPDATE trades SET fee_safe=0 WHERE payout_id=?', (pid,))
                    _invalidate_event_trades(db, event_id)
            db.commit()
        except Exception:
            db.rollback()
            raise


async def reconcile_escrow_send(pid):
    if not isinstance(pid, str) or not pid.strip():
        return
    event = _one('SELECT id FROM escrow_events WHERE payment_id=?', (pid,))
    if event:
        await _deliver_escrow_alerts(event['id'])
    # The final decision is inside finish_*'s transaction, not this advisory lookup.
    for tr in _rows('SELECT id,stage FROM trades WHERE payout_id=? OR refund_id=?', (pid, pid)):
        if tr['stage'] == ST_PAYOUT:
            await finish_payout(tr['id'])
        elif tr['stage'] == ST_REFUND:
            await finish_refund(tr['id'])


async def _reconcile_bound_sends():
    """Boot/periodic recovery: re-run settlement for every trade holding a
    bound send id in an in-flight settle stage.  Idempotent — once settled
    the stage no longer matches and the call is a no-op; without full
    evidence the settle transaction holds the trade and queues an admin
    notice (deduplicated by the notices primary key)."""
    rows = _rows("SELECT payout_id, refund_id FROM trades "
                 "WHERE (stage=? AND COALESCE(payout_id,'')<>'') "
                 "OR (stage=? AND COALESCE(refund_id,'')<>'')", (ST_PAYOUT, ST_REFUND))
    for row in rows:
        for pid in (row['payout_id'], row['refund_id']):
            if isinstance(pid, str) and pid.strip():
                try:
                    await reconcile_escrow_send(pid)
                except Exception:
                    logging.exception('p2p bound-send reconcile failed for payment %s', pid)


async def _deliver_escrow_alerts(event_id=None):
    sql = 'SELECT * FROM escrow_alerts WHERE sent_at IS NULL'
    args = ()
    if event_id is not None:
        sql += ' AND event_id=?'
        args = (event_id,)
    for alert in _rows(sql + ' ORDER BY id', args):
        if alert['direction'] == 'RECEIVE' and alert['status'] not in ('COMPLETED', 'FAILED'):
            # transient/legacy row: a PENDING receipt never pages the admin;
            # its terminal observation queues a fresh alert of its own.
            _exec('UPDATE escrow_alerts SET sent_at=? WHERE id=? AND sent_at IS NULL',
                  (time.time(), alert['id']))
            continue
        try:
            sent = await notify(_bot().client, admin_id(),
                T(admin_id(), 'adm_alert_event', event_id=alert["event_id"], direction=alert["direction"], amount=alert["amount"], status=alert["status"]))
        except Exception as e:
            logging.error(f'p2p escrow alert delivery failed: {e}')
            continue
        if sent is not None:
            _exec('UPDATE escrow_alerts SET sent_at=? WHERE id=? AND sent_at IS NULL', (time.time(), alert['id']))


async def deliver_trade_notices(client, tid=None):
    sql = 'SELECT * FROM escrow_trade_notices WHERE sent_at IS NULL'
    args = ()
    if tid is not None:
        sql += ' AND trade_id=?'
        args = (tid,)
    for row in _rows(sql + ' ORDER BY trade_id,kind,target', args):
        tr = get_trade(row['trade_id'])
        if not tr:
            continue
        target, kind = row['target'], row['kind']
        if tr['stage'] == ST_INVALIDATED and kind != 'invalidated':
            _exec('UPDATE escrow_trade_notices SET sent_at=? WHERE trade_id=? AND kind=? AND target=? AND sent_at IS NULL',
                  (time.time(), tr['id'], kind, target))
            continue
        try:
            if target in ('buyer', 'seller'):
                who = tr[target]
                result = await notify(client, who, T(who, 'trade_notice_' + kind, id=tr['id']))
                if result is None:
                    continue
            elif target == 'admin':
                who = admin_id()
                kw = {'id': tr['id']}
                if kind == 'fee_due':
                    kw['fee'] = fmt(tr['fee'])
                    kw['unit'] = sats_word(who)
                if not who or await notify(client, who, T(who, 'trade_notice_' + kind, **kw)) is None:
                    continue
            elif target == 'room':
                if await update_room(client, tr['id']) is False:
                    continue
            else:
                if await channel_status(tr['order_id'], T(tr['seller'], 'trade_notice_' + kind, id=tr['id'])) is False:
                    continue
            _exec('UPDATE escrow_trade_notices SET sent_at=? WHERE trade_id=? AND kind=? AND target=? AND sent_at IS NULL',
                  (time.time(), tr['id'], kind, target))
        except Exception:
            logging.exception('p2p trade notice failed for #%s', tr['id'])


async def replay_escrow_journal():
    for row in _rows("SELECT payment_id FROM escrow_events WHERE direction='SEND' AND status='COMPLETED' AND conflict=0"):
        try:
            await reconcile_escrow_send(row['payment_id'])
        except Exception:
            logging.exception('p2p journal replay failed for payment %s', row['payment_id'])
    await _deliver_escrow_alerts()
    try:
        await deliver_trade_notices(_bot().client)
    except Exception:
        logging.exception('p2p trade notice replay failed')


def _attribute_lock_receipt(event_id):
    """Exact-amount auto-attribution of an escrow receipt (safety version 2).

    One atomic transaction: validate the journaled event, prove the amount
    matches exactly ONE version>=2 trade in locking with lock_sent=1, then
    claim the transition with a conditional UPDATE (rowcount==1).  Returns
    ('locked', tid) when a trade was credited, ('echo', tid) when the single
    matching trade is already locked by its own verified send (first receipt
    only — resolved quietly), or None for every ambiguous case; None keeps
    the existing hold-and-notify path."""
    with _db_lock:
        db = _connect()
        db.execute('BEGIN IMMEDIATE')
        try:
            ev = db.execute('SELECT * FROM escrow_events WHERE id=?', (event_id,)).fetchone()
            if ev is None or ev['conflict'] or ev['direction'] != 'RECEIVE' \
                    or ev['status'] != 'COMPLETED' or not ev['payment_id']:
                db.commit()
                return None
            try:
                amount = int(str(ev['amount']))
            except (TypeError, ValueError):
                db.commit()
                return None
            if amount <= 0:
                db.commit()
                return None
            pid = ev['payment_id']
            # A payment ID already bound to any send or human decision can
            # never be reused to credit a lock.
            reuse = db.execute('SELECT (SELECT COUNT(*) FROM trades WHERE payout_id=?) '
                               '+ (SELECT COUNT(*) FROM trades WHERE refund_id=?) '
                               '+ (SELECT COUNT(*) FROM escrow_fee_attempts WHERE payment_id=?) '
                               '+ (SELECT COUNT(*) FROM escrow_adjudications WHERE payment_id=?)',
                               (pid, pid, pid, pid)).fetchone()[0]
            if reuse:
                db.commit()
                return None
            # A second completed receipt of the same amount proves nothing;
            # hold it for manual review instead of crediting either.
            dup = db.execute("SELECT COUNT(*) FROM escrow_events WHERE id<>? AND direction='RECEIVE' "
                             "AND amount=? AND status='COMPLETED'", (event_id, ev['amount'])).fetchone()[0]
            if dup:
                db.commit()
                return None
            locking = db.execute('SELECT id FROM trades WHERE stage=? AND COALESCE(lock_sent,0)=1 '
                                 'AND COALESCE(safety_version,0)>=2 AND lock_amount=?',
                                 (ST_LOCKING, amount)).fetchall()
            locked = db.execute('SELECT id FROM trades WHERE stage=? AND COALESCE(escrow_verified,0)=1 '
                                'AND COALESCE(lock_sent,0)=1 AND COALESCE(safety_version,0)>=2 AND lock_amount=?',
                                (ST_LOCKED, amount)).fetchall() if not locking else []
            if len(locking) == 1 and not locked:
                cur = db.execute('UPDATE trades SET stage=?, escrow_verified=1, updated=?, '
                                 'locked_at=COALESCE(locked_at,?), cancel_seller=0, cancel_buyer=0 '
                                 'WHERE id=? AND stage=? AND COALESCE(lock_sent,0)=1 '
                                 'AND COALESCE(safety_version,0)>=2 AND lock_amount=?',
                                 (ST_LOCKED, time.time(), time.time(), locking[0]['id'], ST_LOCKING, amount))
                if cur.rowcount == 1:
                    db.execute('UPDATE escrow_alerts SET sent_at=COALESCE(sent_at,?) WHERE event_id=? '
                               'AND sent_at IS NULL', (time.time(), event_id))
                    tid = locking[0]['id']
                    db.commit()
                    return ('locked', tid)
                db.commit()
                return None
            if len(locking) == 0 and len(locked) == 1:
                # expected counterpart of a lock already verified by the
                # seller's own send result; resolve quietly, no admin alert
                db.execute('UPDATE escrow_alerts SET sent_at=COALESCE(sent_at,?) WHERE event_id=? '
                           'AND sent_at IS NULL', (time.time(), event_id))
                tid = locked[0]['id']
                db.commit()
                return ('echo', tid)
            db.commit()
            return None   # zero or multiple candidates: hold
        except Exception:
            db.rollback()
            raise


async def _attribute_and_announce(event_id):
    """Run receipt attribution; announce an auto-lock like a send-verified lock."""
    try:
        result = _attribute_lock_receipt(event_id)
    except Exception:
        logging.exception('p2p receipt attribution failed')
        return
    if not result:
        return
    kind, tid = result
    tr = get_trade(tid)
    if not tr:
        return
    if kind == 'echo':
        logging.info(f'p2p receipt for trade #{tid} matches its verified lock; resolved quietly')
        return
    await _announce_locked(tr, 'LOCKED (auto-attributed unique lock amount)')
    try:
        await notify(_bot().client, admin_id(),
                     T(admin_id(), 'adm_lock_auto', id=tid, amount=fmt(tr['lock_amount'])))
    except Exception:
        logging.exception('p2p auto-lock admin notice failed')


async def on_escrow_payment(ptype, amount, pid, status, recorded=None):
    """Journal first; receipts are attributed only by exact unique lock amount."""
    event_id, _ = recorded or record_escrow_event(ptype, amount, pid, status)
    if _event_value(ptype) == 'RECEIVE':
        await _attribute_and_announce(event_id)
    await _deliver_escrow_alerts(event_id)
    try:
        await deliver_trade_notices(_bot().client)
    except Exception:
        logging.exception('p2p trade notice delivery failed')
    if _event_value(ptype) == 'SEND':
        await reconcile_escrow_send(pid)


async def startup_scan():
    """One-shot after restart: resolve locks/payouts that landed while down."""
    # Incoming addresses are shared; uncertain seller locks remain held.
    try:
        for tr in _rows('SELECT id FROM trades WHERE stage=? AND COALESCE(safety_version,0)=0', (ST_LOCKING,)):
            await notify(_bot().client, admin_id(),
                         f'⚠️ p2p #{tr["id"]}: legacy lock outcome unknown; held, do not resend; manual investigation required')
        sdk = await escrow_sdk()
        offset, limit = 0, 100
        # Best-effort observations only; this is not a proven stable snapshot.
        until = int(time.time())
        seen_pages = set()
        while True:
            resp = await sdk.list_payments(request=_bot().ListPaymentsRequest(
                to_timestamp=until, offset=offset, limit=limit, sort_ascending=True))
            payments = getattr(resp, 'payments', []) or []
            if not payments:
                break
            page = tuple(getattr(p, 'id', None) for p in payments)
            if page in seen_pages:
                raise RuntimeError('payment pagination repeated; history incomplete')
            seen_pages.add(page)
            for p in payments:
                if _payment_is_sats(p):
                    ev_id, _ = record_escrow_event(str(getattr(p, 'payment_type', '')),
                        getattr(p, 'amount_sats', getattr(p, 'amount', 0)) or 0,
                        getattr(p, 'id', ''), str(getattr(p, 'status', '')))
                    # receipts observed while offline attribute the same way
                    await _attribute_and_announce(ev_id)
            offset += len(payments)
    except Exception as e:
        logging.error(f'p2p startup scan failed: {e}')
        try:
            await notify(_bot().client, admin_id(), '⚠️ P2P payment history scan incomplete; held events require manual investigation.')
        except Exception:
            pass
    # Retry alerts even after failure; observations never authorize settlement.
    await _reconcile_bound_sends()
    await replay_escrow_journal()
    # Done-announcement backfill: every settled-done trade the channel never
    # heard about (failed send, downtime, pre-feature history) posts now,
    # oldest first and gently paced; the row is written only after a
    # successful send, so restarts converge idempotently.
    try:
        for row in _rows(
                'SELECT t.id AS id FROM trades t LEFT JOIN channel_done c ON c.trade_id=t.id '
                'WHERE t.stage=? AND c.trade_id IS NULL ORDER BY t.id ASC', (ST_DONE,)):
            await announce_done_trade(row['id'])
            await asyncio.sleep(2)
    except Exception as e:
        logging.error(f'p2p done backfill failed: {e}')


# ==================== UI renderers ====================

async def _del_pin_note(client, uid, panel_id):
    """Remove the pin service note Telegram posts right after a pin."""
    try:
        from telethon.tl.types import MessageActionPinMessage
        ms = await client.get_messages(uid, ids=list(range(panel_id + 1, panel_id + 5)))
        for m in ms:
            if m and getattr(m, 'action', None) is not None \
                    and isinstance(m.action, MessageActionPinMessage):
                await client.delete_messages(uid, m)
                return
    except Exception:
        pass


async def _strip_panel(client, uid):
    """Delete the previous p2p panel message so the chat stays uncluttered."""
    panel = _last_panel.pop(uid, None)
    if panel:
        try:
            await client.delete_messages(panel[0], panel[1])
        except Exception:
            pass
        await _del_pin_note(client, panel[0], panel[1])


async def _send_panel(client, uid, text, buttons, parse_mode=None):
    await _strip_panel(client, uid)
    kw = {'buttons': buttons}
    if parse_mode:
        kw['parse_mode'] = parse_mode
    msg = await client.send_message(uid, text, **kw)
    _last_panel[uid] = (msg.chat_id, msg.id)
    # pin the trade room so it stays on top in the user's PV
    # (its «pinned» service note is cleaned up when the panel goes away)
    try:
        from telethon.tl.functions.messages import UpdatePinnedMessageRequest
        await client(UpdatePinnedMessageRequest(peer=uid, id=msg.id, silent=True))
    except Exception as e:
        logging.debug(f'p2p pin panel {uid}: {e}')
    return msg


def _btn(label, data):
    from telethon import Button
    return Button.inline(label, data.encode() if isinstance(data, str) else data)


def _url_btn(label, url):
    """A link button: Telegram opens the URL, the bot gets no callback."""
    from telethon import Button
    return Button.url(label, url)



def _dur(uid, secs):
    """A room timer the way one reads it — «۱ ساعت و ۵۳ دقیقه» / '1h 53m',
    minutes alone below the hour. Rounded DOWN: a deadline is never shown
    longer than it really is."""
    h, m = divmod(int(max(0, secs) // 60), 60)
    if h and m:
        return T(uid, 'dur_hm', h=h, m=m)
    if h:
        return T(uid, 'dur_h', h=h)
    return T(uid, 'dur_m', m=m)


def get_stage_timer_text(uid, tr):
    st = tr['stage']
    now = time.time()
    if st == ST_LOCKING:
        start = tr.get('lock_started') or tr.get('created') or now
        rem = LOCK_WAIT_SECS - (now - start)
        if rem > 0:
            m = int(rem // 60)
            s = int(rem % 60)
            return T(uid, 'timer_lock_wait', m=m, s=s)
        else:
            return T(uid, 'timer_lock_expired')
    elif st == ST_LOCKED:
        locked_at = tr.get('locked_at') or tr.get('updated') or tr.get('created') or now
        elapsed = int(now - locked_at)
        rem = FIAT_TIMEOUT_SECS - elapsed
        if rem > 0:
            return T(uid, 'timer_locked', left=_dur(uid, rem))
        else:
            return T(uid, 'timer_locked_over', gone=_dur(uid, elapsed))
    elif st == ST_FIAT:
        fiat_at = tr.get('fiat_at') or tr.get('updated') or now
        elapsed = int(now - fiat_at)
        rem = RELEASE_TIMEOUT_SECS - elapsed
        if rem > 0:
            return T(uid, 'timer_fiat', gone=_dur(uid, elapsed), left=_dur(uid, rem))
        else:
            return T(uid, 'timer_fiat_over', gone=_dur(uid, elapsed))
    return ''


def room_text(uid, tr, stage_note=None):

    fa = lang_of(uid) == 'fa'
    role = T(uid, 'you_are_seller') if uid == tr['seller'] else T(uid, 'you_are_buyer')
    method = f"\n💳 {tr['method']}" if tr.get('method') else ''
    head = T(uid, 'room_head', id=tr['id'], role=role)
    # the counterparty's reputation (owner 2026-11-23): each party sees the
    # other side's star rating / history right under the head, in every stage.
    other = tr['buyer'] if uid == tr['seller'] else tr['seller']
    peer_line = T(uid, 'room_peer_stats', stats=maker_stats_line(uid, other))
    fee_line = (f' (+{fmt(tr["fee"])} {T(uid, "fee_short")})'
                if uid == tr['seller'] else '')
    amount_line = T(uid, 'amount_sats', amount=fmt(tr['sats'])) + fee_line
    deal_line = f'🏷 {tr["price"]}'
    o = (_one('SELECT side, fiat_amount, fiat_code FROM orders WHERE id=?',
              (tr['order_id'],)) if tr.get('order_id') else None)
    if o and o.get('fiat_amount'):
        _fw = fiat_word(uid, o['fiat_code'] or 'IRT')
        deal_line = f'🏷 {int(o["fiat_amount"]):,} {_fw}'
    elif tr.get('rate_used'):
        # sats-based live-rate trade: the STRUCK fiat price (resolved once at
        # take time and stored — the amount the buyer actually pays); premium
        # and source stay on the 📈 rate line below. Rebuilt from stored
        # fields only; the order row is optional (its currency column may
        # be gone).
        _prem = tr.get('premium') or 0
        _val = tr.get('fiat_final')
        if _val is None:
            _val = tr['sats'] / 100_000_000 * tr['rate_used'] * (1 + _prem / 100.0)
        deal_line = _live_price_txt(uid, _val,
                                    ((o['fiat_code'] if o else None) or 'IRT').upper())
    rate_line = ''
    if tr.get('rate_used'):
        fw = 'تومان' if tr['rate_used'] >= 1_000_000 else 'USD'
        _src = 'yadio.io' if fw == 'تومان' else 'bot'
        _p = tr.get('premium')
        _ptag = f' ({_p:+g}%)' if _p else ''
        rate_line = f'\n{T(uid, "rate_line", src=_src, ptag=_ptag)}'
    # FA blank-line rhythm (owner layout rule, like the take-confirmation's
    # {gap}{maker_stats_line}): blank line before the 👤 block — from head's
    # \n\n — and a gap after it in FA so it stands as its own block.
    gap = '\n' if fa else ''
    lines = (
        f'{head}\n\n'
        f'{peer_line}{gap}\n'
        f'{amount_line}\n'
        f'{deal_line}{rate_line}{method}\n\n'
    )
    timer_txt = get_stage_timer_text(uid, tr)
    timer_line = f'{timer_txt}\n\n' if timer_txt else ''
    note = stage_note if stage_note is not None else stage_note_for(uid, tr)
    text = lines + timer_line + note
    if fa:
        text = '\n'.join('\u200f' + ln if ln.strip() else ln
                         for ln in text.split('\n'))
    return text


def deal_parts(uid, tr):
    """(amount, fiat word) the buyer pays on this trade — the room's 🏷 line
    as prose: the order's fiat amount, else the struck live-rate price, else
    the stored price text. The fiat word is '' when that text already carries
    its own unit, so a sentence never says «تومان toman»."""
    o = (_one('SELECT fiat_amount, fiat_code FROM orders WHERE id=?',
              (tr['order_id'],)) if tr.get('order_id') else None)
    code = (o.get('fiat_code') if o else None) or 'IRT'
    if o and o.get('fiat_amount'):
        return f'{int(o["fiat_amount"]):,}', fiat_word(uid, code)
    if tr.get('rate_used'):
        val = tr.get('fiat_final')
        if val is None:
            val = tr['sats'] / 100_000_000 * tr['rate_used'] * (1 + (tr.get('premium') or 0) / 100.0)
        word = (fiat_word(uid, code) if o
                else ('تومان' if tr['rate_used'] >= 1_000_000 else 'USD'))
        return _fmt_fiat_val(val), word
    price = (tr.get('price') or '').strip()
    bare = price.replace(',', '').replace(' ', '').isdigit()
    return price, (fiat_word(uid, code) if bare else '')


def _deal_amount(uid, tr):
    """'{amount} {fiat}' for the templates that name what the buyer pays."""
    amount, fiat = deal_parts(uid, tr)
    return f'{amount} {fiat}'.strip()


def stage_note_for(uid, tr):
    st = tr['stage']
    if st == ST_LOCKING:
        if tr.get('lock_sent') or not tr.get('safety_version'):
            return T(uid, 'lock_held')
        la = lock_amount_of(tr)
        if la is not None and uid == tr['seller'] and int(tr.get('safety_version') or 0) >= 2:
            return T(uid, 'st_locking') + '\n' + T(
                uid, 'lock_amount_note', amt=fmt(la), amt_main=fmt(tr['sats']),
                fee=fmt(tr['fee']), uniq=fmt(la - tr['sats'] - tr['fee']))
        return T(uid, 'st_locking')
    if st == ST_LOCKED:
        if uid != tr['buyer']:
            return T(uid, 'st_locked') + '\n' + T(uid, 'locked_seller')
        # the payment method is optional since the short wizard: without one
        # the buyer has to ask the seller for it instead of reading it above
        line = 'locked_buyer' if tr.get('method') else 'locked_buyer_nomethod'
        return T(uid, 'st_locked') + '\n' + T(uid, line, amount=_deal_amount(uid, tr))
    if st == ST_FIAT:
        if uid != tr['seller']:
            return T(uid, 'st_fiat') + '\n' + T(uid, 'st_fiat_buyer')
        return T(uid, 'st_fiat') + '\n' + T(uid, 'fiat_seller', amount=_deal_amount(uid, tr))
    if st == ST_PAYOUT:
        return T(uid, 'st_payout')
    if st == ST_REFUND:
        return T(uid, 'st_refunding')
    if st == ST_INVALIDATED:
        return T(uid, 'trade_notice_invalidated', id=tr['id'])
    if st == ST_DONE:
        return T(uid, 'st_done')
    if st == ST_REFUNDED:
        return T(uid, 'st_refunded')
    if st == ST_DISPUTED:
        return T(uid, 'dispute_open')
    if st == ST_CANCELED:
        return T(uid, 'st_canceled')
    return ''


def room_buttons(uid, tr, confirm=None):
    """One contextual action per moment + cancel/dispute. confirm = pending two-tap."""
    st = tr['stage']
    rows = []
    if confirm == 'lock' and uid == tr['seller']:
        rows.append([_btn(T(uid, 'lock_yes',
                             amt=fmt(lock_amount_of(tr) or (tr['sats'] + tr['fee']))),
                          f'p2p:lockgo:{tr["id"]}'),
                     _btn('«', f'p2p:room:{tr["id"]}')])
    elif confirm == 'fiat' and uid == tr['buyer']:
        rows.append([_btn(T(uid, 'fiat_yes'), f'p2p:fiatgo:{tr["id"]}'),
                     _btn('«', f'p2p:room:{tr["id"]}')])
    elif confirm == 'rel' and uid == tr['seller']:
        rows.append([_btn(T(uid, 'rel_yes'), f'p2p:relgo:{tr["id"]}'),
                     _btn('«', f'p2p:room:{tr["id"]}')])
    elif confirm == 'cx':
        rows.append([_btn(T(uid, 'cx_yes'), f'p2p:cxgo:{tr["id"]}'),
                     _btn('«', f'p2p:room:{tr["id"]}')])
    elif confirm == 'dispute':
        rows.append([_btn(T(uid, 'dispute_yes'), f'p2p:dspgo:{tr["id"]}'),
                     _btn('«', f'p2p:room:{tr["id"]}')])
    else:
        if st == ST_LOCKING and uid == tr['seller']:
            rows.append([_btn(T(uid, 'lock_btn'), f'p2p:lock:{tr["id"]}')])
        elif st == ST_LOCKED and uid == tr['buyer']:
            rows.append([_btn(T(uid, 'fiat_btn'), f'p2p:fiat:{tr["id"]}')])
        elif st == ST_FIAT and uid == tr['seller']:
            rows.append([_btn(T(uid, 'rel_btn'), f'p2p:rel:{tr["id"]}')])
        if st in (ST_LOCKING, ST_LOCKED, ST_FIAT, ST_PAYOUT, ST_REFUND, ST_DONE, ST_REFUNDED):
            if tr.get('chat_open'):
                rows.append([_btn(T(uid, 'chat_off_btn'), f'p2p:chat:{tr["id"]}')])
            else:
                rows.append([_btn(T(uid, 'chat_btn'), f'p2p:chat:{tr["id"]}')])
        if st in (ST_DONE, ST_REFUNDED) and not _room_shut(tr):
            # settled: offer to close the trade window (both sides at once,
            # one-way — _cb_close)
            rows.append([_btn(T(uid, 'room_close'), f'p2p:close:{tr["id"]}')])
        # «مشکل دارم» from the lock on (incl. payout/refund). While the trade
        # still waits for the lock nothing is in the bot's hands: there is
        # nothing to report yet, and a seller who stalls is cancelled, not
        # reported (open_dispute refuses that stage anyway).
        if st == ST_LOCKING:
            rows.append([_btn(T(uid, 'cx_btn'), f'p2p:cx:{tr["id"]}')])
        elif st in (ST_LOCKED, ST_FIAT):
            rows.append([_btn(T(uid, 'cx_btn'), f'p2p:cx:{tr["id"]}'),
                         _btn(T(uid, 'dispute_btn'), f'p2p:dsp:{tr["id"]}')])
        elif st in (ST_PAYOUT, ST_REFUND):
            rows.append([_btn(T(uid, 'dispute_btn'), f'p2p:dsp:{tr["id"]}')])
    if st == ST_DISPUTED and not confirm:
        rows.append([_btn(T(uid, 'dispute_btn'), f'p2p:dsp:{tr["id"]}')])
    rows.append([_btn(T(uid, 'back_p2p'), 'p2p:home')])
    return rows


async def update_room(client, tid, note=None, buttons=True):
    """Refresh BOTH parties' live room messages."""
    tr = get_trade(tid)
    if not tr:
        return
    panels = json.loads(tr.get('panels') or '{}')
    delivered = True
    for uid_s, chat_msg in panels.items():
        uid = int(uid_s)
        chat_id, msg_id = chat_msg
        try:
            await client.edit_message(
                chat_id, msg_id, room_text(uid, tr, note),
                buttons=room_buttons(uid, tr) if buttons else None)
        except Exception as e:
            delivered = False
            logging.debug(f'p2p room edit {uid}: {e}')
    return delivered


async def channel_status(oid, status_line, delete=False):
    """Edit the channel listing with a status line; delete=True removes it."""
    try:
        o = get_order(oid)
        if not o or not o.get('channel_msg') or not P2P_LIST_CHANNEL:
            return True
        b = _bot()
        if delete:
            await b.client.delete_messages(P2P_LIST_CHANNEL, o['channel_msg'])
            _exec('UPDATE orders SET channel_msg=NULL WHERE id=?', (oid,))
            return True
        card = await order_card(0, o)
        await b.client.edit_message(P2P_LIST_CHANNEL, o['channel_msg'],
                                    f'{status_line}\n\n{card}',
                                    buttons=None, parse_mode='html')
        return True
    except Exception as e:
        logging.debug(f'p2p channel status {oid}: {e}')
        return False


async def channel_repost(oid):
    """Post the order card to the listing channel again (timeout put it
    back on the market) and remember the new post id."""
    try:
        o = get_order(oid)
        if not o or o.get('status') != 'open' or not P2P_LIST_CHANNEL:
            return
        b = _bot()
        card = await order_card(o['maker'], o)
        card = '\n'.join(l for l in card.split('\n')
                         if 'مال خودته' not in l and 'own order' not in l.lower())
        if o['side'] == 'sell':
            label = T(o['maker'], 'take_sell_order')
        else:
            label = T(o['maker'], 'take_buy_order')
        url = f'https://t.me/Zap_lnBot?start=p2p_{oid}'
        from telethon import Button as _BU
        btn = [[_BU.url(label, url)]]
        post = await b.client.send_message(P2P_LIST_CHANNEL, card, buttons=btn,
                                           parse_mode='html')
        _exec('UPDATE orders SET channel_msg=? WHERE id=?', (post.id, oid))
    except Exception as e:
        logging.warning(f'p2p channel repost failed #{oid}: {e}')


_done_tasks = set()   # strong refs: a scheduled announcement is never GC'd mid-flight
_done_claim = set()   # in-process per-tid claim: a live settlement task and the
                      # boot backfill must never both send the same tid


def _done_announce_text(tr):
    """Public success announcement for a settled trade. The fiat amount
    comes from stored evidence ONLY (fiat_final, else the rate_used
    recompute, else the order's fixed fiat amount) — never a live fetch and
    never a guessed parse of the free-text price. Unresolvable amounts
    render the no-amount line instead of a wrong number. The unit word is
    the trade's dynamic currency (تومان fallback), like every other card."""
    o = get_order(tr['order_id']) if tr.get('order_id') else None
    lang_uid = (o['maker'] if o else None) or tr['seller']
    val = code = None
    if tr.get('fiat_final'):
        val = tr['fiat_final']
        code = o['fiat_code'] if o else None
    elif tr.get('rate_used'):
        val = tr['sats'] / 100_000_000 * tr['rate_used'] * (1 + (tr.get('premium') or 0) / 100.0)
        code = o['fiat_code'] if o else None
    elif o and o.get('fiat_amount'):
        val, code = o['fiat_amount'], o['fiat_code']
    if val:
        unit = fiat_word(lang_uid, code or 'IRT')
        return T(lang_uid, 'done_channel', tid=tr['id'], sats=fmt(tr['sats']),
                 fiat=_fmt_fiat_val(val), unit=unit)
    return T(lang_uid, 'done_channel_noamt', sats=fmt(tr['sats']))


async def announce_done_trade(tid, mark_order=True):
    """Post the success announcement once; the channel_done row is written
    ONLY after a successful send, so a failed post stays rowless and the
    boot sweep retries it on the next restart. The in-process claim keeps a
    live settlement task and the boot backfill from double-sending."""
    tr = get_trade(tid)
    if not tr or tr['stage'] != ST_DONE or tid in _done_claim:
        return
    if not P2P_LIST_CHANNEL:   # announcements disabled
        return
    if _one('SELECT 1 FROM channel_done WHERE trade_id=?', (tid,)):
        return
    _done_claim.add(tid)
    try:
        try:
            b = _bot()
            await b.client.send_message(P2P_LIST_CHANNEL, _done_announce_text(tr))
        except Exception as e:
            logging.warning(f'p2p done announce failed #{tid}: {e}')
            return
        _exec('INSERT OR IGNORE INTO channel_done (trade_id, posted_at) VALUES (?,?)',
              (tid, time.time()))
        if mark_order:
            await channel_status(tr['order_id'], T(tr['seller'], 'done_channel_mark'))
    finally:
        _done_claim.discard(tid)


def schedule_done_announce(tid):
    """Fire-and-forget wrapper used by the settlement paths."""
    try:
        task = asyncio.get_event_loop().create_task(announce_done_trade(tid))
        _done_tasks.add(task)
        task.add_done_callback(_done_tasks.discard)
    except Exception:
        logging.exception('p2p done announce scheduling failed for trade %s', tid)


async def audit(client, tid, event, extra=''):
    """Append-only trade/order audit line to the bot's backup channel.
    tid=0 → order-level event (details then come via `extra`).
    Sent as HTML: every interpoland that can carry user text (`event`
    labels built from ids, dispute/ban reasons in `extra`, the price) goes
    through _h() — a bare `<` used to make Telegram reject the whole line
    and the audit entry was lost (only a warning in the log)."""
    try:
        b = _bot()
        tr = get_trade(tid) if tid else None
        ts = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        ev, ex = _h(str(event)), (_h(str(extra)) if extra else '')
        if tr:
            text = (f'🤝 P2P #{tid} · {ev}\n'
                    f'💰 {tr["sats"]}+{tr["fee"]}s · 🏷 {_h(str(tr["price"]))}\n'
                    f'👤 buyer {user_link(tr["buyer"])} · seller {user_link(tr["seller"])}\n'
                    f'📌 stage: {tr["stage"]}\n'
                    f'🕒 {ts}{chr(10) + ex if ex else ""}')
        else:
            text = f'🤝 P2P · {ev}\n🕒 {ts}{chr(10) + ex if ex else ""}'
        # The service env does not export BACKUP_CHANNEL_ID (the bot modules
        # hardcode it); falling back to the running module's constant keeps
        # audit aimed at the same channel the bot's own backup writes to.
        channel = int(os.getenv('BACKUP_CHANNEL_ID', '0') or 0)
        if not channel:
            channel = int(getattr(b, 'BACKUP_CHANNEL_ID', 0) or 0)
        if not channel:
            logging.warning(f'p2p audit skipped #{tid}: no backup channel configured')
            return
        await b.client.send_message(channel, text, parse_mode='html')
    except Exception as e:
        logging.warning(f'p2p audit failed #{tid}: {e}')


async def notify(client, uid, text, buttons=None):
    try:
        return await client.send_message(uid, text, buttons=buttons)
    except Exception as e:
        logging.error(f'p2p notify {uid}: {e}')
        return None


async def reply_to_room(client, tid, uid, text, buttons=None):
    """Reply to a party's live room message so the notice lands in context."""
    tr = get_trade(tid)
    if not tr:
        return await notify(client, uid, text, buttons)
    panels = json.loads(tr.get('panels') or '{}')
    panel = panels.get(str(uid))
    if panel:
        try:
            return await client.send_message(uid, text, reply_to=panel[1],
                                             buttons=buttons)
        except Exception as e:
            logging.debug(f'p2p reply-to-room {uid}: {e}')
    return await notify(client, uid, text, buttons)


# ==================== market / orders UI ====================

def market_orders(filt):
    if filt in ('sell', 'buy'):
        return _rows("SELECT * FROM orders WHERE status='open' AND side=? ORDER BY id DESC", (filt,))
    return _rows("SELECT * FROM orders WHERE status='open' ORDER BY id DESC")


async def bot_fiat_rate_for(code):
    """Rate for a SPECIFIC fiat code (fiat per 1 BTC). Used at take time so
    the rate always matches the ORDER's currency, not the taker's settings —
    a toman order resolved with a taker's USD rate once minted 12.5B sats."""
    try:
        b = _bot()
        rates = await b.get_fiat_rates()
        code = (code or 'IRT').upper()
        rate = rates.get(code)
        if not rate and code == 'IRR':
            rate = rates.get('IRT')
        if rate and rate > 0:
            return float(rate), code
    except Exception as e:
        logging.warning(f'p2p bot_fiat_rate_for failed: {e}')
    return None, None


async def bot_fiat_rate(uid):
    """Rate for the USER'S SAVED fiat currency (settings) — fiat per 1 BTC.
    Falls back IRT → USD. None if unavailable."""
    try:
        b = _bot()
        rates = await b.get_fiat_rates()
        try:
            fiat = b.get_user_fiat(uid) or 'USD'
        except Exception:
            fiat = 'USD'
        rate = rates.get(fiat) or rates.get('IRT') or rates.get('IRR') or rates.get('USD')
        if rate and rate > 0:
            # rates dict is FIAT-per-1-BTC (e.g. IRT=22e9) — use as-is
            return float(rate), fiat
    except Exception as e:
        logging.warning(f'p2p bot_fiat_rate failed: {e}')
    return None, None


def fiat_word(uid, fiat):
    """User-facing name of the currency."""
    return 'تومان' if (fiat or '').upper() in ('IRT', 'IRR') else (fiat or 'USD')


def fixed_price_line(uid, price_text, code):
    """The 🏷 line of a fixed-price card (order card and review card): the
    stored price text, or «—» when there is none. The fiat word follows the
    price only while the stored price is a bare number: fiat-amount orders
    and older free-text orders store «5,000,000 تومان» as their price text,
    and the unit must not be printed twice («تومان تومان»)."""
    text = str(price_text or '').strip()
    if not text:
        return T(uid, 'fixed_price_line', price='—', fiat='').strip()
    bare = text.replace(',', '').replace(' ', '').isdigit()
    return T(uid, 'fixed_price_line', price=_h(text),
             fiat=fiat_word(uid, code) if bare else '').strip()


def float_sats(fiat_amount, premium, rate):
    """sats for a floating order at take time. fiat_amount in Toman,
    premium percent (-… to +…), rate = fiat per 1 BTC."""
    if not rate or rate <= 0:
        return None
    eff = rate * (1 + (premium or 0) / 100.0)
    return int((fiat_amount / eff) * 100_000_000)


def _is_sats_float(o):
    """A live-rate order quoted in sats: the sats are fixed and the fiat
    price follows the market rate (the card that used to say only
    «نرخ لحظه‌ای · 75,000 ساتوشی» with no number)."""
    return bool(o) and o.get('price_mode') == 'float' and not o.get('fiat_amount')


def _fmt_fiat_val(v):
    """Fiat display: thousand-separated, integer style ≥1000, 2dp below."""
    v = round(float(v), 2)
    return f'{int(round(v)):,}' if abs(v) >= 1000 else f'{v:,.2f}'


def _live_price_txt(uid, fiat_val, code):
    """Format the live-price line from an already-resolved fiat value:
    label on its own line, then flag + amount + currency code — the same
    flag map the 💵 amount line uses (FIAT_FLAGS)."""
    code = (code or 'USD').upper()
    return T(uid, 'live_price_line', fiat=_fmt_fiat_val(fiat_val), code=code,
             flag=FIAT_FLAGS.get(code, '💱'))


def order_fiat_code(o):
    """The currency an ORDER is listed in — the one its live price is computed
    and shown in, whoever reads the card (legacy rows without a code are toman)."""
    return ((o.get('fiat_code') if o else None) or 'IRT').upper()


async def live_price_line(uid, sats, premium, list_code, fallback=None):
    """The price line of a live-rate ORDER («📈 yadio.io (+1%) · 🏷 🇮🇷 494,122,704 IRT»)
    — the actual fiat value of the sats, computed at RENDER time (never a cached
    figure) in the LISTING's currency (``list_code`` = the order's fiat code),
    carrying the FULL rate spec: source word + signed premium tag + the value on
    one line (owner 2026-11: a listing must never hide where the rate came from).
    Stage C2: the listing currency is the ONLY input. An IRT order used to show
    «🇺🇸 0.01 USD» to a reader whose saved trade currency was USD, because the
    in-bot cards resolved bot_fiat_rate(uid) — no render site may fall back to
    the viewer's currency any more, so ``list_code`` is required. The trade
    room is the one place that does not come through here: it shows the STRUCK
    price from the stored fields (_live_price_txt).
    A failed rate fetch renders a clean no-number line — or ``fallback``
    (the stored price line) when the caller has evidence to show instead."""
    rate, code = await bot_fiat_rate_for(list_code)
    if not rate or rate <= 0 or not code:
        return fallback if fallback is not None else T(uid, 'live_price_norate', sats=fmt(sats))
    prem = premium or 0
    val = sats / 100_000_000 * rate * (1 + prem / 100.0)
    # yadio-backed codes (IRT/IRR) name the source, other codes get the
    # bot-rate word; the premium keeps its sign, embedded with LRM only (no
    # ZWNJ) so it survives the RTL line intact
    src = (T(uid, 'rate_src_yadio') if code in ('IRT', 'IRR')
           else T(uid, 'float_tag'))
    ptag = f' (\u200e{prem:+g}%)' if prem else ''
    return T(uid, 'channel_rate_line', src=src, ptag=ptag,
             flag=FIAT_FLAGS.get(code, '💱'), fiat=_fmt_fiat_val(val),
             code=code)


async def _take_confirm_text(uid, o):
    """Shared take-confirmation card (inline Take button + channel deep
    link): sats-based live-rate orders show the computed fiat price in the
    ORDER's currency (order_fiat_code) with its rate source, everything else
    keeps the stored price line. A failed rate fetch falls back to the STORED
    price line — never a wrong number, never a blank.
    FA puts each label on its own line with the value below (owner
    2026-11-20): blank line after the side header and before the 👤 line."""
    fa = lang_of(uid) == 'fa'
    gap = '\n' if fa else ''
    method = f'\n💳 {T(uid, "method_l")}: {o["method"]}' if o.get('method') else ''
    stored = label_val(uid, 'price_l', o['price'])
    price = (await live_price_line(uid, o['sats'], o.get('premium'),
                                   list_code=order_fiat_code(o), fallback=stored)
             if _is_sats_float(o) else stored)
    amount = label_val(uid, 'amount_l', f'{fmt(o["sats"])} {sats_word(uid)}')
    return (f'{T(uid, "take_confirm")}\n\n'
            f'{side_word(uid, o["side"])}{gap}\n'
            f'{amount}\n'
            f'{price}{method}\n'
            f'{gap}{maker_stats_line(uid, o["maker"])}')


def rating_stats(uid):
    """(avg_stars, count) from unique trades only; (None, 0) if none."""
    rows = _rows('SELECT AVG(stars) AS a, COUNT(*) AS c FROM ratings WHERE ratee=?', (uid,))
    if not rows or not rows[0]['c']:
        return None, 0
    return round(rows[0]['a'] or 0, 1), rows[0]['c']


async def save_rating(client, rater, ratee, tid, stars):
    """Store one rating per (trade, rater). Returns False if duplicate."""
    exists = _one('SELECT id FROM ratings WHERE trade_id=? AND rater=?', (tid, rater))
    if exists:
        return False
    _exec('INSERT INTO ratings (trade_id, rater, ratee, stars, at) VALUES (?,?,?,?,?)',
          (tid, rater, ratee, stars, time.time()))
    # the prompt's location stays: the close row it shows now has to be
    # editable away when the room shuts (_cb_close)
    loc = _rate_msgs.get((tid, rater))
    if loc:
        try:
            tg = getattr(client, 'client', client)   # bot wrapper → telethon
            # silent confirm: edit the ask-message only — no new message. The
            # close-room button appears now: it follows the rating, it never
            # sits beside the ask (stage C2 item 6)
            await tg.edit_message(loc[0], loc[1], T(rater, 'rate_saved'),
                                  buttons=_after_rate_rows(tid, rater, get_trade(tid)))
            return True
        except Exception as e:
            logging.debug(f'p2p rate edit {rater}: {e}')
    return True


def maker_stats(maker_id):
    """Completed trades of a user (the history behind an unrated reputation)."""
    done = _one("SELECT COUNT(*) AS c FROM trades WHERE (buyer=? OR seller=?) "
                "AND stage='done'", (maker_id, maker_id))
    return done['c'] if done else 0


FIAT_FLAGS = {'IRT': '🇮🇷', 'IRR': '🇮🇷', 'USD': '🇺🇸', 'EUR': '🇪🇺',
              'TRY': '🇹🇷', 'AED': '🇦🇪', 'GBP': '🇬🇧', 'RUB': '🇷🇺'}


async def order_card(uid, o, pos=None, total=None):
    """Order card (market browse, publish echo, channel listing). Sats-based
    live-rate orders price the sats in fiat at RENDER time so the reader
    always sees the actual number — in the LISTING's currency (stage C2: never
    the viewer's saved currency), with the full rate spec (source + premium +
    value) on the price line, in the channel and in the bot alike."""
    fa = lang_of(uid) == 'fa'
    is_float = o.get('price_mode') == 'float'
    prem = o.get('premium') or 0
    code = order_fiat_code(o)
    fw = fiat_word(uid, code)
    flag = FIAT_FLAGS.get(code, '💱')
    src_name = 'yadio.io' if code in ('IRT', 'IRR') else 'bot'

    # headline: «💸 فروش ساتوشی» / «🛒 خرید ساتوشی»
    if o['side'] == 'sell':
        side = T(uid, 'card_sell')
    else:
        side = T(uid, 'card_buy')

    prem_tag = f' {prem:+g}%' if prem else ''
    if is_float and o.get('fiat_amount'):
        # fiat-based: fiat amount fixed; sats at market rate
        amount = T(uid, 'amount_fiat', amount=f'{int(o["fiat_amount"]):,}',
                   fiat=fw, flag=flag).strip()
        price = T(uid, 'rate_market', src_name=src_name, prem_tag=prem_tag)
    elif is_float:
        # sats-based: sats exact; price the sats in fiat at the live rate
        amount = T(uid, 'amount_sats', amount=fmt(o["sats"]))
        price = await live_price_line(uid, o['sats'], prem, list_code=code)
    else:
        amount = T(uid, 'amount_sats', amount=fmt(o["sats"]))
        price = fixed_price_line(uid, o["price"], code)

    method = f'\n{T(uid, "method_l")}: {_h(str(o["method"]))}' if o.get('method') else ''
    stats = f'\n{maker_stats_line(uid, o["maker"])}'
    own = f'\n{T(uid, "card_own")}' if o['maker'] == uid else ''
    page = f'  ·  {pos + 1}/{total}' if pos is not None else ''
    head = f'📢 {T(uid, "market")}{page}'

    card = (f'{head}\n'
            f'━━━━━━━━━━━━━━\n'
            f'{side}\n'
            f'{amount}\n'
            f'{price}{method}\n'
            f'━━━━━━━━━━━━━━{stats}{own}')
    if fa:
        # force RTL rendering line by line
        card = '\n'.join('\u200f' + ln if ln.strip() else ln
                         for ln in card.split('\n'))
    return card


def maker_stats_line(uid, maker_id):
    """A user's reputation line, short (owner, stage C2): rated → ⭐ avg (n
    trades); traded but unrated → n successful trades; never traded → New
    user. The unrated line used to be a sentence with the days since the
    first order («کاربر در 0 روز 0 معامله موفق داشته») — dropped."""
    avg, n = rating_stats(maker_id)
    if n:
        return f'⭐ {avg} ({n} {T(uid, "stats_word")})'
    trades = maker_stats(maker_id)
    return T(uid, 'stats_hist', trades=trades) if trades else T(uid, 'stats_new')


async def channel_link(client):
    """Join link of the public orders channel, for the «کانال سفارش‌ها» button
    (stage C2 item 7, stage C4). Never raises, never asks Telegram.

    P2P_CHANNEL_LINK in the process environment wins (the owner's override,
    read live). Else the module constant P2P_CHANNEL_LINK — the canonical
    invite link the owner supplied. `client` is unused: the entity lookup and
    the private t.me/c fallback are gone; the signature stays so the home and
    market callers keep their `await channel_link(client)`.
    """
    raw = (os.getenv('P2P_CHANNEL_LINK') or '').strip()
    if raw:
        if raw.startswith('@'):
            raw = f't.me/{raw[1:]}'
        return raw if '://' in raw else f'https://{raw}'
    return P2P_CHANNEL_LINK


def market_buttons(uid, orders, idx, filt, link=None):
    is_own = bool(orders) and orders[idx]['maker'] == uid
    rows = []
    if orders:
        if is_own:
            # own open listing: the maker closes it here (taking own order is refused)
            rows.append([_btn(T(uid, 'close_ord_btn'), f'p2p:closeord:{orders[idx]["id"]}')])
        else:
            rows.append([_btn(T(uid, 'take'), f'p2p:take:{orders[idx]["id"]}')])
    flabels = [(T(uid, 'mf_all'), 'all'), (T(uid, 'mf_sell'), 'sell'), (T(uid, 'mf_buy'), 'buy')]
    rows.append([_btn(f'« {t} »' if f == filt else t, f'p2p:mf:{f}') for t, f in flabels])
    if len(orders) > 1:
        rows.append([_btn('⬅️', f'p2p:mprev:{idx}:{filt}'),
                     _btn('➡️', f'p2p:mnext:{idx}:{filt}')])
    if link:
        # the public list this order also sits in (stage C2 item 7)
        rows.append([_url_btn(T(uid, 'orders_channel'), link)])
    rows.append([_btn(T(uid, 'back_p2p'), 'p2p:home')])
    return rows


async def show_market(client, uid, filt='all', idx=0, edit_event=None, uid_view=None):
    """Market carousel. filt='mine' shows only the user's own open orders."""
    if filt == 'mine':
        orders = _rows("SELECT * FROM orders WHERE status='open' AND maker=? ORDER BY id DESC", (uid,))
    else:
        orders = market_orders(filt)
    link = await channel_link(client)
    if not orders:
        text = f'🌐 {T(uid, "market")}\n\n{T(uid, "order_none")}'
        buttons = [[_btn(T(uid, 'new_order'), 'p2p:new')],
                   [_url_btn(T(uid, 'orders_channel'), link)],
                   [_btn(T(uid, 'back_p2p'), 'p2p:home')]]
    else:
        idx = max(0, min(idx, len(orders) - 1))
        text = await order_card(uid, orders[idx], idx, len(orders))
        buttons = market_buttons(uid, orders, idx, filt, link)
    if edit_event is not None:
        await edit_event.edit(text, buttons=buttons)
    else:
        await _send_panel(client, uid, text, buttons)


# ==================== wizard ====================

def _prem_buttons(uid):
    """Preset premium/discount picker for the order wizard."""
    row1 = [_btn('-2%', 'p2p:prem:-2'), _btn('-1%', 'p2p:prem:-1'), _btn('0%', 'p2p:prem:0')]
    row2 = [_btn('+1%', 'p2p:prem:1'), _btn('+2%', 'p2p:prem:2'), _btn('+3%', 'p2p:prem:3')]
    custom = _btn(T(uid, 'prem_custom'), 'p2p:prem:custom')
    return [row1, row2, [custom]]


async def _wiz_premium_done(client, uid, prem):
    """Shared tail of the wizard premium step (button or typed).
    Returns the optional fixed_resolved notice, or None when the live rate
    is unavailable (wizard stays on the premium step to retry)."""
    w = _wiz.get(uid) or {}
    w['premium'] = prem
    if w.get('price_mode') == 'float':
        w['step'] = 'review'
        _wiz[uid] = w
        return ''   # rate is read at take time
    if w.get('unit') == 'sats' or not w.get('fiat_amount'):
        w['step'] = 'review'
        _wiz[uid] = w
        return ''
    # toman+fixed: resolve sats NOW from rate + premium
    rate, rate_fiat = await bot_fiat_rate(uid)
    if _wiz.get(uid) is not w:
        return None
    if not rate:
        _wiz[uid] = w
        return None   # step stays 'premium' so the retry lands here again
    w['step'] = 'review'
    w['fiat_code'] = rate_fiat
    w['sats'] = float_sats(w['fiat_amount'], prem, rate)
    w['fee'] = fee_for(w['sats'])
    _wiz[uid] = w
    return T(uid, 'fixed_resolved',
             sats=fmt(w['sats']), fiat=f'{int(w["fiat_amount"]):,}',
             prem=(f'+{prem:g}' if prem >= 0 else f'{prem:g}'))


def _wiz_fiat_word(uid):
    """Fiat word on the wizard's buttons and prompts: the user's SAVED trade
    currency — no rate lookup just to print a word."""
    try:
        return fiat_word(uid, _bot().get_user_fiat(uid))
    except Exception:
        return fiat_word(uid, None)


def _wiz_fiat_code(uid):
    """Currency CODE a sats-side draft takes at its fixed-price step: the
    user's SAVED trade currency — the one the number he is about to type is
    in. (The fiat-side steps take theirs from the rate lookup.)"""
    try:
        return (_bot().get_user_fiat(uid) or 'IRT').upper()
    except Exception:
        return 'IRT'


def _wiz_verb(uid, side):
    return T(uid, 'verb_sell') if side == 'sell' else T(uid, 'verb_buy')


def _wiz_pmode_buttons(uid):
    """Price-method screen: fixed / live rate as is / live rate + a percent.
    `p2p:pmode:float` (the percent picker) keeps its payload bytes; the
    no-percent choice is the newer `p2p:pmode:market`."""
    return [[_btn(T(uid, 'price_fixed'), 'p2p:pmode:fixed')],
            [_btn(T(uid, 'price_float'), 'p2p:pmode:market')],
            [_btn(T(uid, 'price_float_pct'), 'p2p:pmode:float')],
            [_btn(T(uid, 'cancel'), 'p2p:wcancel')]]


def _wiz_cancel_row(uid):
    """The one way out of every typed wizard prompt."""
    return [[_btn(T(uid, 'cancel'), 'p2p:wcancel')]]


async def _wiz_ask_amount(event, uid, w):
    """Amount prompt of a fresh draft — in sats, or in the user's fiat when
    he picked a fiat button (side and unit were chosen together)."""
    fiat_unit = w.get('unit') == 'toman'
    w['step'] = 'fiat_amount' if fiat_unit else 'amount'
    w['_ts'] = time.time()
    _wiz[uid] = w
    if fiat_unit:
        text = T(uid, 'wiz_fiat_amount', fiat=_wiz_fiat_word(uid),
                 verb=_wiz_verb(uid, w.get('side')))
    else:
        text = T(uid, 'wiz_amount', verb=_wiz_verb(uid, w.get('side')))
    await event.edit(text, buttons=_wiz_cancel_row(uid))


async def wiz_start(client, uid, edit_event=None):
    # one screen for side + unit; the order TTL defaults to 24h and is
    # changed on the review card (there is no TTL screen any more)
    _wiz[uid] = {'step': 'side', 'ttl_secs': ORDER_TTLS[1][2], '_ts': time.time()}
    fw = _wiz_fiat_word(uid)
    text = T(uid, 'wiz_what')
    buttons = [[_btn(T(uid, 'side_sell_sats'), 'p2p:side:sell'),
                _btn(T(uid, 'side_buy_sats'), 'p2p:side:buy')],
               [_btn(T(uid, 'side_sell_fiat', fiat=fw), 'p2p:side:sell:toman'),
                _btn(T(uid, 'side_buy_fiat', fiat=fw), 'p2p:side:buy:toman')],
               [_btn(T(uid, 'cancel'), 'p2p:wcancel')]]
    if edit_event is not None:
        await edit_event.edit(text, buttons=buttons)
    else:
        await _send_panel(client, uid, text, buttons)


async def wiz_text(client, event, uid, text):
    """Returns True when the step consumed the text."""
    w = _wiz.get(uid)
    if not w:
        return False
    w['_ts'] = time.time()
    _wiz[uid] = w
    step = w.get('step')
    if step == 'fiat_amount' and (w.get('unit') == 'toman' and not w.get('sats')):
        # sell-by-toman first step: store the toman amount, resolve sats from rate
        try:
            amt = float(text.replace(',', '').strip())
            if amt <= 0:
                raise ValueError
        except Exception:
            _r, _f = await bot_fiat_rate(uid)
            _fw = fiat_word(uid, _f)
            await event.respond(T(uid, 'wiz_bad_fiat', fiat=_fw))
            return True
        w['fiat_amount'] = amt
        _wiz[uid] = w
        rate, rate_fiat = await bot_fiat_rate(uid)
        if _wiz.get(uid) is not w:
            return True
        if not rate:
            await event.respond(T(uid, 'float_no_rate'))
            return True
        w['fiat_code'] = rate_fiat
        w['sats'] = float_sats(amt, 0, rate)
        w['fee'] = fee_for(w['sats'])
        w['step'] = 'pmode'
        _wiz[uid] = w
        await event.respond(T(uid, 'price_mode'), buttons=_wiz_pmode_buttons(uid))
        return True
    if step == 'amount':
        n = parse_sats(text)
        if not n:
            await event.respond(T(uid, 'wiz_bad_amount'))
            return True
        w['sats'] = n
        w['fee'] = fee_for(n)
        w['step'] = 'pmode'
        _wiz[uid] = w
        await event.respond(T(uid, 'price_mode'), buttons=_wiz_pmode_buttons(uid))
        return True
    if step == 'sats_price':
        n = parse_sats(text)
        if not n:
            await event.respond(T(uid, 'wiz_bad_sats'))
            return True
        w['sats'] = n
        w['fee'] = fee_for(n)
        _wiz[uid] = w
        await wiz_review(client, event, uid)
        return True
    if step == 'price':
        # digits only (Persian digits and separators accepted). The number is
        # stored WITH its currency word, like a fiat-amount order: the trade
        # window and the admin panels print the stored text as it is.
        n = parse_sats(text)
        if not n:
            await event.respond(T(uid, 'wiz_bad_price'))
            return True
        w['price'] = f'{n:,} {fiat_word(uid, w.get("fiat_code") or "IRT")}'
        w['price_mode'] = 'fixed'
        _wiz[uid] = w
        await wiz_review(client, event, uid)
        return True
    if step == 'fiat_amount':
        try:
            amt = float(text.replace(',', '').strip())
            if amt <= 0:
                raise ValueError
        except Exception:
            await event.respond(T(uid, 'wiz_bad_fiat', fiat=_wiz_fiat_word(uid)))
            return True
        w['fiat_amount'] = amt
        w['step'] = 'premium'
        _wiz[uid] = w
        await event.respond(T(uid, 'wiz_premium'), buttons=_prem_buttons(uid))
        return True
    if step == 'premium':
        try:
            prem = float(text.replace('%', '').strip())
        except Exception:
            await event.respond(T(uid, 'wiz_bad_premium'))
            return True
        notice = await _wiz_premium_done(client, uid, prem)
        if notice is None:
            await event.respond(T(uid, 'float_no_rate'))
            return True
        await wiz_review(client, event, uid, notice or None)
        return True
    if step == 'method':
        w['method'] = text[:80] if text else ''
        _wiz[uid] = w
        await wiz_review(client, event, uid)
        return True
    return False


ORDER_TTLS = [
    ('12 ساعت', '12h', 12 * 3600),
    ('24 ساعت', '24h', 24 * 3600),
    ('2 روز', '2 days', 2 * 86400),
]
_TTL_KEYS = ('ttl_12h', 'ttl_24h', 'ttl_2d')   # TXT label of each ORDER_TTLS row


def _wiz_ttl_btn(uid, w):
    """Review-card TTL button: its LABEL is the draft's current TTL, its
    payload picks the next one (12h → 24h → 2d → 12h)."""
    secs = [r[2] for r in ORDER_TTLS]
    if w.get('ttl_secs') not in secs:
        w['ttl_secs'] = ORDER_TTLS[1][2]      # 24h — the wizard no longer asks
    i = secs.index(w['ttl_secs'])
    return _btn(T(uid, 'ttl_btn', label=T(uid, _TTL_KEYS[i])),
                f'p2p:ttl:{secs[(i + 1) % len(secs)]}')


def _wiz_price_disp(uid, w, mode):
    """The `price` column text of a draft — the ONE place the review card and
    wiz_publish both read it from."""
    fw = fiat_word(uid, w.get('fiat_code') or 'IRT')
    fiat_unit = w.get('unit') == 'toman' and w.get('fiat_amount')
    if mode == 'float' and w.get('unit') == 'sats':
        return f'{T(uid, "float_tag")} · {fmt(w["sats"])} {sats_word(uid)}'
    if mode == 'float':
        prem = w.get('premium') or 0
        return (f'{int(w.get("fiat_amount") or 0):,} {fw} · '
                f'{T(uid, "float_tag")} ({prem:+g}%)')
    if fiat_unit:
        # fiat manual price: price is the fiat amount (sats shown in مقدار)
        return f'{int(w["fiat_amount"]):,} {fw}'
    return w.get('price') or ''


def _wiz_review_view(uid, note=None):
    """(text, buttons) of the review card — check, adjust, publish: ONE screen."""
    w = _wiz.get(uid) or {}
    fa = lang_of(uid) == 'fa'
    mode = w.get('price_mode') or 'fixed'
    prem = w.get('premium') or 0
    code = (w.get('fiat_code') or 'IRT').upper()
    fw = fiat_word(uid, code)
    flag = FIAT_FLAGS.get(code, '💱')
    src_name = 'yadio.io' if code in ('IRT', 'IRR') else 'bot'
    prem_tag = f' {prem:+g}%' if prem else ''
    if w.get('side') == 'sell':
        side = T(uid, 'card_sell')
    else:
        side = T(uid, 'card_buy')

    if mode == 'float' and w.get('unit') == 'toman' and w.get('fiat_amount'):
        amount = T(uid, 'amount_fiat', amount=f'{int(w["fiat_amount"]):,}',
                   fiat=fw, flag=flag).strip()
        price = T(uid, 'rate_market', src_name=src_name, prem_tag=prem_tag)
    elif mode == 'float':
        amount = T(uid, 'amount_sats', amount=fmt(w["sats"]))
        price = T(uid, 'rate_market', src_name=src_name, prem_tag=prem_tag)
    else:
        amount = T(uid, 'amount_sats', amount=fmt(w["sats"]))
        price = fixed_price_line(uid, _wiz_price_disp(uid, w, mode), code)

    text = (f'{T(uid, "wiz_review")}\n\n'
            f'━━━━━━━━━━━━━━\n'
            f'{side}\n'
            f'{amount}\n'
            f'{price}\n'
            f'━━━━━━━━━━━━━━')
    if note:
        text += f'\n\n{note}'
    if fa:
        text = '\n'.join('\u200f' + ln if ln.strip() else ln
                         for ln in text.split('\n'))
    method = w.get('method') or ''
    method_btn = (_btn(T(uid, 'method_set', method=method[:40]), 'p2p:method')
                  if method else _btn(T(uid, 'method_none'), 'p2p:method'))
    buttons = [[_btn(T(uid, 'publish'), 'p2p:publish')],
               [method_btn],
               [_wiz_ttl_btn(uid, w)],
               [_btn(T(uid, 'cancel'), 'p2p:wcancel')]]
    return text, buttons


async def wiz_review(client, event, uid, note=None):
    """Land on the review card. When the payment method was just typed, the
    prompt message itself becomes the card again (no extra message); a
    callback edits its own message, typed input is answered with a new one."""
    w = _wiz.get(uid) or {}
    loc = w.pop('panel', None)
    w['step'] = 'review'
    w['_ts'] = time.time()
    text, buttons = _wiz_review_view(uid, note)   # may default w['ttl_secs']
    _wiz[uid] = w
    if loc and client is not None and loc[0] and loc[1]:
        try:
            tg = getattr(client, 'client', client)   # bot wrapper → telethon
            await tg.edit_message(loc[0], loc[1], text, buttons=buttons)
            return
        except Exception as e:
            logging.debug(f'p2p review edit {uid}: {e}')
    try:
        await event.edit(text, buttons=buttons)
    except Exception:
        await event.respond(text, buttons=buttons)


async def wiz_publish(client, uid):
    w = _wiz.pop(uid, None)
    if not w or 'sats' not in w:
        return None
    if w.get('price_mode') == 'float' and 'fiat_amount' not in w             and not (w.get('unit') == 'sats' and w.get('sats')):
        return None
    if w.get('price_mode') != 'float' and 'price' not in w \
            and not (w.get('unit') == 'toman' and w.get('fiat_amount')):
        return None
    mode = w.get('price_mode') or 'fixed'
    price_disp = _wiz_price_disp(uid, w, mode)
    cur = _exec(
        'INSERT INTO orders (side, maker, sats, price, method, status, created, ttl_secs, '
        'price_mode, fiat_amount, premium, fiat_code) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
        (w['side'], uid, w['sats'], price_disp, w.get('method') or '', 'open',
         time.time(), w.get('ttl_secs') or ORDER_TTLS[1][2], mode,
         w.get('fiat_amount'),
         w.get('premium') if mode == 'float' else None,
         w.get('fiat_code')))
    oid = cur.lastrowid
    await audit(client, 0, 'ORDER PUBLISHED',
                f'🆔 order #{oid} · side {w["side"]} · maker {uid}')
    # public listing post in the channel
    try:
        if not P2P_LIST_CHANNEL:
            logging.warning(f'p2p channel post skipped #{oid}: no list channel configured')
            return oid
        b = _bot()
        o = get_order(oid)
        card = await order_card(uid, o)   # maker's language
        card = '\n'.join(l for l in card.split('\n')
                         if 'مال خودته' not in l and 'own order' not in l.lower())
        if o['side'] == 'sell':
            label = T(uid, 'take_sell_order')
        else:
            label = T(uid, 'take_buy_order')
        url = f'https://t.me/Zap_lnBot?start=p2p_{oid}'
        from telethon import Button as _BU
        btn = [[_BU.url(label, url)]]
        post = await b.client.send_message(P2P_LIST_CHANNEL, card, buttons=btn,
                                           parse_mode='html')
        _exec('UPDATE orders SET channel_msg=? WHERE id=?', (post.id, oid))
    except Exception as e:
        logging.warning(f'p2p channel post failed #{oid}: {e}')
    return oid


# ==================== data access ====================

def get_trade(tid):
    return _one('SELECT * FROM trades WHERE id=?', (tid,))


def get_order(oid):
    return _one('SELECT * FROM orders WHERE id=?', (oid,))


def active_trade_of(uid):
    rows = _rows(
        'SELECT * FROM trades WHERE (buyer=? OR seller=?) AND stage IN (?,?,?,?,?,?,?,?) '
        'ORDER BY id DESC LIMIT 1',
        (uid, uid, ST_LOCKING, ST_LOCKED, ST_FIAT, ST_PAYOUT, ST_DISPUTED,
         ST_REFUND, ST_DONE, ST_REFUNDED))
    return rows[0] if rows else None


# ==================== engine actions ====================

def live_trade_of(uid):
    """An actually-in-flight trade (blocks taking new orders)."""
    rows = _rows(
        'SELECT * FROM trades WHERE (buyer=? OR seller=?) AND stage IN (?,?,?,?,?,?) '
        'ORDER BY id DESC LIMIT 1',
        (uid, uid, ST_LOCKING, ST_LOCKED, ST_FIAT, ST_PAYOUT, ST_REFUND, ST_DISPUTED))
    return rows[0] if rows else None


LOCK_OFFSET_MIN = 1        # unique identification sats added to lock amounts
LOCK_OFFSET_MAX = 997
LOCK_UNIQUE_WINDOW_SECS = 48 * 3600
_ACTIVE_LOCK_STAGES = ('locking', 'locked', 'fiat', 'payout', 'refund', 'refunding', 'disputed')


def _assign_lock_amount(db, tid, sats, fee):
    """Give the trade a lock amount unique among recent/live trades.

    Must run inside the caller's IMMEDIATE transaction: candidate selection
    and the UPDATE are one atomic step, so two concurrent takers of
    equal-sized orders can never be assigned the same amount.  The small
    offset (1..997 sats) differs from the raw sats+fee every legacy trade
    paid, and from every lock/payment amount of the last 48h or still in a
    money-live stage.  Returns the assigned amount, or None when the offset
    space is exhausted (the trade then stays on the manual path, v1)."""
    base = int(sats) + int(fee)
    rows = db.execute(
        'SELECT COALESCE(lock_amount, sats+fee) AS amt FROM trades WHERE id<>? '
        'AND (COALESCE(lock_started,created,updated) > ? OR stage IN ('
        + ','.join('?' for _ in _ACTIVE_LOCK_STAGES) + '))',
        (tid, time.time() - LOCK_UNIQUE_WINDOW_SECS) + _ACTIVE_LOCK_STAGES).fetchall()
    used = {int(r['amt']) for r in rows if r['amt'] is not None}
    for offset in range(LOCK_OFFSET_MIN, LOCK_OFFSET_MAX + 1):
        candidate = base + offset
        if candidate not in used:
            db.execute('UPDATE trades SET lock_amount=? WHERE id=? AND lock_amount IS NULL',
                       (candidate, tid))
            return candidate
    return None   # pathological volume; trade stays manual-lock (safety v1)


def lock_amount_of(tr):
    """Exact sats the seller must send; None for legacy rows (manual handling)."""
    la = tr.get('lock_amount') if tr else None
    return int(la) if la else None


def _tr_field(tr, name):
    """Read a trade column from a dict (read API) or sqlite3.Row (in-txn)."""
    if not tr:
        return None
    if isinstance(tr, dict):
        return tr.get(name)
    try:
        return tr[name]
    except (IndexError, KeyError):
        return None


def _v2_unique_lock(tr):
    """The provably-unique lock amount, only for safety-version-2 trades.

    Version 2 is set exactly when a unique lock amount was assigned, so the
    pair (lock_amount set, safety_version>=2) is the dust-free settlement
    contract; every lesser version keeps the historical amounts."""
    la = _tr_field(tr, 'lock_amount')
    sv = _tr_field(tr, 'safety_version')
    return int(la) if la and int(sv or 0) >= 2 else None


def payout_amount_of(tr):
    """Exact sats the escrow pays the buyer on release.

    v2: lock_amount - fee — the buyer also receives the unique-tag offset, so
    the shared escrow wallet is left with zero dust once the fee sweeps
    (locked = sats + fee + tag; paid out = (lock - fee) + fee).
    v1/legacy: the raw trade amount, byte-identical to the historical send."""
    la = _v2_unique_lock(tr)
    return la - int(tr['fee']) if la is not None else int(tr['sats'])


def refund_amount_of(tr):
    """Exact sats refunded to the seller.

    v2: the whole unique lock amount (seller gets everything back, dust = 0).
    v1/legacy: sats + fee, byte-identical to the historical send."""
    la = _v2_unique_lock(tr)
    return la if la is not None else int(tr['sats']) + int(tr['fee'])


async def take_order(client, uid, oid):
    """Transactional take: first taker wins; creates the trade."""
    if live_trade_of(uid):
        await notify(client, uid, T(uid, 'busy_trade'))
        return None
    # floating price: resolve sats NOW from the bot's own rate (before claiming)
    row0 = get_order(oid)
    rate_used = None
    if row0 and (row0.get('price_mode') == 'float'):
        # resolve in the ORDER's currency — never the taker's saved fiat
        rate_used, _rate_fiat = await bot_fiat_rate_for(row0.get('fiat_code') or 'IRT')
        if not rate_used:
            await notify(client, uid, T(uid, 'float_no_rate'))
            return None
    with _db_lock:
        db = _connect()
        try:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM orders WHERE id=?', (oid,)).fetchone()
            if row is None or row['status'] != 'open':
                db.rollback()
                return None
            db.execute("UPDATE orders SET status='taken', taken_at=? WHERE id=?",
                       (time.time(), oid))
            side = row['side']
            buyer, seller = (row['maker'], uid) if side == 'buy' else (uid, row['maker'])
            sats = row['sats']
            fiat_final = None
            if row['price_mode'] == 'float' and rate_used:
                if row['fiat_amount']:
                    # toman-based float: sats follow the rate
                    sats = float_sats(row['fiat_amount'], row['premium'], rate_used)
                    fiat_final = row['fiat_amount']
                else:
                    # sats-based float: fiat value follows the rate (+premium)
                    _prem = row['premium'] or 0
                    fiat_final = round(sats / 100_000_000 * rate_used
                                       * (1 + _prem / 100.0), 2)
            fee = fee_for(sats)
            cur = db.execute(
                'INSERT INTO trades (order_id, buyer, seller, sats, fee, price, method, '
                'stage, created, updated, lock_started, fiat_final, rate_used, premium, safety_version) '
                'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (oid, buyer, seller, sats, fee, row['price'],
                 row['method'], ST_LOCKING, time.time(), time.time(), time.time(),
                 fiat_final, rate_used, row['premium'], 1))
            tid = cur.lastrowid
            # Unique lock amount, assigned inside the same IMMEDIATE claim
            # transaction: exact-amount receipt attribution becomes safe.
            # Version 2 marks trades whose lock amount is provably unique;
            # on exhaustion the trade stays v1 (manual path, unchanged).
            if _assign_lock_amount(db, tid, sats, fee) is not None:
                db.execute('UPDATE trades SET safety_version=2 WHERE id=?', (tid,))
            db.commit()
        except Exception:
            db.rollback()
            raise
    # a live trade outranks any half-finished order wizard for BOTH parties —
    # a stale price/amount step must never swallow trade-room chat (#29)
    for party in (buyer, seller):
        _wiz.pop(party, None)
    await audit(client, tid, 'TAKEN', f'🆔 order #{oid} · taker {uid}')
    # the channel mark names the taker's role: taker BUYS a sell order,
    # SELLS a buy order (side is the ORDER's side, resolved in the claim above)
    taker_role = 'خریدار' if side == 'sell' else 'فروشنده'
    await channel_status(oid, f'🤝 برداشته شد — {taker_role}', delete=True)
    tr = get_trade(tid)
    # open a live room panel for both parties
    for party in (buyer, seller):
        try:
            msg = await _send_panel(client, party, room_text(party, tr),
                                    room_buttons(party, tr))
            panels = json.loads(get_trade(tid)['panels'] or '{}')
            panels[str(party)] = [msg.chat_id, msg.id]
            _exec('UPDATE trades SET panels=? WHERE id=?', (json.dumps(panels), tid))
        except Exception as e:
            logging.error(f'p2p room open {party}: {e}')
    return tid


async def do_lock(client, uid, tid):
    """Seller locks sats+fee: internal wallet -> escrow spark send."""
    tr = get_trade(tid)
    if not tr or tr['stage'] != ST_LOCKING or uid != tr['seller']:
        await notify(client, uid, T(uid, 'no_action'))
        return
    b = _bot()
    # v2 trades lock the pre-assigned unique amount (sats+fee+tag); v1/legacy
    # trades keep sending the raw sats+fee exactly as before.
    need = lock_amount_of(tr) or (tr['sats'] + tr['fee'])

    async def _lock_sdk():
        # runs on a worker loop — slow SDK calls never freeze buttons/chat
        sdk = await b.get_wallet(uid)
        bal = int(await b.get_balance(uid))
        if bal < need:
            try:
                info = await sdk.get_info(request=b.GetInfoRequest(ensure_synced=True))
                bal = int(info.balance_sats)
            except Exception:
                bal = int(await b.get_balance(uid))
            if bal < need:
                return None
        dest = await escrow_address()
        prep = await sdk.prepare_send_payment(request=b.PrepareSendPaymentRequest(
            payment_request=b.PaymentRequest.INPUT(input=dest),
            amount=need))
        resp = await sdk.send_payment(request=b.SendPaymentRequest(prepare_response=prep))
        payment = getattr(resp, 'payment', None)
        return (str(getattr(payment, 'status', '')),
                getattr(payment, 'id', '') or '')

    claim = _exec('UPDATE trades SET lock_sent=1 WHERE id=? AND stage=? AND seller=? '
                  'AND COALESCE(safety_version,0)>=1 AND COALESCE(lock_sent,0)=0 '
                  "AND COALESCE(lock_started,created) > ((julianday('now')-2440587.5)*86400.0 - ?)",
                  (tid, ST_LOCKING, uid, LOCK_WAIT_SECS))
    if claim.rowcount != 1:
        await notify(client, uid, T(uid, 'lock_held'))
        return
    try:
        result = await offloop(_lock_sdk())
        if result is None:
            _exec('UPDATE trades SET lock_sent=0 WHERE id=? AND stage=?', (tid, ST_LOCKING))
            await notify(client, uid, T(uid, 'lock_fail_bal', need=fmt(need)))
            return
        status, pay_id = result
        logging.info(f'p2p lock send trade #{tid}: {need}s -> {status} ({pay_id})')
        if pay_id:
            _exec('UPDATE trades SET lock_pay_id=? WHERE id=? AND stage=?', (pay_id, tid, ST_LOCKING))
        if _event_value(status) == 'COMPLETED':
            await mark_locked(tid)
        else:
            # Pending, failure and unknown outcomes all remain claimed. A send
            # may have succeeded despite an error; safe reconciliation is unavailable.
            await notify(client, uid, T(uid, 'lock_held'))
            if _event_value(status) != 'PENDING':
                # a merely PENDING send has the payment-hold UX and settles via
                # the journal; only failed/unknown outcomes page the admin now.
                await notify(client, admin_id(), f'⚠️ p2p #{tid}: lock {status or "unknown"} — held; safe reconciliation unavailable')
    except Exception as e:
        logging.error(f'p2p lock trade #{tid}: {e}')
        await notify(client, admin_id(), f'⚠️ p2p #{tid}: lock outcome unknown — manual reconciliation required')
        await notify(client, uid, T(uid, 'lock_held'))


async def _announce_locked(tr, event='LOCKED (escrow funded)'):
    """Room/audit announcements shared by the send-result and receipt paths."""
    b = _bot()
    for party in (tr['buyer'], tr['seller']):
        await reply_to_room(b.client, tr['id'], party, f'🔒 {T(party, "st_locked")}')
    await update_room(b.client, tr['id'])
    await audit(b.client, tr['id'], event)
    logging.info(f'p2p trade #{tr["id"]} LOCKED')
    # warm the buyer's spark address so the payout later doesn't stall
    asyncio.get_event_loop().create_task(spark_address_of(tr['buyer']))


async def mark_locked(tid):
    """Only called after the seller's own send returned COMPLETED."""
    tr = get_trade(tid)
    if not tr or tr['stage'] != ST_LOCKING:
        return
    cur = _exec('UPDATE trades SET stage=?, escrow_verified=1, updated=?, locked_at=?, '
                'cancel_seller=0, cancel_buyer=0 WHERE id=? AND stage=? AND lock_sent=1',
                (ST_LOCKED, time.time(), time.time(), tid, ST_LOCKING))
    if cur.rowcount != 1:
        return
    # the room is now live with chat: drop both parties' stale wizard steps so
    # room text can never be step-validated (#29)
    _wiz.pop(tr['buyer'], None)
    _wiz.pop(tr['seller'], None)
    await _announce_locked(tr)


async def do_fiat(client, uid, tid):
    tr = get_trade(tid)
    if not tr or tr['stage'] != ST_LOCKED or uid != tr['buyer'] or not tr['escrow_verified']:
        await notify(client, uid, T(uid, 'no_action'))
        return
    cur = _exec('UPDATE trades SET stage=?, fiat_at=?, updated=?, '
                'cancel_seller=0, cancel_buyer=0 WHERE id=? AND stage=?',
                (ST_FIAT, time.time(), time.time(), tid, ST_LOCKED))
    if cur.rowcount != 1:
        return
    await update_room(client, tid)
    await reply_to_room(client, tid, tr['seller'],
                        T(tr['seller'], 'ping_fiat', amount=_deal_amount(tr['seller'], tr)))
    await audit(client, tid, 'FIAT CONFIRMED (buyer pressed paid)')
    logging.info(f'p2p trade #{tid} fiat confirmed by buyer')


async def do_release(client, uid, tid):
    """Seller releases: escrow pays buyer's wallet; fee sweeps to owner."""
    tr = get_trade(tid)
    if not tr or tr['stage'] != ST_FIAT or uid != tr['seller'] or not tr['escrow_verified'] or (tr['safety_version'] or 0) < 1:
        await notify(client, uid, T(uid, 'no_action'))
        return
    # atomic claim: only ONE money-moving path may own this trade — a second
    # click, a replayed callback, or a racing cancel can never double-send
    cur = _exec("UPDATE trades SET stage=?, cancel_seller=0, cancel_buyer=0, updated=? "
                "WHERE id=? AND stage=? AND escrow_verified=1 AND COALESCE(safety_version,0)>=1", (ST_PAYOUT, time.time(), tid, ST_FIAT))
    if cur.rowcount != 1:
        await notify(client, uid, T(uid, 'no_action'))
        return
    await update_room(client, tid, note=T(uid, 'st_payout'), buttons=False)
    try:
        dest = await spark_address_of(tr['buyer'])
    except Exception as e:
        logging.error(f'p2p payout: buyer wallet unreachable #{tid}: {e}')
        _exec("UPDATE trades SET stage=?, updated=? WHERE id=? AND stage=?",
              (ST_FIAT, time.time(), tid, ST_PAYOUT))
        await update_room(client, tid)
        await notify(client, admin_id(), f'⚠️ p2p #{tid}: buyer wallet unreachable — payout parked')
        return
    ok, pid, err = await send_sats_from_escrow(dest, payout_amount_of(tr), f'payout#{tid}')
    if ok == 'PENDING' or (ok is True):
        _bind_escrow_send(tid, pid, True)
        await reconcile_escrow_send(pid)
    else:
        logging.error(f'p2p payout send failed #{tid}: {err}')
        # Once a send is attempted its outcome may be unknown; never reopen it.
        _spark_addr.pop(tr['buyer'], None)
        await notify(client, admin_id(), f'⚠️ p2p #{tid}: payout outcome uncertain ({str(err)[:80]}); manual reconciliation required')


_rate_msgs = {}   # (tid, uid) -> (chat_id, msg_id)


def _stars_row(tid, ratee):
    """The five star counts on ONE row («2⭐» — five star glyphs do not fit
    a fifth of the keyboard)."""
    return [_btn(f'{i}⭐', f'p2p:rate:{tid}:{ratee}:{i}') for i in (1, 2, 3, 4, 5)]


def _room_shut(tr):
    """True once p2p:close shut this trade's window — both sides at once
    (stage C2 item 5)."""
    return bool(tr.get('chat_off_seller')) and bool(tr.get('chat_off_buyer'))


def _rate_rows(tid, party, ratee):
    """Rows of the settlement rating prompt as it is posted: the stars, and
    under them «رد کردن» / 'Skip' for the user who will not rate. The
    close-room button is not here — it shows on this message only after the
    user rated or skipped (_after_rate_rows), never beside the ask (owner
    2026-11-25, stage C2 item 6)."""
    return [_stars_row(tid, ratee),
            [_btn(T(party, 'skip'), f'p2p:rateskip:{tid}')]]


def _after_rate_rows(tid, party, tr):
    """The rating prompt's buttons once the user rated or skipped: the
    close-room button, as long as the window is still open."""
    if not tr or _room_shut(tr):
        return None
    return [[_btn(T(party, 'room_close'), f'p2p:close:{tid}')]]


async def finish_payout(tid):
    tr = _complete_escrow_trade(tid, True)
    if not tr:
        return
    schedule_done_announce(tid)   # public success post (channel_done-gated)
    b = _bot()
    await update_room(b.client, tid)
    other = {tr['buyer']: tr['seller'], tr['seller']: tr['buyer']}
    for party in (tr['buyer'], tr['seller']):
        ratee = other[party]
        stars = _rate_rows(tid, party, ratee)
        rate_txt = f'{T(party, "st_done")}\n\n{T(party, "rate_ask")}'
        msg = await reply_to_room(b.client, tid, party, rate_txt, buttons=stars)
        if msg:
            _rate_msgs[(tid, party)] = (msg.chat_id, msg.id)
    tr2 = get_trade(tid)
    if (tr2['fee'] or 0) > 0 and not tr2['fee_paid']:
        # Owner decision: the trade fee AUTO-SENDS to the owner wallet the
        # moment the payout settles — the shared one-shot core (identical to
        # the admin fee button) runs in the background so DONE/rating never
        # waits on a wallet call, and the task is referenced so it cannot be
        # GC'd mid-flight.  The fee-due notice is the FALLBACK only: the
        # sweep queues it when the auto-send fails or holds.  Boot recovery
        # re-enters here via _reconcile_bound_sends.
        try:
            task = asyncio.get_event_loop().create_task(sweep_fee_to_owner(tr2))
            _fee_tasks.add(task)
            task.add_done_callback(_fee_tasks.discard)
        except Exception:
            logging.exception('p2p auto fee send scheduling failed for trade %s', tid)
            _exec('INSERT OR IGNORE INTO escrow_trade_notices(trade_id,kind,target) VALUES (?,?,?)',
                  (tid, 'fee_due', 'admin'))
    await audit(b.client, tid, 'DONE (payout completed)')
    logging.info(f'p2p trade #{tid} DONE')


async def request_cancel(client, uid, tid):
    tr = get_trade(tid)
    if not tr or uid not in (tr['buyer'], tr['seller']) or tr['stage'] not in (ST_LOCKING, ST_LOCKED, ST_FIAT):
        await notify(client, uid, T(uid, 'no_action'))
        return
    other = tr['buyer'] if uid == tr['seller'] else tr['seller']
    if tr['stage'] == ST_LOCKING:
        cur = _exec('UPDATE trades SET stage=?, updated=? WHERE id=? AND stage=? AND COALESCE(safety_version,0)>=1 AND COALESCE(lock_sent,0)=0',
                    (ST_CANCELED, time.time(), tid, ST_LOCKING))
        if cur.rowcount != 1:
            await notify(client, uid, T(uid, 'lock_held'))
            return
        _exec("UPDATE orders SET status='canceled' WHERE id=?", (tr['order_id'],))
        await audit(client, tid, f'CANCELED (one-sided pre-lock) by {uid}')
        await channel_status(tr['order_id'], '⛔️ لغو شد', delete=True)
        await notify(client, uid, T(uid, 'cx_solo'))
        await notify(client, other, T(other, 'cx_solo'))
        await update_room(client, tid)
        return
    if tr['stage'] == ST_LOCKED and uid == tr['seller'] and time.time() - (tr.get('locked_at') or tr.get('updated') or tr.get('created') or 0) >= FIAT_TIMEOUT_SECS:
        await timeout_dispute(client, tr, time.time(), FIAT_TIMEOUT_SECS)
        return
    col = 'cancel_seller' if uid == tr['seller'] else 'cancel_buyer'
    cur = _exec(f'UPDATE trades SET {col}=1 WHERE id=? AND stage=?', (tid, tr['stage']))
    if cur.rowcount != 1:
        return
    tr = get_trade(tid)
    if tr['stage'] in (ST_LOCKED, ST_FIAT) and tr['cancel_seller'] and tr['cancel_buyer']:
        await start_refund(client, tid, expected_stage=tr['stage'], require_votes=True)
    else:
        await notify(client, other, T(other, 'cx_req'))
        await update_room(client, tid)


async def start_refund(client, tid, expected_stage=None, timeout_before=None, require_votes=False):
    tr = get_trade(tid)
    if not tr or tr['stage'] not in (ST_LOCKED, ST_FIAT) or not tr['escrow_verified'] or (tr['safety_version'] or 0) < 1:
        return
    expected_stage = expected_stage or tr['stage']
    sql = 'UPDATE trades SET stage=?, updated=? WHERE id=? AND stage=? AND escrow_verified=1 AND COALESCE(safety_version,0)>=1'
    args = [ST_REFUND, time.time(), tid, expected_stage]
    if timeout_before is not None:
        # A deadline is never evidence that fiat was not sent.
        return
    if require_votes:
        sql += ' AND cancel_seller=1 AND cancel_buyer=1'
    if _exec(sql, args).rowcount != 1:
        return
    try:
        dest = await spark_address_of(tr['seller'])
    except Exception as e:
        logging.error(f'p2p refund: seller wallet unreachable #{tid}: {e}')
        cur = _exec("UPDATE trades SET stage=?, updated=? WHERE id=? AND stage=?",
                    (ST_REFUND, time.time(), tid, ST_REFUND))
        if cur.rowcount != 1:
            logging.warning(f'p2p refund park skipped #{tid}: stage changed concurrently')
            return
        await notify(client, admin_id(), f'⚠️ p2p #{tid}: refund parked (seller wallet unreachable)')
        return
    ok, pid, err = await send_sats_from_escrow(dest, refund_amount_of(tr), f'refund#{tid}')
    if ok == 'PENDING' or (ok is True):
        _bind_escrow_send(tid, pid, False)
        await reconcile_escrow_send(pid)
    else:
        cur = _exec("UPDATE trades SET stage=?, updated=? WHERE id=? AND stage=?",
                    (ST_REFUND, time.time(), tid, ST_REFUND))
        if cur.rowcount != 1:
            logging.warning(f'p2p refund park skipped #{tid}: stage changed concurrently')
            return
        await notify(client, admin_id(), f'⚠️ p2p #{tid}: refund failed ({str(err)[:80]})')


async def finish_refund(tid):
    tr = _complete_escrow_trade(tid, False)
    if not tr:
        return
    await channel_status(tr['order_id'], T(tr['seller'], 'refunded_channel'))
    b = _bot()
    await update_room(b.client, tid)
    await audit(b.client, tid, 'REFUNDED (sats returned to seller)')
    other = {tr['buyer']: tr['seller'], tr['seller']: tr['buyer']}
    for party in (tr['buyer'], tr['seller']):
        ratee = other[party]
        stars = _rate_rows(tid, party, ratee)
        msg = await reply_to_room(b.client, tid, party,
                                  f'{T(party, "st_refunded")}\n\n{T(party, "rate_ask")}',
                                  buttons=stars)
        if msg:
            _rate_msgs[(tid, party)] = (msg.chat_id, msg.id)
    logging.info(f'p2p trade #{tid} REFUNDED')


async def timeout_dispute(client, tr, now, seconds):
    # Read the clock only after acquiring the same lock that serializes writes.
    with _db_lock:
        now = time.time()
        cur = _exec("UPDATE trades SET stage=?, dispute_reason=?, updated=?, cancel_seller=0, cancel_buyer=0 "
                    "WHERE id=? AND stage=? AND COALESCE(locked_at,updated,created) <= ?",
                    (ST_DISPUTED, 'Fiat payment unconfirmed at deadline; verify with both parties',
                     now, tr['id'], ST_LOCKED, now - seconds))
    if cur.rowcount != 1:
        return
    await update_room(client, tr['id'])
    for party in (tr['buyer'], tr['seller']):
        await notify(client, party, T(party, 'fiat_timeout_dispute'))
    await admin_case(client, tr['id'], auto=True)


async def open_dispute(client, uid, tid, reason=None):
    tr = get_trade(tid)
    # dispute only makes sense once the escrow is actually funded (lock paid)
    if not tr or uid not in (tr['buyer'], tr['seller']) or tr['stage'] not in (ST_LOCKED, ST_FIAT, ST_DISPUTED):
        await notify(client, uid, T(uid, 'dispute_not_locked'))
        return False
    prev = (tr.get('dispute_reason') or '').strip()
    merged = f'{prev}\n—\n{reason}' if prev and reason else (reason or prev or '')
    cur = _exec("UPDATE trades SET stage='disputed', dispute_reason=?, updated=?, cancel_seller=0, cancel_buyer=0 WHERE id=? AND stage=?",
                (merged, time.time(), tid, tr['stage']))
    if cur.rowcount != 1:
        return False
    await audit(client, tid, f'DISPUTE FILED by {uid}', f'📝 {(merged or "")[:200]}')
    await update_room(client, tid)
    await admin_case(client, tid, auto=False)
    return True


def user_link(uid):
    """Clickable tg://user?id= link for a numeric Telegram id."""
    return f'<a href="tg://user?id={uid}">{uid}</a>'


_nudged = set()   # (tid, uid): the username nudge went out for this trade party


async def username_line(uid, tid):
    """What an admin reads for a user: '@username'; without one, the Telegram
    name — plus the nudge asking for a username, ONCE per trade party (an
    admin who reopens a case must not write to the parties again). '—' when
    Telegram gives neither. The list is in memory: after a restart a trade's
    parties can hear the nudge once more."""
    b = _bot()
    try:
        entity = await b.client.get_entity(uid)
    except Exception as e:
        logging.error(f'p2p username lookup {uid}: {e}')
        return '—'
    un = getattr(entity, 'username', None)
    if un:
        return f'@{un}'
    if (tid, uid) not in _nudged:
        _nudged.add((tid, uid))
        try:
            await b.client.send_message(uid, T(uid, 'username_nudge'))
        except Exception:
            pass
    name = ' '.join(x for x in (getattr(entity, 'first_name', None),
                                getattr(entity, 'last_name', None)) if x)
    return name or '—'


def admin_party(uid, label):
    """One party of a case the way an admin reads it: the handle / name as a
    clickable mention — a user who has either is not shown as a raw numeric
    id — and the clickable numeric id itself when there is neither."""
    if label and label != '—':
        return f'<a href="tg://user?id={uid}">{_h(label)}</a>'
    return user_link(uid)


async def admin_case(client, tid, auto=False):
    tr = get_trade(tid)
    if not tr:
        return
    admins = p2p_admin_ids()
    if not admins:
        return
    buyer_un = await username_line(tr['buyer'], tid)
    seller_un = await username_line(tr['seller'], tid)
    b = _bot()
    for adm in admins:
        st = stage_label(adm, tr['stage'])
        reason = T(adm, 'adm_reason', reason=_h(tr["dispute_reason"])) if tr.get('dispute_reason') else ''
        auto_line = T(adm, 'adm_auto') if auto else ''
        text = T(adm, 'adm_case_text', id=tid, auto=auto_line,
                 buyer=admin_party(tr['buyer'], buyer_un),
                 seller=admin_party(tr['seller'], seller_un),
                 sats=fmt(tr['sats']), fee=fmt(tr['fee']), price=_h(str(tr['price'] or '—')),
                 stage=_h(st), age=_h(_age_label(adm, tr)), reason=reason)
        buttons = [[_btn(T(adm, 'adm_release_btn'), f'p2p:admrel:{tid}'),
                    _btn(T(adm, 'adm_refund_btn'), f'p2p:admref:{tid}')],
                   [_btn(T(adm, 'adm_chat_btn'), f'p2p:admchat:{tid}')]]
        try:
            await b.client.send_message(adm, text, buttons=buttons, parse_mode='html')
        except Exception as e:
            logging.error(f'p2p case notify {adm}: {e}')
    logging.info(f'p2p dispute case #{tid} -> {len(admins)} admin(s) (auto={auto})')


async def admin_release(client, tid, legacy_ack=False, actor=None):
    tr = get_trade(tid)
    if legacy_ack and (not actor or not is_p2p_admin(actor)):
        return
    if not tr or tr['stage'] not in (ST_DISPUTED, ST_FIAT, ST_LOCKED) or not tr['escrow_verified'] or ((tr['safety_version'] or 0) < 1 and not legacy_ack):
        await notify(client, admin_id(), T(admin_id(), 'no_action'))
        return
    cur = _exec("UPDATE trades SET stage=?, payout_id=NULL, updated=? "
                "WHERE id=? AND stage=? AND escrow_verified=1 AND (COALESCE(safety_version,0)>=1 OR ?=1)",
                (ST_PAYOUT, time.time(), tid, tr['stage'], int(legacy_ack)))
    if cur.rowcount != 1:
        await notify(client, admin_id(), T(admin_id(), 'no_action'))
        return
    # force path: pay the buyer from escrow regardless of whose turn it is
    await update_room(client, tid, note=T(tr['buyer'], 'st_payout'), buttons=False)
    try:
        dest = await spark_address_of(tr['buyer'])
    except Exception as e:
        await notify(client, admin_id(), T(admin_id(), 'adm_buyer_unreachable', id=tid, err=str(e)[:80]))
        return
    ok, pid, err = await send_sats_from_escrow(dest, payout_amount_of(tr), f'adminpayout#{tid}')
    if ok == 'PENDING' or (ok is True):
        _bind_escrow_send(tid, pid, True)
        await reconcile_escrow_send(pid)
    else:
        await notify(client, admin_id(), T(admin_id(), 'adm_payout_failed', id=tid, err=str(err)[:80]))


async def admin_refund(client, tid, legacy_ack=False, actor=None):
    tr = get_trade(tid)
    if legacy_ack and (not actor or not is_p2p_admin(actor)):
        return
    if not tr or not tr['escrow_verified'] or ((tr['safety_version'] or 0) < 1 and not legacy_ack):
        return
    if tr['stage'] in (ST_DONE, ST_REFUNDED, ST_CANCELED):
        await notify(client, admin_id(), T(admin_id(), 'no_action'))
        return
    if tr['stage'] in (ST_DISPUTED, ST_LOCKED, ST_FIAT):
        # Claim directly, including explicitly acknowledged legacy cases.
        cur = _exec("UPDATE trades SET stage=?, refund_id=NULL, updated=? "
                    "WHERE id=? AND stage=? AND escrow_verified=1 AND (COALESCE(safety_version,0)>=1 OR ?=1)",
                    (ST_REFUND, time.time(), tid, tr['stage'], int(legacy_ack)))
        if cur.rowcount != 1:
            await notify(client, admin_id(), T(admin_id(), 'no_action'))
            return
        await update_room(client, tid, buttons=False)
        try:
            dest = await spark_address_of(tr['seller'])
        except Exception as e:
            await notify(client, admin_id(), T(admin_id(), 'adm_seller_unreachable', id=tid, err=str(e)[:80]))
            return
        ok, pid, err = await send_sats_from_escrow(dest, refund_amount_of(tr), f'adminrefund#{tid}')
        if ok == 'PENDING' or (ok is True):
            _bind_escrow_send(tid, pid, False)
            await reconcile_escrow_send(pid)
            return
        cur = _exec("UPDATE trades SET stage=?, updated=? WHERE id=? AND stage=?",
                    (ST_REFUND, time.time(), tid, ST_REFUND))
        if cur.rowcount != 1:
            logging.warning(f'p2p admin refund park skipped #{tid}: stage changed concurrently')
            return
        await notify(client, admin_id(), T(admin_id(), 'adm_refund_failed', id=tid, err=str(err)[:80]))
        return
    await start_refund(client, tid)


# ==================== sweep (rides the bot's existing sweeper) ====================

async def sweep(client):
    now = time.time()
    # -2) auto-close chats of finished trades 2h after completion
    _exec("UPDATE trades SET chat_open=0 WHERE chat_open=1 AND stage IN (?,?,?) AND updated < ?",
          (ST_DONE, ST_REFUNDED, ST_CANCELED, time.time() - 2 * 3600))

    # -1) abandoned wizards (user pressed new-order then walked away)
    for wuid in list(_wiz.keys()):
        w = _wiz.get(wuid)
        if isinstance(w, dict) and time.time() - w.get('_ts', 0) > 900:
            _wiz.pop(wuid, None)

    # 0) expired open orders (user-picked TTL) -> close them
    for o in _rows("SELECT * FROM orders WHERE status='open' AND ttl_secs IS NOT NULL"):
        if now - o['created'] > o['ttl_secs']:
            _exec("UPDATE orders SET status='expired' WHERE id=? AND status='open'", (o['id'],))
            await audit(client, 0, 'ORDER EXPIRED', f'🆔 order #{o["id"]} · maker {o["maker"]}')
            await channel_status(o['id'], T(o['maker'], 'expired_channel'), delete=True)
            await notify(client, o['maker'], T(o['maker'], 'expired_notify', id=o['id']))
    # 1) taken but never locked
    for tr in _rows('SELECT * FROM trades WHERE stage=?', (ST_LOCKING,)):
        if now - (tr['lock_started'] or tr['created']) > LOCK_WAIT_SECS:
            cur = _exec("UPDATE trades SET stage='canceled', updated=? WHERE id=? AND stage=? AND COALESCE(safety_version,0)>=1 AND COALESCE(lock_sent,0)=0 AND COALESCE(lock_started,created) <= ?",
                        (now, tr['id'], ST_LOCKING, now - LOCK_WAIT_SECS))
            if cur.rowcount != 1:
                continue
            _exec("UPDATE orders SET status='open', taken_at=NULL WHERE id=? AND status='taken'",
                  (tr['order_id'],))
            await channel_repost(tr['order_id'])
            o = _one('SELECT maker, side FROM orders WHERE id=?', (tr['order_id'],))
            maker = o['maker'] if o else tr['seller']
            if maker == tr['seller']:
                # sell order: maker flaked, taker buyer waited in vain
                await notify(client, maker, T(maker, 'order_back_sell'))
                await notify(client, tr['buyer'], T(tr['buyer'], 'partner_gone'))
            else:
                # buy order: taker seller flaked, maker buyer waited in vain
                await notify(client, maker, T(maker, 'order_back_buy'))
                await notify(client, tr['seller'], T(tr['seller'], 'lock_timeout_self'))
    # 2) Buyer silence is not proof of non-payment.
    for tr in _rows('SELECT * FROM trades WHERE stage=?', (ST_LOCKED,)):
        locked_at = tr.get('locked_at') or tr.get('updated') or tr.get('created') or now
        if now - locked_at >= FIAT_TIMEOUT_SECS * 2:
            await timeout_dispute(client, tr, now, FIAT_TIMEOUT_SECS * 2)
        elif tr['warned'] == 0 and now - locked_at >= FIAT_TIMEOUT_SECS:
            cur = _exec('UPDATE trades SET warned=1 WHERE id=? AND stage=? AND warned=0 '
                        'AND COALESCE(locked_at,updated,created) <= ?',
                        (tr['id'], ST_LOCKED, now - FIAT_TIMEOUT_SECS))
            if cur.rowcount:
                for party in (tr['buyer'], tr['seller']):
                    await notify(client, party, T(party, 'fiat_warn'))
    # 3) fiat confirmed, seller silent -> auto dispute
    for tr in _rows('SELECT * FROM trades WHERE stage=?', (ST_FIAT,)):
        if tr['fiat_at'] and now - tr['fiat_at'] > RELEASE_TIMEOUT_SECS:
            cur = _exec("UPDATE trades SET stage='disputed', updated=?, cancel_seller=0, cancel_buyer=0 WHERE id=? AND stage=?",
                        (now, tr['id'], ST_FIAT))
            if cur.rowcount != 1:
                continue
            await update_room(client, tr['id'])
            for party in (tr['buyer'], tr['seller']):
                await notify(client, party, T(party, 'auto_dispute'))
            await admin_case(client, tr['id'], auto=True)
    # Replay and alerts do not depend on wallet connectivity.
    await replay_escrow_journal()
    # 4) payout/refund in flight — check escrow ledger (send-side bookkeeping)
    try:
        async def _lp():
            sdk = await escrow_sdk()
            return await sdk.list_payments(request=_bot().ListPaymentsRequest(limit=50))
        resp = await offloop(_lp())
        for payment in getattr(resp, 'payments', []) or []:
            if _payment_is_sats(payment):
                await on_escrow_payment(str(getattr(payment, 'payment_type', '')),
                    getattr(payment, 'amount_sats', getattr(payment, 'amount', 0)) or 0,
                    getattr(payment, 'id', ''), str(getattr(payment, 'status', '')))
        for row in _rows("SELECT payment_id FROM escrow_events WHERE direction='SEND' AND status='COMPLETED' AND conflict=0"):
            await reconcile_escrow_send(row['payment_id'])
    except Exception as e:
        logging.debug(f'p2p sweep ledger check: {e}')
    # 4b) bound payout/refund ids reconcile even when the ledger check above
    # failed — settlement needs only the journaled evidence, not the wallet.
    await _reconcile_bound_sends()
    # Fee auto-sends fire only at settlement time (finish_payout); trades
    # already DONE before that are left to the admin fee panel.


# ==================== boot ====================

async def boot(client):
    init_db()
    if not enabled_for_all():
        logging.info('p2p: no public access or valid allowlist users — module idle')
        return
    if not os.path.exists(ESCROW_SEED_PATH):
        await replay_escrow_journal()
        logging.warning('p2p: escrow seed missing — section disabled')
        return
    try:
        await escrow_sdk()
        await startup_scan()
        logging.info('p2p section booted')
    except Exception as e:
        logging.error(f'p2p boot failed: {e}')
        await replay_escrow_journal()


def enabled_for_all():
    return p2p_public() or bool(test_users())


# ==================== admin panel ====================
def p2p_stats():
    def c(sql):
        r = _one(sql)
        return (r.get('c') if isinstance(r, dict) else 0) or 0
    fees = (_one('SELECT COALESCE(SUM(fee),0) AS s FROM trades WHERE fee_paid=1') or {}).get('s') or 0
    return {
        'trades': c('SELECT COUNT(*) AS c FROM trades'),
        'done': c("SELECT COUNT(*) AS c FROM trades WHERE stage IN ('done','refunded')"),
        'users': c('SELECT COUNT(DISTINCT u) AS c FROM '
                   '(SELECT buyer AS u FROM trades UNION SELECT seller FROM trades)'),
        'fees': fees,
        'open_orders': c("SELECT COUNT(*) AS c FROM orders WHERE status='open'"),
        'disputes': c("SELECT COUNT(*) AS c FROM trades WHERE stage='disputed'"),
        'banned': c('SELECT COUNT(*) AS c FROM banned'),
        'admins': len(p2p_admin_ids()),
    }


def chat_summary(tid, limit=30, trunc=200, uid=None):
    who = uid if uid is not None else admin_id()
    rows = _rows('SELECT * FROM chat_msgs WHERE tid=? ORDER BY id DESC LIMIT ?', (tid, limit))
    if not rows:
        return T(who, 'adm_chat_empty')
    rows = list(reversed(rows))
    tr = get_trade(tid)
    seller = tr['seller'] if tr else None
    lines = [T(who, 'adm_chat_title', id=tid, n=len(rows))]
    for r in rows:
        role = T(who, 'adm_chat_seller') if r['uid'] == seller else T(who, 'adm_chat_buyer')
        t = r['text'] or ''
        if r.get('fwd'):   # v33 security: forwarded proof is called out for the admin
            t = f'{T(who, "fwd_mark")} {t}'
        if len(t) > trunc:
            t = t[:trunc] + '…'
        lines.append(f'{role}: {t}')
    return '\n'.join(lines)


def _hold_conflict_lines(tr, attempt=None):
    """Read-only conflict evidence bound to this trade's payment IDs (if any)."""
    pids = [pid for pid in (tr.get('lock_pay_id'), tr.get('payout_id'), tr.get('refund_id'),
                            (attempt or {}).get('payment_id')) if pid]
    if not pids:
        return []
    q = ','.join('?' for _ in pids)
    lines = []
    for ev in _rows(f'SELECT * FROM escrow_events WHERE payment_id IN ({q}) AND conflict=1', pids):
        obs = _rows('SELECT direction,amount,status FROM escrow_observations '
                    'WHERE event_id=? ORDER BY observed_at', (ev['id'],))
        obs_txt = ' | '.join(f'{o["direction"]} {o["amount"]} {o["status"]}' for o in obs) or '—'
        lines.append(f'#{ev["id"]} {ev["payment_id"]}: {obs_txt}')
    return lines


_STAGE_LABEL_KEY = {
    ST_LOCKING: 'adm_stage_locking', ST_LOCKED: 'adm_stage_locked',
    ST_FIAT: 'adm_stage_fiat', ST_DISPUTED: 'adm_stage_disputed',
    ST_PAYOUT: 'adm_stage_payout', ST_REFUND: 'adm_stage_refunding',
    ST_DONE: 'adm_stage_done', ST_REFUNDED: 'adm_stage_refunded',
    ST_CANCELED: 'adm_stage_canceled', ST_INVALIDATED: 'adm_stage_invalidated',
}


def stage_label(uid, stage):
    """Localized stage badge for admin listings (raw stage as fallback)."""
    key = _STAGE_LABEL_KEY.get(stage)
    return T(uid, key) if key else stage


def _age_label(uid, tr):
    """Rough trade age since its last update, for admin case cards."""
    ts = tr.get('updated') or tr.get('created')
    if not ts:
        return T(uid, 'unknown')
    secs = max(0, time.time() - ts)
    if secs < 3600:
        return T(uid, 'age_mins', n=int(secs // 60))
    if secs < 86400:
        return T(uid, 'age_hours', n=int(secs // 3600))
    return T(uid, 'age_days', n=int(secs // 86400))


def _back_row(uid):
    return [_btn(T(uid, 'admin_back'), 'p2p:adm')]


async def _show_panel(client, uid, text, buttons, edit_event=None, parse_mode=None):
    """Shared tail for admin screens: edit in place or push a pinned panel."""
    if edit_event is not None:
        kw = {'buttons': buttons}
        if parse_mode:
            kw['parse_mode'] = parse_mode
        await edit_event.edit(text, **kw)
    else:
        await _send_panel(client, uid, text, buttons, parse_mode=parse_mode)


async def admin_panel(client, uid, edit_event=None):
    st = p2p_stats()
    attention = []
    if st['disputes']:
        attention.append(T(uid, 'adm_attn_disputes', n=st['disputes']))
    header = (T(uid, 'adm_attention_title') + '\n' + '\n'.join(attention) + '\n\n') if attention else ''
    text = (header + T(uid, 'adm_panel_title') + '\n'
            + T(uid, 'adm_st_trades', trades=st['trades'], done=st['done']) + '\n'
            + T(uid, 'adm_st_users', users=st['users']) + '\n'
            + T(uid, 'adm_st_fees', fees=fmt(st['fees'])) + '\n'
            + T(uid, 'adm_st_orders', orders=st['open_orders']) + '\n'
            + T(uid, 'adm_st_disputes', disputes=st['disputes']) + '\n'
            + T(uid, 'adm_st_mod', banned=st['banned'], admins=st['admins']))
    def _badge(label, n):
        return f'{label} ({n})' if n else label
    buttons = [
        [_btn(_badge(T(uid, 'adm_disputes_btn'), st['disputes']), 'p2p:adm:disputes')],
        [_btn(T(uid, 'adm_ban_btn'), 'p2p:adm:ban'), _btn(T(uid, 'adm_banlist_btn'), 'p2p:adm:banlist')],
        [_btn(T(uid, 'adm_admins_btn'), 'p2p:adm:admins')],
        [_btn(T(uid, 'back_p2p'), 'p2p:home')],
    ]
    await _show_panel(client, uid, text, buttons, edit_event)


async def admin_disputes(client, uid, edit_event=None):
    rows = _rows("SELECT * FROM trades WHERE stage='disputed' ORDER BY updated DESC LIMIT 20")
    if not rows:
        text, buttons = T(uid, 'adm_disputes_empty'), [_back_row(uid)]
    else:
        text = T(uid, 'adm_disputes_title', n=len(rows))
        for r in rows:
            text += '\n' + T(uid, 'adm_dispute_card', id=r['id'], sats=fmt(r['sats']),
                             price=str(r['price'] or '—'), buyer=r['buyer'], seller=r['seller'],
                             age=_age_label(uid, r))
        buttons = [[_btn(f'#{r["id"]} · {fmt(r["sats"])} {sats_word(uid)}', f'p2p:admcase:{r["id"]}')] for r in rows]
        buttons.append(_back_row(uid))
    await _show_panel(client, uid, text, buttons, edit_event)


async def admin_banlist(client, uid, edit_event=None):
    rows = _rows('SELECT * FROM banned ORDER BY at DESC LIMIT 30')
    if not rows:
        text, buttons = T(uid, 'adm_banlist_empty'), [_back_row(uid)]
    else:
        text = T(uid, 'adm_banlist_title', n=len(rows))
        buttons = []
        for r in rows:
            reason = f' — {r["reason"]}' if r['reason'] else ''
            text += f'\n• {r["uid"]}{reason}'
            buttons.append([_btn(T(uid, 'adm_unban_btn', target=r['uid']), f'p2p:adm:unban:{r["uid"]}')])
        buttons.append(_back_row(uid))
    await _show_panel(client, uid, text, buttons, edit_event)


async def admin_admins(client, uid, edit_event=None):
    ids = p2p_admin_ids()
    text = T(uid, 'adm_admins_title') + '\n' + '\n'.join(
        f'• {i}' + (T(uid, 'adm_owner_tag') if i == admin_id() else '') for i in ids)
    buttons = []
    if uid == admin_id():
        buttons.append([_btn(T(uid, 'adm_add_btn'), 'p2p:adm:admadd')])
        for i in ids:
            if i != admin_id():
                buttons.append([_btn(T(uid, 'adm_del_btn', target=i), f'p2p:adm:admdel:{i}')])
    buttons.append(_back_row(uid))
    await _show_panel(client, uid, text, buttons, edit_event)


async def admin_case_view(client, uid, tid, edit_event=None):
    tr = get_trade(tid)
    if not tr:
        text, buttons = T(uid, 'adm_case_missing'), [_back_row(uid)]
    else:
        # two wallet/username lookups run concurrently — the loading toast
        # on the admcase route covers the wait
        buyer_un, seller_un = await asyncio.gather(username_line(tr['buyer'], tid),
                                                   username_line(tr['seller'], tid))
        reason = T(uid, 'adm_reason', reason=_h(tr["dispute_reason"])) if tr.get('dispute_reason') else ''
        text = T(uid, 'adm_case_view_text', id=tid,
                 buyer=admin_party(tr['buyer'], buyer_un),
                 seller=admin_party(tr['seller'], seller_un),
                 sats=fmt(tr['sats']), fee=fmt(tr['fee']), price=_h(str(tr['price'] or '—')),
                 stage=_h(stage_label(uid, tr['stage'])), reason=reason,
                 age=_h(_age_label(uid, tr)),
                 chat=_h(chat_summary(tid, uid=uid)))
        buttons = [[_btn(T(uid, 'adm_release_btn'), f'p2p:admrel:{tid}'),
                    _btn(T(uid, 'adm_refund_btn'), f'p2p:admref:{tid}')],
                   [_btn(T(uid, 'adm_chat_full_btn'), f'p2p:admchat:{tid}'),
                    _btn(T(uid, 'admin_back'), 'p2p:adm')]]
    await _show_panel(client, uid, text, buttons, edit_event, parse_mode='html')


def _home_rows(uid, link=None):
    """Shared P2P home keyboard (single admin entry, in-progress badge, and —
    with the channel's resolved link — the public orders channel, stage C2
    item 7)."""
    rows = [[_btn(T(uid, 'market'), 'p2p:market'), _btn(T(uid, 'new_order'), 'p2p:new')]]
    n = active_trade_count(uid)
    if n:
        rows.append([_btn(f'{T(uid, "active_title")} ({n})', 'p2p:active')])
    rows.append([_btn(T(uid, 'my_orders'), 'p2p:mine'), _btn(T(uid, 'guide'), 'p2p:guide')])
    if is_p2p_admin(uid):
        rows.append([_btn(T(uid, 'admin_panel_btn'), 'p2p:adm')])
    if link:
        rows.append([_url_btn(T(uid, 'orders_channel'), link)])
    rows.append([_btn(T(uid, 'back_menu'), 'p2p:exit')])
    return rows


# ==================== routing: callbacks ====================

async def _admin_gate(event, uid):
    """Shared admin prelude for on_callback branches (item 25): alerts
    non-admins with the admin_only popup. Returns True when the caller
    must return immediately."""
    if is_p2p_admin(uid):
        return False
    await event.answer(T(uid, 'admin_only'), alert=True)
    return True


def _cb_int(data, idx):
    """v33 security: int() of one ':'-separated callback field, or None when the
    (user-forgeable) payload is truncated / not numeric. Callers skip on None
    instead of letting ValueError/IndexError escape the handler and leave the
    tap spinning."""
    try:
        return int(str(data).split(':')[idx])
    except (ValueError, IndexError, TypeError):
        return None


def _cb_safe(fn):
    """v33 security: the single last net under the callback dispatcher. A forged
    or truncated payload — or any unexpected failure — must never escape
    on_callback (the tap would spin until Telegram times it out). Logs the
    branch prefix only (never the user-controlled payload) and answers with the
    generic `err_internal_short` alert; never re-raises.

    Stage B2: the net used to answer `no_action` ("not your turn / this button
    is no longer active"), which told a user whose lock / release / cancel tap
    died on an internal failure that the trade was dead. A failure is a
    failure; "not your turn" stays where the code actually means it (stale or
    duplicate presses, forged ids)."""
    @functools.wraps(fn)
    async def wrapper(client, event, data):
        try:
            return await fn(client, event, data)
        except Exception as e:
            uid = getattr(event, 'sender_id', None)
            branch = ':'.join(str(data).split(':')[:2])
            logging.error(f'p2p callback {branch} failed for {uid}: {e}')
            try:
                await event.answer(T(uid, 'err_internal_short'), alert=True)
            except Exception:
                pass
    return wrapper


async def _cb_rate(client, event, uid, data):
    """p2p:rate:<tid>:<ratee>:<stars> — membership-gated rating save."""
    await event.answer()
    try:
        _, _, tid, ratee, stars = data.split(':')
        tid, ratee, stars = int(tid), int(ratee), int(stars)
    except (ValueError, TypeError):
        return  # forged callback data
    # membership gate (IDOR fix): only a done trade's counterparty may be rated
    tr = get_trade(tid)
    if (not tr or uid not in (tr['buyer'], tr['seller'])
            or ratee not in (tr['buyer'], tr['seller'])
            or ratee == uid or tr['stage'] != ST_DONE):
        return
    await save_rating(client, uid, ratee, tid, stars)


async def _cb_rateskip(client, event, uid, data):
    """p2p:rateskip:<tid> — «رد کردن» / 'Skip' on the settlement rating
    prompt: the user will not rate (the stars stay). What the skip unlocks is
    the close-room button, which never sits beside the ask (stage C2 item 6).
    Only a party of a settled trade; a repeat press edits to the same state."""
    tid = _cb_int(data, 2)
    tr = get_trade(tid) if tid is not None else None
    if (not tr or uid not in (tr['buyer'], tr['seller'])
            or tr['stage'] not in (ST_DONE, ST_REFUNDED)):
        await event.answer(T(uid, 'no_action'))
        return
    await event.answer()
    loc = _rate_msgs.get((tid, uid))
    if not loc:
        return   # the prompt predates this process: nothing to edit
    other = tr['buyer'] if uid == tr['seller'] else tr['seller']
    head = T(uid, 'st_refunded') if tr['stage'] == ST_REFUNDED else T(uid, 'st_done')
    rows = [_stars_row(tid, other)]
    after = _after_rate_rows(tid, uid, tr)
    if after:
        rows += after
    try:
        tg = getattr(client, 'client', client)   # bot wrapper → telethon
        await tg.edit_message(loc[0], loc[1], f'{head}\n\n{T(uid, "rate_ask")}',
                              buttons=rows)
    except Exception as e:
        logging.debug(f'p2p rate-skip edit {uid}: {e}')


async def _cb_close(client, event, uid, data):
    """p2p:close:<tid> — shut the trade window for BOTH parties: their room
    panels + pin notes go, the chat relay is cut both ways, each gets the
    room_closed notice with the way back (stage C2 item 5: it used to close
    the closer's side only, so the counterparty's panel, pin and chat side
    outlived the trade). Offered on the settlement rating prompt once the
    user rated or skipped, and on the settled room view; only a participant
    of a DONE/REFUNDED trade closes, and the room shuts exactly once — the
    other side's later press finds nothing left to do."""
    tid = _cb_int(data, 2)
    if tid is None:
        await event.answer()
        return  # forged callback data
    tr = get_trade(tid)
    if not tr or uid not in (tr['buyer'], tr['seller']):
        await event.answer(T(uid, 'no_action'))
        return
    # atomic: settled trade AND a side still open — mid-trade or duplicate
    # presses (either side's stale button) refuse without touching anything
    cur = _exec('UPDATE trades SET chat_off_seller=1, chat_off_buyer=1, chat_open=0 '
                'WHERE id=? AND (chat_off_seller=0 OR chat_off_buyer=0) AND stage IN (?,?)',
                (tid, ST_DONE, ST_REFUNDED))
    if cur.rowcount != 1:
        await event.answer(T(uid, 'no_action'))
        return
    await event.answer()
    parties = (tr['buyer'], tr['seller'])
    # both panels (message + its pin) go; chat_open=0 above cut the chat
    panels = json.loads(tr.get('panels') or '{}')
    if panels:
        for party in parties:
            chat_msg = panels.pop(str(party), None)
            if chat_msg:
                try:
                    await client.delete_messages(chat_msg[0], chat_msg[1])
                except Exception:
                    pass
                await _del_pin_note(client, chat_msg[0], chat_msg[1])
        _exec('UPDATE trades SET panels=? WHERE id=?', (json.dumps(panels), tid))
    # each rating prompt drops its close row — the window is shut, the button
    # would be dead; the stars stay rateable, a saved rating stays saved
    tg = getattr(client, 'client', client)   # bot wrapper → telethon
    for party in parties:
        loc = _rate_msgs.get((tid, party))
        if not loc:
            continue
        head = T(party, 'st_refunded') if tr['stage'] == ST_REFUNDED else T(party, 'st_done')
        if _one('SELECT id FROM ratings WHERE trade_id=? AND rater=?', (tid, party)):
            text, rows = T(party, 'rate_saved'), None
        else:
            other = tr['buyer'] if party == tr['seller'] else tr['seller']
            text, rows = f'{head}\n\n{T(party, "rate_ask")}', [_stars_row(tid, other)]
        try:
            await tg.edit_message(loc[0], loc[1], text, buttons=rows)
        except Exception as e:
            logging.debug(f'p2p close-rate edit {party}: {e}')
    # the panels are gone: the notice is where each trader is left, so it
    # carries the way back to the P2P home (same button as every other screen)
    for party in parties:
        await notify(client, party, T(party, 'room_closed'),
                     buttons=[[_btn(T(party, 'back_p2p'), 'p2p:home')]])


@_cb_safe
async def on_callback(client, event, data):
    uid = event.sender_id
    init_db()
    admin = is_p2p_admin(uid)
    if is_banned(uid) and not admin:
        await event.answer(T(uid, 'banned_answer'), alert=True)
        return
    if not admin and not enabled_for(uid):
        await event.answer(T(uid, 'testing_answer'))
        return

    if data == 'p2p' or data == 'p2p:home':
        await event.answer()
        if not has_agreed(uid):
            text = f'{T(uid, "tos_title")}\n\n{T(uid, "tos_body")}'
            await event.edit(text, buttons=[[_btn(T(uid, 'tos_ok'), 'p2p:agree')]])
            return
        text = (f'{T(uid, "home_title")}\n\n{T(uid, "home_body")}\n'
                f'{T(uid, "home_fee")}')
        await event.edit(text, buttons=_home_rows(uid, await channel_link(client)))
        return

    if data == 'p2p:agree':
        await event.answer()
        set_agreed(uid)
        text = (f'{T(uid, "home_title")}\n\n{T(uid, "home_body")}\n'
                f'{T(uid, "home_fee")}')
        await event.edit(text, buttons=_home_rows(uid, await channel_link(client)))
        return

    if data == 'p2p:exit':
        await event.answer()
        b = _bot()
        await b.show_main_menu(event, edit=True)
        return

    if data.startswith('p2p:chat:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr or uid not in (tr['buyer'], tr['seller']):
            return
        other = tr['buyer'] if uid == tr['seller'] else tr['seller']
        if tr.get('chat_open'):
            _exec('UPDATE trades SET chat_open=0 WHERE id=?', (tid,))
            await notify(client, uid, T(uid, 'chat_turned_off'))
            await notify(client, other, T(other, 'chat_off_notice'))
        else:
            _exec('UPDATE trades SET chat_open=1 WHERE id=?', (tid,))
            await notify(client, uid, T(uid, 'chat_turned_on'))
            await notify(client, other, T(other, 'chat_turned_on'))
        await update_room(client, tid)
        return

    if data.startswith('p2p:pmode:'):
        await event.answer()
        raw = data.split(':')[2]
        w = _wiz.get(uid) or {}
        if w.get('step') != 'pmode':
            return  # stale screen: this draft is not on the price-method step
        if raw == 'market' and (w.get('unit') == 'sats'
                                or (w.get('unit') == 'toman' and w.get('fiat_amount'))):
            # «live rate, no percent»: a float order at exactly the market rate
            w['price_mode'] = 'float'
            w['premium'] = 0
            _wiz[uid] = w
            await wiz_review(client, event, uid)
            return
        mode = 'float' if raw == 'market' else raw
        w['price_mode'] = mode
        if mode == 'fixed' and w.get('unit') == 'toman' and w.get('fiat_amount'):
            # toman-seller manual price: ask how many SATS for his toman amount
            w['step'] = 'sats_price'
            _wiz[uid] = w
            await event.edit(T(uid, 'wiz_sats_price',
                                fiatamt=f'{int(w["fiat_amount"]):,}',
                                fiat=fiat_word(uid, w.get('fiat_code') or 'IRT'),
                                verb=_wiz_verb(uid, w.get('side'))),
                             buttons=_wiz_cancel_row(uid))
        elif mode == 'fixed':
            w['step'] = 'price'
            # a typed number carries no unit of its own: the draft takes the
            # maker's currency here, and every later card reads the word here
            w['fiat_code'] = w.get('fiat_code') or _wiz_fiat_code(uid)
            _wiz[uid] = w
            await event.edit(T(uid, 'wiz_price', sats=fmt(w.get('sats') or 0),
                                fiat=fiat_word(uid, w['fiat_code']),
                                verb=_wiz_verb(uid, w.get('side'))),
                             buttons=_wiz_cancel_row(uid))
        elif mode == 'float' and w.get('unit') == 'sats':
            # sats + live rate: premium % adjusts the derived fiat value
            w['step'] = 'premium'
            _wiz[uid] = w
            await event.edit(T(uid, 'wiz_premium'), buttons=_prem_buttons(uid))
        elif mode == 'float' and w.get('unit') == 'toman' and w.get('fiat_amount'):
            # toman + live rate: premium % on top of the market rate
            w['step'] = 'premium'
            _wiz[uid] = w
            await event.edit(T(uid, 'wiz_premium'), buttons=_prem_buttons(uid))
        else:
            w['step'] = 'fiat_amount'
            _wiz[uid] = w
            _rate, _fiat = await bot_fiat_rate(uid)
            txt = T(uid, 'wiz_fiat_amount', fiat=fiat_word(uid, _fiat),
                    verb=_wiz_verb(uid, w.get('side')))
            await event.edit(txt)
        return


    if data.startswith('p2p:rate:'):
        await _cb_rate(client, event, uid, data)
        return

    if data.startswith('p2p:rateskip:'):
        await _cb_rateskip(client, event, uid, data)
        return

    if data.startswith('p2p:close:'):
        await _cb_close(client, event, uid, data)
        return

    if data == 'p2p:active':
        # in-progress trades list -> tap one to jump back into its live room
        await event.answer()
        rows = _rows('SELECT * FROM trades WHERE (buyer=? OR seller=?) '
                     'AND stage IN (?,?,?,?,?,?) ORDER BY id DESC',
                     (uid, uid, ST_LOCKING, ST_LOCKED, ST_FIAT, ST_PAYOUT,
                      ST_REFUND, ST_DISPUTED))
        if not rows:
            return
        if len(rows) == 1:
            await _open_room(client, uid, rows[0]['id'])
            return
        # several in progress: list them as buttons
        btns = []
        for tr in rows:
            role = T(uid, 'side_sell') if uid == tr['seller'] else T(uid, 'side_buy')
            btns.append([_btn(f'#{tr["id"]} · {role} {fmt(tr["sats"])} {sats_word(uid)}',
                              f'p2p:room:{tr["id"]}')])
        btns.append([_btn(T(uid, 'back_p2p'), 'p2p:home')])
        await event.edit(f'🔄 {T(uid, "active_title")}', buttons=btns)
        return

    if data == 'p2p:guide':
        await event.answer()
        await event.edit(T(uid, 'guide_text'),
                         buttons=[[_btn(T(uid, 'back_p2p'), 'p2p:home')]])
        return

    if data == 'p2p:market':
        await event.answer()
        await show_market(client, uid, edit_event=event, uid_view=uid)
        return

    if data.startswith('p2p:mf:') or data.startswith('p2p:mprev:') or data.startswith('p2p:mnext:') \
:
        await event.answer()
        parts = data.split(':')
        if parts[1] == 'mf':
            filt = parts[2]
            await show_market(client, uid, filt=filt, idx=0, edit_event=event)
        else:
            idx = _cb_int(data, 2)
            if idx is None or len(parts) != 4:
                return  # forged callback data
            filt = parts[3]
            step = -1 if parts[1] == 'mprev' else 1
            await show_market(client, uid, filt=filt, idx=idx + step, edit_event=event)
        return

    if data == 'p2p:new':
        await event.answer()
        await wiz_start(client, uid, edit_event=event)
        return

    if data == 'p2p:wcancel':
        await event.answer()
        _wiz.pop(uid, None)
        await on_callback(client, event, 'p2p:home')
        return

    if data.startswith('p2p:side:'):
        await event.answer()
        # `p2p:side:<sell|buy>[:<sats|toman>]` — side and unit in ONE tap
        parts = data.split(':')
        if len(parts) < 3 or parts[2] not in ('sell', 'buy') \
                or (len(parts) > 3 and parts[3] not in ('sats', 'toman')):
            return  # forged callback data
        w = _wiz.get(uid)
        if not isinstance(w, dict):
            w = {}
        w['side'] = parts[2]
        w['unit'] = parts[3] if len(parts) > 3 else 'sats'
        await _wiz_ask_amount(event, uid, w)
        return

    if data.startswith('p2p:unit:'):
        # a unit screen still open in a chat from before the four-button
        # first screen: same payload bytes, straight to the amount prompt
        await event.answer()
        w = _wiz.get(uid) or {}
        w['unit'] = data.split(':')[2]
        await _wiz_ask_amount(event, uid, w)
        return

    if data.startswith('p2p:prem:'):
        await event.answer()
        w = _wiz.get(uid) or {}
        if w.get('step') != 'premium':
            return
        val = data.split(':')[2]
        if val == 'custom':
            await event.edit(T(uid, 'wiz_premium'))
            return
        try:
            prem = float(val)
        except Exception:
            return
        notice = await _wiz_premium_done(client, uid, prem)
        if notice is None:
            await event.edit(T(uid, 'float_no_rate'))
            return
        await wiz_review(client, event, uid, notice or None)
        return

    if data == 'p2p:method':
        # optional step: write a payment method, then come back to the card
        await event.answer()
        w = _wiz.get(uid) or {}
        if w.get('step') != 'review':
            return
        w['step'] = 'method'
        w['panel'] = [getattr(event, 'chat_id', None), getattr(event, 'message_id', None)]
        _wiz[uid] = w
        await event.edit(T(uid, 'wiz_method'), buttons=[
            [_btn(T(uid, 'skip'), 'p2p:skipmethod')],
            [_btn(T(uid, 'cancel'), 'p2p:wcancel')]])
        return

    if data == 'p2p:skipmethod':
        # «رد کردن»: the prompt closes and the card comes back; a method
        # typed on an earlier visit is kept
        await event.answer()
        w = _wiz.get(uid) or {}
        if w.get('step') != 'method':
            return  # stale screen: no method prompt is open
        await wiz_review(client, event, uid)
        return

    if data.startswith('p2p:ttl:'):
        await event.answer()
        w = _wiz.get(uid) or {}
        ttl = _cb_int(data, 2)
        if ttl is None or ttl not in [r[2] for r in ORDER_TTLS] or w.get('step') != 'review':
            return  # forged / stale callback data
        w['ttl_secs'] = ttl
        _wiz[uid] = w
        await wiz_review(client, event, uid)
        return

    if data == 'p2p:publish':
        await event.answer()
        if uid in _wiz and _wiz[uid].get('published'):
            return
        oid = await wiz_publish(client, uid)
        if oid:
            if uid in _wiz:
                _wiz[uid]['published'] = True
                _wiz.pop(uid, None)
            card = await order_card(uid, get_order(oid))
            await event.edit(f'{T(uid, "published")}  (#{oid})\n\n'
                             f'{card}',
                             buttons=[[_btn(T(uid, 'back_p2p'), 'p2p:home')]])
        else:
            await event.answer('⚠️')
        return

    if data == 'p2p:mine':
        await event.answer()
        rows = _rows('SELECT * FROM orders WHERE maker=? ORDER BY id DESC LIMIT 15', (uid,))
        smap = {'open': 'mine_open', 'taken': 'mine_taken', 'done': 'mine_done',
                'canceled': 'mine_canceled', 'expired': 'mine_expired'}
        lines = []
        btns = []
        for o in rows:
            lines.append(f'#{o["id"]} · {side_word(uid, o["side"])} {fmt(o["sats"])} {sats_word(uid)} — '
                         f'{T(uid, smap.get(o["status"], "mine_open"))}')
            if o['status'] == 'open':
                btns.append([_btn(f'{T(uid, "my_cancel")} #{o["id"]}', f'p2p:ocancel:{o["id"]}')])
        text = (f'🧾 {T(uid, "my_orders")}\n\n' + ('\n'.join(lines) if lines else T(uid, 'my_empty')))
        btns.append([_btn(T(uid, 'back_p2p'), 'p2p:home')])
        await event.edit(text, buttons=btns)
        return

    if data.startswith('p2p:ocancel:'):
        oid = _cb_int(data, 2)
        if oid is None:
            await event.answer(T(uid, 'no_action'))
            return  # forged callback data
        o = get_order(oid)
        if o and o['maker'] == uid and o['status'] == 'open':
            # v33 security: a taker can claim the order between the read above
            # and this write — the UPDATE is status-guarded (closego pattern) and
            # the cancel proceeds only when it actually flipped the row
            if _exec("UPDATE orders SET status='canceled' WHERE id=? AND status='open'",
                     (oid,)).rowcount != 1:
                await event.answer(T(uid, 'no_action'))   # claimed meanwhile / duplicate press
                return
            await event.answer('⛔️')
            await channel_status(oid, '⛔️ لغو شد', delete=True)
            await on_callback(client, event, 'p2p:mine')
        else:
            await event.answer('⚠️')
        return

    if data.startswith('p2p:closeord:'):
        oid = _cb_int(data, 2)
        if oid is None:
            await event.answer(T(uid, 'no_action'))
            return  # forged callback data
        o = get_order(oid)
        if not o or o['maker'] != uid:
            await event.answer(T(uid, 'no_action'))
            return
        if o['status'] == 'taken':
            await event.answer(T(uid, 'close_ord_taken'))
            return
        if o['status'] != 'open':
            await event.answer(T(uid, 'no_action'))
            return
        await event.answer()
        gap = '\n' if lang_of(uid) == 'fa' else ''
        method = f'\n💳 {T(uid, "method_l")}: {o["method"]}' if o.get('method') else ''
        price = (await live_price_line(uid, o['sats'], o.get('premium'),
                                       list_code=order_fiat_code(o))
                 if _is_sats_float(o) else label_val(uid, 'price_l', o['price']))
        amount = label_val(uid, 'amount_l', f'{fmt(o["sats"])} {sats_word(uid)}')
        text = (f'{T(uid, "close_ord_sure")}\n\n'
                f'{side_word(uid, o["side"])}{gap}\n'
                f'{amount}\n'
                f'{price}{method}')
        await event.edit(text, buttons=[
            [_btn(T(uid, 'close_ord_yes'), f'p2p:closego:{oid}'),
             _btn(T(uid, 'cancel'), 'p2p:market')]])
        return

    if data.startswith('p2p:closego:'):
        oid = _cb_int(data, 2)
        if oid is None:
            await event.answer(T(uid, 'no_action'))
            return  # forged callback data
        o = get_order(oid)
        if not o or o['maker'] != uid:
            await event.answer(T(uid, 'no_action'))
            return
        if o['status'] == 'taken':
            # a trade claimed the order between the two taps
            await event.answer()
            await event.edit(T(uid, 'close_ord_taken'),
                             buttons=[[_btn(T(uid, 'back_p2p'), 'p2p:home')]])
            return
        if _exec("UPDATE orders SET status='canceled' WHERE id=? AND status='open'",
                 (oid,)).rowcount != 1:
            await event.answer(T(uid, 'no_action'))   # stale or duplicate press
            return
        await event.answer('⛔️')
        await channel_status(oid, '⛔️ بسته شد', delete=True)
        await event.edit(T(uid, 'close_ord_done'),
                         buttons=[[_btn(T(uid, 'back_p2p'), 'p2p:home')]])
        return

    if data.startswith('p2p:take:'):
        await event.answer()
        if live_trade_of(uid):
            await event.answer('⚠️')
            try:
                await event.edit(T(uid, 'busy_trade'), buttons=[
                    [_btn(f'{T(uid, "active_title")}', 'p2p:active')],
                    [_btn(T(uid, 'back_p2p'), 'p2p:home')]])
            except Exception:
                pass
            return
        oid = _cb_int(data, 2)
        if oid is None:
            return  # forged callback data
        o = get_order(oid)
        if not o or o['status'] != 'open':
            await event.edit(T(uid, 'order_gone'))
            return
        if o['maker'] == uid:
            await event.answer('⚠️')
            return
        text = await _take_confirm_text(uid, o)
        await event.edit(text, buttons=[
            [_btn(T(uid, 'take_yes'), f'p2p:takego:{oid}'),
             _btn('«', 'p2p:market')]])
        return

    if data.startswith('p2p:takego:'):
        await event.answer()
        oid = _cb_int(data, 2)
        if oid is None:
            return  # forged callback data
        tid = await take_order(client, uid, oid)
        if tid is None:
            await event.edit(T(uid, 'order_gone'))
            return
        await event.answer('🤝')
        return

    if data.startswith('p2p:room:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        await _open_room(client, uid, tid)
        return

    if data.startswith('p2p:lock:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr:
            return
        await _edit_event_room(event, uid, tr, confirm='lock')
        return

    if data.startswith('p2p:lockgo:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        try:
            await event.edit(T(uid, 'busy_locking'), buttons=None)
        except Exception:
            pass
        asyncio.get_event_loop().create_task(do_lock(client, uid, tid))
        return

    if data.startswith('p2p:fiat:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr:
            return
        await _edit_event_room(event, uid, tr, confirm='fiat')
        return

    if data.startswith('p2p:fiatgo:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        try:
            await event.edit(T(uid, 'busy_fiating'), buttons=None)
        except Exception:
            pass
        await do_fiat(client, uid, tid)
        return

    if data.startswith('p2p:rel:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr:
            return
        await _edit_event_room(event, uid, tr, confirm='rel')
        return

    if data.startswith('p2p:relgo:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        try:
            await event.edit(T(uid, 'st_payout'), buttons=None)
        except Exception:
            pass
        asyncio.get_event_loop().create_task(do_release(client, uid, tid))
        return

    if data.startswith('p2p:cx:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr:
            return
        await _edit_event_room(event, uid, tr, confirm='cx')
        return

    if data.startswith('p2p:cxgo:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        await request_cancel(client, uid, tid)
        return

    if data.startswith('p2p:dsp:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr:
            return
        await _edit_event_room(event, uid, tr, confirm='dispute')
        return

    if data.startswith('p2p:dspgo:'):
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr or uid not in (tr['buyer'], tr['seller']) or tr['stage'] not in (ST_LOCKED, ST_FIAT, ST_DISPUTED):
            await notify(client, uid, T(uid, 'no_action'))
            return
        _wiz[f'dsp:{uid}'] = tid  # capture optional note as next text
        # in-place: the confirm row becomes the note prompt — no leftover buttons
        await event.edit(T(uid, 'dispute_note'),
                         buttons=[[_btn('«', f'p2p:room:{tid}')]])
        return

    # ---- پنل ادمین ----
    if data.startswith('p2p:admhold:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if not tr:
            await event.edit(T(uid, 'trade_missing')); return
        attempt = _one('SELECT * FROM escrow_fee_attempts WHERE trade_id=?', (tr['id'],))
        unknown = T(uid, 'unknown')
        text = T(uid, 'hold_detail', id=tr['id'], stage=stage_label(uid, tr['stage']), buyer=tr['buyer'], seller=tr['seller'], lock=tr['lock_pay_id'] or unknown, payout=tr['payout_id'] or unknown, refund=tr['refund_id'] or unknown, fee=tr['fee'], tries=tr['fee_tries'], fee_id=(attempt or {}).get('payment_id') or unknown)
        # conflict evidence for invalidated / conflicted holds
        conflicts = _hold_conflict_lines(tr, attempt)
        if conflicts:
            text += T(uid, 'hold_conflict_title', lines='\n'.join(conflicts))
        buttons = []
        settled = {r['kind'] for r in _rows('SELECT kind FROM escrow_adjudications WHERE trade_id=?', (tr['id'],))}
        # settle buttons only where bound evidence can exist and none is recorded yet
        if tr['payout_id'] and 'payout' not in settled and tr['stage'] in (ST_PAYOUT, ST_DONE):
            buttons.append([_btn(T(uid, 'mark_settled_payout'), f'p2p:adjudicate:payout:{tr["id"]}')])
        if tr['refund_id'] and 'refund' not in settled and tr['stage'] == ST_REFUND:
            buttons.append([_btn(T(uid, 'mark_settled_refund'), f'p2p:adjudicate:refund:{tr["id"]}')])
        if (attempt or {}).get('payment_id') and 'fee' not in settled and tr['stage'] == ST_DONE and not tr['fee_paid']:
            buttons.append([_btn(T(uid, 'mark_settled_fee'), f'p2p:adjudicate:fee:{tr["id"]}')])
        # one-attempt fee send: only with an adjudicated, conflict-free payout and no prior attempt
        if tr['stage'] == ST_DONE and not tr['fee_paid'] and not tr['fee_tries'] and not attempt:
            proof = _one("SELECT a.payment_id FROM escrow_adjudications a JOIN escrow_events e ON e.id=a.event_id "
                         "WHERE a.trade_id=? AND a.kind='payout' AND e.conflict=0 AND e.direction='SEND' "
                         "AND e.amount=a.amount AND e.status='COMPLETED' AND e.payment_id=a.payment_id "
                         "AND EXISTS (SELECT 1 FROM escrow_observations o WHERE o.event_id=e.id "
                         "AND o.direction='SEND' AND o.amount=e.amount AND o.status='COMPLETED')", (tr['id'],))
            if proof and proof.get('payment_id') == tr['payout_id']:
                buttons.append([_btn(T(uid, 'send_fee'), f'p2p:feeconfirm:{tr["id"]}')])
        # legacy trades resolve through the dispute case (acknowledgement path)
        if (tr['safety_version'] or 0) < 1 and tr['stage'] in (ST_LOCKED, ST_FIAT, ST_DISPUTED):
            buttons.append([_btn(T(uid, 'hold_open_case'), f'p2p:admcase:{tr["id"]}')])
        buttons.append(_back_row(uid))
        await event.edit(text, buttons=buttons, parse_mode=None)
        return
    if data.startswith('p2p:adjudicate:'):
        if await _admin_gate(event, uid):
            return
        parts = data.split(':')
        tid = _cb_int(data, 3) if len(parts) == 4 else None
        if tid is None:
            await event.answer(T(uid, 'no_action'), alert=True); return  # forged
        kind = parts[2]
        result = admin_adjudicate(uid, tid, kind)
        if result == 'settled':
            await deliver_trade_notices(client, int(tid))
            tr_done = get_trade(int(tid))
            if tr_done and tr_done['stage'] == ST_DONE:
                schedule_done_announce(int(tid))
        await event.answer(T(uid, 'result_' + result.replace(' ', '_')), alert=True)
        return
    if data.startswith('p2p:feeconfirm:'):
        if await _admin_gate(event, uid):
            return
        tid = _cb_int(data, 2)
        if tid is None:
            await event.answer(T(uid, 'no_action'), alert=True); return  # forged
        tr = get_trade(tid)
        if not tr or tr['stage'] != ST_DONE or tr['fee_paid'] or tr['fee_tries'] \
                or _one('SELECT 1 FROM escrow_fee_attempts WHERE trade_id=?', (tid,)):
            await event.answer(T(uid, 'result_held'), alert=True); return
        nonce = issue_escrow_confirmation(uid, tid, 'fee')
        await event.answer()
        await event.edit(T(uid, 'confirm_fee_text', fee=tr['fee']), buttons=[[_btn(T(uid, 'confirm_fee'), f'p2p:feesend:{tid}:{nonce}')], [_btn(T(uid, 'cancel_admin'), f'p2p:admhold:{tid}')]])
        return
    if data.startswith('p2p:feesend:'):
        if await _admin_gate(event, uid):
            return
        parts = data.split(':')
        if len(parts) != 4 or not parts[2].isdigit() or not consume_escrow_confirmation(uid, int(parts[2]), 'fee', parts[3]):
            await event.answer(T(uid, 'confirmation_invalid'), alert=True); return
        await event.answer()
        result = await admin_send_fee(client, uid, int(parts[2]))
        await event.respond(T(uid, 'result_held') if result.startswith('held') else T(uid, 'result_' + result.replace(' ', '_')))
        return
    if data.startswith('p2p:admevent:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        eid = _cb_int(data, 2)
        if eid is None:
            return  # forged callback data
        row = _one('SELECT * FROM escrow_events WHERE id=?', (eid,))
        if not row:
            await event.edit(T(uid, 'event_missing')); return
        observations = _rows('SELECT direction,amount,status FROM escrow_observations WHERE event_id=? ORDER BY observed_at', (eid,))
        evidence = '\n'.join(f'{r["direction"]} {r["amount"]} · {r["status"]}' for r in observations)
        text = T(uid, 'event_detail', id=eid, pid=row['payment_id'] or T(uid, 'unknown'), direction=row['direction'], amount=row['amount'], status=row['status'], conflict=row['conflict'], evidence=evidence, review=row['review_note'] or T(uid, 'not_reviewed'))
        buttons = [[_btn(T(uid, 'record_evidence'), f'p2p:admreview:{eid}')], _back_row(uid)]
        await event.edit(text, buttons=buttons, parse_mode=None)
        return
    if data.startswith('p2p:admreview:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        eid = _cb_int(data, 2)
        if eid is None:
            return  # forged callback data
        _wiz[f'adm:{uid}'] = {'m': 'event_review', 'id': eid, 'ts': time.time()}
        await event.edit(T(uid, 'event_review_prompt'))
        return
    if data.startswith('p2p:admcase:'):
        if await _admin_gate(event, uid):
            return
        # loading toast: the case view performs wallet/username lookups
        await event.answer(T(uid, 'adm_loading_case'))
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        await admin_case_view(client, uid, tid, edit_event=event)
        return
    if data.startswith('p2p:admchat:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        await event.edit(chat_summary(tid, 60, uid=uid),
                         buttons=[[_btn(T(uid, 'adm_case_back'), f'p2p:admcase:{tid}')]])
        return
    if data.startswith('p2p:adm:unban:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        tuid = _cb_int(data, 3)
        if tuid is None:
            return  # forged callback data
        unban_user(tuid)
        try:
            await notify(client, tuid, T(tuid, 'adm_unban_notify'))
        except Exception:
            pass
        await admin_banlist(client, uid, edit_event=event)
        return
    if data.startswith('p2p:adm:admdel:'):
        if uid != admin_id():
            await event.answer(T(uid, 'adm_owner_only'), alert=True); return
        await event.answer()
        target = _cb_int(data, 3)
        if target is None:
            return  # forged callback data
        _exec('DELETE FROM p2p_admins WHERE uid=?', (target,))
        await admin_admins(client, uid, edit_event=event)
        return
    if data == 'p2p:adm':
        if await _admin_gate(event, uid):
            return
        await event.answer()
        await admin_panel(client, uid, edit_event=event)
        return
    if data == 'p2p:adm:disputes':
        if await _admin_gate(event, uid):
            return
        await event.answer()
        await admin_disputes(client, uid, edit_event=event)
        return
    if data == 'p2p:adm:ban':
        if await _admin_gate(event, uid):
            return
        await event.answer()
        _wiz[f'adm:{uid}'] = {'m': 'ban', 'ts': time.time()}
        await event.edit(T(uid, 'adm_ban_prompt'),
                         buttons=[_back_row(uid)])
        return
    if data == 'p2p:adm:banlist':
        if await _admin_gate(event, uid):
            return
        await event.answer()
        await admin_banlist(client, uid, edit_event=event)
        return
    if data == 'p2p:adm:admins':
        if await _admin_gate(event, uid):
            return
        await event.answer()
        await admin_admins(client, uid, edit_event=event)
        return
    if data == 'p2p:adm:admadd':
        if uid != admin_id():
            await event.answer(T(uid, 'adm_owner_only_add'), alert=True); return
        await event.answer()
        _wiz[f'adm:{uid}'] = {'m': 'admadd', 'ts': time.time()}
        await event.edit(T(uid, 'adm_add_prompt'),
                         buttons=[_back_row(uid)])
        return
    if data.startswith('p2p:adm:banok:'):
        if await _admin_gate(event, uid):
            return
        st = _wiz.get(f'adm:{uid}')
        if (not isinstance(st, dict) or st.get('m') != 'ban2'
                or time.time() - (st.get('ts') or 0) > 900):
            await event.answer(T(uid, 'adm_ban_expired'), alert=True); return
        target = _cb_int(data, 3)
        if target is None or target != st.get('target'):
            await event.answer(T(uid, 'adm_ban_mismatch'), alert=True); return
        await event.answer()
        _wiz.pop(f'adm:{uid}', None)
        reason = st.get('reason', '')
        ban_user(target, reason)
        try:
            await notify(client, target, T(target, 'adm_ban_notify'))
        except Exception:
            pass
        await audit(client, 0, 'P2P BAN', f'{target} — {reason or "—"} (by {uid})')
        await admin_banlist(client, uid, edit_event=event)
        return
    if data.startswith('p2p:adm:cxlive:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        tid = _cb_int(data, 3)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if tr and tr['stage'] == ST_LOCKING:
            cur = _exec("UPDATE trades SET stage=?, updated=? WHERE id=? AND stage=? AND COALESCE(safety_version,0)>=1 AND COALESCE(lock_sent,0)=0",
                        (ST_CANCELED, time.time(), tid, ST_LOCKING))
            if cur.rowcount != 1:
                await event.respond(T(uid, 'adm_cx_inflight'))
                return
            _exec("UPDATE orders SET status='open', taken_at=NULL WHERE id=? AND status='taken'",
                  (tr['order_id'],))
            for party in (tr['buyer'], tr['seller']):
                await notify(client, party, T(party, 'cx_solo'))
            await channel_status(tr['order_id'], '⛔️ لغو شد', delete=True)
            await update_room(client, tid)
            await audit(client, 0, 'P2P ADMIN CANCEL', f'trade #{tid} (by {uid})')
            await event.respond(T(uid, 'adm_cx_done', id=tid))
        else:
            await event.respond(T(uid, 'adm_cx_only_locking'))
        return
    if data.startswith('p2p:legacyack:'):
        if await _admin_gate(event, uid):
            return
        parts = data.split(':')
        if len(parts) != 5 or parts[2] not in ('release', 'refund') or not parts[3].isdigit():
            await event.answer(T(uid, 'confirmation_invalid'), alert=True); return
        action, tid = parts[2], int(parts[3])
        if not consume_escrow_confirmation(uid, tid, 'legacy_' + action, parts[4]):
            await event.answer(T(uid, 'confirmation_invalid'), alert=True); return
        tr = get_trade(tid)
        if not tr or (tr['safety_version'] or 0) >= 1:
            await event.answer(T(uid, 'legacy_none'), alert=True); return
        _exec('INSERT INTO escrow_admin_actions(trade_id,kind,admin_uid,acted_at) VALUES (?,?,?,?)', (tid, 'legacy_ack_' + action, uid, time.time()))
        await event.answer()
        if action == 'release':
            await admin_release(client, tid, legacy_ack=True, actor=uid)
        else:
            await admin_refund(client, tid, legacy_ack=True, actor=uid)
        await event.respond(T(uid, 'legacy_recorded'))
        return
    if data.startswith('p2p:admrel:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if tr and (tr['safety_version'] or 0) < 1:
            nonce = issue_escrow_confirmation(uid, tid, 'legacy_release')
            await event.edit(T(uid, 'legacy_warning'), buttons=[[_btn(T(uid, 'legacy_release'), f'p2p:legacyack:release:{tid}:{nonce}')], [_btn(T(uid, 'cancel_admin'), f'p2p:admcase:{tid}')]])
            return
        await admin_release(client, tid)
        await notify(client, uid, T(uid, 'admin_check_status', id=tid))
        return

    if data.startswith('p2p:admref:'):
        if await _admin_gate(event, uid):
            return
        await event.answer()
        tid = _cb_int(data, 2)
        if tid is None:
            return  # forged callback data
        tr = get_trade(tid)
        if tr and (tr['safety_version'] or 0) < 1:
            nonce = issue_escrow_confirmation(uid, tid, 'legacy_refund')
            await event.edit(T(uid, 'legacy_warning'), buttons=[[_btn(T(uid, 'legacy_refund'), f'p2p:legacyack:refund:{tid}:{nonce}')], [_btn(T(uid, 'cancel_admin'), f'p2p:admcase:{tid}')]])
            return
        await admin_refund(client, tid)
        await notify(client, uid, T(uid, 'admin_check_status', id=tid))
        return

    await event.answer()


async def _edit_event_room(event, uid, tr, confirm):
    if not tr or uid not in (tr['buyer'], tr['seller']):
        return
    await event.edit(room_text(uid, tr), buttons=room_buttons(uid, tr, confirm=confirm))


# ==================== routing: text (wizard + anonymous chat) ====================

async def on_text(client, event, text):
    """Returns True when the p2p section consumed this text."""
    uid = event.sender_id
    init_db()
    if not is_p2p_admin(uid) and not enabled_for(uid):
        return False

    if not text and any(getattr(event, kind, None) for kind in ('media', 'photo', 'document', 'audio', 'video', 'voice')):
        return False

    # dispute note capture
    key = f'dsp:{uid}'
    if key in _wiz:
        tid = _wiz.pop(key)
        opened = await open_dispute(client, uid, tid, reason=text)
        if opened:
            await event.respond(T(uid, 'dispute_open'))
        return True

    # admin panel input capture (ban uid / add admin)
    akey = f'adm:{uid}'
    if akey in _wiz:
        st = _wiz.pop(akey)
        mode = st.get('m') if isinstance(st, dict) else None
        if not is_p2p_admin(uid) or not mode or time.time() - (st.get('ts') or 0) > 900:
            return True
        if mode == 'event_review':
            if review_escrow_event(uid, st.get('id'), text):
                await event.respond(T(uid, 'event_review_saved'))
            else:
                await event.respond(T(uid, 'event_review_failed'))
            return True
        if mode == 'admadd' and uid != admin_id():
            await event.respond(T(uid, 'adm_owner_only_add'))
            return True
        parts = text.split(None, 1)
        try:
            target = int(parts[0].strip().lstrip('@'))
        except Exception:
            await event.respond(T(uid, 'adm_invalid_uid'))
            _wiz[akey] = {'m': mode, 'ts': time.time()}
            return True
        reason = parts[1].strip() if len(parts) > 1 else ''
        if mode == 'ban':
            if target == uid:
                await event.respond(T(uid, 'adm_ban_self'))
                return True
            _wiz[akey] = {'m': 'ban2', 'target': target, 'reason': reason, 'ts': time.time()}
            lines = [T(uid, 'adm_ban_confirm'), '', T(uid, 'adm_ban_user', target=target)]
            if reason:
                lines.append(T(uid, 'adm_ban_reason', reason=reason))
            kb = [[_btn(T(uid, 'adm_ban_yes'), f'p2p:adm:banok:{target}'), _btn(T(uid, 'adm_ban_no'), 'p2p:adm')]]
            lt = live_trade_of(target)
            if lt:
                lines.append(T(uid, 'adm_ban_active', id=lt['id'], stage=lt['stage']))
                if lt['stage'] == ST_LOCKING:
                    lines.append(T(uid, 'adm_ban_locking_hint'))
                    kb.insert(1, [_btn(T(uid, 'adm_cx_btn', id=lt['id']), f'p2p:adm:cxlive:{lt["id"]}')])
                else:
                    lines.append(T(uid, 'adm_ban_money_hint'))
            await event.respond('\n'.join(lines), buttons=kb)
            return True
        elif mode == 'admadd':
            if is_banned(target):
                await event.respond(T(uid, 'adm_banned_target'))
                return True
            _exec('INSERT OR REPLACE INTO p2p_admins (uid, added_by, at) VALUES (?,?,?)',
                  (target, uid, time.time()))
            try:
                await notify(client, target, T(target, 'adm_added_notify'))
            except Exception:
                pass
            await event.respond(T(uid, 'adm_added', target=target))
            await audit(client, 0, 'P2P ADMIN ADD', f'{target} (by {uid})')
        return True

    # anonymous trade chat — only when the chat toggle is ON for this trade
    tr = active_trade_of(uid)
    if tr and tr.get('chat_open') and tr['stage'] in (ST_LOCKING, ST_LOCKED, ST_FIAT, ST_DISPUTED, ST_PAYOUT, ST_REFUND, ST_DONE, ST_REFUNDED):
        # don't trap payment inputs — let the wallet's send flow take them
        try:
            b = _bot()
            if b._looks_like_payment_input(text):
                return False
        except Exception:
            pass
        other = tr['buyer'] if uid == tr['seller'] else tr['seller']
        try:
            _exec('INSERT INTO chat_msgs (tid, uid, text, at) VALUES (?,?,?,?)',
                  (tr['id'], uid, text[:500], time.time()))
        except Exception:
            pass
        try:
            # v33 security: the body is the OTHER user's free text — send it
            # plain, never through the client's default Markdown (links,
            # mentions and formatting a user could plant in a bot message).
            await client.send_message(other, T(uid, 'chat_relay_msg',
                                               tid=tr['id'], text=text),
                                      parse_mode=None)
            await event.respond(T(uid, 'msg_sent'))
        except Exception as e:
            logging.error(f'p2p chat relay {uid}: {e}')
            await event.respond(T(uid, 'msg_fail'))
        return True

    # wizard capture — LAST: an open trade room's chat always outranks a
    # half-finished order wizard, so a stale step can never swallow room text
    w = _wiz.get(uid)
    if w and isinstance(w, dict) and w.get('step') in ('amount', 'price', 'sats_price', 'method', 'fiat_amount', 'premium', 'unit', 'pmode'):
        # the review card is button-only (its step is not in this tuple):
        # free text while it is up falls through to chat/wallet
        result = await wiz_text(client, event, uid, text)
        if result and _wiz.get(uid) is w:
            _wiz[uid] = w          # persist mutations back to the shelf
        return result
    return False


async def on_photo(client, event):
    """Relay a photo through the anonymous trade chat (receipts etc.).
    Returns True when consumed."""
    uid = event.sender_id
    init_db()
    if not enabled_for(uid):
        return False
    tr = active_trade_of(uid)
    if not tr or not tr.get('chat_open') or tr['stage'] not in (ST_LOCKING, ST_LOCKED, ST_FIAT, ST_DISPUTED, ST_PAYOUT, ST_REFUND, ST_DONE, ST_REFUNDED):
        return False
    other = tr['buyer'] if uid == tr['seller'] else tr['seller']
    # v33 security: a FORWARDED photo is not the sender's own proof (a screenshot
    # of somebody else's receipt) — flag it in the relay caption, the stored
    # chat row and the admin case view
    fwd = bool(getattr(event, 'fwd_from', None))
    try:
        _exec('INSERT INTO chat_msgs (tid, uid, text, at, fwd) VALUES (?,?,?,?,?)',
              (tr['id'], uid, '[📷 عکس]', time.time(), 1 if fwd else 0))
    except Exception:
        pass
    try:
        caption = f'💬 #{tr["id"]}'
        if fwd:
            caption = f'{T(other, "fwd_mark")} {caption}'
        await client.send_file(other, event.photo, caption=caption)
        await event.respond('✅')
        return True
    except Exception as e:
        logging.error(f'p2p photo relay {uid}: {e}')
        try:
            await event.respond('⚠️')
        except Exception:
            pass
        return True


async def on_media(client, event):
    """Relay photos only; unsupported media remains with the wallet handler."""
    if not getattr(event, 'photo', None):
        return False
    return await on_photo(client, event)


# ==================== main-menu hook ====================

async def _open_room(client, uid, tid):
    """Open (or re-open) the live trade room for one party.
    Always sends a FRESH message and deletes the stale one — keeps chat clean."""
    tr = get_trade(tid)
    if not tr or uid not in (tr['buyer'], tr['seller']):
        return
    panels = json.loads(tr.get('panels') or '{}')
    if str(uid) in panels:
        chat_id, msg_id = panels[str(uid)]
        try:
            await client.delete_messages(chat_id, msg_id)
        except Exception:
            pass
        await _del_pin_note(client, chat_id, msg_id)
    try:
        msg = await _send_panel(client, uid, room_text(uid, tr),
                                room_buttons(uid, tr))
        panels[str(uid)] = [msg.chat_id, msg.id]
        _exec('UPDATE trades SET panels=? WHERE id=?', (json.dumps(panels), tid))
    except Exception as e:
        logging.error(f'p2p room open {uid}: {e}')


def active_trade_count(uid):
    try:
        row = _one('SELECT COUNT(*) AS c FROM trades WHERE (buyer=? OR seller=?) '
                   'AND stage IN (?,?,?,?,?,?)',
                   (uid, uid, ST_LOCKING, ST_LOCKED, ST_FIAT, ST_PAYOUT,
                    ST_DISPUTED, ST_REFUND))
        return row['c'] if row else 0
    except Exception:
        return 0


def main_menu_button(uid):
    """Returns the P2P button for the bot's main menu, or None when hidden.
    The wallet menu puts it in the money row next to Convert; the label is
    the plain «معامله» and an in-progress badge jumps straight back
    into the trade room."""
    if not enabled_for(uid):
        return None
    n = active_trade_count(uid)
    label = T(uid, 'p2p_btn')
    if n > 0:
        return _btn(f"{label} {T(uid, 'p2p_btn_active', n=n)}", 'p2p')
    return _btn(label, 'p2p')

async def deep_link_take(client, uid, oid):
    """Channel deep link → same path as pressing Take inside the bot."""
    init_db()
    o = get_order(oid)
    if not o or o['status'] != 'open':
        await _send_panel(client, uid, T(uid, 'order_gone'),
                          [[_btn(T(uid, 'back_p2p'), 'p2p:home')]])
        return
    if o['maker'] == uid:
        await _send_panel(client, uid, T(uid, 'own_order_note'),
                          [[_btn(T(uid, 'back_p2p'), 'p2p:home')]])
        return
    if live_trade_of(uid):
        await _send_panel(client, uid, T(uid, 'busy_trade'),
                          [[_btn(T(uid, 'active_title'), 'p2p:active')],
                           [_btn(T(uid, 'back_p2p'), 'p2p:home')]])
        return
    text = await _take_confirm_text(uid, o)
    await _send_panel(client, uid, text, buttons=[
        [_btn(T(uid, 'take_yes'), f'p2p:takego:{oid}')],
        [_btn(T(uid, 'back_p2p'), 'p2p:home')]])
