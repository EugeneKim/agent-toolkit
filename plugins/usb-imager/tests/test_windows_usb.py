"""Verify Windows disk and volume handling without opening physical devices."""

import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

from disk_models import ImagingError

if os.name == "nt":
    import windows_usb


def _disk_row(**overrides: object) -> dict[str, object]:
    return {
        "number": 5,
        "interface_path": r"\\?\example-usb",
        "unique_id": "USB123",
        "serial": "123",
        "model": "Test USB",
        "size": 4096,
        "sector_size": 512,
        "partition_table": "GPT",
        "system": False,
        "offline": False,
        "read_only": False,
        "partition_error": "",
        "partitions": [],
        **overrides,
    }


@unittest.skipUnless(os.name == "nt", "Windows USB backend")
class WindowsUsbTests(unittest.TestCase):
    def test_discovers_efi_and_data_partitions(self) -> None:
        volume_guid = r"\\?\Volume{4f075884-d25a-11ec-9e01-f42679f03597}"
        row = _disk_row(
            partitions=[
                {
                    "number": 1,
                    "size": 1024,
                    "offset": 512,
                    "type": "System",
                    "gpt_type": "{C12A7328-F81F-11D2-BA4B-00A0C93EC93B}",
                    "mbr_type": None,
                    "system": False,
                    "access_paths": [],
                    "volume_path": "",
                    "filesystem": "",
                    "label": "",
                },
                {
                    "number": 2,
                    "size": 2048,
                    "offset": 1536,
                    "type": "Basic",
                    "gpt_type": "{EBD0A0A2-B9E5-4433-87C0-68B6B72699C7}",
                    "mbr_type": None,
                    "system": False,
                    "access_paths": [],
                    "volume_path": volume_guid + "\\",
                    "filesystem": "NTFS",
                    "label": "DATA",
                },
            ]
        )

        record = windows_usb._disk_record(row)

        self.assertEqual(record.disk.path, r"\\.\PhysicalDrive5")
        self.assertIsNone(record.disk.blocked_reason)
        self.assertEqual(record.disk.partition_table, "GPT")
        self.assertEqual(len(record.disk.partitions), 2)
        self.assertTrue(record.disk.partitions[0].is_efi)
        self.assertEqual(record.disk.partitions[1].label, "DATA")
        self.assertEqual(record.volumes, (windows_usb._Volume(volume_guid, 1536),))

    def test_rejects_system_disk_before_opening(self) -> None:
        record = windows_usb._disk_record(_disk_row(system=True))
        with (
            patch.object(windows_usb, "_discover", return_value=[record]),
            patch.object(windows_usb, "_DeviceIo") as api,
            self.assertRaisesRegex(ImagingError, "boot or system disk"),
            windows_usb.open_device(record.disk, write=True),
        ):
            self.fail("A system disk was opened")
        api.assert_not_called()

    def test_rejects_replacement_before_opening(self) -> None:
        selected = windows_usb._disk_record(_disk_row())
        replacement = windows_usb._disk_record(_disk_row(serial="replacement"))
        with (
            patch.object(windows_usb, "_discover", return_value=[replacement]),
            patch.object(windows_usb, "_DeviceIo") as api,
            self.assertRaisesRegex(ImagingError, "selected USB disk changed"),
            windows_usb.open_device(selected.disk, write=True),
        ):
            self.fail("A replacement disk was opened")
        api.assert_not_called()

    def test_locks_all_volumes_before_dismounting_any(self) -> None:
        first = windows_usb._Volume(r"\\.\E:", 512)
        second = windows_usb._Volume(r"\\.\F:", 1536)
        record = replace(windows_usb._disk_record(_disk_row()), volumes=(first, second))
        api = Mock()
        api.open.side_effect = [10, 20]
        api.control.side_effect = [
            windows_usb._VOLUME_EXTENT.pack(1, 5, first.offset, 1024),
            b"",
            windows_usb._VOLUME_EXTENT.pack(1, 5, second.offset, 2048),
            OSError("Volume in use"),
        ]

        with (
            self.assertRaisesRegex(ImagingError, "Could not lock USB volume"),
            ExitStack() as stack,
        ):
            windows_usb._lock_volumes(api, stack, record, write=True)

        self.assertEqual(api.control.call_count, 4)
        self.assertEqual(api.close.call_args_list, [call(20), call(10)])

    def test_rejects_volume_on_a_different_disk(self) -> None:
        volume = windows_usb._Volume(r"\\.\E:", 512)
        record = replace(windows_usb._disk_record(_disk_row()), volumes=(volume,))
        api = Mock()
        api.open.return_value = 10
        api.control.return_value = windows_usb._VOLUME_EXTENT.pack(1, 6, volume.offset, 1024)
        with self.assertRaisesRegex(ImagingError, "no longer belongs"), ExitStack() as stack:
            windows_usb._lock_volumes(api, stack, record, write=True)

        api.control.assert_called_once_with(
            10, windows_usb._IOCTL_VOLUME_GET_VOLUME_DISK_EXTENTS, windows_usb._VOLUME_EXTENT.size
        )
        api.close.assert_called_once_with(10)

    def test_win32_handle_supports_writing_and_readback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "disk.img"
            path.write_bytes(bytes(4096))
            record = windows_usb._disk_record(_disk_row(interface_path=str(path)))
            api = windows_usb._DeviceIo()
            with (
                patch.object(windows_usb, "_discover", return_value=[record]),
                patch.object(windows_usb, "_DeviceIo", return_value=api),
                patch.object(
                    api,
                    "control",
                    side_effect=[
                        windows_usb._DISK_NUMBER.pack(7, 5, 0),
                        windows_usb._DISK_LENGTH.pack(4096),
                        b"",
                    ],
                ) as controls,
                windows_usb.open_device(record.disk, write=True) as device,
            ):
                self.assertEqual(device.write(b"U" * 512), 512)
                device.flush()
                os.fsync(device.fileno())
                device.seek(0)
                self.assertEqual(device.read(512), b"U" * 512)

            self.assertEqual(controls.call_args.args[1], windows_usb._IOCTL_DISK_UPDATE_PROPERTIES)
            self.assertEqual(path.read_bytes(), b"U" * 512 + bytes(3584))

    def test_open_image_blocks_concurrent_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "disk.img"
            path.write_bytes(b"image")

            with path.open("r+b"), self.assertRaisesRegex(ImagingError, "sharing writes"):
                windows_usb.open_image(path).close()

            with windows_usb.open_image(path) as image:
                self.assertEqual(image.read(), b"image")
                with self.assertRaises(PermissionError):
                    path.open("r+b").close()

            path.write_bytes(b"updated")


if __name__ == "__main__":
    unittest.main()
