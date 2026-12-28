"""The switch that keeps every request to a paid model provider off by default.

An API key alone never turns a provider on: a key left in the environment must
not start costing money.
"""

from app.config import settings


class PaidApiDisabledError(RuntimeError):
    """A feature that needs a paid provider was used without opting in."""


def require_paid_api(feature: str) -> None:
    """Raise unless paid providers were explicitly enabled."""

    if not settings.ENABLE_PAID_API:
        raise PaidApiDisabledError(
            f"{feature} uses a paid API, which is off. "
            "Set ENABLE_PAID_API=true on the backend to allow it."
        )
