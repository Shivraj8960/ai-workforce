# NEX AI Database Forensic Validation

## Scope and safety

This report compares the following SQLite databases:

- **Database A:** `/home/shiva/nex-ai/backend/workforce.db`
- **Database B:** `/home/shiva/nex-ai/workforce.db`

The investigation and quality verification were read-only. Both databases were opened using SQLite URIs with `mode=ro&immutable=1`, and `PRAGMA query_only=ON` was enabled. No database, application source, Git state, environment file, service, deployment, or existing untracked file was modified.

This report does not designate a canonical database, recommend discarding records, or begin remediation or implementation.

No customer names, email addresses, customer IDs, task content, project content, password hashes, or secret values are included.

## 1. Snapshot metadata

| Property | Database A | Database B |
|---|---:|---:|
| Size in bytes | 1,978,368 | 45,056 |
| File mode | `0644` | `0644` |
| Modification time (UTC) | `2026-11-22T15:00:30.605811Z` | `2026-10-06T04:40:37.566286Z` |
| SHA-256 | `348bd73c42a15bf85ad93fecc66a1ca8313076929a5d57358088be9fcfe27368` | `e6c22797dfb468bb7962e9ee4498476909a229f038481e72c106bee3ce4311b4` |
| SQLite page size | 4,096 | 4,096 |
| SQLite page count | 483 | 11 |
| Size equals page count times page size | Yes | Yes |
| Journal mode | `delete` | `delete` |
| `user_version` | `0` | `0` |
| `application_id` | `0` | `0` |
| Text encoding | UTF-8 | UTF-8 |
| `PRAGMA integrity_check` | `ok` | `ok` |
| WAL sidecar present | No | No |
| SHM sidecar present | No | No |
| Rollback-journal sidecar present | No | No |

The hashes, sizes, file modes, modification times, and sidecar presence remained unchanged throughout verification.

## 2. Counting conventions

The report distinguishes actual source records from values calculated from those records:

- **Actual row:** a row returned by `COUNT(*)` on a source table.
- **Stored-value classification:** a count of stored fields classified as valid JSON, malformed JSON, or another storage category.
- **Derived fact:** a value calculated by parsing, joining, grouping, deduplicating, or traversing stored data.

For ownership:

- **Owned** means `owner_id IS NOT NULL`.
- **Ownerless** means `owner_id IS NULL`.

For dependency edges:

- A parsed entry is an element of a stored JSON array.
- A text dependency occurrence is a parsed element whose JSON type is `text`.
- A valid unique edge is a distinct source/target pair whose target exists in `tasks` and whose source differs from its target.
- Missing-target occurrences, self-edge occurrences, duplicate occurrences, and cycle edges are calculated independently.

## 3. Actual source row counts

| Source table | Database A | Database B |
|---|---:|---:|
| `customers` | 2 | 3 |
| `projects` | 5 | 0 |
| `tasks` | 145 | 1 |
| `execution_history` | 138 | 0 |
| `agent_memory` | 138 | 0 |

## 4. Dependency calculations

| Metric | Classification | Database A | Database B |
|---|---|---:|---:|
| Task rows | Actual rows | 145 | 1 |
| Non-null dependency fields | Actual stored fields | 145 | 1 |
| Valid JSON values | Stored-value classification | 145 | 0 |
| Valid JSON array fields | Stored-value classification | 145 | 0 |
| Valid JSON non-array fields | Stored-value classification | 0 | 0 |
| Malformed JSON fields | Stored-value classification | 0 | 1 |
| Parsed array entries | Derived | 135 | 0 |
| Text dependency occurrences | Derived | 135 | 0 |
| Distinct text source/target pairs | Derived | 135 | 0 |
| Repeated text pairs | Derived | 0 | 0 |
| Duplicate occurrences | Derived | 0 | 0 |
| Missing-target occurrences | Derived | 0 | 0 |
| Self-edge occurrences | Derived | 0 | 0 |
| Unique existing non-self edges | Derived | 135 | 0 |
| Cycle edges | Derived | 0 | 0 |

### Corrected duplicate calculation

