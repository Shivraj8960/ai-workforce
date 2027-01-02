"""One JSON line for everything the server logs, and a list of its errors for the operator.

An error is described by its type and by where it happened in the code. Its own text is left
out everywhere: texts of exceptions can quote customers, and answers of providers can hold keys.
The list is kept in a small file of its own beside the database. It still works when the
database does not, holds nothing about customers, and can be deleted at any time.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import closing, contextmanager
from contextvars import ContextVar
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

log = logging.getLogger("nex.server")
CODE = Path(__file__).resolve().parent
KEEP_SECONDS = 30 * 86400
KEEP_ERRORS = 500
PENDING = 200  # Different errors that wait to be written.
MAIL_INTERVAL = 15 * 60
REMIND_AFTER = 86400
# Loggers of this application. Their texts are fixed and safe to fill in.
_OURS = re.compile(r"(?:nex|uvicorn|workforce|vision_engine)(?:\.|$)")
_request = ContextVar("nex_request", default=None)


def _frames(error):
    """Where it happened, from the outside in: code of this application, and the last step anywhere."""
    frames, steps = [], traceback.extract_tb(error.__traceback__)
    for number, step in enumerate(steps):
        path = Path(step.filename)
        ours = path.is_relative_to(CODE) and "site-packages" not in path.parts
        if ours or number == len(steps) - 1:
            name = path.relative_to(CODE).as_posix() if ours else "/".join(path.parts[-2:])
            frames.append(f"{name}:{step.lineno} {step.name}")
    return frames[-12:]


def describe(error):
    """The type and the places of an error and of what caused it, without any of their texts."""
    chain, seen = [], set()
    while error is not None and id(error) not in seen and len(chain) < 4:
        seen.add(id(error))
        chain.append({"type": type(error).__name__, "at": _frames(error)})
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return chain


def _text(record):
    if _OURS.match(record.name):
        return record.getMessage().strip()[:1000]
    # Other libraries put addresses, queries and answers into their values.
    return (str(record.msg).splitlines() or [""])[0][:300]


def _error(record):
    return record.exc_info[1] if record.exc_info and record.exc_info[1] is not None else None


class Lines(logging.Formatter):
    def format(self, record):
        line = {"time": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created)) + f".{int(record.msecs):03d}Z",
                "level": record.levelname.lower(), "logger": record.name, "message": _text(record)}
        request = _request.get()
        if request:
            line["request"] = request["id"]
        line.update(getattr(record, "fields", {}))
        if _error(record):
            line["error"] = describe(_error(record))
        return json.dumps(line, ensure_ascii=False)


class Screen(logging.Formatter):
    """For a developer: the full text of an error helps, and it stays on this screen."""

    def __init__(self):
        super().__init__("%(levelname)s %(name)s: %(message)s")

    def formatMessage(self, record):
        return " ".join([super().formatMessage(record), *map(str, getattr(record, "fields", {}).values())])


class Errors:
    """The list of errors. The same error at the same place is one entry with a count."""

    def __init__(self, path):
        self.path = Path(path)

    @contextmanager
    def _open(self):
        with closing(sqlite3.connect(self.path, timeout=2, isolation_level=None)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("""
                CREATE TABLE IF NOT EXISTS errors (
                    id TEXT PRIMARY KEY, type TEXT NOT NULL, place TEXT NOT NULL, message TEXT NOT NULL,
                    route TEXT, detail TEXT NOT NULL, reference TEXT, count INTEGER NOT NULL,
                    first_seen INTEGER NOT NULL, last_seen INTEGER NOT NULL, solved_at INTEGER, mailed_at INTEGER
                )
            """)
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise

    def add(self, entries):
        entries = [*entries]
        try:
            self._add(entries)
        except sqlite3.OperationalError:
            raise
        except sqlite3.DatabaseError:  # The file is damaged. Nothing in it is worth a repair.
            self.path.unlink()
            self._add(entries)

    def _add(self, entries):
        if not self.path.exists():
            os.close(os.open(self.path, os.O_CREAT | os.O_WRONLY, 0o600))
        with self._open() as conn:
            for entry in entries:
                # An error that comes back after it was marked as solved is news again.
                conn.execute("""
                    INSERT INTO errors(id,type,place,message,route,detail,reference,count,first_seen,last_seen)
                    VALUES (:id,:type,:place,:message,:route,:detail,:reference,:count,:first_seen,:last_seen)
                    ON CONFLICT(id) DO UPDATE SET count=count+excluded.count,last_seen=excluded.last_seen,
                        message=excluded.message,route=excluded.route,detail=excluded.detail,
                        reference=coalesce(excluded.reference,reference),
                        mailed_at=CASE WHEN solved_at IS NULL THEN mailed_at END,solved_at=NULL
                """, entry)
            conn.execute("DELETE FROM errors WHERE last_seen<?", (int(time.time()) - KEEP_SECONDS,))
            conn.execute("""
                DELETE FROM errors WHERE id NOT IN (SELECT id FROM errors ORDER BY last_seen DESC LIMIT ?)
            """, (KEEP_ERRORS,))

    def list(self):
        if not self.path.exists():
            return []
        with self._open() as conn:
            rows = conn.execute("SELECT * FROM errors ORDER BY solved_at IS NOT NULL,last_seen DESC LIMIT 100").fetchall()
        return [{**{key: row[key] for key in row.keys() if key != "mailed_at"}, "detail": json.loads(row["detail"])}
                for row in rows]

    def solve(self, error_id):
        if not self.path.exists():
            return False
        with self._open() as conn:
            return conn.execute("UPDATE errors SET solved_at=? WHERE id=?", (int(time.time()), error_id)).rowcount == 1

    def unmailed(self):
        if not self.path.exists():
            return []
        with self._open() as conn:
            return [dict(row) for row in conn.execute("""
                SELECT * FROM errors WHERE solved_at IS NULL AND (mailed_at IS NULL OR mailed_at<? AND last_seen>mailed_at)
                ORDER BY last_seen DESC
            """, (int(time.time()) - REMIND_AFTER,))]

    def mailed(self, rows):
        with self._open() as conn:
            conn.executemany("UPDATE errors SET mailed_at=? WHERE id=?", [(int(time.time()), row["id"]) for row in rows])


class Recorder(logging.Handler):
    """Collects errors and writes them from its own thread, so that logging never waits or fails."""

    def __init__(self, errors, send=None):
        super().__init__(logging.ERROR)
        self.errors, self.send = errors, send
        self.pending, self.wake, self.stopping = {}, threading.Event(), threading.Event()
        self.next_mail = 0
        self.thread = threading.Thread(target=self._run, name="nex-errors", daemon=True)
        self.thread.start()

    def emit(self, record):
        try:
            error, request, now = _error(record), _request.get(), int(record.created)
            if request:
                request["logged"] = True
            detail = describe(error) if error else []
            place = (detail[0]["at"] or [""])[-1] if detail else record.name
            kind = detail[0]["type"] if detail else record.levelname.capitalize()
            route = request["route"]() if request else None
            # Lines move with every release. The function does not.
            same = [record.name, str(record.msg), kind, re.sub(r":\d+ ", " ", place), "" if error else route]
            key = hashlib.sha256(json.dumps(same).encode()).hexdigest()[:32]
            entry = self.pending.get(key)  # logging holds the lock of this handler.
            if entry is None and len(self.pending) >= PENDING:
                return
            self.pending[key] = {
                "id": key, "type": kind, "place": place, "message": _text(record), "route": route,
                "detail": json.dumps(detail), "reference": request["id"] if request else None,
                "count": entry["count"] + 1 if entry else 1,
                "first_seen": entry["first_seen"] if entry else now, "last_seen": now,
            }
            self.wake.set()
        except Exception:
            self.handleError(record)

    def handleError(self, record):
        """The standard way prints the values of the failed record."""

    def flush(self):
        with self.lock:
            entries, self.pending = self.pending, {}
        if not entries:
            return
        try:
            self.errors.add(entries.values())
        except (OSError, sqlite3.Error):
            # A warning, so that it does not end up here again. The errors themselves are in the log.
            log.warning("The list of errors could not be written")

    def mail(self):
        """New errors at once, then at most one email in 15 minutes."""
        if not self.send or time.monotonic() < self.next_mail:
            return
        try:
            rows = self.errors.unmailed()
            if rows:
                self.next_mail = time.monotonic() + MAIL_INTERVAL
                if self.send(rows) == "sent":
                    self.errors.mailed(rows)
                else:
                    log.warning("The email about new errors could not be sent")
        except Exception as exc:
            log.warning("The email about new errors failed: %s", type(exc).__name__)

    def _run(self):
        while not self.stopping.is_set():
            self.wake.wait(60)
            self.wake.clear()
            if not self.stopping.wait(.5):  # Errors seldom come alone.
                self.flush()
                self.mail()

    def close(self):
        self.stopping.set()
        self.wake.set()
        self.thread.join(timeout=5)
        self.flush()
        super().close()


def alert(rows):
    """Tell the operator. The email names places in the code, never a customer."""
    from mailer import send_work_update

    recipient = os.getenv("NEX_ALERT_EMAIL", "").strip()
    if not recipient or not os.getenv("NEX_SMTP_HOST"):
        return None
    lines = [f"- {row['type']} in {row['place']}\n  {row['message']}\n  {row['count']} times"
             + (f", last reference {row['reference']}" if row["reference"] else "") for row in rows[:20]]
    more = f"\n\nAnd {len(rows) - 20} more." if len(rows) > 20 else ""
    return send_work_update(
        recipient, f"NEX AI: {len(rows)} new server error{'s' if len(rows) > 1 else ''}",
        "The server recorded errors that nobody has looked at yet.\n\n" + "\n".join(lines) + more
        + "\n\nSee Account, Server errors in NEX AI. The server log has more under the same reference.")


def errors_path(database):
    return Path(database).with_name("errors.db")


@contextmanager
def recording(database):
    """Log in one format and record errors while the server runs."""
    root, uvicorn, access = (logging.getLogger(name) for name in ("", "uvicorn", "uvicorn.access"))
    before = (root.level, uvicorn.handlers[:], uvicorn.propagate, access.disabled, threading.excepthook)
    output = logging.StreamHandler()
    output.setFormatter(Screen() if os.getenv("NEX_ENV", "").strip().lower() == "development" else Lines())
    recorder = Recorder(Errors(errors_path(database)), alert if os.getenv("NEX_ALERT_EMAIL", "").strip() else None)
    ours = logging.getLogger("nex")
    ours_level = ours.level

    def thread_failed(args):
        if args.exc_type is not SystemExit:
            log.error("A thread ended with an error", exc_info=(args.exc_type, args.exc_value, args.exc_traceback))

    root.setLevel(logging.WARNING)
    ours.setLevel(logging.INFO)
    root.addHandler(output)
    root.addHandler(recorder)
    uvicorn.handlers, uvicorn.propagate = [], True
    access.disabled = True  # It logs full addresses. The class Requests below writes its own line.
    threading.excepthook = thread_failed
    try:
        yield recorder
    finally:
        root.removeHandler(output)
        root.removeHandler(recorder)
        root.setLevel(before[0])
        ours.setLevel(ours_level)
        uvicorn.handlers, uvicorn.propagate, access.disabled, threading.excepthook = before[1:]
        recorder.close()


class Requests:
    """Gives every request a reference, logs how it ended, and answers when the code failed."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        reference, began, status = secrets.token_hex(8), time.monotonic(), None
        # The template of the route. A real path can hold names and keys.
        request = {"id": reference, "route": lambda: getattr(scope.get("route"), "path", None) or "unknown", "logged": False}
        token = _request.set(request)

        async def reply(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message = {**message, "headers": [*message.get("headers", []), (b"x-request-id", reference.encode())]}
            await send(message)

        try:
            try:
                await self.app(scope, receive, reply)
            except Exception:
                log.exception("A request failed")
                if scope["type"] == "websocket":
                    raise
                if status is not None:
                    raise  # Half an answer is out. Only closing the connection is honest now.
                await JSONResponse(
                    {"detail": f"Something went wrong on our side. Reference: {reference}"}, 500,
                    headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
                )(scope, receive, reply)
            if status == 500 and not request["logged"]:
                log.error("A request ended with status 500")
            if scope["type"] == "http" and request["route"]() != "/health":
                log.info("request", extra={"fields": {
                    "method": scope["method"], "route": request["route"](), "status": status,
                    "ms": round((time.monotonic() - began) * 1000)}})
        finally:
            _request.reset(token)


def router(database_path, current_customer):
    """For platform administrators only."""
    import accounts

    api, current = APIRouter(prefix="/admin/errors"), Depends(current_customer)

    @api.get("")
    def errors(customer=current):
        accounts.require_admin(customer, platform=True)
        return {"errors": Errors(errors_path(database_path())).list(),
                "alerts": bool(os.getenv("NEX_ALERT_EMAIL", "").strip() and os.getenv("NEX_SMTP_HOST"))}

    @api.post("/{error_id}/solved")
    def solved(error_id: str, customer=current):
        accounts.require_admin(customer, platform=True)
        if not Errors(errors_path(database_path())).solve(error_id):
            raise HTTPException(404, "Error not found")
        return {"message": "Marked as solved"}

    return api


def main():
    """Show the list on the server itself, for when nobody can sign in."""
    if len(sys.argv) != 2:
        sys.exit("Usage: python -m observability DATABASE")
    for row in Errors(errors_path(sys.argv[1])).list():
        seen = time.strftime("%Y-%m-%d %H:%M", time.gmtime(row["last_seen"]))
        print(f"{seen} UTC  {row['count']}x  {row['type']} in {row['place']}"
              f"{'  (solved)' if row['solved_at'] else ''}\n    {row['message']}  route={row['route']}  reference={row['reference']}")


if __name__ == "__main__":
    main()
