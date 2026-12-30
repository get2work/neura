"""Expected provider failures. Messages must be safe for clients and logs."""

from ..errors import QwenError


class ProviderError(QwenError):
    def __init__(self, code: str, message: str, status: int = 502, *, uncertain: bool = False):
        super().__init__(message, status=status)
        self.code = code
        self.http_status = status
        self.uncertain = uncertain
        self.error_type = {401: "authentication_error", 429: "rate_limit_error"}.get(
            status, "invalid_request_error" if status < 500 else "server_error"
        )
