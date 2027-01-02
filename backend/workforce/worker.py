"""Single-process dispatcher for the durable SQLite workflow queue."""

import json
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from fastapi import HTTPException

from database.repositories import Conflict, History, NotFound
from database.tasks import Tasks
import platform_overview
import work_updates
from . import automations
from .engine import Execution
from .store import Workforce
from .workflows import Workflows
from knowledge import (
    claim_knowledge_job,
    claim_memory_job,
    expire_knowledge,
    process_knowledge_job,
    process_memory_job,
)


log = logging.getLogger("nex.automations")
REFUSED = object()  # A task could not start and was ended. Ask for the next one.


def _bounded_setting(name, default, minimum, maximum):
    try:
        value = int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def refuse(conn, row, reason):
    """End a queued task that cannot start, with the reason."""
    reason = reason if isinstance(reason, str) else "The task could not start."
    result = {"status": "failed", "result": reason, "failure_analysis": {"failure_type": "not_started"}}
    conn.execute("""
        UPDATE tasks SET status='failed',result=?,phase='',progress=100,
            approval_status=CASE WHEN approval_status='approved' THEN 'awaiting_approval' ELSE approval_status END
        WHERE owner_id=? AND id=? AND status IN ('pending','failed')
    """, (json.dumps(result), row["owner_id"], row["task_id"]))
    conn.execute("""
        UPDATE workflow_queue SET state='failed',last_error='not started',updated_at=unixepoch()
        WHERE owner_id=? AND task_id=? AND state='pending'
    """, (row["owner_id"], row["task_id"]))
    agent = conn.execute("SELECT assigned_to FROM tasks WHERE id=?", (row["task_id"],)).fetchone()[0]
    History(conn, row["owner_id"]).append(row["task_id"], {**result, "agent": agent})
    workflows = Workflows(conn, row["owner_id"])
    workflows.event(row["workflow_id"], "task.failed", {
        "task_id": row["task_id"], "status": "failed", "reason": reason[:300]}, row["task_id"])
    workflows.reconcile(row["workflow_id"], row["task_id"])


