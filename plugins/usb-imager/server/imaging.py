"""Copy complete USB disks to and from raw images."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import logging
import os
import secrets
import shutil
import stat
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from disk_models import ImagingError, UsbDisk

CHUNK_SIZE = 4 * 1024 * 1024
CONFIRMATION_SECONDS = 600

logger = logging.getLogger(__name__)


class DiskBackend(Protocol):
    def list_devices(self) -> list[UsbDisk]: ...

    def open_device(self, disk: UsbDisk, *, write: bool) -> AbstractContextManager[BinaryIO]: ...


@dataclass(frozen=True)
class _Image:
    path: Path
    fingerprint: tuple[int, int, int, int, int]

    @property
    def size(self) -> int:
        return self.fingerprint[2]


@dataclass(frozen=True)
class _Restore:
    token: str
    disk: UsbDisk
    image: _Image
    expires: float


@dataclass
class _Job:
    operation: str
    disk: UsbDisk
    image_path: Path
    size: int
    state: str = "running"
    phase: str = "preparing"
    processed: int = 0
    summary: dict[str, object] | None = None
    error: str | None = None

    def describe(self) -> dict[str, object]:
        result: dict[str, object] = {
            "operation": self.operation,
            "state": self.state,
            "phase": self.phase,
            "drive": self.disk.path,
            "image_path": str(self.image_path),
            "bytes_processed": self.processed,
            "total_bytes": self.size,
        }
        if self.summary is not None:
            result["summary"] = self.summary
        if self.error is not None:
            result["error"] = self.error
        return result


def _image_path(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or path.suffix.casefold() != ".img":
        raise ImagingError("Choose an absolute path for a local .img file.")
    if os.name == "nt" and (
        len(path.drive) != 2 or ":" in path.name or path.name.endswith((" ", "."))
    ):
        raise ImagingError("Choose a regular .img file on a local Windows drive letter.")
    return path


def _fingerprint(info: os.stat_result) -> tuple[int, int, int, int, int]:
    if not stat.S_ISREG(info.st_mode):
        raise ImagingError("The image must be a regular file.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _open_image(path: Path) -> BinaryIO:
    if os.name == "nt":
        from windows_usb import open_image

        return open_image(path)

    def opener(name: str, flags: int) -> int:
        # A substituted named pipe must not block a tool while it checks the open file.
        return os.open(name, flags | getattr(os, "O_NONBLOCK", 0))

    return open(path, "rb", opener=opener)


def _dump_destination(path: Path, size: int) -> None:
    if os.path.lexists(path):
        raise ImagingError(f"The image already exists: {path}")
    if shutil.disk_usage(path.parent).free < size:
        raise ImagingError(f"The destination needs at least {size:,} bytes of free space.")


def _publish_image(staged: Path, destination: Path) -> None:
    """Publish a complete image atomically, failing if the name is already taken."""
    if os.name == "nt":
        staged.rename(destination)
        return

    # Linux rename can replace a file by default. The no-replace flag also works on
    # filesystems without hard links, such as recent exFAT implementations.
    rename_no_replace = getattr(ctypes.CDLL(None, use_errno=True), "renameat2", None)
    if rename_no_replace is not None:
        at_fdcwd = -100
        rename_noreplace = 1
        result = rename_no_replace(
            at_fdcwd, os.fsencode(staged), at_fdcwd, os.fsencode(destination), rename_noreplace
        )
        if result == 0:
            return
        error = ctypes.get_errno()
        if error not in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
            raise OSError(error, os.strerror(error), destination)

    os.link(staged, destination)


def _transfer(
    source: BinaryIO,
    target: BinaryIO,
    size: int,
    sector_size: int,
    progress: Callable[[int], None],
    *,
    digest: Callable[[bytes], None] | None = None,
    verify: bool = False,
) -> None:
    chunk_size = max(1, CHUNK_SIZE // sector_size) * sector_size
    processed = 0
    while processed < size:
        length = min(chunk_size, size - processed)
        data = source.read(length)
        if len(data) != length:
            raise ImagingError(f"Short read at byte {processed:,}.")
        if verify:
            if target.read(length) != data:
                raise ImagingError(f"Verification failed in the block at byte {processed:,}.")
        elif target.write(data) != length:
            raise ImagingError(f"Short write at byte {processed:,}.")
        if digest is not None:
            digest(data)
        processed += length
        progress(processed)


class Imager:
    """Run one imaging job at a time and bind restore approval to a disk and image."""

    def __init__(self, backend: DiskBackend) -> None:
        self._backend = backend
        self._lock = threading.Lock()
        self._job: _Job | None = None
        self._pending: _Restore | None = None

    def list_drives(self) -> list[dict[str, object]]:
        return [disk.describe() for disk in self._backend.list_devices()]

    def _select_drive(self, drive: str) -> UsbDisk:
        disk = next((disk for disk in self._backend.list_devices() if disk.path == drive), None)
        if disk is None:
            raise ImagingError(f"No USB disk matches {drive!r}. List USB drives again.")
        if disk.blocked_reason:
            raise ImagingError(disk.blocked_reason)
        if disk.size <= 0 or disk.sector_size <= 0 or disk.size % disk.sector_size:
            raise ImagingError("The USB disk reported invalid capacity or sector size.")
        return disk

    def start_dump(self, drive: str, image_path: str) -> dict[str, object]:
        disk = self._select_drive(drive)
        path = _image_path(image_path)
        path = path.parent.resolve(strict=True) / path.name
        _dump_destination(path, disk.size)
        with self._lock:
            return self._start(_Job("dump", disk, path, disk.size))

    def prepare_restore(
        self, drive: str, image_path: str, source_sector_size: int | None = None
    ) -> dict[str, object]:
        disk = self._select_drive(drive)
        if source_sector_size is not None and source_sector_size != disk.sector_size:
            raise ImagingError("The target's logical sector size differs from the source disk.")
        path = _image_path(image_path).resolve(strict=True)
        with _open_image(path) as source:
            image = _Image(path, _fingerprint(os.fstat(source.fileno())))
        if image.size == 0 or image.size % disk.sector_size:
            raise ImagingError(
                "The image must be nonempty and aligned to the target's sector size."
            )
        if image.size > disk.size:
            raise ImagingError("The image is larger than the target USB disk.")

        pending = _Restore(
            secrets.token_urlsafe(24), disk, image, time.monotonic() + CONFIRMATION_SECONDS
        )
        with self._lock:
            self._require_idle()
            self._pending = pending
        return {
            "target": disk.describe(),
            "image_path": str(path),
            "image_size_bytes": image.size,
            "source_logical_sector_size": source_sector_size,
            "warning": "Restoring replaces the target's partition layout and overwrites "
            "existing data in the imaged range.",
            "confirmation_token": pending.token,
            "expires_in_seconds": CONFIRMATION_SECONDS,
        }

    def start_restore(self, confirmation_token: str) -> dict[str, object]:
        with self._lock:
            pending = self._pending
            if (
                pending is None
                or pending.token != confirmation_token
                or time.monotonic() >= pending.expires
            ):
                raise ImagingError("Restore confirmation is missing or expired. Prepare it again.")
            job = _Job("restore", pending.disk, pending.image.path, pending.image.size)
            result = self._start(job, pending.image)
            self._pending = None
            return result

    def _require_idle(self) -> None:
        if self._job is not None and self._job.state == "running":
            raise ImagingError("An imaging job is already running. Check its status.")

    def _start(self, job: _Job, image: _Image | None = None) -> dict[str, object]:
        self._require_idle()
        threading.Thread(target=self._run, args=(job, image), daemon=True).start()
        self._job = job
        return job.describe()

    def status(self) -> dict[str, object]:
        with self._lock:
            if self._job is None:
                return {"state": "idle"}
            return self._job.describe()

    def _progress(self, job: _Job, phase: str, processed: int) -> None:
        with self._lock:
            job.phase = phase
            job.processed = processed

    def _run(self, job: _Job, image: _Image | None) -> None:
        started = time.monotonic()
        try:
            if image is None:
                checksum = self._dump(job)
                summary = {"source": job.disk.describe(), "sha256": checksum}
            else:
                self._restore(job, image)
                summary = {
                    "target_before_restore": job.disk.describe(),
                    "readback_verified": True,
                }
        except (ImagingError, OSError) as error:
            self._fail(job, str(error))
            return
        except Exception:
            # An unexpected backend error must clear the running job and retain its traceback.
            logger.exception("USB imaging failed")
            self._fail(job, "Unexpected imaging error. Check the plugin's logs.")
            return

        summary.update(
            image_path=str(job.image_path),
            image_size_bytes=job.size,
            elapsed_seconds=round(time.monotonic() - started, 2),
        )
        with self._lock:
            job.state = "succeeded"
            job.phase = "complete"
            job.summary = summary

    def _fail(self, job: _Job, message: str) -> None:
        with self._lock:
            if job.operation == "restore" and job.phase != "preparing":
                message += " The target disk may contain a partial or unverified image."
            job.state = "failed"
            job.error = message

    def _dump(self, job: _Job) -> str:
        _dump_destination(job.image_path, job.size)
        checksum = hashlib.sha256()
        staged_path = None
        try:
            with (
                self._backend.open_device(job.disk, write=False) as source,
                tempfile.NamedTemporaryFile(
                    mode="wb", dir=job.image_path.parent, suffix=".partial", delete=False
                ) as staged,
            ):
                staged_path = Path(staged.name)
                _transfer(
                    source,
                    staged,
                    job.size,
                    job.disk.sector_size,
                    lambda size: self._progress(job, "dumping", size),
                    digest=checksum.update,
                )
                staged.flush()
                os.fsync(staged.fileno())
            _publish_image(staged_path, job.image_path)
        finally:
            if staged_path is not None:
                staged_path.unlink(missing_ok=True)
        return checksum.hexdigest()

    def _restore(self, job: _Job, image: _Image) -> None:
        with _open_image(image.path) as source:
            if _fingerprint(os.fstat(source.fileno())) != image.fingerprint:
                raise ImagingError(
                    "The image changed after confirmation. Prepare the restore again."
                )
            with self._backend.open_device(job.disk, write=True) as target:
                if _fingerprint(os.fstat(source.fileno())) != image.fingerprint:
                    raise ImagingError("The image changed before writing could start.")
                self._progress(job, "restoring", 0)
                _transfer(
                    source,
                    target,
                    job.size,
                    job.disk.sector_size,
                    lambda size: self._progress(job, "restoring", size),
                )
                target.flush()
                os.fsync(target.fileno())
                source.seek(0)
                target.seek(0)
                self._progress(job, "verifying", 0)
                _transfer(
                    source,
                    target,
                    job.size,
                    job.disk.sector_size,
                    lambda size: self._progress(job, "verifying", size),
                    verify=True,
                )
                if _fingerprint(os.fstat(source.fileno())) != image.fingerprint:
                    raise ImagingError("The image changed during the restore.")