The earlier expression:

```text
COUNT(text_occurrences) - COUNT(unique_existing_non_self_edges)
```

was not generally correct because it could also subtract missing-target or self-edge occurrences. It has been replaced with an independent `GROUP BY` calculation over **all text dependency occurrences**.

For every `(source_id, target_id)` pair, the number of duplicate occurrences is:

```text
occurrence_count - 1
```

The duplicate total is the sum of that value for every pair whose occurrence count exceeds one. Missing-target, self-edge, duplicate, and edge metrics are now independent.

Revalidation results:

| Database | Text occurrences | Distinct text pairs | Repeated pairs | Duplicate occurrences | Missing-target occurrences | Self-edge occurrences |
|---|---:|---:|---:|---:|---:|---:|
| A | 135 | 135 | 0 | 0 | 0 | 0 |
| B | 0 | 0 | 0 | 0 | 0 | 0 |

Database B contains one actual malformed stored dependency value. It therefore has zero parsed entries and zero parseable edges, but its **intended dependency count is unknown**. Zero parsed edges must not be interpreted as proof that the intended dependency count was zero.

### Dependency target status in Database A

| Derived classification | Count |
|---|---:|
| Edges targeting completed tasks | 124 |
| Edges targeting pending tasks | 11 |
| Edges targeting tasks with NULL status | 0 |
| Edges targeting tasks with another non-NULL status | 0 |
| **Total valid unique edges** | **135** |

`tasks.status` is nullable in both databases: `PRAGMA table_info(tasks)` reports `notnull=0` for the `status` column, whose default is `'pending'`. NULL statuses are therefore counted separately from other non-completed/non-pending statuses. Neither database currently contains a task with a NULL status.

### Dependency ownership in Database A

| Derived classification | Count |
|---|---:|
| Owned source to owned target | 38 |
| Ownerless source to ownerless target | 97 |
| Mixed owner class | 0 |
| Different customer owner | 0 |
| Same customer owner | 38 |
| **Total valid unique edges** | **135** |

## 5. Ownership and referential integrity

| Metric | Database A | Database B |
|---|---:|---:|
| Project rows | 5 | 0 |
| Owned projects | 3 | 0 |
| Ownerless projects | 2 | 0 |
| Empty-string project owners | 0 | 0 |
| Dangling project customer owners | 0 | 0 |
| Task rows | 145 | 1 |
| Owned tasks | 39 | 1 |
| Ownerless tasks | 106 | 0 |
| Empty-string task owners | 0 | 0 |
| Dangling task customer owners | 0 | 0 |
| Dangling task project references | 0 | 0 |

Every non-null project or task owner in either database matches an existing `customers.id`.

Database A's ownerless partitions are:

- 106 ownerless tasks = 94 completed + 12 pending.
- 2 ownerless projects = 1 with tasks + 1 without tasks.

## 6. Execution-history and agent-memory lineage

Each source table is joined independently to `tasks`: `execution_history` is aliased `eh` and joined through `t.id=eh.task_id`, while `agent_memory` is aliased `am` and joined through `t.id=am.task_id`. These are conceptual join definitions, not one generic executable query. Complete, separate, directly executable queries are provided in Section 10.12.

| Table and metric | Database A | Database B |
|---|---:|---:|
| `execution_history` source rows | 138 | 0 |
| Matched a task | 138 | 0 |
| Referenced an owned task | 38 | 0 |
| Referenced an ownerless task | 100 | 0 |
| Unmatched task reference | 0 | 0 |
| Distinct referenced tasks | 130 | 0 |
| Distinct owned tasks | 38 | 0 |
| Distinct ownerless tasks | 92 | 0 |
| `agent_memory` source rows | 138 | 0 |
| Matched a task | 138 | 0 |
| Referenced an owned task | 38 | 0 |
| Referenced an ownerless task | 100 | 0 |
| Unmatched task reference | 0 | 0 |
| Distinct referenced tasks | 130 | 0 |
| Distinct owned tasks | 38 | 0 |
| Distinct ownerless tasks | 92 | 0 |

