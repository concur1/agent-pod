"""Reading files an agent wrote to its out dir: untrusted input.

The out dir is a host dir the agent can write freely, so a file there may be a
symlink to a host secret, a FIFO that blocks the reader, or arbitrarily large.
Only a regular file at the exact name is read (never followed), up to a size
cap, and parsed strictly into a pydantic model.
"""

import os
import stat
from pathlib import Path
from typing import TypeVar

from pydantic import BaseModel, ValidationError

MAX_OUT_BYTES = 256 * 1024
T = TypeVar("T", bound=BaseModel)


class OutFileError(Exception):
    """The agent's file is missing, not a regular file, too large, or invalid."""


def read_out_file(directory: Path, name: str, limit: int = MAX_OUT_BYTES) -> bytes:
    try:
        fd = os.open(directory / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        raise OutFileError(f"{name} was not written") from None
    except OSError as error:
        raise OutFileError(f"{name} can't be opened as a regular file: {error.strerror}") from None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OutFileError(f"{name} is not a regular file")
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise OutFileError(f"{name} is larger than {limit} bytes")
    return data


def parse_out_json(directory: Path, name: str, model: type[T]) -> T:
    data = read_out_file(directory, name)
    try:
        return model.model_validate_json(data)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or '(root)'}: {e['msg']}"
            for e in error.errors()[:5]
        )
        raise OutFileError(f"{name} is invalid: {problems}") from None
