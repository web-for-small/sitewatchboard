"""Acknowledged messages: somebody has seen it, so it moves out of the way and sends no more reminders.

Stored next to the website, job or hosting account as {code: {"at", "until", "by"}}. An entry ends when the
problem is solved, when it gets worse (that is a new code) or when its time is over, so nothing stays hidden for good."""
import json
import time

DAYS = {"down": 7, "alarm": 7, "notice": 30}
TABLES = {"m": "monitors", "c": "connections"}


def active(row, now=None):
    now = now or time.time()
    return {code: a for code, a in json.loads(row["acks"]).items() if a["until"] > now}


def _change(con, target, change):
    table, number = TABLES[target[0]], int(target[1:])
    row = con.execute(f"SELECT acks FROM {table} WHERE id=?", (number,)).fetchone()
    if row:
        acks = json.loads(row["acks"])
        new = change(dict(acks))
        if new != acks:
            con.execute(f"UPDATE {table} SET acks=? WHERE id=?", (json.dumps(new), number))


def add(con, target, code, by, now=None):
    now = now or time.time()
    _change(con, target, lambda acks: {**acks, code: {"at": now, "until": now + DAYS[code.split(":")[0]] * 86400, "by": by}})


def remove(con, target, code):
    _change(con, target, lambda acks: {k: v for k, v in acks.items() if k != code})


def keep(con, target, codes, kinds):
    """Forget entries of these kinds whose problem is gone. If it returns, it is news again."""
    _change(con, target, lambda acks: {k: v for k, v in acks.items() if k in codes or k.split(":")[0] not in kinds})
