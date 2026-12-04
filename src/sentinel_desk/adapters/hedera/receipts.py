"""Receipt status validation shared by the Hedera SDK adapters."""

from __future__ import annotations

from hiero_sdk_python import ResponseCode

from sentinel_desk.domain.errors import InfrastructureUnavailableError


def require_success(status: object, action: str, *, dependency: str = "hedera_schedule") -> None:
    """Raise unless a receipt reports SUCCESS.

    `Transaction.execute()` in hiero-sdk-python returns the receipt of a rejected transaction
    without raising, so every caller that acts on the outcome has to check the status itself.
    """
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