The union of distinct task references across both lineage tables is also 130 tasks: 38 owned, 92 ownerless, and 0 unmatched.

`138` is a count of reference rows. `130` is a count of distinct referenced tasks.

## 7. Task/project categories

| Task category | Database A | Database B |
|---|---:|---:|
| Owned task linked to same-owner owned project | 21 | 0 |
| Owned task linked to different-owner owned project | 0 | 0 |
| Owned task linked to ownerless project | 0 | 0 |
| Owned task unlinked | 18 | 1 |
| Ownerless task linked to owned project | 0 | 0 |
| Ownerless task linked to ownerless project | 7 | 0 |
| Ownerless task unlinked | 99 | 0 |
| **Total tasks** | **145** | **1** |

## 8. Discrepancy resolution

### Discrepancy 1: 11 versus 135 dependency edges

`11` was only the subset of valid edges targeting pending tasks. Database A has 135 valid unique edges in total:

```text
124 completed-target edges + 11 pending-target edges = 135 total valid edges
```

The 11 pending-target edges are not the total dependency count.

### Discrepancy 2: 100/138 versus 138/138 lineage

These percentages measured different properties:

- `100/138` measured references to ownerless tasks.
- `138/138` measured references that matched any task.

The correct partition for each lineage table in Database A is:

```text
38 owned-task references + 100 ownerless-task references = 138 matched references
```

The earlier statement that all 138 history and memory rows referenced ownerless tasks was incorrect.

## 9. Independent arithmetic verification

All requested identities were recomputed independently from read-only SQL.

| Identity | Verification |
|---|---|
| `145 = 39 owned tasks + 106 ownerless tasks` | Confirmed |
| `5 = 3 owned projects + 2 ownerless projects` | Confirmed |
| `138 = 38 owned-task references + 100 ownerless-task references` | Confirmed for both `execution_history` and `agent_memory` |
| `135 = 124 completed-target edges + 11 pending-target edges` | Confirmed; NULL-target edges: 0 |
| `135 = 38 owned-to-owned edges + 97 ownerless-to-ownerless edges` | Confirmed |
| `145 = 21 + 18 + 7 + 99 task/project categories` | Confirmed |

The remaining three task/project categories were independently confirmed as zero: owned/different-owner linked, owned/ownerless-project linked, and ownerless/owned-project linked. The four displayed nonzero categories sum exactly to 145.

## 10. Reproducible SQL appendix

### 10.1 Read-only connection

```python
import sqlite3

connection = sqlite3.connect(
    "file:/home/shiva/nex-ai/backend/workforce.db?mode=ro&immutable=1",
    uri=True,
)
connection.row_factory = sqlite3.Row
connection.execute("PRAGMA query_only=ON")
```

Use the corresponding Database B path when verifying Database B.

### 10.2 Actual source row counts

```sql
SELECT 'customers', COUNT(*) FROM customers
UNION ALL SELECT 'projects', COUNT(*) FROM projects
UNION ALL SELECT 'tasks', COUNT(*) FROM tasks
UNION ALL SELECT 'execution_history', COUNT(*) FROM execution_history
UNION ALL SELECT 'agent_memory', COUNT(*) FROM agent_memory;
```

### 10.3 Dependency storage classification

```sql
SELECT
  COUNT(*) AS task_rows,
  SUM(dependencies IS NOT NULL) AS non_null_values,
  SUM(
    dependencies IS NOT NULL AND json_valid(dependencies)
  ) AS valid_json_values,
  SUM(
    CASE WHEN json_valid(dependencies) THEN
      CASE WHEN json_type(dependencies)='array' THEN 1 ELSE 0 END
    ELSE 0 END
  ) AS valid_json_arrays,
  SUM(
    CASE WHEN json_valid(dependencies) THEN
      CASE WHEN json_type(dependencies)<>'array' THEN 1 ELSE 0 END
    ELSE 0 END
  ) AS valid_json_non_arrays,
  SUM(
    dependencies IS NOT NULL AND NOT json_valid(dependencies)
  ) AS malformed_json_values
FROM tasks;
```

### 10.4 Corrected independent duplicate calculation

