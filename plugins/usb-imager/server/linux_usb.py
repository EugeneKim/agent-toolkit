"""Discover and exclusively open USB block devices on Linux."""

import errno
import json
import os
import stat
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, BinaryIO

from disk_models import ImagingError, Partition, UsbDisk

_LSBLK_COLUMNS = (
    "NAME,TYPE,TRAN,SUBSYSTEMS,MAJ:MIN,MODEL,SERIAL,SIZE,LOG-SEC,"
    "MOUNTPOINTS,PTTYPE,PARTTYPE,FSTYPE,LABEL,PARTLABEL"
)
_SYSFS_BLOCKS = Path("/sys/dev/block")


def _device_number(node: os.stat_result) -> str:
    if not stat.S_ISBLK(node.st_mode):
        raise ImagingError("The selected device path does not point to a Linux block device.")
    return f"{os.major(node.st_rdev)}:{os.minor(node.st_rdev)}"


def _device_identity(node: os.stat_result) -> str:
    sysfs_path = (_SYSFS_BLOCKS / _device_number(node)).resolve(strict=True)
    try:
        sequence = (sysfs_path / "diskseq").read_text(encoding="ascii").strip()
    except FileNotFoundError:
        # Older kernels do not expose diskseq. The device node stat still detects replacement.
        sequence = ""
    return json.dumps((str(sysfs_path), sequence, node.st_dev, node.st_ino, node.st_ctime_ns))


def _descendants(row: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for child in row.get("children", ()):
        yield child
        yield from _descendants(child)


def _blocked_reason(row: dict[str, Any]) -> str | None:
    devices = [row, *_descendants(row)]
    mounts = sorted({mount for device in devices for mount in device["mountpoints"] or [] if mount})
    if any(mount in {"/", "/boot", "/boot/efi", "/efi"} for mount in mounts):
        return "The USB drive contains a mounted system volume."
    if mounts:
        return f"In use at {', '.join(mounts)}. Unmount the drive before imaging it."
    if any(device["type"] != "part" for device in devices[1:]):
        return "The drive has an active dependent block device. Release it before imaging."
    return None


def _partition(row: dict[str, Any]) -> Partition:
    return Partition(
        path=row["name"],
        size=int(row["size"]),
        type=row["parttype"] or "",
        filesystem=row["fstype"] or "",
        label=row["label"] or row["partlabel"] or "",
    )


def _lsblk() -> list[dict[str, Any]]:
    try:
        result = subprocess.run(
            ["lsblk", "--json", "--bytes", "--paths", "--tree", "--output", _LSBLK_COLUMNS],
            capture_output=True,
            check=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
        )
    except FileNotFoundError as error:
        raise ImagingError("Linux USB discovery requires lsblk from util-linux.") from error
    except subprocess.CalledProcessError as error:
        reason = error.stderr.strip() or f"exit status {error.returncode}"
        raise ImagingError(f"lsblk could not list block devices: {reason}") from error
    except subprocess.TimeoutExpired as error:
        raise ImagingError("lsblk timed out while listing block devices.") from error

    try:
        return json.loads(result.stdout)["blockdevices"]
    except (json.JSONDecodeError, KeyError, TypeError) as error:
        raise ImagingError("lsblk returned invalid block device information.") from error


def list_devices() -> list[UsbDisk]:
    """Return whole USB disks and their recognized partitions."""
    devices = []
    for row in _lsblk():
        if row["type"] != "disk" or not int(row["size"]):
            continue
        if row["tran"] != "usb" and "usb" not in (row["subsystems"] or "").split(":"):
            continue

        path = row["name"]
        try:
            node = os.stat(path, follow_symlinks=False)
            if _device_number(node) != row["maj:min"]:
                continue
            identity = _device_identity(node)
        except FileNotFoundError:
            continue  # The disk was removed during discovery.

        partition_table = (row["pttype"] or "").upper()
        if partition_table == "DOS":
            partition_table = "MBR"
        devices.append(
            UsbDisk(
                path=path,
                identity=identity,
                model=(row["model"] or "USB disk").strip(),
                serial=(row["serial"] or "").strip(),
                size=int(row["size"]),
                sector_size=int(row["log-sec"]),
                partitions=tuple(
                    _partition(child)
                    for child in row.get("children", ())
                    if child["type"] == "part"
                ),
                blocked_reason=_blocked_reason(row),
                partition_table=partition_table,
            )
        )
    return devices


@contextmanager
def open_device(disk: UsbDisk, *, write: bool) -> Iterator[BinaryIO]:
    """Revalidate and exclusively claim an unmounted USB block device."""
    current = next((device for device in list_devices() if device.path == disk.path), None)
    if current is None or (
        current.identity,
        current.size,
        current.sector_size,
        current.model,
        current.serial,
    ) != (disk.identity, disk.size, disk.sector_size, disk.model, disk.serial):
        raise ImagingError("The USB drive changed or was disconnected. List drives again.")
    if current.blocked_reason:
        raise ImagingError(current.blocked_reason)

    flags = (os.O_RDWR if write else os.O_RDONLY) | os.O_EXCL | os.O_NOFOLLOW
    try:
        descriptor = os.open(current.path, flags)
    except PermissionError as error:
        raise ImagingError(
            "Access denied. Run the tool with permission to open the raw USB disk."
        ) from error
    except OSError as error:
        if error.errno == errno.EBUSY:
            raise ImagingError("The USB drive is in use. Unmount and release it first.") from error
        if error.errno == errno.EROFS:
            raise ImagingError("The USB drive is write-protected.") from error
        raise ImagingError(f"Could not open {current.path}: {error.strerror}") from error

    try:
        try:
            identity = _device_identity(os.fstat(descriptor))
        except FileNotFoundError as error:
            raise ImagingError("The USB drive disconnected before it could be opened.") from error
        if identity != current.identity:
            raise ImagingError("The USB drive changed during opening. List drives again.")
        mode = "r+b" if write else "rb"
        with os.fdopen(descriptor, mode, buffering=0, closefd=False) as device:
            yield device
    finally:
        os.close(descriptor)
