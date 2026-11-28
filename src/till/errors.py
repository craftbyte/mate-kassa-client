"""The one error the till shows to its UI."""

from typing import Any


class Refused(Exception):
    """An action the till will not do, with the HTTP status the local API answers.

    `code` is stable and meant for the UI; `detail` is English text for a
    developer. Neither ever carries a PIN, a hash or anything read from a card.
    """

    def __init__(self, code: str, detail: str, status: int = 409, **extra: Any) -> None:
        super().__init__(f"{code}: {detail}")
        self.code = code
        self.detail = detail
        self.status = status
        self.extra = extra