```sql
WITH
array_elements AS (
  SELECT
    t.id AS source_id,
    j.type AS element_type,
    j.value AS target_id
  FROM tasks t
  JOIN json_each(
    CASE WHEN json_valid(t.dependencies)
         THEN t.dependencies ELSE '[]' END
  ) j
  WHERE t.dependencies IS NOT NULL
    AND json_valid(t.dependencies)
    AND CASE WHEN json_valid(t.dependencies)
            THEN json_type(t.dependencies) END='array'
),
text_occurrences AS (
  SELECT source_id, target_id
  FROM array_elements
  WHERE element_type='text'
),
occurrence_counts AS (
  SELECT
    source_id,
    target_id,
    COUNT(*) AS occurrences
  FROM text_occurrences
  GROUP BY source_id, target_id
)
SELECT
  COALESCE(SUM(
    CASE WHEN occurrences>1 THEN occurrences-1 ELSE 0 END
  ),0) AS duplicate_occurrences,
  COALESCE(SUM(
    CASE WHEN occurrences>1 THEN 1 ELSE 0 END
  ),0) AS repeated_pairs,
  COUNT(*) AS distinct_text_pairs,
  (SELECT COUNT(*) FROM text_occurrences) AS text_occurrences,
  (SELECT COUNT(*) FROM text_occurrences o
   WHERE NOT EXISTS (
     SELECT 1 FROM tasks target
     WHERE target.id=o.target_id
   )) AS missing_target_occurrences,
  (SELECT COUNT(*) FROM text_occurrences o
   WHERE o.source_id=o.target_id) AS self_edge_occurrences
FROM occurrence_counts;
```

### 10.5 Valid unique edges

```sql
WITH
array_elements AS (
  SELECT
    t.id AS source_id,
    j.type AS element_type,
    j.value AS target_id
  FROM tasks t
  JOIN json_each(
    CASE WHEN json_valid(t.dependencies)
         THEN t.dependencies ELSE '[]' END
  ) j
  WHERE t.dependencies IS NOT NULL
    AND json_valid(t.dependencies)
    AND CASE WHEN json_valid(t.dependencies)
            THEN json_type(t.dependencies) END='array'
),
text_occurrences AS (
  SELECT source_id, target_id
  FROM array_elements
  WHERE element_type='text'
),
edges AS (
  SELECT DISTINCT source_id, target_id
  FROM text_occurrences
  WHERE source_id<>target_id
    AND EXISTS (
      SELECT 1 FROM tasks target
      WHERE target.id=text_occurrences.target_id
    )
)
SELECT
  COUNT(*) AS unique_existing_non_self_edges
FROM edges;
```

### 10.6 Dependency target status

`tasks.status` is nullable in both databases. Read-only schema inspection with:

```sql
PRAGMA table_info(tasks);
```

reports the `status` column as `TEXT`, `notnull=0`, with default `'pending'`. Consequently, the query below counts NULL target statuses separately from other non-completed/non-pending statuses. This is directly executable against either database.

```sql
WITH
array_elements AS (
  SELECT
    t.id AS source_id,
    j.type AS element_type,
    j.value AS target_id
  FROM tasks t
  JOIN json_each(
    CASE WHEN json_valid(t.dependencies)
         THEN t.dependencies ELSE '[]' END
  ) j
  WHERE t.dependencies IS NOT NULL
    AND json_valid(t.dependencies)
    AND CASE WHEN json_valid(t.dependencies)
            THEN json_type(t.dependencies) END='array'
),
text_occurrences AS (
  SELECT source_id, target_id
  FROM array_elements
  WHERE element_type='text'
),
edges AS (
  SELECT DISTINCT source_id, target_id
  FROM text_occurrences
  WHERE source_id<>target_id
    AND EXISTS (
      SELECT 1 FROM tasks target
      WHERE target.id=text_occurrences.target_id
    )
)
SELECT
  COUNT(*) AS total_edges,
  COALESCE(SUM(t.status='completed'),0) AS completed_targets,
  COALESCE(SUM(t.status='pending'),0) AS pending_targets,
  COALESCE(SUM(t.status IS NULL),0) AS null_status_targets,
  COALESCE(SUM(
    t.status IS NOT NULL
    AND t.status NOT IN ('completed','pending')
  ),0) AS other_status_targets
FROM edges e
JOIN tasks t ON t.id=e.target_id;
```

