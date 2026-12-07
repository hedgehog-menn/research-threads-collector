"""Merge the two US 2026 databases and split them at Election Day.

    python scripts/merge_split_us2026.py            # merge + re-tag + split
    python scripts/merge_split_us2026.py --split-only   # re-split an existing merged DB

Inputs (never modified): threads_us2026_campaign.db (historical, Sep-Nov 9) and
threads_us2026.db (live rounds 2026-11-10..17). They overlap: the same posts and users
were seen by both, and both hold posts from either side of Election Day.

1. threads_us2026_merged.db - every post, user, snapshot and page visit from both.
   Posts seen by both: the later scrape's row (engagement counts closer to final), with
   the strongest found_as, the earliest first_scraped_at, and a 'post:<url>' source kept
   if either copy had one (that link is what makes a thread reply on-topic).
   posts.collected_in = campaign / live / both. Users seen by both: the later-seen row,
   with the location fields of whichever copy was looked up last.
   visits.source_db says which collection logged the page load.
   post_topics is rebuilt with one topic (topics/us2026_en.json, the shared rules), so
   "on-topic" means the same thing in both halves. Feature tables are not copied
   (recompute them per dataset).
2. threads_us2026_before.db - posts with taken_at in [2026-09-01, Election Day).
   threads_us2026_after.db  - posts with taken_at in [Election Day, 2026-11-18).
   Boundaries are midnight US Eastern time (EDT on Sep 1, EST from Nov 1).
   **Threads go by their ORIGINAL post's date (KT, 2026-12-07); replies can have any date.**
   posts.anchor_at is that date, posts.anchor_pk the original post, posts.anchor_how how it
   was found: 'own' (an original post), 'page' (a reply collected on the original's post
   page, linked by posts.source = 'post:<url>'), 'page_root' (the page's post was itself a
   reply; followed thread_root_pk up to an original), 'root' (a reply seen elsewhere;
   followed thread_root_pk, which is often the immediate parent, up to an original), and
   'own_fallback' (a reply whose original is not in the DB: its own date is used).
   Users are kept if they authored a post in the set. All visits are kept (provenance).
   The after set's originals end 2026-11-17, the last live collection day: later posts exist
   only as profile pages opened during location lookups, not as topic collection.
"""
import argparse
import os
import sqlite3
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CAMPAIGN = os.path.join(ROOT, "threads_us2026_campaign.db")
LIVE = os.path.join(ROOT, "threads_us2026.db")
MERGED = os.path.join(ROOT, "threads_us2026_merged.db")
BEFORE = os.path.join(ROOT, "threads_us2026_before.db")
AFTER = os.path.join(ROOT, "threads_us2026_after.db")
TOPIC_FILE = os.path.join(ROOT, "topics", "us2026_en.json")
TOPIC = "us2026_en"

START = 1788235200      # 2026-09-01 00:00 EDT  (04:00 UTC)
ELECTION = 1793682000   # 2026-11-03 00:00 EST  (05:00 UTC)
END = 1794978000        # 2026-11-18 00:00 EST  (05:00 UTC), exclusive

CORE = ("users", "posts", "post_snapshots", "visits", "post_topics")
ROLE_RANK = {"other": 0, "quoted": 1, "parent": 2, "reply": 3, "result": 4}