def claim_next(db, max_concurrent_workflows=None):
    """Claim one ready row and its task in a single BEGIN IMMEDIATE transaction."""
    workflow_limit = (
        _bounded_setting("NEX_MAX_CONCURRENT_WORKFLOWS", 2, 1, 8)
        if max_concurrent_workflows is None else max_concurrent_workflows
    )
    now = int(time.time())
    with db.transaction() as conn:
        expired = conn.execute("""
            SELECT q.owner_id,q.workflow_id,q.task_id,q.lease_token
            FROM workflow_queue q JOIN tasks t ON t.owner_id=q.owner_id AND t.id=q.task_id
            WHERE q.state='running' AND q.lease_until<=? AND t.status='running'
            ORDER BY q.lease_until LIMIT 20
        """, (now,)).fetchall()
        for lease in expired:
            try:
                tasks = Tasks(conn, lease["owner_id"])
                tasks.finish(lease["task_id"], lease["lease_token"], {
                    "status": "failed", "result": "Execution lease expired; stale output was fenced.",
                    "failure_analysis": {"failure_type": "lease_expired"},
                    "recovery": "lease_expired", "retryable": True,
                })
                Workflows(conn, lease["owner_id"]).reconcile(lease["workflow_id"], lease["task_id"])
            except Exception:
                # A changed run ID or task state means another transaction owns it.
                continue

        conn.execute("""
            UPDATE workflows SET status='failed',completed_at=unixepoch(),updated_at=unixepoch()
            WHERE status IN ('queued','running') AND deadline_at<=?
        """, (now,))
        overdue = conn.execute("""
            SELECT owner_id,id FROM workflows WHERE status='failed' AND deadline_at<=?
              AND completed_at=?
        """, (now, now)).fetchall()
        for workflow in overdue:
            conn.execute("""
                UPDATE tasks SET status='failed',run_id=NULL,lease_until=NULL,heartbeat_at=NULL,
                    phase='deadline exceeded',progress=100,control='cancelled',
                    reserved_tokens=0,reserved_cost_micros=0
                WHERE owner_id=? AND workflow_id=? AND status IN ('pending','running')
            """, (workflow["owner_id"], workflow["id"]))
            conn.execute("""
                UPDATE workflow_queue SET state='failed',lease_token=NULL,lease_until=NULL,
                    heartbeat_at=NULL,last_error='deadline exceeded',updated_at=unixepoch()
                WHERE owner_id=? AND workflow_id=? AND state IN ('pending','running')
            """, (workflow["owner_id"], workflow["id"]))
            Workflows(conn, workflow["owner_id"]).event(
                workflow["id"], "workflow.deadline", {"status": "failed"}
            )
            work_updates.add(conn, workflow["owner_id"], "workflow", workflow["id"])

        row = conn.execute("""
            SELECT q.owner_id,q.workflow_id,q.task_id
            FROM workflow_queue q
            JOIN workflows w ON w.owner_id=q.owner_id AND w.id=q.workflow_id
            JOIN tasks t ON t.owner_id=q.owner_id AND t.id=q.task_id
            JOIN account_controls c ON c.owner_id=q.owner_id
            LEFT JOIN projects p ON p.owner_id=w.owner_id AND p.id=w.project_id
            WHERE q.state='pending' AND q.available_at<=?
              AND t.available_at<=? AND t.deadline_at>?
              AND t.status IN ('pending','failed') AND t.control='active'
              AND (t.approval_status='not_required' OR t.approval_status='approved'
                   AND (t.tool IS NULL OR t.grant_until>?))
              AND w.status IN ('queued','running') AND w.deadline_at>?
              AND c.emergency_stop=0 AND coalesce(p.emergency_stop,0)=0
              AND NOT EXISTS (
                SELECT 1 FROM task_dependencies d LEFT JOIN tasks parent
                  ON parent.owner_id=d.owner_id AND parent.id=d.depends_on
                WHERE d.owner_id=t.owner_id AND d.task_id=t.id
                  AND parent.status IS NOT 'completed'
              )
              AND NOT EXISTS (
                SELECT 1 FROM agent_status a
                WHERE a.owner_id=t.owner_id AND
                    (a.name=t.assigned_to OR (a.name='Reviewer' AND t.review=1))
                    AND (a.paused=1 OR a.running_task IS NOT NULL)
              )
              AND (SELECT count(*) FROM workflow_queue running
                   WHERE running.owner_id=q.owner_id AND running.workflow_id=q.workflow_id
                     AND running.state='running') < w.parallelism
              AND (SELECT count(DISTINCT running.workflow_id) FROM workflow_queue running
                   WHERE running.owner_id=q.owner_id AND running.state='running') < ?
            ORDER BY t.priority_rank DESC,q.available_at,t.rowid LIMIT 1
        """, (now, now, now, now, now, workflow_limit)).fetchone()
        if not row:
            return None
        workforce = Workforce(conn, row["owner_id"])
        conn.execute("SAVEPOINT start_task")
        try:
            work = workforce.start(row["task_id"])
        except (Conflict, NotFound, HTTPException) as exc:
            # For example a used-up budget. Left in the queue, this row would be chosen again
            # and again, and nobody's work would go on.
            conn.execute("ROLLBACK TO start_task")
            conn.execute("RELEASE start_task")
            refuse(conn, row, exc.detail if isinstance(exc, HTTPException) else exc.args[0])
            return REFUSED
        conn.execute("RELEASE start_task")
        Workflows(conn, row["owner_id"]).event(row["workflow_id"], "task.claimed", {
            "task_id": row["task_id"], "agent": work.profile["name"],
        }, row["task_id"])
        return row["owner_id"], work


