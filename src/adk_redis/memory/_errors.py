"""Errors raised by managed memory services."""

from typing import Any


class MemoryWriteError(RuntimeError):
  """A bulk memory write completed with per-record failures.

  Attributes:
      created_ids: IDs successfully created before the failure was reported.
      errors: Per-record errors returned by the SDK. Successful writes are
          not rolled back.
  """

  def __init__(self, *, created_ids: list[str], errors: list[Any]) -> None:
    self.created_ids = created_ids
    self.errors = errors
    super().__init__(
        f"Memory write failed for {len(errors)} record(s); {len(created_ids)} created"
    )
