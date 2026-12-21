"""Series-aligned, resumable review receipts. No patient or Git writes."""
import io, json, re, secrets, sqlite3
from contextlib import closing
from PIL import Image, ImageDraw
from . import viewer


def compact(meta):
    rows = meta["frames"]
    w = rows[0]["window"]
    if any(r["window"] != w for r in rows):
        w = "per-frame; inspect frame for exact settings"
    return json.dumps(dict(start=rows[0]["number"], n=len(rows), window=w,
        order=meta["order"]), ensure_ascii=False, separators=(",", ":"))


def connect():
    c = sqlite3.connect(viewer.home() / "rounds.sqlite", timeout=60)
    c.row_factory = sqlite3.Row
    c.executescript("""
    CREATE TABLE IF NOT EXISTS jobs(run TEXT PRIMARY KEY, token TEXT, total INTEGER);
    CREATE TABLE IF NOT EXISTS pages(
        id INTEGER PRIMARY KEY, run TEXT, sid TEXT, start INTEGER, n INTEGER, mode TEXT,
        state TEXT DEFAULT 'due', ticket TEXT, digits TEXT, result TEXT, note TEXT, info TEXT,
        UNIQUE(run,sid,mode,start));
    CREATE INDEX IF NOT EXISTS todo ON pages(run,state,id);
    """)
    return c


def _start(c, run, db):
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", run):
        raise ValueError("short run label required; no patient identifiers")
    job = c.execute("SELECT * FROM jobs WHERE run=?", (run,)).fetchone()
    if job:
        if job["token"] != db["token"]:
            raise ValueError("catalog changed; choose a fresh run name")
        return
    frames = sum(s["frames"] for s in db["catalog"].values())
    if not frames:
        raise ValueError("no images")
    c.execute("INSERT INTO jobs VALUES(?,?,?)", (run, db["token"], frames))
    for sid, g in sorted(db["catalog"].items()):
        c.executemany("INSERT INTO pages(run,sid,start,n,mode) VALUES(?,?,?,?,'grid')",
            [(run, sid, i, min(16, g["frames"] - i + 1)) for i in range(1, g["frames"] + 1, 16)])


def _reply(c, run, reply, note):
    p = c.execute("SELECT * FROM pages WHERE run=? AND state='out'", (run,)).fetchone()
    if not p:
        raise ValueError("no page awaiting response")
    ticket, _, pairs = reply.partition(":")
    if ticket == p["ticket"] and pairs == "split":
        if p["n"] == 1:
            c.execute("UPDATE pages SET state='blocked',note='visual code unreadable' WHERE id=?", (p["id"],))
        else:
            c.execute("DELETE FROM pages WHERE id=?", (p["id"],))
            half = p["n"] // 2
            c.executemany("INSERT INTO pages(run,sid,start,n,mode) VALUES(?,?,?,?,'grid')",
                [(run, p["sid"], p["start"], half), (run, p["sid"], p["start"] + half, p["n"] - half)])
        return
    if ticket != p["ticket"] or pairs[::2] != p["digits"] or len(pairs) != 2 * p["n"] or not re.fullmatch("[012]+", pairs[1::2]):
        raise ValueError("wrong page, visual code or decision count; request current image again")
    codes = pairs[1::2]
    if len(note) > 800 or (p["mode"] == "detail" and codes != "0" and not note.strip()):
        raise ValueError("supply a short local review note for unresolved detail")
    if p["mode"] == "grid":
        for j, decision in enumerate(codes):
            if decision != "0":
                c.execute("INSERT INTO pages(run,sid,start,n,mode) VALUES(?,?,?,1,'detail')",
                          (run, p["sid"], p["start"] + j))
    c.execute("UPDATE pages SET state='done', result=?,note=? WHERE id=?", (codes, note, p["id"]))


