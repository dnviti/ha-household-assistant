from .languages import say


class ServiceError(Exception):
    """An expected failure, with a text that may be shown to the person."""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def not_found(kind: str, number: int | str = "") -> ServiceError:
    """`kind` is one of the names in the phrases: entry, recipe, attachment, ..."""
    return ServiceError(404, "not_found", f"{say(kind)} {number}".strip() + ": " + say("does_not_exist"))


def invalid(message: str) -> ServiceError:
    return ServiceError(400, "invalid_request", message)
