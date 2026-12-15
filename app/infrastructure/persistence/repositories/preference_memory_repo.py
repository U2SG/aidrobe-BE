"""Preference persistence with scoped upserts and evidence revocation fences."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from app.infrastructure.persistence.models.ask_conversation import AskConversationState
from app.infrastructure.persistence.models.preference_memory import UserPreferenceMemory
from app.infrastructure.persistence.models.user import User


class PreferenceEvidenceRevoked(ValueError):
    """This evidence predates the user's correction; it must not be relearned."""


class SqlAlchemyPreferenceMemoryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def lock_user(self, user_id: uuid.UUID, *, nowait: bool = False) -> User:
        # NO KEY UPDATE serializes memory writes but remains compatible with
        # FK KEY SHARE locks held by concurrent newly-created conversations.
        user = await self.session.scalar(
            select(User).where(User.id == user_id).with_for_update(key_share=True, nowait=nowait)
            .execution_options(populate_existing=True)
        )
        if user is None:
            raise ValueError("Unknown preference owner")
        return user

    async def reset_context(self, user: User, at: datetime) -> None:
        user.memory_context_reset_at = at
        # Keep the user's messages, outfit and current factual constraints.
        # Unattributed prose is not safe to reuse after correcting a memory.
        await self.session.execute(
            update(AskConversationState)
            .where(AskConversationState.user_id == user.id)
            .values(summary=None)
        )

    async def upsert(
        self,
        *,
        user_id: uuid.UUID,
        preference_type: str,
        preference_value: str,
        polarity: str,
        confidence: float,
        source: str,
        source_message_id: uuid.UUID | None = None,
        scope: dict[str, str] | None = None,
        expires_at: datetime | None = None,
        evidence_at: datetime | None = None,
        evidence_count: int = 1,
        last_observed_at: datetime | None = None,
    ) -> UserPreferenceMemory:
        user = await self.lock_user(user_id)
        now = datetime.now(UTC)
        incoming_at = evidence_at or now
        incoming_last_observed_at = last_observed_at or incoming_at
        scope = scope or {}
        revoked_at = await self.session.scalar(
            select(func.max(UserPreferenceMemory.deleted_at)).where(
                UserPreferenceMemory.user_id == user_id,
                UserPreferenceMemory.preference_type == preference_type,
                func.lower(UserPreferenceMemory.preference_value) == preference_value.lower(),
                UserPreferenceMemory.scope == scope,
            )
        )
        barriers = [stamp for stamp in (revoked_at, user.memory_cleared_at) if stamp is not None]
        if barriers and (
            incoming_at <= max(barriers)
            or (source != "explicit_user_statement" and evidence_at is None)
        ):
            raise PreferenceEvidenceRevoked("Preference evidence was revoked")
        if source != "explicit_user_statement" and expires_at is None:
            expires_at = incoming_last_observed_at + timedelta(days=14)
        insert_stmt = pg_insert(UserPreferenceMemory).values(
            user_id=user_id,
            preference_type=preference_type,
            preference_value=preference_value,
            polarity=polarity,
            confidence=confidence,
            source=source,
            source_message_id=source_message_id,
            scope=scope,
            expires_at=expires_at,
            evidence_at=incoming_at,
            evidence_count=evidence_count,
            last_observed_at=incoming_last_observed_at,
        )
        explicit = source == "explicit_user_statement"
        newer_evidence = and_(
            or_(
                UserPreferenceMemory.evidence_at.is_(None),
                UserPreferenceMemory.evidence_at <= incoming_at,
            ),
            or_(
                UserPreferenceMemory.last_observed_at.is_(None),
                UserPreferenceMemory.last_observed_at <= incoming_last_observed_at,
            ),
        )
        stmt = insert_stmt.on_conflict_do_update(
            index_elements=["user_id", "preference_type", "preference_value", "scope"],
            index_where=UserPreferenceMemory.deleted_at.is_(None),
            set_={
                "polarity": polarity,
                "confidence": confidence,
                "source": source,
                "source_message_id": source_message_id,
                "expires_at": expires_at,
                "evidence_at": incoming_at,
                "evidence_count": evidence_count,
                "last_observed_at": incoming_last_observed_at,
                "deletion_reason": None,
                "updated_at": now,
            },
            where=newer_evidence if explicit else and_(
                UserPreferenceMemory.source != "explicit_user_statement", newer_evidence
            ),
        ).returning(UserPreferenceMemory.id)
        row_id = (await self.session.execute(stmt)).scalar_one_or_none()
        changed = row_id is not None
        if row_id is None:
            row_id = await self.session.scalar(
                select(UserPreferenceMemory.id).where(
                    UserPreferenceMemory.user_id == user_id,
                    UserPreferenceMemory.preference_type == preference_type,
                    UserPreferenceMemory.preference_value == preference_value,
                    UserPreferenceMemory.scope == scope,
                    UserPreferenceMemory.deleted_at.is_(None),
                )
            )
        if explicit and changed:
            await self.reset_context(user, now)
        assert row_id is not None
        row = await self.session.get(UserPreferenceMemory, row_id, populate_existing=True)
        assert row is not None
        return row

    async def list_live(self, user_id: uuid.UUID) -> list[UserPreferenceMemory]:
        now = datetime.now(UTC)
        result = await self.session.scalars(
            select(UserPreferenceMemory)
            .where(
                UserPreferenceMemory.user_id == user_id,
                UserPreferenceMemory.deleted_at.is_(None),
                or_(UserPreferenceMemory.expires_at.is_(None), UserPreferenceMemory.expires_at > now),
            )
            .order_by(UserPreferenceMemory.confidence.desc(), UserPreferenceMemory.updated_at.desc())
        )
        return list(result)

    async def learning_cutoffs(self, user_id: uuid.UUID) -> tuple[datetime | None, dict[tuple[str, str], datetime]]:
        """Fence old evidence; a marked-wrong correction blocks implicit relearning.

        Ordinary deletion/forget permits genuinely new evidence to relearn the
        key. A marked-wrong correction is stronger: behavioral signals for that
        global key stay blocked until the user clears memory or explicitly
        states the preference again. Explicit writes do not use this cutoff.
        """
        reset_at = await self.session.scalar(select(User.memory_cleared_at).where(User.id == user_id))
        revoked = await self.session.execute(
            select(
                UserPreferenceMemory.preference_type,
                func.lower(UserPreferenceMemory.preference_value),
                func.max(UserPreferenceMemory.deleted_at),
            ).where(
                UserPreferenceMemory.user_id == user_id,
                UserPreferenceMemory.deleted_at.is_not(None),
                UserPreferenceMemory.scope == {},
            ).group_by(UserPreferenceMemory.preference_type, func.lower(UserPreferenceMemory.preference_value))
        )
        cutoffs = {
            (ptype, value): stamp
            for ptype, value, stamp in revoked
            if stamp is not None
        }
        marked_wrong = await self.session.execute(
            select(
                UserPreferenceMemory.preference_type,
                func.lower(UserPreferenceMemory.preference_value),
                func.max(UserPreferenceMemory.deleted_at),
            ).where(
                UserPreferenceMemory.user_id == user_id,
                UserPreferenceMemory.deleted_at.is_not(None),
                UserPreferenceMemory.deletion_reason == "marked_wrong",
                UserPreferenceMemory.scope == {},
            ).group_by(UserPreferenceMemory.preference_type, func.lower(UserPreferenceMemory.preference_value))
        )
        explicit_reassertions = await self.session.execute(
            select(
                UserPreferenceMemory.preference_type,
                func.lower(UserPreferenceMemory.preference_value),
                func.max(UserPreferenceMemory.evidence_at),
            ).where(
                UserPreferenceMemory.user_id == user_id,
                UserPreferenceMemory.source == "explicit_user_statement",
                UserPreferenceMemory.scope == {},
                UserPreferenceMemory.evidence_at.is_not(None),
            ).group_by(UserPreferenceMemory.preference_type, func.lower(UserPreferenceMemory.preference_value))
        )
        explicit_at_by_key = {
            (preference_type, preference_value): evidence_at
            for preference_type, preference_value, evidence_at in explicit_reassertions
            if evidence_at is not None
        }
        blocked_forever = datetime.max.replace(tzinfo=UTC)
        for preference_type, preference_value, corrected_at in marked_wrong:
            key = (preference_type, preference_value)
            explicit_at = explicit_at_by_key.get(key)
            # A later explicit statement is an intentional override of the
            # correction. It also lifts the behavioral-learning block if the
            # user subsequently deletes that explicit memory.
            explicitly_reasserted = (
                explicit_at is not None and corrected_at is not None and explicit_at > corrected_at
            )
            if (
                corrected_at is not None
                and (reset_at is None or corrected_at > reset_at)
                and not explicitly_reasserted
            ):
                cutoffs[key] = blocked_forever
        return reset_at, cutoffs

    async def soft_delete_all_live(self, user_id: uuid.UUID) -> int:
        user = await self.lock_user(user_id)
        now = datetime.now(UTC)
        user.memory_cleared_at = now
        ids = list(await self.session.scalars(
            update(UserPreferenceMemory)
            .where(UserPreferenceMemory.user_id == user_id, UserPreferenceMemory.deleted_at.is_(None))
            .values(deleted_at=now, deletion_reason="cleared")
            .returning(UserPreferenceMemory.id)
        ))
        # Advance the watermark even when no rows exist: old events may not
        # have reached the learning threshold yet.
        await self.reset_context(user, now)
        await self.session.flush()
        return len(ids)

    async def soft_delete(
        self,
        user_id: uuid.UUID,
        preference_id: uuid.UUID,
        *,
        deletion_reason: str = "deleted",
    ) -> bool:
        if deletion_reason not in {"deleted", "marked_wrong"}:
            raise ValueError("unsupported preference deletion reason")
        # Foreign/unknown ids remain a no-op even for a nonexistent caller.
        owned = await self.session.scalar(select(UserPreferenceMemory.id).where(
            UserPreferenceMemory.id == preference_id, UserPreferenceMemory.user_id == user_id
        ))
        if owned is None:
            return False
        user = await self.lock_user(user_id)
        row = await self.session.scalar(
            select(UserPreferenceMemory).where(
                UserPreferenceMemory.id == preference_id,
                UserPreferenceMemory.user_id == user_id,
                UserPreferenceMemory.deleted_at.is_(None),
            ).execution_options(populate_existing=True)
        )
        if row is None:
            return False
        now = datetime.now(UTC)
        row.deleted_at = now
        row.deletion_reason = deletion_reason
        await self.reset_context(user, now)
        await self.session.flush()
        return True

    async def soft_delete_matching(
        self,
        user_id: uuid.UUID,
        *,
        preference_type: str,
        preference_value: str,
        scope: dict[str, str] | None = None,
        evidence_at: datetime | None = None,
    ) -> int:
        """Revoke a named preference even before its first write has finished."""
        user = await self.lock_user(user_id)
        pref_type = preference_type.strip().lower()
        value = preference_value.strip().lower()
        scope = scope or {}
        key: list[ColumnElement[bool]] = [
            UserPreferenceMemory.user_id == user_id,
            UserPreferenceMemory.preference_type == pref_type,
            func.lower(UserPreferenceMemory.preference_value) == value,
            UserPreferenceMemory.scope == scope,
        ]
        now = datetime.now(UTC)
        # The user's turn is the ordering boundary, not when its model response
        # finishes. A slower forget must leave later evidence writable.
        revoked_at = evidence_at or now
        ids = list(await self.session.scalars(
            update(UserPreferenceMemory).where(
                *key,
                UserPreferenceMemory.deleted_at.is_(None),
                or_(UserPreferenceMemory.evidence_at.is_(None), UserPreferenceMemory.evidence_at <= revoked_at),
            ).values(deleted_at=revoked_at, deletion_reason="forgotten")
            .returning(UserPreferenceMemory.id)
        ))
        new_fence = False
        if not ids:
            previous = await self.session.scalar(select(func.max(UserPreferenceMemory.deleted_at)).where(*key))
            if previous is None or previous < revoked_at:
                # A deleted neutral row carries only a revocation fence. It is
                # invisible to memory readers, uses the existing user cascade,
                # and is also consumed by the feedback learner's cutoffs.
                self.session.add(UserPreferenceMemory(
                    user_id=user_id, preference_type=pref_type, preference_value=value,
                    polarity="neutral", confidence=0, source="explicit_user_statement",
                    scope=scope, evidence_at=revoked_at, deleted_at=revoked_at,
                    deletion_reason="forgotten",
                ))
                new_fence = True
        if ids or new_fence:
            await self.reset_context(user, now)
            await self.session.flush()
        return len(ids)