def _mark(data, digits, grid):
    im = Image.open(io.BytesIO(data)).convert("L")
    if not grid:
        pic = Image.new("L", (max(im.width, 80), im.height + 30))
        pic.paste(im)
        y = im.height
        im = pic
    draw = ImageDraw.Draw(im)
    for j, d in enumerate(digits):
        x, y0 = (320 * (j % 4) + 230, 344 * (j // 4) + 319) if grid else (1, y)
        draw.text((x, y0), "#" + d, fill=255, font_size=22)
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def _summary(c, run):
    total = c.execute("SELECT total FROM jobs WHERE run=?", (run,)).fetchone()[0]
    counts = {m + "_" + s: n for m, s, n in c.execute(
        "SELECT mode,state,sum(n) FROM pages WHERE run=? GROUP BY mode,state", (run,))}
    confirmed = counts.get("grid_done", 0)
    pending = counts.get("detail_due", 0) + counts.get("detail_out", 0) + counts.get("detail_blocked", 0)
    unresolved = c.execute("SELECT COUNT(*) FROM pages WHERE run=? AND mode='detail' AND state='done' AND result!='0'", (run,)).fetchone()[0]
    return dict(total=total, grid_receipts=confirmed, grid_missing=total - confirmed,
        detail_missing=pending, detail_receipts=counts.get("detail_done", 0),
        blocked=counts.get("grid_blocked", 0) + counts.get("detail_blocked", 0),
        unresolved=unresolved, receipts_complete=(confirmed == total and pending == 0))


def status(run, offset=0):
    if offset < 0:
        raise ValueError("offset")
    with closing(connect()) as c, c:
        c.execute("BEGIN IMMEDIATE")
        db = viewer.load()
        _start(c, run, db)
        result = _summary(c, run)
        result["token"] = db["token"]
        result["items"] = [dict(x) for x in c.execute("""SELECT sid,start,n,mode,state,result,note
            FROM pages WHERE run=? AND (state='blocked' OR (mode='detail' AND state='done' AND result!='0'))
            ORDER BY id LIMIT 25 OFFSET ?""", (run, offset))]
        return result


def step(run, reply="", note="", pause=False):
    with closing(connect()) as c:
        with c:
            c.execute("BEGIN IMMEDIATE")
            db = viewer.load()
            _start(c, run, db)
            if reply:
                _reply(c, run, reply, note)
            if pause:
                return json.dumps(_summary(c, run)), None
        with c:
            c.execute("BEGIN IMMEDIATE")
            if db["token"] != viewer.load()["token"]:
                raise ValueError("catalog changed")
            p = c.execute("SELECT * FROM pages WHERE run=? AND state='out'", (run,)).fetchone()
            if p is None:
                p = c.execute("SELECT * FROM pages WHERE run=? AND state='due' ORDER BY id LIMIT 1", (run,)).fetchone()
            if p is None:
                return json.dumps(_summary(c, run)), None
            grid = p["mode"] == "grid"
            try:
                info, data = viewer.view(db["token"], p["sid"], p["start"], p["n"], preview=grid)
            except Exception as exc:
                if p["n"] > 1:
                    c.execute("DELETE FROM pages WHERE id=?", (p["id"],))
                    c.executemany("INSERT INTO pages(run,sid,start,n,mode) VALUES(?,?,?,1,'grid')",
                        [(run, p["sid"], p["start"] + i) for i in range(p["n"])])
                    action = "split"
                else:
                    c.execute("UPDATE pages SET state='blocked',note=? WHERE id=?", (type(exc).__name__, p["id"]))
                    action = "blocked"
                return json.dumps(dict(action=action, series=p["sid"], start=p["start"], resume=True)), None
            ticket = p["ticket"] or secrets.token_hex(6)
            digits = p["digits"] or "".join(secrets.choice("23456789") for _ in range(p["n"]))
            marked = _mark(data, digits, grid)
            c.execute("UPDATE pages SET state='out',ticket=?,digits=?,info=? WHERE id=?",
                      (ticket, digits, json.dumps(info), p["id"]))
            g = db["catalog"][p["sid"]]
            text = f'{ticket} {p["mode"]} {g["modality"]} {p["sid"]} ' + compact(info)
            return text, marked