def merge():
    for f in (MERGED, MERGED + "-journal"):
        if os.path.exists(f):
            os.remove(f)
    src = sqlite3.connect(f"file:{CAMPAIGN}?mode=ro", uri=True)
    src.execute(f"VACUUM INTO '{MERGED}'")
    src.close()
    db = sqlite3.connect(MERGED)
    for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
        if t not in CORE:
            db.execute(f"DROP TABLE {t}")
    db.execute("ATTACH ? AS l", (f"file:{LIVE}?mode=ro",))
    db.execute("ALTER TABLE posts ADD COLUMN collected_in TEXT")
    db.execute("UPDATE posts SET collected_in = 'campaign'")
    db.execute("ALTER TABLE visits ADD COLUMN source_db TEXT")
    db.execute("UPDATE visits SET source_db = 'campaign'")

    cols = [r[1] for r in db.execute("PRAGMA table_info(posts)") if r[1] != "collected_in"]
    clist = ", ".join(cols)
    # posts both have (before the live-only insert, or those would match themselves)
    both = db.execute(f"""SELECT {", ".join("m." + c for c in cols)}, {", ".join("q." + c for c in cols)}
                          FROM main.posts m JOIN l.posts q ON q.pk = m.pk""").fetchall()
    n = len(cols)
    ix = {c: i for i, c in enumerate(cols)}
    rows = []
    for r in both:
        a, b = list(r[:n]), list(r[n:])                   # a = campaign, b = live
        newer, other = (b, a) if (b[ix["last_scraped_at"]] or 0) > (a[ix["last_scraped_at"]] or 0) else (a, b)
        out = list(newer)
        fa, fb = a[ix["found_as"]], b[ix["found_as"]]
        out[ix["found_as"]] = max((fa, fb), key=lambda x: ROLE_RANK.get(x, -1))
        firsts = [x for x in (a[ix["first_scraped_at"]], b[ix["first_scraped_at"]]) if x]
        out[ix["first_scraped_at"]] = min(firsts) if firsts else None
        src_new, src_old = newer[ix["source"]] or "", other[ix["source"]] or ""
        if not src_new.startswith("post:") and src_old.startswith("post:"):
            out[ix["source"]] = src_old
        rows.append(out)
    sets = ", ".join(f"{c} = ?" for c in cols if c != "pk")
    db.executemany(f"UPDATE posts SET {sets}, collected_in = 'both' WHERE pk = ?",
                   [[v for c, v in zip(cols, r) if c != "pk"] + [r[ix["pk"]]] for r in rows])
    # posts only the live DB has
    db.execute(f"""INSERT INTO posts ({clist}, collected_in)
                   SELECT {clist}, 'live' FROM l.posts WHERE pk NOT IN (SELECT pk FROM main.posts)""")

    # users
    ucols = [r[1] for r in db.execute("PRAGMA table_info(users)")]
    ulist = ", ".join(ucols)
    loc = ("country", "country_raw", "country_checked_at", "lookup_reason", "gone_at")
    uix = {c: i for i, c in enumerate(ucols)}
    m = len(ucols)
    urows = []
    for r in db.execute(f"""SELECT {", ".join("m." + c for c in ucols)}, {", ".join("q." + c for c in ucols)}
                            FROM main.users m JOIN l.users q ON q.pk = m.pk""").fetchall():
        a, b = list(r[:m]), list(r[m:])
        out = list(b if (b[uix["last_seen"]] or 0) > (a[uix["last_seen"]] or 0) else a)
        checked = max((a, b), key=lambda x: x[uix["country_checked_at"]] or 0)
        for c in loc:
            out[uix[c]] = checked[uix[c]]
        fs = [x for x in (a[uix["first_seen"]], b[uix["first_seen"]]) if x]
        out[uix["first_seen"]] = min(fs) if fs else None
        out[uix["last_seen"]] = max(a[uix["last_seen"]] or 0, b[uix["last_seen"]] or 0) or None
        urows.append(out)
    usets = ", ".join(f"{c} = ?" for c in ucols if c != "pk")
    db.executemany(f"UPDATE users SET {usets} WHERE pk = ?",
                   [[v for c, v in zip(ucols, r) if c != "pk"] + [r[uix["pk"]]] for r in urows])
    db.execute(f"""INSERT INTO users ({ulist})
                   SELECT {ulist} FROM l.users WHERE pk NOT IN (SELECT pk FROM main.users)""")

    # snapshots (dedupe identical rows) and visits
    db.execute("""INSERT INTO post_snapshots SELECT * FROM l.post_snapshots s
                  WHERE NOT EXISTS (SELECT 1 FROM main.post_snapshots t WHERE t.post_pk = s.post_pk
                                    AND t.scraped_at = s.scraped_at)""")
    vcols = [r[1] for r in db.execute("PRAGMA table_info(visits)") if r[1] != "source_db"]
    db.execute(f"INSERT INTO visits ({', '.join(vcols)}, source_db) SELECT {', '.join(vcols)}, 'live' FROM l.visits")
    db.execute("DELETE FROM post_topics")
    db.execute("CREATE INDEX IF NOT EXISTS idx_posts_taken ON posts(taken_at)")
    db.commit()
    db.execute("DETACH l")
    print("merged:", dict(db.execute("SELECT collected_in, COUNT(*) FROM posts GROUP BY 1").fetchall()),
          "users", db.execute("SELECT COUNT(*) FROM users").fetchone()[0])
    db.close()
    # one topic, the shared rules, over everything
    py = sys.executable
    subprocess.run([py, os.path.join(ROOT, "threads_collector.py"), "--db", MERGED, "tag", TOPIC_FILE],
                   check=True, cwd=ROOT)
    anchor()


