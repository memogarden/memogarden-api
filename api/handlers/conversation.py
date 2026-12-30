"""Conversation verb handlers for Project Studio.

Session 18: Fold Verb
Implements Semantic API verb for conversation fold operation:
- fold: Collapse conversation branch with summary
"""

import logging

from system.core import get_core
from system.exceptions import ResourceNotFound
from system.soil import Fact, generate_soil_uuid, get_soil
from utils import isodatetime, uid

from .decorators import with_audit

from ..schemas.semantic import FoldRequest

logger = logging.getLogger(__name__)


# ============================================================================
# Conversation Verb Handlers
# ============================================================================

@with_audit
def handle_fold(request: FoldRequest, actor: str) -> dict:
    """Handle fold verb - collapse conversation branch with summary.

    Per Project Studio spec (§6.3):
    - Creates summary object attached to ConversationLog
    - Marks branch as folded (collapsed=true)
    - Branch remains visible and can continue (messages can be appended after fold)

    Per RFC-005: fold is a single-word verb applicable to any entity/fact.

    Args:
        request: Validated FoldRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with log_uuid, summary, and collapsed status

    Raises:
        ResourceNotFound: If ConversationLog doesn't exist
        ValueError: If summary_content is empty or invalid
    """
    # W2 delta-integrity (spec B §2): the soil write_txn wraps the core
    # session — the same ordering handle_edit uses — so the delta can
    # never orphan: soil commits only AFTER the core commit succeeds.
    # (Soil and Core are separate databases; "same transaction" here
    # means the wrap discipline, not a literal shared txn.)
    with get_soil() as soil, soil.write_txn(), get_core() as core:
        # Pre-fold read for the delta diff. Error paths stay delta-free:
        # ResourceNotFound and the empty-summary ValueError raise before
        # any write (a missing entity must surface as fold's canonical
        # ConversationLog error, so a failed pre-read is tolerated here
        # and left to fold).
        prev_hash = None
        pre_data: dict = {}
        try:
            prev_hash = core.entity.get_current_hash(request.target)
            pre_data = core.entity.get_by_id(request.target).get("data") or {}
        except ResourceNotFound:
            pass

        result = core.conversation.fold(
            log_uuid=request.target,
            summary_content=request.summary_content,
            author=request.author,
            fragment_ids=request.fragment_ids if request.fragment_ids else None,
        )

        # W2 (spec B §2): fold refreshed the hash chain (update_data in
        # conversation.py); the delta rides the soil.write_txn opened
        # above. Only fields whose value actually changed appear (a
        # re-fold of an already collapsed log with an identical summary
        # is a no-op → no delta).
        post_data = core.entity.get_by_id(request.target).get("data") or {}
        changed = {}
        for field in ("summary", "collapsed"):
            old = pre_data.get(field)
            new = post_data.get(field)
            if old != new:
                changed[field] = {"from": old, "to": new}
        if changed:
            new_hash = core.entity.get_current_hash(request.target)
            soil.create_fact(
                Fact(
                    uuid=generate_soil_uuid(),
                    _type="EntityDelta",
                    realized_at=isodatetime.now(),
                    canonical_at=isodatetime.now(),
                    data={
                        # entity_uuid per the entitydelta schema
                        # (core_-prefixed); entity_id mirrors it plain
                        # because the RFC-008 orphan checker reads
                        # data.entity_id.
                        "entity_uuid": uid.add_core_prefix(request.target),
                        "entity_id": uid.strip_prefix(request.target),
                        "entity_type": "ConversationLog",
                        "commit": new_hash,
                        "parent": prev_hash,
                        "ops": {"changed": changed},
                    },
                    metadata={"source": "semantic_api", "lane": "conversation_fold"},
                    integrity_hash=None,  # computed by create_fact
                    fidelity="full",
                )
            )

        # log_uuid already has core_ prefix from conversation.py
        return {
            "log_uuid": result.log_uuid,
            "summary": result.summary,
            "collapsed": result.collapsed,
        }


@with_audit
def handle_get_conversation(request, actor: str) -> dict:
    """Handle get operation for ConversationLog entities.

    Args:
        request: Validated GetRequest
        actor: Authenticated user/agent UUID

    Returns:
        dict with ConversationLog data

    Raises:
        ResourceNotFound: If ConversationLog doesn't exist
    """
    with get_core() as core:
        result = core.conversation.get(log_uuid=request.target)
        return result


__all__ = [
    "handle_fold",
    "handle_get_conversation",
]
