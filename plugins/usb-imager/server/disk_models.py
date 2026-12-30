"""Hardware details shared by the USB imaging backends."""

from dataclasses import dataclass


class ImagingError(Exception):
    """An imaging problem that can be reported to the user."""


@dataclass(frozen=True)
class Partition:
    path: str
    size: int
    type: str = ""
    filesystem: str = ""
    label: str = ""

    @property
    def is_efi(self) -> bool:
        return self.type.strip("{}").casefold() in {
            "0xef",
            "ef",
            "239",
            "efi system partition",
            "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
        }


@dataclass(frozen=True)
class UsbDisk:
    path: str
    identity: str
    model: str
    size: int
    sector_size: int
    partitions: tuple[Partition, ...] = ()
    blocked_reason: str | None = None
    serial: str = ""
    partition_table: str = ""

    def describe(self) -> dict[str, object]:
        """Describe the disk and its partitions without internal identity information."""
        return {
            "drive": self.path,
            "model": self.model,
            "serial": self.serial,
            "size_bytes": self.size,
            "logical_sector_size": self.sector_size,
            "partition_table": self.partition_table,
            "partition_count": len(self.partitions),
            "has_efi_system_partition": any(partition.is_efi for partition in self.partitions),
            "partitions": [
                {
                    "path": partition.path,
                    "size_bytes": partition.size,
                    "type": partition.type,
                    "filesystem": partition.filesystem,
                    "label": partition.label,
                    "is_efi_system_partition": partition.is_efi,
                }
                for partition in self.partitions
            ],
            "blocked_reason": self.blocked_reason,
        }