def anchor():
    """posts.anchor_at / anchor_pk / anchor_how: the date of the thread's original post."""
    db = sqlite3.connect(MERGED)
    have = {r[1] for r in db.execute("PRAGMA table_info(posts)")}
    for c, t in (("anchor_at", "INTEGER"), ("anchor_pk", "TEXT"), ("anchor_how", "TEXT")):
        if c not in have:
            db.execute(f"ALTER TABLE posts ADD COLUMN {c} {t}")
    info = {pk: (ts, rep, root) for pk, ts, rep, root in
            db.execute("SELECT pk, taken_at, is_reply, thread_root_pk FROM posts")}
    page = dict(db.execute("SELECT url, pk FROM posts WHERE found_as = 'result' AND url IS NOT NULL"))
    for url, pk in db.execute("SELECT url, pk FROM posts WHERE url IS NOT NULL"):
        page.setdefault(url, pk)

    def up(pk):  # follow thread_root_pk to an original post (not a reply); None if lost
        seen = set()
        while pk in info and pk not in seen:
            seen.add(pk)
            ts, rep, root = info[pk]
            if not rep:
                return pk
            pk = root
        return None

    out = []
    for pk, found_as, source, rep, root in db.execute(
            "SELECT pk, found_as, source, is_reply, thread_root_pk FROM posts"):
        how, a = "own", pk
        if found_as == "reply" and source and source.startswith("post:") and source[5:] in page:
            pg = page[source[5:]]
            if info[pg][1]:
                r = up(info[pg][2])
                how, a = ("page_root", r) if r else ("page", pg)
            else:
                how, a = "page", pg
        elif rep:
            r = up(root)
            how, a = ("root", r) if r else ("own_fallback", pk)
        out.append((info[a][0], a, how, pk))
    db.executemany("UPDATE posts SET anchor_at = ?, anchor_pk = ?, anchor_how = ? WHERE pk = ?", out)
    db.execute("CREATE INDEX IF NOT EXISTS idx_posts_anchor ON posts(anchor_at)")
    db.commit()
    print("anchors:", dict(db.execute("SELECT anchor_how, COUNT(*) FROM posts GROUP BY 1").fetchall()))
    db.close()


def split(path, lo, hi):
    for f in (path, path + "-journal"):
        if os.path.exists(f):
            os.remove(f)
    db = sqlite3.connect(f"file:{MERGED}?mode=ro", uri=True)
    db.execute(f"VACUUM INTO '{path}'")
    db.close()
    db = sqlite3.connect(path)
    db.execute("DELETE FROM posts WHERE anchor_at IS NULL OR anchor_at < ? OR anchor_at >= ?", (lo, hi))
    db.execute("DELETE FROM post_snapshots WHERE post_pk NOT IN (SELECT pk FROM posts)")
    db.execute("DELETE FROM post_topics WHERE post_pk NOT IN (SELECT pk FROM posts)")
    db.execute("DELETE FROM users WHERE pk NOT IN (SELECT DISTINCT user_pk FROM posts)")
    db.commit()
    db.execute("VACUUM")
    db.close()


def report(path, label):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    q = lambda s: db.execute(s).fetchone()
    on = f"FROM posts p JOIN post_topics t ON t.post_pk = p.pk AND t.topic = '{TOPIC}' WHERE t.on_topic = 1"
    posts, users = q("SELECT COUNT(*) FROM posts")[0], q("SELECT COUNT(*) FROM users")[0]
    n_on, n_auth = q(f"SELECT COUNT(*), COUNT(DISTINCT p.user_pk) {on}")
    lo, hi = q(f"SELECT datetime(MIN(p.taken_at), 'unixepoch'), datetime(MAX(p.taken_at), 'unixepoch') {on}")
    a3 = q(f"SELECT COUNT(*) FROM (SELECT p.user_pk {on} GROUP BY 1 HAVING COUNT(*) >= 3)")[0]
    a5 = q(f"SELECT COUNT(*) FROM (SELECT p.user_pk {on} GROUP BY 1 HAVING COUNT(*) >= 5)")[0]
    src = dict(db.execute(f"SELECT p.collected_in, COUNT(*) {on} GROUP BY 1").fetchall())
    cross = (q(f"SELECT COUNT(*) {on} AND p.anchor_pk != p.pk AND (p.taken_at < {START} OR p.taken_at >= "
               f"{ELECTION if label == 'before' else END})")[0] if label == "before" else
             q(f"SELECT COUNT(*) {on} AND p.anchor_pk != p.pk AND p.taken_at >= {END}")[0] if label == "after" else None)
    own = q(f"SELECT datetime(MIN(p.taken_at), 'unixepoch'), datetime(MAX(p.taken_at), 'unixepoch') {on} AND p.anchor_how IN ('own', 'own_fallback')")
    print(f"{label}: posts {posts}, users {users}; on-topic {n_on} from {n_auth} authors "
          f"({lo} .. {hi} UTC); 3+ {a3}, 5+ {a5}; by collection {src}"
          + (f"; originals {own[0]} .. {own[1]}; replies dated outside the window {cross}" if cross is not None else ""))
    db.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--split-only", action="store_true")
    a = ap.parse_args()
    if not a.split_only:
        merge()
    else:
        anchor()
    report(MERGED, "merged")
    split(BEFORE, START, ELECTION)
    report(BEFORE, "before")
    split(AFTER, ELECTION, END)
    report(AFTER, "after")
