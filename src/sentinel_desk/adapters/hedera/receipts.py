"""Receipt status validation shared by the Hedera SDK adapters."""

from __future__ import annotations

from sentinel_desk.adapters.hedera._optional import require_hedera_extra
from sentinel_desk.domain.errors import InfrastructureUnavailableError

try:
    from hiero_sdk_python import ResponseCode
except ImportError:  # pragma: no cover - optional legacy hedera extra
    ResponseCode = None  # type: ignore[assignment]


def require_success(status: object, action: str, *, dependency: str = "hedera_schedule") -> None:
    """Raise unless a receipt reports SUCCESS.

    `Transaction.execute()` in hiero-sdk-python returns the receipt of a rejected transaction
    without raising, so every caller that acts on the outcome has to check the status itself.
    """
    require_hedera_extra("Hedera receipt status validation", available=ResponseCode is not None)
    code = int(status) if status is not None else -1  # type: ignore[call-overload]
    if code == ResponseCode.SUCCESS:
        return
    try:
        name = ResponseCode(code).name
    except ValueError:
        name = f"status {code}"
    raise InfrastructureUnavailableError(
        f"Hedera rejected {action}: {name}",
        dependency=dependency,
    )