The status partition is exhaustive because:

```text
total_edges = completed_targets
            + pending_targets
            + null_status_targets
            + other_status_targets
```

### 10.7 Dependency ownership

The following statement is independently executable against either database. It includes all required CTE definitions and joins each edge to its source and destination task.

```sql
WITH
array_elements AS (
  SELECT
    t.id AS source_id,
    j.type AS element_type,
    j.value AS target_id
  FROM tasks t
  JOIN json_each(
    CASE WHEN json_valid(t.dependencies)
         THEN t.dependencies ELSE '[]' END
  ) j
  WHERE t.dependencies IS NOT NULL
    AND json_valid(t.dependencies)
    AND CASE WHEN json_valid(t.dependencies)
            THEN json_type(t.dependencies) END='array'
),
text_occurrences AS (
  SELECT source_id, target_id
  FROM array_elements
  WHERE element_type='text'
),
edges AS (
  SELECT DISTINCT source_id, target_id
  FROM text_occurrences
  WHERE source_id<>target_id
    AND EXISTS (
      SELECT 1 FROM tasks target
      WHERE target.id=text_occurrences.target_id
    )
)
SELECT
  COUNT(*) AS total_edges,
  COALESCE(SUM(
    src.owner_id IS NOT NULL AND dst.owner_id IS NOT NULL
  ),0) AS owned_to_owned,
  COALESCE(SUM(
    src.owner_id IS NULL AND dst.owner_id IS NULL
  ),0) AS ownerless_to_ownerless,
  COALESCE(SUM(
    (src.owner_id IS NULL) <> (dst.owner_id IS NULL)
  ),0) AS mixed_owner_edges,
  COALESCE(SUM(
    src.owner_id IS NOT NULL
    AND dst.owner_id IS NOT NULL
    AND src.owner_id<>dst.owner_id
  ),0) AS cross_customer_owner_edges,
  COALESCE(SUM(
    src.owner_id IS NOT NULL
    AND dst.owner_id IS NOT NULL
    AND src.owner_id=dst.owner_id
  ),0) AS same_customer_owner_edges
FROM edges e
JOIN tasks src ON src.id=e.source_id
JOIN tasks dst ON dst.id=e.target_id;
```

### 10.8 Cycle calculation

An edge `u -> v` is a cycle edge only when a forward path exists from `v` back to `u`.

```sql
WITH RECURSIVE
array_elements AS (
  SELECT
    t.id AS source_id,
    j.type AS element_type,
    j.value AS target_id
  FROM tasks t
  JOIN json_each(
    CASE WHEN json_valid(t.dependencies)
         THEN t.dependencies ELSE '[]' END
  ) j
  WHERE t.dependencies IS NOT NULL
    AND json_valid(t.dependencies)
    AND CASE WHEN json_valid(t.dependencies)
            THEN json_type(t.dependencies) END='array'
),
text_occurrences AS (
  SELECT source_id, target_id
  FROM array_elements
  WHERE element_type='text'
),
edges AS (
  SELECT DISTINCT source_id, target_id
  FROM text_occurrences
  WHERE source_id<>target_id
    AND EXISTS (
      SELECT 1 FROM tasks target
      WHERE target.id=text_occurrences.target_id
    )
),
reach(start_id,end_id) AS (
  SELECT source_id, target_id FROM edges
  UNION
  SELECT r.start_id, e.target_id
  FROM reach r
  JOIN edges e ON e.source_id=r.end_id
)
SELECT COUNT(*) AS cycle_edges
FROM edges e
WHERE EXISTS (
  SELECT 1 FROM reach r
  WHERE r.start_id=e.target_id
    AND r.end_id=e.source_id
);
```

### 10.9 Project ownership

