class SyncError(RuntimeError):
    pass


class SchemaError(SyncError):
    pass


class ApiError(SyncError):
    def __init__(self, text: str, status: int | None, code: int | None = None, message: str = ""):
        super().__init__(text)
        self.status = status
        self.code = code
        self.message = message


class RecoveryError(SyncError):
    """A folder was changed and could not be put back; its remote state is unknown."""


__all__ = ["ApiError", "RecoveryError", "SchemaError", "SyncError"]
