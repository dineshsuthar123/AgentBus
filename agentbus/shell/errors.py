class ShellConnectionError(RuntimeError):
    """Only fixed, non-sensitive descriptions cross into user-facing diagnostics."""

    def __init__(self, message: str, *, status: int | None = None):
        super().__init__(message)
        self.status = status