```sql
SELECT
  COUNT(*) AS rows,
  SUM(owner_id IS NOT NULL) AS owned,
  SUM(owner_id IS NULL) AS ownerless,
  SUM(owner_id='') AS empty_string_owner,
  SUM(
    owner_id IS NOT NULL
    AND NOT EXISTS (
      SELECT 1 FROM customers c
      WHERE c.id=projects.owner_id
    )
  ) AS dangling_customer_owner
FROM projects;
```

### 10.10 Task ownership

```sql
SELECT
  COUNT(*) AS rows,
  SUM(owner_id IS NOT NULL) AS owned,
  SUM(owner_id IS NULL) AS ownerless,
  SUM(owner_id='') AS empty_string_owner,
  SUM(
    owner_id IS NOT NULL
    AND NOT EXISTS (
      SELECT 1 FROM customers c
      WHERE c.id=tasks.owner_id
    )
  ) AS dangling_customer_owner,
  SUM(
    project_id IS NOT NULL
    AND NOT EXISTS (
      SELECT 1 FROM projects p
      WHERE p.id=tasks.project_id
    )
  ) AS dangling_project_reference
FROM tasks;
```

### 10.11 Task/project categories

```sql
SELECT
  COALESCE(SUM(
    t.owner_id IS NOT NULL
    AND p.id IS NOT NULL
    AND p.owner_id IS NOT NULL
    AND p.owner_id=t.owner_id
  ),0) AS owned_same_owner_linked,
  COALESCE(SUM(
    t.owner_id IS NOT NULL
    AND p.id IS NOT NULL
    AND p.owner_id IS NOT NULL
    AND p.owner_id<>t.owner_id
  ),0) AS owned_different_owner_linked,
  COALESCE(SUM(
    t.owner_id IS NOT NULL
    AND p.id IS NOT NULL
    AND p.owner_id IS NULL
  ),0) AS owned_to_ownerless_project,
  COALESCE(SUM(
    t.owner_id IS NOT NULL AND p.id IS NULL
  ),0) AS owned_unlinked,
  COALESCE(SUM(
    t.owner_id IS NULL
    AND p.id IS NOT NULL
    AND p.owner_id IS NOT NULL
  ),0) AS ownerless_to_owned_project,
  COALESCE(SUM(
    t.owner_id IS NULL
    AND p.id IS NOT NULL
    AND p.owner_id IS NULL
  ),0) AS ownerless_to_ownerless_project,
  COALESCE(SUM(
    t.owner_id IS NULL AND p.id IS NULL
  ),0) AS ownerless_unlinked
FROM tasks t
LEFT JOIN projects p ON p.id=t.project_id;
```

### 10.12 Lineage

The following are separate, directly executable queries. Their source tables and aliases are explicit, and the row/reference/distinct counting definitions are unchanged.

#### `execution_history` lineage

```sql
SELECT
  COUNT(*) AS source_rows,
  COALESCE(SUM(t.id IS NOT NULL),0) AS matched_task_rows,
  COALESCE(SUM(
    t.id IS NOT NULL AND t.owner_id IS NOT NULL
  ),0) AS owned_task_rows,
  COALESCE(SUM(
    t.id IS NOT NULL AND t.owner_id IS NULL
  ),0) AS ownerless_task_rows,
  COALESCE(SUM(t.id IS NULL),0) AS unmatched_task_rows,
  COUNT(DISTINCT t.id) AS distinct_referenced_tasks,
  COUNT(DISTINCT CASE
    WHEN t.owner_id IS NOT NULL THEN t.id END) AS distinct_owned_tasks,
  COUNT(DISTINCT CASE
    WHEN t.owner_id IS NULL THEN t.id END) AS distinct_ownerless_tasks
FROM execution_history eh
LEFT JOIN tasks t ON t.id=eh.task_id;
```

#### `agent_memory` lineage

