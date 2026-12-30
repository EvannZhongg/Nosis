"""Expose the underlying errors from MCP transport task groups."""


def unwrap_exception_group(error: BaseException) -> BaseException:
    """Expose the actionable MCP error instead of an async task-group wrapper."""
    if isinstance(error, BaseExceptionGroup) and len(error.exceptions) == 1:
        return unwrap_exception_group(error.exceptions[0])
    return error


def exception_message(error: BaseException) -> str:
    error = unwrap_exception_group(error)
    return str(error) or type(error).__name__
