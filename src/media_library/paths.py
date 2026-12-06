import contextlib
import os
import stat
from pathlib import Path, PurePosixPath

READ = os.O_RDONLY
WRITE = os.O_WRONLY | os.O_CREAT | os.O_TRUNC


def safe(path: str) -> str:
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts:
        raise ValueError(f"path {path!r} leaves the source")
    return PurePosixPath(*parts).as_posix()


def open_beneath(root: Path, path: str, flags: int) -> int:
    """Args:
        root: trusted directory; it may itself be reached through a symbolic link.
        path: relative path below root, checked by safe().
        flags: READ or WRITE; WRITE also creates missing folders.

    Returns:
        A descriptor of a regular file below root, opened component by component without following any symbolic
        link. Raises OSError for a link, a non-regular file or a missing component.
    """
    *folders, name = safe(path).split("/")
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for folder in folders:
            if flags & os.O_CREAT:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(folder, 0o755, dir_fd=directory)
            child = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        handle = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=directory)
    finally:
        os.close(directory)
    if not stat.S_ISREG(os.fstat(handle).st_mode):
        os.close(handle)
        raise OSError(f"{path!r} is not a regular file")
    return handle


def read_beneath(root: Path, path: str, limit: int) -> bytes:
    """Args:
        root, path: see open_beneath.
        limit: largest accepted size in bytes; a larger file raises ValueError.
    """
    with os.fdopen(open_beneath(root, path, READ), "rb") as handle:
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path!r} is larger than {limit} bytes")
    return data


def write_beneath(root: Path, path: str, data: bytes) -> None:
    with os.fdopen(open_beneath(root, path, WRITE), "wb") as handle:
        handle.write(data)