class WorkflowWorker:
    def __init__(
        self, db_factory, invoke, connected, *, concurrency=None,
        max_concurrent_workflows=None, link=None,
    ):
        self.link = link
        self.db_factory = db_factory
        self.invoke = invoke
        self.connected = connected
        self.concurrency = concurrency or _bounded_setting("NEX_WORKFLOW_CONCURRENCY", 4, 1, 12)
        self.max_concurrent_workflows = (
            max_concurrent_workflows
            if max_concurrent_workflows is not None
            else _bounded_setting("NEX_MAX_CONCURRENT_WORKFLOWS", 2, 1, 8)
        )
        self.stop_event = threading.Event()
        self.thread = None

    def start(self):
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="nex-workflow-dispatch", daemon=True)
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)

    def _execute(self, owner, work):
        try:
            Execution(self.db_factory(), {"id": owner}, work, self.invoke, self.connected, self.link).execute()
        except HTTPException:
            pass  # Stopped or taken over, or already logged where it failed.
        except Exception:
            log.exception("A task of a workflow failed inside the server")

    def _index_knowledge(self, job):
        self._index(process_knowledge_job, job)

    def _index_memory(self, job):
        self._index(process_memory_job, job)

    def _index(self, process, job):
        try:
            process(self.db_factory, job)
        except Exception:
            log.exception("The search index could not be updated")

    def _send_updates(self):
        try:
            work_updates.deliver(self.db_factory())
        except Exception:
            log.exception("Emails about work could not be sent")

    def _run(self):
        futures = set()
        executor = ThreadPoolExecutor(max_workers=self.concurrency, thread_name_prefix="workflow-task")
        prefer_knowledge = False
        last_expiry_sweep = last_automation_tick = 0
        last_watch = None  # The clock may be younger than an hour.
        # A slow mail server must not hold up the work, so emails have their own thread.
        mail = ThreadPoolExecutor(max_workers=1, thread_name_prefix="work-updates")
        sending = None
        try:
            while not self.stop_event.is_set():
                futures = {future for future in futures if not future.done()}
                if time.monotonic() - last_expiry_sweep >= 60:
                    try:
                        expire_knowledge(self.db_factory)
                    except Exception:
                        log.exception("Expired knowledge could not be removed")
                    last_expiry_sweep = time.monotonic()
                if last_watch is None or time.monotonic() - last_watch >= 3600:
                    try:
                        platform_overview.watch(self.db_factory())
                    except Exception:
                        log.exception("Unusual use could not be checked")
                    last_watch = time.monotonic()
                if time.monotonic() - last_automation_tick >= 5:
                    try:
                        automations.tick(self.db_factory())
                    except Exception:
                        log.exception("Automations could not be checked")
                    last_automation_tick = time.monotonic()
                    if sending is None or sending.done():
                        sending = mail.submit(self._send_updates)
                dispatched = False
                while len(futures) < self.concurrency and not self.stop_event.is_set():
                    knowledge_job = None
                    memory_job = None
                    workflow = None
                    try:
                        if prefer_knowledge:
                            knowledge_job = claim_knowledge_job(self.db_factory)
                            if not knowledge_job:
                                memory_job = claim_memory_job(self.db_factory)
                        if not knowledge_job:
                            workflow = claim_next(
                                self.db_factory(), self.max_concurrent_workflows,
                            ) if not memory_job else None
                        if not workflow and not knowledge_job:
                            if not memory_job:
                                knowledge_job = claim_knowledge_job(self.db_factory)
                            if not knowledge_job and not memory_job:
                                memory_job = claim_memory_job(self.db_factory)
                    except Exception:
                        log.exception("The next work could not be claimed")
                        break
                    if knowledge_job:
                        futures.add(executor.submit(self._index_knowledge, knowledge_job))
                        prefer_knowledge = False
                        dispatched = True
                        continue
                    if memory_job:
                        futures.add(executor.submit(self._index_memory, memory_job))
                        prefer_knowledge = False
                        dispatched = True
                        continue
                    if workflow is REFUSED:
                        dispatched = True
                        continue
                    if workflow:
                        owner, work = workflow
                        futures.add(executor.submit(self._execute, owner, work))
                        prefer_knowledge = True
                        dispatched = True
                        continue
                    break
                if not dispatched:
                    self.stop_event.wait(0.2)
        finally:
            executor.shutdown(wait=False, cancel_futures=False)
            mail.shutdown(wait=False, cancel_futures=True)
