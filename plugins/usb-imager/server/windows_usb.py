"""Whole-disk USB access through Windows Storage and Win32."""

import ctypes
import json
import msvcrt
import os
import re
import struct
import subprocess
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

from disk_models import ImagingError, Partition, UsbDisk

_DISK_LIST_SCRIPT = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$items = @(foreach ($disk in (Get-Disk | Where-Object BusType -eq 'USB')) {
    $partitions = @()
    $partitionError = ''
    if (!$disk.IsOffline -and $disk.NumberOfPartitions -gt 0) {
        try {
            $partitions = @(foreach ($partition in (Get-Partition -DiskNumber $disk.Number)) {
                $volume = $partition | Get-Volume -ErrorAction SilentlyContinue
                @{
                    number = $partition.PartitionNumber
                    size = $partition.Size
                    offset = $partition.Offset
                    type = [string] $partition.Type
                    gpt_type = [string] $partition.GptType
                    mbr_type = $partition.MbrType
                    system = ($partition.IsBoot -or $partition.IsSystem)
                    access_paths = @($partition.AccessPaths | Where-Object { $_ })
                    volume_path = [string] $volume.Path
                    filesystem = [string] $volume.FileSystem
                    label = [string] $volume.FileSystemLabel
                }
            })
        } catch {
            $partitionError = $_.Exception.Message
        }
    }
    @{
        number = $disk.Number
        interface_path = $disk.Path
        unique_id = $disk.UniqueId
        serial = $disk.SerialNumber
        model = $disk.FriendlyName
        size = $disk.Size
        sector_size = $disk.LogicalSectorSize
        partition_table = [string] $disk.PartitionStyle
        system = ($disk.IsBoot -or $disk.IsSystem)
        offline = $disk.IsOffline
        read_only = $disk.IsReadOnly
        partition_error = $partitionError
        partitions = $partitions
    }
})
ConvertTo-Json -InputObject $items -Depth 5 -Compress
"""

_GENERIC_READ = 0x80000000
_GENERIC_WRITE = 0x40000000
_SHARE_READ = 0x00000001
_SHARE_WRITE = 0x00000002
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_ACCESS_DENIED = 5

_FSCTL_LOCK_VOLUME = 0x00090018
_FSCTL_DISMOUNT_VOLUME = 0x00090020
_IOCTL_DISK_GET_LENGTH_INFO = 0x0007405C
_IOCTL_DISK_UPDATE_PROPERTIES = 0x00070140
_IOCTL_STORAGE_GET_DEVICE_NUMBER = 0x002D1080
_IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS = 0x00560000

_DISK_NUMBER = struct.Struct("<III")
_DISK_LENGTH = struct.Struct("<q")
# VOLUME_DISK_EXTENTS with one DISK_EXTENT, including Win32 structure padding.
_VOLUME_EXTENT = struct.Struct("<I4xI4xqq")
_VOLUME_GUID = re.compile(r"\\\\\?\\Volume\{[0-9a-f-]{36}\}\\?", re.IGNORECASE)
_DRIVE_LETTER = re.compile(r"[a-z]:\\?", re.IGNORECASE)
_EFI_GPT_TYPE = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"


@dataclass(frozen=True)
class _Volume:
    path: str
    offset: int


@dataclass(frozen=True)
class _DiskRecord:
    disk: UsbDisk
    number: int
    interface_path: str
    volumes: tuple[_Volume, ...]
    read_only: bool


class _DeviceIo:
    def __init__(self) -> None:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self._create_file = kernel.CreateFileW
        self._create_file.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.DWORD,
            wintypes.HANDLE,
        )
        self._create_file.restype = wintypes.HANDLE
        self.close = kernel.CloseHandle
        self.close.argtypes = (wintypes.HANDLE,)
        self.close.restype = wintypes.BOOL
        self._control = kernel.DeviceIoControl
        self._control.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            wintypes.LPDWORD,
            wintypes.LPVOID,
        )
        self._control.restype = wintypes.BOOL

    def open(self, path: str, access: int, share: int) -> int:
        handle = self._create_file(path, access, share, None, _OPEN_EXISTING, 0, None)
        if handle == _INVALID_HANDLE:
            raise ctypes.WinError(ctypes.get_last_error())
        return handle

    def control(self, handle: int, code: int, length: int = 0) -> bytes:
        buffer = ctypes.create_string_buffer(length) if length else None
        written = wintypes.DWORD()
        if not self._control(handle, code, None, 0, buffer, length, ctypes.byref(written), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return buffer.raw[: written.value] if buffer is not None else b""


def _volume_path(volume_path: str, access_paths: list[str]) -> str:
    for path in [volume_path, *access_paths]:
        if _VOLUME_GUID.fullmatch(path):
            return path.rstrip("\\")
    for path in access_paths:
        if _DRIVE_LETTER.fullmatch(path):
            return "\\\\.\\" + path.rstrip("\\")
    return ""


def _disk_record(item: dict) -> _DiskRecord:
    number = item["number"]
    interface_path = item["interface_path"] or ""
    serial = (item["serial"] or "").strip()
    blocked_reason = None
    if item["system"] or any(partition["system"] for partition in item["partitions"]):
        blocked_reason = "Windows identifies this disk as a current boot or system disk."
    elif item["offline"]:
        blocked_reason = "Windows reports that this disk is offline."
    elif not interface_path or not item["size"] or not item["sector_size"]:
        blocked_reason = "Windows could not identify the USB disk or its geometry."
    elif item["partition_error"]:
        blocked_reason = (
            f"Windows could not enumerate the disk's partitions. {item['partition_error']}"
        )

    partitions = []
    volumes = []
    for partition in item["partitions"]:
        access_paths = partition["access_paths"]
        volume_path = _volume_path(partition["volume_path"], access_paths)
        if volume_path:
            volumes.append(_Volume(volume_path, partition["offset"]))
        elif (access_paths or partition["volume_path"]) and blocked_reason is None:
            blocked_reason = "Windows could not identify a mounted USB volume for locking."

        label_path = next((path for path in access_paths if _DRIVE_LETTER.fullmatch(path)), "")
        label_path = label_path or f"Disk {number}, partition {partition['number']}"
        partition_type = partition["type"] or partition["gpt_type"]
        if (
            partition["gpt_type"].strip("{}").casefold() == _EFI_GPT_TYPE
            or partition["mbr_type"] == 0xEF
        ):
            partition_type = "EFI System Partition"
        partitions.append(
            Partition(
                path=label_path,
                size=partition["size"],
                type=partition_type,
                filesystem=partition["filesystem"],
                label=partition["label"],
            )
        )
    disk = UsbDisk(
        path=f"\\\\.\\PhysicalDrive{number}",
        identity="|".join((interface_path, item["unique_id"] or "", serial)).casefold(),
        model=item["model"] or "USB disk",
        size=item["size"] or 0,
        sector_size=item["sector_size"] or 0,
        partitions=tuple(partitions),
        blocked_reason=blocked_reason,
        serial=serial,
        partition_table=item["partition_table"],
    )
    return _DiskRecord(disk, number, interface_path, tuple(volumes), item["read_only"])


def _discover() -> list[_DiskRecord]:
    system_root = os.environ.get("SystemRoot")
    if not system_root:
        raise ImagingError("Windows did not provide the SystemRoot required to locate PowerShell.")
    powershell = Path(system_root) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    try:
        result = subprocess.run(
            [
                str(powershell),
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                _DISK_LIST_SCRIPT,
            ],
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            creationflags=subprocess.CREATE_NO_WINDOW,
            check=True,
        )
    except subprocess.CalledProcessError as error:
        raise ImagingError(f"Windows USB disk discovery failed. {error.stderr.strip()}") from error
    except (OSError, subprocess.TimeoutExpired) as error:
        raise ImagingError(f"Could not run Windows PowerShell disk discovery. {error}") from error
    try:
        return [_disk_record(item) for item in json.loads(result.stdout)]
    except (KeyError, TypeError, ValueError) as error:
        raise ImagingError("Windows returned invalid USB disk discovery data.") from error


def list_devices() -> list[UsbDisk]:
    """List USB physical disks using the Windows Storage provider."""
    return [record.disk for record in _discover()]


def _check_disk_handle(api: _DeviceIo, handle: int, record: _DiskRecord) -> None:
    try:
        _, number, _ = _DISK_NUMBER.unpack(
            api.control(handle, _IOCTL_STORAGE_GET_DEVICE_NUMBER, _DISK_NUMBER.size)
        )
        (size,) = _DISK_LENGTH.unpack(
            api.control(handle, _IOCTL_DISK_GET_LENGTH_INFO, _DISK_LENGTH.size)
        )
    except (OSError, struct.error) as error:
        raise ImagingError(f"Could not verify the opened USB disk. {error}") from error
    if number != record.number or size != record.disk.size:
        raise ImagingError("The opened USB disk no longer matches the selected disk.")


def _lock_volumes(api: _DeviceIo, stack: ExitStack, record: _DiskRecord, write: bool) -> None:
    handles = []
    access = _GENERIC_READ | (_GENERIC_WRITE if write else 0)
    for volume in record.volumes:
        try:
            handle = api.open(volume.path, access, _SHARE_READ | _SHARE_WRITE)
            stack.callback(api.close, handle)
            count, number, offset, _ = _VOLUME_EXTENT.unpack(
                api.control(handle, _IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, _VOLUME_EXTENT.size)
            )
            if count != 1 or number != record.number or offset != volume.offset:
                raise ImagingError("The Windows volume no longer belongs to the selected disk.")
            api.control(handle, _FSCTL_LOCK_VOLUME)
            handles.append(handle)
        except (OSError, struct.error) as error:
            raise ImagingError(
                f"Could not lock USB volume {volume.path}. Close files and programs using it "
                f"and keep the image on a different disk. {error}"
            ) from error
    if write:
        for handle in handles:
            try:
                api.control(handle, _FSCTL_DISMOUNT_VOLUME)
            except OSError as error:
                raise ImagingError(f"Could not dismount a locked USB volume. {error}") from error


def _file_descriptor(api: _DeviceIo, handle: int, flags: int) -> int:
    try:
        return msvcrt.open_osfhandle(handle, flags | os.O_BINARY)
    except OSError:
        api.close(handle)
        raise


def open_image(path: Path) -> BinaryIO:
    """Keep other Windows processes from modifying or replacing an open restore image."""
    api = _DeviceIo()

    def opener(name: str, flags: int) -> int:
        try:
            handle = api.open(name, _GENERIC_READ, _SHARE_READ)
        except OSError as error:
            raise ImagingError(
                f"Could not open the image without sharing writes. {error}"
            ) from error
        return _file_descriptor(api, handle, flags)

    return open(path, "rb", opener=opener)


@contextmanager
def open_device(disk: UsbDisk, *, write: bool) -> Iterator[BinaryIO]:
    """Revalidate a physical USB disk and hold volume locks during raw I/O."""
    records = _discover()
    record = next((item for item in records if item.disk.path == disk.path), None)
    if record is None or (record.disk.identity, record.disk.size, record.disk.sector_size) != (
        disk.identity,
        disk.size,
        disk.sector_size,
    ):
        raise ImagingError("The selected USB disk changed or is no longer connected.")
    if record.disk.blocked_reason:
        raise ImagingError(record.disk.blocked_reason)
    if write and record.read_only:
        raise ImagingError("Windows reports that the selected USB disk is read-only.")

    api = _DeviceIo()
    access = _GENERIC_READ | (_GENERIC_WRITE if write else 0)

    def open_descriptor(path: str, flags: int) -> int:
        try:
            handle = api.open(path, access, _SHARE_READ)
        except OSError as error:
            message = f"Could not open {disk.path} for raw disk access. {error}"
            if getattr(error, "winerror", None) == _ACCESS_DENIED:
                message += " Start the imaging process from an Administrator session."
            raise ImagingError(message) from error
        return _file_descriptor(api, handle, flags)

    mode = "r+b" if write else "rb"
    with open(record.interface_path, mode, buffering=0, opener=open_descriptor) as stream:
        handle = msvcrt.get_osfhandle(stream.fileno())
        _check_disk_handle(api, handle, record)
        with ExitStack() as volumes:
            _lock_volumes(api, volumes, record, write)
            yield stream
            if write:
                try:
                    api.control(handle, _IOCTL_DISK_UPDATE_PROPERTIES)
                except OSError as error:
                    raise ImagingError(
                        "Windows could not refresh the restored disk's partitions. Safely eject "
                        f"and reconnect the USB disk. {error}"
                    ) from error
