"""v33: single source of truth for the data directory.

The code can live anywhere (e.g. /opt/zap-lnbot); the DATA — bot DB, p2p DB,
.env, escrow wallet + seed — lives in ONE directory, the data dir:

    ZAP_DATA_DIR=/path/to/data   when set in the real process environment
    otherwise                      the working directory
                                  (systemd: WorkingDirectory=/opt/zap-lnbot)

Resolved once, at import, BEFORE .env is read (ENV_PATH depends on it), so
ZAP_DATA_DIR itself cannot come from .env. Assignment-only module body:
importing it has no side effects.
"""

import os

DATA_DIR = os.path.abspath(os.environ.get("ZAP_DATA_DIR") or os.getcwd())
ENV_PATH = os.path.join(DATA_DIR, '.env')
DB_PATH = os.path.join(DATA_DIR, 'db-bot.sqlite')
P2P_DB_PATH = os.path.join(DATA_DIR, 'p2p.db')
ESCROW_STORAGE_DIR = os.path.join(DATA_DIR, '.p2p_escrow')
ESCROW_SEED_PATH = os.path.join(DATA_DIR, '.p2p_escrow_seed')
