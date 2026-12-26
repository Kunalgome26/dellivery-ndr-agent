from app.schemas import CaseStatus, Intent


class InvalidTransitionError(ValueError):
    """Raised when an NDR case attempts an invalid state transition."""


ALLOWED_TRANSITIONS: dict[CaseStatus, frozenset[CaseStatus]] = {
    CaseStatus.OPEN: frozenset(
        {
            CaseStatus.AWAITING_CUSTOMER,
            CaseStatus.RESCHEDULED,
            CaseStatus.ADDRESS_UPDATED,
            CaseStatus.RETURN_TO_ORIGIN,
            CaseStatus.ESCALATED,
            CaseStatus.RESOLVED,
        }
    ),
    CaseStatus.AWAITING_CUSTOMER: frozenset(
        {
            CaseStatus.AWAITING_CUSTOMER,
            CaseStatus.RESCHEDULED,
            CaseStatus.ADDRESS_UPDATED,
            CaseStatus.RETURN_TO_ORIGIN,
            CaseStatus.ESCALATED,
            CaseStatus.RESOLVED,
        }
    ),
    CaseStatus.RESCHEDULED: frozenset(
        {
            CaseStatus.RESCHEDULED,
            CaseStatus.ADDRESS_UPDATED,
            CaseStatus.RETURN_TO_ORIGIN,
            CaseStatus.ESCALATED,
            CaseStatus.RESOLVED,
        }
    ),
    CaseStatus.ADDRESS_UPDATED: frozenset(
        {
            CaseStatus.RESCHEDULED,
            CaseStatus.ADDRESS_UPDATED,
            CaseStatus.RETURN_TO_ORIGIN,
            CaseStatus.ESCALATED,
            CaseStatus.RESOLVED,
        }
    ),
    CaseStatus.ESCALATED: frozenset(
        {
            CaseStatus.AWAITING_CUSTOMER,
            CaseStatus.RESCHEDULED,
            CaseStatus.ADDRESS_UPDATED,
            CaseStatus.RETURN_TO_ORIGIN,
            CaseStatus.ESCALATED,
            CaseStatus.RESOLVED,
        }
    ),
    CaseStatus.RETURN_TO_ORIGIN: frozenset(
        {
            CaseStatus.ESCALATED,
            CaseStatus.RESOLVED,
        }
    ),
    CaseStatus.RESOLVED: frozenset(),
}

TERMINAL_STATUSES: frozenset[CaseStatus] = frozenset({CaseStatus.RESOLVED})


def can_transition(current: CaseStatus, target: CaseStatus) -> bool:
    return target in ALLOWED_TRANSITIONS.get(current, frozenset())


def validate_transition(current: CaseStatus, target: CaseStatus) -> CaseStatus:
    if not can_transition(current, target):
        raise InvalidTransitionError(
            f"Invalid status transition: {current.value} -> {target.value}"
        )
    return target


def next_status_for_intent(
    current: CaseStatus,
    intent: Intent,
    needs_human_handoff: bool = False,
) -> CaseStatus:
    """Map an agent decision intent to the next CaseStatus."""
    if current in TERMINAL_STATUSES:
        raise InvalidTransitionError(
            f"Cannot process intent {intent.value} on terminal status {current.value}"
        )

    if needs_human_handoff or intent == Intent.SPEAK_TO_HUMAN:
        return validate_transition(current, CaseStatus.ESCALATED)

    mapping: dict[Intent, CaseStatus] = {
        Intent.RESCHEDULE: CaseStatus.RESCHEDULED,
        Intent.CONFIRM_AVAILABLE: CaseStatus.RESCHEDULED,
        Intent.UPDATE_ADDRESS: CaseStatus.ADDRESS_UPDATED,
        Intent.CANCEL_RTO: CaseStatus.RETURN_TO_ORIGIN,
    }

    if intent == Intent.UNCLEAR:
        if current in {
            CaseStatus.RESCHEDULED,
            CaseStatus.ADDRESS_UPDATED,
            CaseStatus.RETURN_TO_ORIGIN,
        }:
            return current
        return validate_transition(current, CaseStatus.AWAITING_CUSTOMER)

    target = mapping[intent]
    return validate_transition(current, target)
