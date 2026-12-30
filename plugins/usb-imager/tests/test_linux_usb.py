"""Exercise Linux discovery and exclusive device validation without physical disks."""

import errno
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import linux_usb
from disk_models import ImagingError, UsbDisk


def _device_row(**overrides: object) -> dict[str, object]:
    return {
        "name": "/dev/sdb",
        "type": "disk",
        "tran": "usb",
        "subsystems": "block:scsi:usb:pci",
        "maj:min": "8:16",
        "model": "Test USB",
        "serial": "123456",
        "size": 4096,
        "log-sec": 512,
        "pttype": "gpt",
        "mountpoints": [None],
        **overrides,
    }


class LinuxDiscoveryTests(unittest.TestCase):
    def test_lists_usb_disk_with_efi_and_data_partitions(self) -> None:
        row = _device_row(
            tran=None,
            children=[
                {
                    "name": "/dev/sdb1",
                    "type": "part",
                    "size": 1024,
                    "mountpoints": [None],
                    "parttype": "c12a7328-f81f-11d2-ba4b-00a0c93ec93b",
                    "fstype": "vfat",
                    "label": None,
                    "partlabel": "BOOT",
                },
                {
                    "name": "/dev/sdb2",
                    "type": "part",
                    "size": 2048,
                    "mountpoints": [None],
                    "parttype": "0x07",
                    "fstype": "exfat",
                    "label": "DATA",
                    "partlabel": None,
                },
            ],
        )
        non_usb = _device_row(tran="sata", subsystems="block:scsi:pci")
        with (
            patch.object(linux_usb, "_lsblk", return_value=[row, non_usb]),
            patch.object(linux_usb.os, "stat"),
            patch.object(linux_usb, "_device_number", return_value="8:16"),
            patch.object(linux_usb, "_device_identity", return_value="identity"),
        ):
            devices = linux_usb.list_devices()

        self.assertEqual(len(devices), 1)
        disk = devices[0]
        self.assertEqual(disk.partition_table, "GPT")
        self.assertIsNone(disk.blocked_reason)
        self.assertEqual([partition.label for partition in disk.partitions], ["BOOT", "DATA"])
        self.assertTrue(disk.partitions[0].is_efi)
        self.assertEqual(disk.partitions[1].filesystem, "exfat")

    def test_active_dependent_volume_blocks_imaging(self) -> None:
        dependent = {"type": "crypt", "mountpoints": [None]}
        partition = {"type": "part", "mountpoints": [None], "children": [dependent]}
        row = _device_row(children=[partition])

        self.assertIn("dependent", linux_usb._blocked_reason(row))
        dependent["mountpoints"] = ["/"]
        self.assertIn("system volume", linux_usb._blocked_reason(row))


class LinuxExclusiveDeviceTests(unittest.TestCase):
    disk = UsbDisk(path="/dev/sdb", identity="current", model="USB", size=4096, sector_size=512)

    def test_rejects_changed_device_before_opening(self) -> None:
        replacement = UsbDisk(
            path=self.disk.path,
            identity="replacement",
            model="USB",
            size=4096,
            sector_size=512,
        )
        with (
            patch.object(linux_usb, "list_devices", return_value=[replacement]),
            patch.object(linux_usb.os, "open") as raw_open,
            self.assertRaisesRegex(ImagingError, "changed or was disconnected"),
            linux_usb.open_device(self.disk, write=True),
        ):
            self.fail("A changed device was opened")
        raw_open.assert_not_called()

    def test_busy_exclusive_open_is_rejected(self) -> None:
        with (
            patch.object(linux_usb, "list_devices", return_value=[self.disk]),
            patch.object(linux_usb.os, "O_NOFOLLOW", 0x20000, create=True),
            patch.object(
                linux_usb.os, "open", side_effect=OSError(errno.EBUSY, "Busy")
            ) as raw_open,
            self.assertRaisesRegex(ImagingError, "in use"),
            linux_usb.open_device(self.disk, write=True),
        ):
            self.fail("A busy device was opened")
        self.assertTrue(raw_open.call_args.args[1] & linux_usb.os.O_EXCL)

    def test_rejects_and_closes_replaced_open_descriptor(self) -> None:
        with (
            patch.object(linux_usb, "list_devices", return_value=[self.disk]),
            patch.object(linux_usb.os, "O_NOFOLLOW", 0x20000, create=True),
            patch.object(linux_usb.os, "open", return_value=89),
            patch.object(linux_usb.os, "fstat"),
            patch.object(linux_usb, "_device_identity", return_value="replacement"),
            patch.object(linux_usb.os, "close") as raw_close,
            self.assertRaisesRegex(ImagingError, "changed during opening"),
            linux_usb.open_device(self.disk, write=True),
        ):
            self.fail("A changed descriptor was opened")
        raw_close.assert_called_once_with(89)


if __name__ == "__main__":
    unittest.main()
