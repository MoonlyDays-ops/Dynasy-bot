"""SQLite operations for Dynasty warn work-off: does not depend on discord.py."""

def init_warn_storage(db):
    with db.conn:
        db.conn.executescript("""
        CREATE TABLE IF NOT EXISTS warn_settings (
          guild_id INTEGER PRIMARY KEY,
          panel_channel_id INTEGER,
          review_channel_id INTEGER,
          panel_message_id INTEGER,
          issuer_role_ids TEXT NOT NULL DEFAULT '',
          reviewer_role_ids TEXT NOT NULL DEFAULT '',
          ping_role_id INTEGER
        );
        CREATE TABLE IF NOT EXISTS warn_reports (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          guild_id INTEGER NOT NULL,
          author_id INTEGER NOT NULL,
          issuer_id INTEGER NOT NULL,
          reason TEXT NOT NULL,
          warned_on TEXT NOT NULL,
          proof_url TEXT NOT NULL DEFAULT '',
          message_id INTEGER UNIQUE,
          channel_id INTEGER,
          status TEXT NOT NULL DEFAULT 'pending',
          reviewer_id INTEGER,
          decision_reason TEXT,
          submitted_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
          decided_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_warn_guild ON warn_reports(guild_id,status);
        """)


def get_settings(db, guild_id):
    with db.conn:
        db.conn.execute("INSERT OR IGNORE INTO warn_settings(guild_id) VALUES(?)", (guild_id,))
    return db.conn.execute("SELECT * FROM warn_settings WHERE guild_id=?", (guild_id,)).fetchone()



def update_settings(db, guild_id, **kwargs):
    allowed = {"panel_channel_id", "review_channel_id", "panel_message_id", "issuer_role_ids", "reviewer_role_ids", "ping_role_id"}
    if not kwargs or set(kwargs)-allowed:
        raise ValueError("Неизвестный параметр системы варнов")
    get_settings(db,guild_id)
    with db.conn:
        db.conn.execute("UPDATE warn_settings SET " + ", ".join(k+"=?" for k in kwargs) + " WHERE guild_id=?",
                        (*kwargs.values(),guild_id))


def role_ids(value):
    return {int(i) for i in (value or "").split(",") if i.isdigit()}


def create_report(db, guild_id, author_id, issuer_id, reason, warned_on):
    with db.conn:
        row=db.conn.execute("INSERT INTO warn_reports(guild_id,author_id,issuer_id,reason,warned_on) VALUES(?,?,?,?,?)",
                             (guild_id,author_id,issuer_id,reason,warned_on))
    return row.lastrowid


def attach_report(db, report_id, message_id, channel_id, proof_url):
    with db.conn:
        db.conn.execute("UPDATE warn_reports SET message_id=?,channel_id=?,proof_url=? WHERE id=? AND status='pending'",
                        (message_id,channel_id,proof_url,report_id))


def remove_unpublished_report(db,report_id):
    with db.conn:
        db.conn.execute("DELETE FROM warn_reports WHERE id=? AND message_id IS NULL",(report_id,))


def by_message(db,message_id):
    return db.conn.execute("SELECT * FROM warn_reports WHERE message_id=?",(message_id,)).fetchone()


def decide(db,report_id,status,reviewer_id,reason):
    if status not in ("approved", "rejected"):
        raise ValueError("Неверное решение")
    with db.conn:
        cur=db.conn.execute("""UPDATE warn_reports SET status=?,reviewer_id=?,decision_reason=?,decided_at=CURRENT_TIMESTAMP
                        WHERE id=? AND status='pending'""",(status,reviewer_id,reason,report_id))
    return cur.rowcount==1


