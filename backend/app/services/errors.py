"""AI-service errors shared by ai.py and quota.py."""

from datetime import datetime


class AIServiceError(Exception):
    """The model service failed. `status` is the HTTP code the API should return.
    `retryable=False` means trying again cannot help (bad key, unknown model,
    request rejected, daily quota used up), so ingestion does not re-run the job."""

    def __init__(self, message: str, status: int = 502, retryable: bool = True):
        super().__init__(message)
        self.status = status
        self.retryable = retryable


class QuotaDeferred(AIServiceError):
    """Background work must wait for AI quota (daily budget, or a wait longer than
    allowed). Ingestion postpones the job until `retry_at` and resumes from its
    checkpoints; it is not a failure."""

    def __init__(self, message: str, retry_at: datetime):
        super().__init__(message, status=503, retryable=False)
        self.retry_at = retry_at
