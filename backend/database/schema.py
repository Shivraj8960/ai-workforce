"""Ordered schema revisions. All DDL runs inside the caller's transaction."""

import sqlite3
from pathlib import Path


APP_ID = 0x4E455841
SECURITY_ID = 0x4E455853
REVISIONS = (
    "001_workforce.sql", "002_security.sql", "003_identity.sql",
    "004_workforce_engine.sql", "005_autonomous_workflows.sql",
    "006_knowledge_memory.sql", "007_computer_automation.sql", "008_ai_models.sql",
    "009_billing.sql", "010_synthetic_payment_intents.sql",
    "011_phase4_agent.sql", "012_provider_operation_events.sql",
    "013_html_deliverables.sql", "014_more_employees.sql",
    "015_larger_files.sql", "016_app_connections.sql",
    "017_automations.sql", "018_computer_proposals.sql",
    "019_recordings_and_rules.sql", "020_account_deletion.sql",
    "021_ai_spending.sql", "022_work_updates.sql",
    "023_two_step_sign_in.sql", "024_team_shares.sql",
    "025_legal_acceptances.sql", "026_support.sql",
    "027_task_ratings.sql",
)
VERSION = len(REVISIONS)
SECURITY_VERSION = 2
OWNED_TABLES = {
    1: ("projects", "tasks", "agents", "execution_history", "agent_memory", "task_dependencies"),
    2: ("devices", "pairing_codes", "approval_requests", "approval_audit", "audit_events"),
    3: ("sessions", "refresh_tokens", "account_tokens", "security_events", "customer_files", "api_usage"),
    4: ("agent_messages", "agent_calls"),
    5: ("workflows", "workflow_queue", "workflow_events", "workflow_deliverables", "account_controls"),
    6: (
        "knowledge_settings", "knowledge_bases", "knowledge_permissions",
        "knowledge_documents", "knowledge_document_versions", "knowledge_jobs",
        "knowledge_chunks", "knowledge_embeddings", "memory_records",
        "memory_index_jobs", "memory_embeddings",
        "retrieval_events", "source_citations",
    ),
    7: (
        "device_capabilities", "device_connection_events",
        "automation_permissions", "computer_commands",
        "computer_command_events", "computer_checkpoints",
        "browser_sessions", "automation_audit_events",
    ),
    8: (
        "ai_model_preferences", "ai_agent_model_preferences",
        "ai_provider_credentials", "ai_models", "ai_provider_circuit_breakers",
        "ai_response_cache", "ai_model_evaluations",
    ),
    9: (
        "billing_subscriptions", "billing_checkout_sessions", "billing_invoices",
        "billing_refunds", "billing_credit_journals", "billing_credit_entries",
        "billing_usage_events", "billing_notifications", "organizations",
        "organization_members", "organization_invites", "billing_reconciliation_runs",
    ),
    10: ("billing_synthetic_provider_intents",),
    11: (
        "agent_devices", "agent_safety", "agent_rate_events", "agent_desktop_capabilities",
        "agent_browser_sessions", "computer_observations", "computer_action_proposals",
        "agent_commands", "agent_approvals", "agent_audit_log", "agent_execution_sessions",
    ),
    12: ("billing_provider_operation_events",),
    13: ("workflow_deliverables",),  # Rebuilt, so its owner trigger is reinstalled.
    14: (),
    15: (),
    16: ("app_connections", "app_tools", "app_sign_ins", "app_actions"),
    17: ("automations", "automation_runs"),
    18: ("computer_proposals",),
    19: ("computer_recordings", "computer_rules"),
    20: (),
    21: ("ai_spending_limits", "ai_spending"),
    22: ("email_settings", "email_updates"),
    23: ("two_step_sign_in", "two_step_recovery_codes"),
    24: ("team_shares",),
    25: ("legal_acceptances",),
    26: ("support_requests", "support_messages"),
    27: ("task_ratings",),
}
# Accounting records outlive a deleted account, without its name or address. The ledgers cannot
# be changed or shortened by anyone, and payment providers may still report a late refund.
ACCOUNTING_TABLES = frozenset({
    "billing_subscriptions", "billing_checkout_sessions", "billing_invoices", "billing_refunds",
    "billing_credit_journals", "billing_credit_entries", "billing_provider_operation_events",
    "billing_reconciliation_runs",
})


def verify_integrity(conn):
    if [row[0] for row in conn.execute("PRAGMA integrity_check")] != ["ok"]:
        raise ValueError("SQLite integrity check failed")
    if conn.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError("Foreign key check failed")


def _script(conn, filename):
    # executescript() implicitly commits a pending transaction. Split only
    # complete statements so trigger bodies and schema versions stay atomic.
    statement = ""
    for line in Path(__file__).with_name(filename).read_text().splitlines(True):
        statement += line
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""
    if statement.strip():
        raise ValueError("Incomplete migration")


def install(conn, *, standalone=False, current=0):
    if not conn.in_transaction:
        raise RuntimeError("Schema installation requires a transaction")
    if standalone:
        # A separate file format for callers of the original standalone
        # libraries. No login credentials or application tables exist here.
        conn.execute(
            "CREATE TABLE customers(id TEXT PRIMARY KEY NOT NULL, is_active INTEGER NOT NULL DEFAULT 1)"
        )
        current = 1
    revisions = REVISIONS[:SECURITY_VERSION] if standalone else REVISIONS
    for version, filename in enumerate(revisions, 1):
        if version <= current:
            continue
        _script(conn, filename)
        # Identifiers and PRAGMA values are exclusively migration constants.
        for table in OWNED_TABLES[version]:
            conn.execute(f"""
                CREATE TRIGGER {table}_owner BEFORE UPDATE OF owner_id ON {table}
                WHEN OLD.owner_id IS NOT NEW.owner_id BEGIN
                    SELECT RAISE(ABORT, 'Owner cannot change');
                END
            """)
        conn.execute(f"PRAGMA user_version = {version}")
    if "deleted_at" in {row[1] for row in conn.execute("PRAGMA table_info(customers)")}:
        # Work that was still running when its account was deleted ends here, without an error.
        for table in sorted({name for version, names in OWNED_TABLES.items() if version <= len(revisions)
                             for name in names} - ACCOUNTING_TABLES):
            conn.execute(f"""
                CREATE TRIGGER IF NOT EXISTS {table}_closed BEFORE INSERT ON {table}
                WHEN EXISTS(SELECT 1 FROM customers WHERE id=NEW.owner_id AND deleted_at IS NOT NULL) BEGIN
                    SELECT RAISE(IGNORE);
                END
            """)
    conn.execute(f"PRAGMA application_id = {SECURITY_ID if standalone else APP_ID}")