```sql
SELECT
  COUNT(*) AS source_rows,
  COALESCE(SUM(t.id IS NOT NULL),0) AS matched_task_rows,
  COALESCE(SUM(
    t.id IS NOT NULL AND t.owner_id IS NOT NULL
  ),0) AS owned_task_rows,
  COALESCE(SUM(
    t.id IS NOT NULL AND t.owner_id IS NULL
  ),0) AS ownerless_task_rows,
  COALESCE(SUM(t.id IS NULL),0) AS unmatched_task_rows,
  COUNT(DISTINCT t.id) AS distinct_referenced_tasks,
  COUNT(DISTINCT CASE
    WHEN t.owner_id IS NOT NULL THEN t.id END) AS distinct_owned_tasks,
  COUNT(DISTINCT CASE
    WHEN t.owner_id IS NULL THEN t.id END) AS distinct_ownerless_tasks
FROM agent_memory am
LEFT JOIN tasks t ON t.id=am.task_id;
```

Combined distinct lineage:

```sql
WITH refs AS (
  SELECT task_id FROM execution_history
  UNION
  SELECT task_id FROM agent_memory
)
SELECT
  COUNT(*) AS distinct_referenced_tasks,
  COALESCE(SUM(
    t.id IS NOT NULL AND t.owner_id IS NOT NULL
  ),0) AS distinct_owned_tasks,
  COALESCE(SUM(
    t.id IS NOT NULL AND t.owner_id IS NULL
  ),0) AS distinct_ownerless_tasks,
  COALESCE(SUM(t.id IS NULL),0) AS distinct_unmatched_tasks
FROM refs r
LEFT JOIN tasks t ON t.id=r.task_id;
```

### 10.13 Ownerless status and project partitions

```sql
SELECT status, COUNT(*) AS rows
FROM tasks
WHERE owner_id IS NULL
GROUP BY status
ORDER BY status;

SELECT
  CASE WHEN EXISTS (
    SELECT 1 FROM tasks t WHERE t.project_id=p.id
  ) THEN 'with_tasks' ELSE 'without_tasks' END AS category,
  COUNT(*) AS rows
FROM projects p
WHERE p.owner_id IS NULL
GROUP BY category
ORDER BY category;
```

### 10.14 Metadata

```sql
PRAGMA page_size;
PRAGMA page_count;
PRAGMA journal_mode;
PRAGMA user_version;
PRAGMA application_id;
PRAGMA encoding;
PRAGMA integrity_check;
```

File metadata and hashes were obtained with read-only filesystem operations equivalent to:

```bash
stat -c '%n|%s|%a|%y' backend/workforce.db workforce.db
sha256sum backend/workforce.db workforce.db
```

## 11. Operational context and safety notes

- `backend/main.py` defines `DATABASE = "workforce.db"` as a relative path.
- The observed running Uvicorn process had working directory `/home/shiva/nex-ai/backend`, so it resolved to Database A at verification time.
- `deploy/systemd/nex-ai.service` also uses `/home/shiva/nex-ai/backend` as its working directory.
- `start-backend.sh` changes to the repository root, so that launch path would resolve to Database B.
- The repository was observed on `master`, seven commits behind `origin/master`, with mixed staged and unstaged changes and many untracked files. Existing work was preserved.
- Credentials previously exposed in an audit transcript still require rotation. No secret values were accessed or reproduced during this validation.

## 12. Final state

- The report artifact was created at `/home/shiva/nex-ai/database_forensic_validation.md`.
- The duplicate SQL was corrected to use an independent `GROUP BY` calculation.
- Section 10.6 now explicitly accounts for NULL target statuses after read-only schema inspection confirmed that `tasks.status` is nullable in both databases.
- Section 10.7 now contains a complete, independently executable dependency-ownership query with its required CTEs.
- Section 6 now describes the table-specific lineage joins and directs readers to the separate executable queries in Section 10.12.
- Section 10.12 now contains separate directly executable `execution_history` and `agent_memory` lineage queries with explicit source-table aliases.
- Read-only revalidation confirmed zero duplicate occurrences in Database A and Database B.
- Both database hashes remained unchanged.
- No database records, application source, Git index/branch/commit state, environment files, services, deployments, or unrelated existing untracked files were modified. The only file modified in this technical review was this forensic Markdown report.
- No remediation or implementation was started. Explicit approval is required before any such work.
