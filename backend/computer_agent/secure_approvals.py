"""Compatibility API for customer-isolated, persistent approvals."""

from computer_agent.approval_store import (
    PersistentApprovalManager,
    StoredApprovalRequest as SecureApprovalRequest,
)


class SecureApprovalManager(PersistentApprovalManager):
    """Keep the legacy constructor and event shape on the durable store."""

    def __init__(self, ttl_seconds: int = 120, *, db_path=None):
        super().__init__(db_path, ttl_seconds)

    def audit_events(self, owner_id: str) -> list[dict]:
        return [
            {"owner_id": owner_id, "action": event["action"],
             "status": event["event"], "timestamp": event["created_at"]}
            for event in super().audit_events(owner_id)
        ]
