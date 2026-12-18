"""Guard helper for the optional legacy Hedera / Web3 adapter extra."""

from __future__ import annotations

from sentinel_desk.domain.errors import InfrastructureUnavailableError

HEDERA_EXTRA_INSTALL_HINT = "uv sync --extra hedera"


def require_hedera_extra(feature: str, *, available: bool) -> None:
    """Raise an actionable 503 error if the optional `hedera` extra is not installed."""
    if available:
        return
    raise InfrastructureUnavailableError(
        f"{feature} requires the optional legacy Hedera extra. "
        f"Install it with `{HEDERA_EXTRA_INSTALL_HINT}`.",
        dependency="hedera_sdk",
    )
