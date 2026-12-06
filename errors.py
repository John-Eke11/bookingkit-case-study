"""Error types and the Bedrock error tuple."""
import botocore.exceptions
from pydantic import ValidationError


class OutOfRange(Exception):
    """Year/month outside June-August 2026-2027."""

    code = "out_of_range"

    def __init__(self, year, month):
        super().__init__(
            f"year {year} month {month} is outside the seeded range: "
            f"June, July and August of 2026 and 2027"
        )


class GuardrailRejection(Exception):
    """A candidate or edited payload that breaks a hard limit."""

    code = "guardrail_rejected"

    def __init__(self, rejected_by: str, explanation: str):
        self.rejected_by = rejected_by
        self.explanation = explanation
        super().__init__(f"{rejected_by}: {explanation}")


class RateLimited(Exception):
    """The daily cap on paid runs is reached."""

    code = "rate_limited"

    def __init__(self, limit: int, retry_after: int):
        self.limit, self.retry_after = limit, retry_after
        super().__init__(f"{limit} plan runs have started in the last 24 hours, the most "
                         f"allowed; the next can start in about "
                         f"{max(1, retry_after // 60)} minutes")


class StalePlan(Exception):
    """Configuration changed since the plan item was generated."""

    code = "stale_plan"


API_ERRORS = (
    botocore.exceptions.ClientError,
    botocore.exceptions.BotoCoreError,
    botocore.exceptions.ReadTimeoutError,
    botocore.exceptions.ConnectTimeoutError,
)

# A response that arrived but does not fit the schema. OutputParserException is a
# ValueError; ValidationError is listed too because coercion can raise it unwrapped.
PARSE_ERRORS = (ValidationError, ValueError)

MODEL_ERRORS = API_ERRORS + PARSE_ERRORS


def is_throttling(exc: Exception) -> bool:
    if isinstance(exc, botocore.exceptions.ClientError):
        return exc.response.get("Error", {}).get("Code") in (
            "ThrottlingException", "TooManyRequestsException",
        )
    return False


GENERIC_ERROR_MESSAGE = "Something went wrong. Please try again in a moment."
THROTTLED_MESSAGE = (
    "The model is rate limited right now. This is a quota ceiling, not a transient "
    "failure, so retrying immediately will not help."
)


def message_for(exc: Exception) -> str:
    return THROTTLED_MESSAGE if is_throttling(exc) else GENERIC_ERROR_MESSAGE
