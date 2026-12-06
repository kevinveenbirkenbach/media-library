import contextlib
import os
import secrets
import stat
from pathlib import Path, PurePosixPath

READ = os.O_RDONLY
WRITE = os.O_WRONLY | os.O_CREAT | os.O_TRUNC


def safe(path: str) -> str:
    parts = PurePosixPath(path).parts
    if not parts or path.startswith("/") or ".." in parts or "\\" in path:
        raise ValueError(f"path {path!r} leaves the source")
    return PurePosixPath(*parts).as_posix()


def open_beneath(root: Path, path: str, flags: int) -> int:
    """Args:
        root: trusted directory; it may itself be reached through a symbolic link.
        path: relative path below root, checked by safe().
        flags: READ or WRITE; WRITE also creates missing folders and refuses a file with more than one hard link.

    Returns:
        A descriptor of a regular file below root, opened component by component without following any symbolic
        link. Raises OSError for a link, a non-regular file, a hard-linked write target or a missing component.
    """
    *folders, name = safe(path).split("/")
    directory = _folder_beneath(root, folders, bool(flags & os.O_CREAT))
    try:
        handle = os.open(name, flags & ~os.O_TRUNC | os.O_NOFOLLOW | os.O_NONBLOCK, 0o644, dir_fd=directory)
    finally:
        os.close(directory)
    try:
        _check_regular(os.fstat(handle), path, bool(flags & os.O_WRONLY))
    except OSError:
        os.close(handle)
        raise
    if flags & os.O_TRUNC:
        os.ftruncate(handle, 0)
    return handle


def _folder_beneath(root: Path, folders: list[str], create: bool) -> int:
    directory = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for folder in folders:
            if create:
                with contextlib.suppress(FileExistsError):
                    os.mkdir(folder, 0o755, dir_fd=directory)
            child = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
    except BaseException:
        os.close(directory)
        raise
    return directory


def _check_regular(status: os.stat_result, path: str, single_link: bool) -> None:
    if not stat.S_ISREG(status.st_mode) or (single_link and status.st_nlink > 1):
        raise OSError(f"{path!r} is not a regular file with a single link")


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
    """Args:
        root, path: see open_beneath; missing folders are created, an existing target must be a regular file with a
            single link.
        data: written to a synced temporary file beside the target, which then replaces the target by rename and
            keeps its permission bits.
    """
    *folders, name = safe(path).split("/")
    directory = _folder_beneath(root, folders, True)
    try:
        mode = 0o644
        with contextlib.suppress(FileNotFoundError):
            status = os.stat(name, dir_fd=directory, follow_symlinks=False)
            _check_regular(status, path, True)
            mode = stat.S_IMODE(status.st_mode)
        temporary = f".{name}.{secrets.token_hex(8)}"
        handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode, dir_fd=directory)
        try:
            with os.fdopen(handle, "wb") as stream:
                os.fchmod(stream.fileno(), mode)
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=directory)
            raise
        os.fsync(directory)
    finally:
        os.close(directory)
