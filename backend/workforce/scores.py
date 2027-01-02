"""How well each AI employee works for one customer, from finished work and the customer's ratings."""

from database.repositories import Conflict, NotFound
from database.tasks import Tasks

DAYS = 90
# Below this, one good or bad day would decide the score.
ENOUGH_JOBS, ENOUGH_CHECKED, ENOUGH_RATED = 5, 3, 3
# Only failures of the work itself. Outages, limits and settings say nothing about the employee.
OWN_FAILURES = ("deliverable_qa", "review_limit", "tool_limit", "invalid_citation")
# What the customer thinks weighs as much as both automatic signs together.
RATED_WEIGHT, FINISHED_WEIGHT, FIRST_TIME_WEIGHT = 2, 1, 1


def score(jobs, finished, checked, first_time, rated, good):
    """A number from 0 to 100, or None while there is too little work to judge."""
    if jobs < ENOUGH_JOBS:
        return None
    parts = [(FINISHED_WEIGHT, finished / jobs)]
    if checked >= ENOUGH_CHECKED:
        parts.append((FIRST_TIME_WEIGHT, first_time / checked))
    if rated >= ENOUGH_RATED:
        parts.append((RATED_WEIGHT, good / rated))
    return round(100 * sum(weight * share for weight, share in parts) / sum(weight for weight, _ in parts))


def overview(conn, owner):
    """The score and its parts for every employee of this customer."""
    marks = ",".join("?" * len(OWN_FAILURES))
    work = {row["agent"].casefold(): dict(row) for row in conn.execute(f"""
        WITH runs AS (
            SELECT h.agent,h.status,
                -- A reviewed run ends with the Reviewer accepting. Any other remark before asked for a correction.
                (SELECT count(*) FROM agent_messages m WHERE m.owner_id=h.owner_id AND m.task_id=h.task_id
                    AND m.run_id=h.run_id AND m.kind='feedback') remarks,
                EXISTS (SELECT 1 FROM agent_messages m WHERE m.owner_id=h.owner_id AND m.task_id=h.task_id
                    AND m.run_id=h.run_id AND m.kind='feedback' AND m.sender='Reviewer') checked
            FROM execution_history h
            WHERE h.owner_id=? AND h.agent IS NOT NULL AND h.created_at>=datetime('now','-{DAYS} days')
                AND (h.status='completed' OR h.status='failed'
                    AND json_extract(h.failure_analysis,'$.failure_type') IN ({marks}))
        )
        SELECT agent,count(*) jobs,sum(status='completed') finished,
            sum(status='completed' AND checked) checked,
            sum(status='completed' AND checked AND remarks=1) first_time
        FROM runs GROUP BY agent COLLATE NOCASE
    """, (owner, *OWN_FAILURES))}
    ratings = {row["agent"].casefold(): dict(row) for row in conn.execute(f"""
        SELECT agent,count(*) rated,sum(good) good FROM task_ratings
        WHERE owner_id=? AND created_at>=unixepoch('now','-{DAYS} days') GROUP BY agent
    """, (owner,))}
    result = {}
    for row in conn.execute("SELECT name FROM agents WHERE owner_id=? ORDER BY name", (owner,)):
        key = row["name"].casefold()
        parts = {"jobs": 0, "finished": 0, "checked": 0, "first_time": 0, "rated": 0, "good": 0,
                 **work.get(key, {}), **ratings.get(key, {})}
        parts.pop("agent", None)
        result[row["name"]] = {"score": score(**parts), **parts}
    return {"days": DAYS, "enough_jobs": ENOUGH_JOBS, "enough_rated": ENOUGH_RATED, "agents": result}


def rate(conn, owner, task_id, good):
    """Rate finished work, change the rating, or take it back with None."""
    task = Tasks(conn, owner).get(task_id)
    if task.status != "completed":
        raise Conflict("Only finished work can be rated")
    if good is None:
        conn.execute("DELETE FROM task_ratings WHERE owner_id=? AND task_id=?", (owner, task_id))
        return
    # The employee who did the work, even if the task was handed over before.
    done = conn.execute("""
        SELECT a.name FROM execution_history h JOIN agents a ON a.owner_id=h.owner_id AND a.name=h.agent
        WHERE h.owner_id=? AND h.task_id=? AND h.status='completed' ORDER BY h.id DESC LIMIT 1
    """, (owner, task_id)).fetchone()
    if done is None:
        raise NotFound("No employee finished this task")
    conn.execute("""
        INSERT INTO task_ratings(owner_id,task_id,agent,good) VALUES (?,?,?,?)
        ON CONFLICT(owner_id,task_id) DO UPDATE SET agent=excluded.agent,good=excluded.good,created_at=unixepoch()
    """, (owner, task_id, done["name"], good))
