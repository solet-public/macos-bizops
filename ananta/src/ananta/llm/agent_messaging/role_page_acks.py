"""Issued role read pages, their acknowledgement, receipts and watermarks."""

from __future__ import annotations

import json
from collections.abc import Callable
from datetime import datetime

from ananta.interfaces.state_management_interface import StateManagementInterface

from .messaging_policy import (
    AgentMessagingError,
    AgentRequestInvalidError,
)
from .models import (
    PeerInboxEntry,
)
from .role_read_models import RoleReadAck, RoleReadPage, RoleReadReceiptResult
from .role_read_pages import (
    held_role_scope_hash,
    page_external_id,
    page_item_digest,
    page_item_external_id,
    page_token,
    token_digest,
)
from .role_read_receipts import receipt_external_id, watermark_external_id
from .role_rows import RoleRows
from .schema import NAMESPACE as _ROLE_NAMESPACE
from .schema import (
    TABLE_ROLE_READ_PAGE,
    TABLE_ROLE_READ_PAGE_ITEM,
    TABLE_ROLE_READ_RECEIPT,
    TABLE_ROLE_READ_WATERMARK,
)
from .state_results import require_completed, require_records, require_updated


class RolePageAcks:
    """Receipts are written only for the exact rows of a page the server issued."""

    def __init__(
        self,
        *,
        state_service: StateManagementInterface,
        clock: Callable[[], datetime],
        role_rows: RoleRows,
    ) -> None:
        self._state = state_service
        self._clock = clock
        self._rows = role_rows

    def issue_role_read_page(
        self,
        *,
        agent_session_id: str,
        agent_instance_id: str,
        held_roles: tuple[str, ...],
        include_important: bool,
        entries: tuple[PeerInboxEntry, ...],
    ) -> RoleReadPage:
        """Persist a pending exact page before returning its opaque token.

        This writes no receipts.  It is intentionally called only after the
        normal role page has been assembled, so cursor input can never choose
        page item content.
        """
        if not agent_session_id:
            raise AgentRequestInvalidError("recipient_agent_session_id is required for role page issuance")
        item_specs = [self._role_read_item_spec(entry) for entry in entries]
        if len(item_specs) > 1000:
            raise AgentRequestInvalidError("role read page exceeds 1000 issued items")
        token = page_token()
        digest = token_digest(token)
        external_id = page_external_id(digest)
        now = self._clock().isoformat()
        require_completed(
            self._state.upsert_state(
                _ROLE_NAMESPACE,
                {
                    "table": TABLE_ROLE_READ_PAGE,
                    "record": {
                        "external_id": external_id,
                        "token_hash": digest,
                        "agent_session_id": agent_session_id,
                        "agent_instance_id": agent_instance_id,
                        "held_role_scope_hash": held_role_scope_hash(held_roles),
                        "include_important": include_important,
                        "status": "pending",
                        "expected_item_count": len(item_specs),
                        "item_digest": page_item_digest(item_specs),
                        "issued_at": now,
                    },
                    "conflict_columns": ["external_id"],
                },
            ),
            "issue role_read_page",
        )
        for recipient_key, role_row_id, message_id, created_at in item_specs:
            require_completed(
                self._state.upsert_state(
                    _ROLE_NAMESPACE,
                    {
                        "table": TABLE_ROLE_READ_PAGE_ITEM,
                        "record": {
                            "external_id": page_item_external_id(external_id, role_row_id),
                            "page_external_id": external_id,
                            "recipient_key": recipient_key,
                            "role_row_id": role_row_id,
                            "role_message_id": message_id,
                            "role_created_at": created_at,
                        },
                        "conflict_columns": ["external_id"],
                    },
                ),
                "issue role_read_page_item",
            )
        return RoleReadPage(token=token, status="pending_ack", item_count=len(item_specs))

    @staticmethod
    def _role_read_item_spec(entry: PeerInboxEntry) -> tuple[str, str, str, str]:
        metadata = entry.message.metadata
        recipient_key = str(metadata.get("recipient_key", ""))
        role_row_id = str(metadata.get("role_row_id", ""))
        created_at = str(metadata.get("role_created_at", ""))
        if not recipient_key or not role_row_id or not created_at:
            raise AgentMessagingError("role page entry omitted immutable envelope identity")
        return recipient_key, role_row_id, entry.message.id, created_at

    def acknowledge_role_read_page(
        self,
        *,
        agent_session_id: str,
        agent_instance_id: str,
        token: str,
    ) -> RoleReadAck:
        """Convert immutable server-issued items to exact display receipts."""
        if not token:
            raise AgentRequestInvalidError("page_token is required")
        page = self._rows.read_owed_row(TABLE_ROLE_READ_PAGE, page_external_id(token_digest(token)))
        if page is None:
            raise AgentRequestInvalidError("unknown role read page token")
        if page.get("agent_session_id") != agent_session_id or page.get("agent_instance_id") != agent_instance_id:
            raise AgentRequestInvalidError("role read page token belongs to another session or instance")
        current_roles = tuple(self._rows.enumerate_held_roles(agent_instance_id))
        if page.get("held_role_scope_hash") != held_role_scope_hash(current_roles):
            raise AgentRequestInvalidError("role read page scope changed since issuance")
        items = self._read_complete_role_read_page_items(page)
        if str(page.get("status")) == "acked":
            return RoleReadAck(status="already_acked", receipt_count=len(items))
        for item in items:
            recipient_key = str(item.get("recipient_key", ""))
            row_id = str(item.get("role_row_id", ""))
            if not self.has_role_read_receipt(
                recipient_key=recipient_key,
                agent_instance_id=agent_instance_id,
                role_row_id=row_id,
            ):
                require_completed(
                    self._state.upsert_state(
                        _ROLE_NAMESPACE,
                        {
                            "table": TABLE_ROLE_READ_RECEIPT,
                            "record": {
                                "external_id": receipt_external_id(recipient_key, agent_instance_id, row_id),
                                "recipient_key": recipient_key,
                                "agent_instance_id": agent_instance_id,
                                "role_row_id": row_id,
                                "role_message_id": str(item.get("role_message_id", "")),
                                "role_created_at": str(item.get("role_created_at", "")),
                                "acknowledged_at": self._clock().isoformat(),
                            },
                            "conflict_columns": ["external_id"],
                            "on_conflict": "do_nothing",
                        },
                    ),
                    "insert role_read_receipt",
                )
            self.advance_role_read_watermark(
                recipient_key=recipient_key,
                agent_instance_id=agent_instance_id,
                created_at=str(item.get("role_created_at", "")),
                row_id=row_id,
                message_id=str(item.get("role_message_id", "")),
            )
        require_completed(
            self._state.update_state(
                _ROLE_NAMESPACE,
                {"table": TABLE_ROLE_READ_PAGE, "filters": {"external_id": str(page.get("external_id", "")), "status": "pending"}},
                {"status": "acked", "acked_at": self._clock().isoformat()},
            ),
            "ack role_read_page",
        )
        return RoleReadAck(status="acked", receipt_count=len(items))

    def _read_complete_role_read_page_items(
        self,
        page: dict[str, object],
    ) -> list[dict[str, object]]:
        expected_count = page.get("expected_item_count")
        expected_digest = page.get("item_digest")
        if not isinstance(expected_count, int) or not isinstance(expected_digest, str):
            raise AgentMessagingError("role read page is missing completeness metadata")
        if expected_count < 0 or expected_count > 1000:
            raise AgentMessagingError("role read page item count is out of bounds")
        items = require_records(
            self._state.query_ordered(
                _ROLE_NAMESPACE,
                {"table": TABLE_ROLE_READ_PAGE_ITEM, "filters": {"page_external_id": str(page.get("external_id", ""))}, "order_by": [("role_row_id", "asc"), ("external_id", "asc")], "limit": 1001, "unbounded": True},
            )
        )
        item_specs = [(str(item.get("recipient_key", "")), str(item.get("role_row_id", "")), str(item.get("role_message_id", "")), str(item.get("role_created_at", ""))) for item in items]
        if len(items) != expected_count or page_item_digest(item_specs) != expected_digest:
            raise AgentMessagingError("role read page items are incomplete or malformed")
        return items

    def advance_role_read_watermark(
        self,
        *,
        recipient_key: str,
        agent_instance_id: str,
        created_at: str,
        row_id: str,
        message_id: str,
    ) -> None:
        """Bounded compare-and-swap update; receipts remain authoritative."""
        external_id = watermark_external_id(recipient_key, agent_instance_id)
        proposed = (created_at, row_id)
        for _ in range(8):
            old = self._rows.read_owed_row(TABLE_ROLE_READ_WATERMARK, external_id)
            if old is None:
                require_completed(
                    self._state.upsert_state(
                        _ROLE_NAMESPACE,
                        {
                            "table": TABLE_ROLE_READ_WATERMARK,
                            "record": {
                                "external_id": external_id,
                                "recipient_key": recipient_key,
                                "agent_instance_id": agent_instance_id,
                                "read_created_at": created_at,
                                "read_id": row_id,
                                "read_message_id": message_id,
                                "observed_at": self._clock().isoformat(),
                            },
                            "conflict_columns": ["external_id"],
                            "on_conflict": "do_nothing",
                        },
                    ),
                    "insert role_read_watermark",
                )
                # A lower concurrent writer may have won the insert. Re-read
                # before deciding the proposed boundary is already stored.
                old = self._rows.read_owed_row(TABLE_ROLE_READ_WATERMARK, external_id)
                if old is None:
                    raise AgentMessagingError("role read watermark vanished after insert")
            current = (str(old.get("read_created_at", "")), str(old.get("read_id", "")))
            if current >= proposed:
                return
            updated = require_updated(
                self._state.update_state(
                    _ROLE_NAMESPACE,
                    {
                        "table": TABLE_ROLE_READ_WATERMARK,
                        "filters": {
                            "external_id": external_id,
                            "read_created_at": current[0],
                            "read_id": current[1],
                        },
                    },
                    {"read_created_at": created_at, "read_id": row_id, "read_message_id": message_id, "observed_at": self._clock().isoformat()},
                )
            )
            if updated == 1:
                return
        raise AgentMessagingError("role read watermark compare-and-swap exhausted")

    def has_role_read_receipt(
        self,
        *,
        recipient_key: str,
        agent_instance_id: str,
        role_row_id: str,
    ) -> bool:
        """Receipt existence is the sole weak-suppression authority."""
        if not role_row_id:
            return False
        row = self._rows.read_owed_row(
            TABLE_ROLE_READ_RECEIPT,
            receipt_external_id(recipient_key, agent_instance_id, role_row_id),
        )
        return row is not None

    def role_read_receipts(
        self,
        *,
        agent_instance_id: str,
        candidates: list[tuple[str, str]],
    ) -> tuple[RoleReadReceiptResult, ...]:
        """Read-only exact receipt lookup for a caller's currently held roles."""
        held = set(self._rows.enumerate_held_roles(agent_instance_id))
        if len(candidates) > 1000:
            raise AgentRequestInvalidError("too many role receipt candidates")
        if len(json.dumps(candidates, separators=(",", ":")).encode()) > 256 * 1024:
            raise AgentRequestInvalidError("role receipt candidates exceed 256KiB")
        results: list[RoleReadReceiptResult] = []
        for recipient_key, role_row_id in candidates:
            if recipient_key not in held:
                raise AgentRequestInvalidError("receipt candidate is outside the caller's held roles")
            results.append(
                RoleReadReceiptResult(
                    recipient_key=recipient_key,
                    role_row_id=role_row_id,
                    served=self.has_role_read_receipt(
                        recipient_key=recipient_key,
                        agent_instance_id=agent_instance_id,
                        role_row_id=role_row_id,
                    ),
                )
            )
        return tuple(results)


__all__ = [
    "RolePageAcks",
]
