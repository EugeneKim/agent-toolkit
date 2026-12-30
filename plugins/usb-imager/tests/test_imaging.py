"""Exercise whole-disk imaging using temporary files as USB devices."""

import hashlib
import io
import struct
import sys
import tempfile
import threading
import time
import unittest
import uuid
import zlib
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "server"))

import imaging
from disk_models import ImagingError, Partition, UsbDisk
from imaging import Imager

SECTOR_SIZE = 512
SOURCE_SIZE = 256 * SECTOR_SIZE
EFI_TYPE = "c12a7328-f81f-11d2-ba4b-00a0c93ec93b"
DATA_TYPE = "ebd0a0a2-b9e5-4433-87c0-68b6b72699c7"


def gpt_image() -> bytes:
    """Build an image with a protective MBR, both GPT headers, and two partitions."""
    image = bytearray(SOURCE_SIZE)
    image[446:462] = struct.pack("<B3sB3sII", 0, bytes(3), 0xEE, bytes(3), 1, 255)
    image[510:512] = b"\x55\xaa"

    entries = bytearray(128 * 128)
    for index, (type_id, first, last, name) in enumerate(
        ((EFI_TYPE, 40, 79, "EFI"), (DATA_TYPE, 100, 159, "Data"))
    ):
        struct.pack_into(
            "<16s16sQQQ72s",
            entries,
            index * 128,
            uuid.UUID(type_id).bytes_le,
            uuid.UUID(int=index + 1).bytes_le,
            first,
            last,
            0,
            name.encode("utf-16-le"),
        )
        image[first * SECTOR_SIZE : (last + 1) * SECTOR_SIZE] = bytes([index + 1]) * (
            (last + 1 - first) * SECTOR_SIZE
        )

    for header_block, entries_block, alternate in ((1, 2, 255), (255, 223, 1)):
        header = bytearray(SECTOR_SIZE)
        struct.pack_into(
            "<8sIIIIQQQQ16sQIII",
            header,
            0,
            b"EFI PART",
            0x10000,
            92,
            0,
            0,
            header_block,
            alternate,
            34,
            222,
            uuid.UUID(int=3).bytes_le,
            entries_block,
            128,
            128,
            zlib.crc32(entries),
        )
        struct.pack_into("<I", header, 16, zlib.crc32(header[:92]))
        image[header_block * SECTOR_SIZE : (header_block + 1) * SECTOR_SIZE] = header
        image[entries_block * SECTOR_SIZE : entries_block * SECTOR_SIZE + len(entries)] = entries
    image[80 * SECTOR_SIZE : 81 * SECTOR_SIZE] = b"gap".ljust(SECTOR_SIZE, b"!")
    return bytes(image)


class CorruptReadback(io.FileIO):
    def read(self, size: int = -1) -> bytes:
        data = super().read(size)
        return bytes([data[0] ^ 1]) + data[1:] if data else data


class FileBackend:
    def __init__(self, source: Path, target: Path) -> None:
        self.source = UsbDisk(
            str(source),
            "source",
            "Test USB",
            SOURCE_SIZE,
            SECTOR_SIZE,
            (
                Partition("p1", 40 * SECTOR_SIZE, EFI_TYPE, "vfat", "EFI"),
                Partition("p2", 60 * SECTOR_SIZE, DATA_TYPE, "ntfs", "Data"),
            ),
            partition_table="GPT",
        )
        self.target = UsbDisk(
            str(target), "target", "Test target", SOURCE_SIZE + SECTOR_SIZE, SECTOR_SIZE
        )
        self.corrupt_readback = False

    def list_devices(self) -> list[UsbDisk]:
        return [self.source, self.target]

    @contextmanager
    def open_device(self, disk: UsbDisk, *, write: bool):
        if disk not in self.list_devices():
            raise ImagingError("USB identity changed.")
        opener = CorruptReadback if write and self.corrupt_readback else io.FileIO
        with opener(disk.path, mode="r+b" if write else "rb") as device:
            yield device


class ImagingTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)
        self.source = self.directory / "source"
        self.target = self.directory / "target"
        self.image = self.directory / "backup.img"
        self.data = gpt_image()
        self.original_target = b"!" * (SOURCE_SIZE + SECTOR_SIZE)
        self.source.write_bytes(self.data)
        self.target.write_bytes(self.original_target)
        self.backend = FileBackend(self.source, self.target)
        self.imager = Imager(self.backend)
        chunk_size = patch.object(imaging, "CHUNK_SIZE", 4096)
        chunk_size.start()
        self.addCleanup(chunk_size.stop)

    def finish(self) -> dict[str, object]:
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            status = self.imager.status()
            if status["state"] != "running":
                return status
            time.sleep(0.01)
        self.fail("Imaging job did not complete.")

    def prepare(self) -> str:
        self.image.write_bytes(self.data)
        return self.imager.prepare_restore(str(self.target), str(self.image))["confirmation_token"]

    def test_round_trip_preserves_both_gpt_headers_partitions_and_gap(self) -> None:
        self.imager.start_dump(str(self.source), str(self.image))
        status = self.finish()
        self.assertEqual(status["state"], "succeeded", status)
        self.assertEqual(self.image.read_bytes(), self.data)
        summary = status["summary"]
        self.assertEqual(summary["image_size_bytes"], SOURCE_SIZE)
        self.assertEqual(summary["sha256"], hashlib.sha256(self.data).hexdigest())
        self.assertEqual(summary["source"]["partition_count"], 2)
        self.assertEqual(summary["source"]["partition_table"], "GPT")
        self.assertTrue(summary["source"]["has_efi_system_partition"])
        self.assertEqual(summary["source"]["partitions"][0]["type"], EFI_TYPE)

        confirmation = self.imager.prepare_restore(str(self.target), str(self.image))
        token = confirmation["confirmation_token"]
        self.assertEqual(self.target.read_bytes(), self.original_target)
        self.imager.start_restore(token)
        status = self.finish()
        self.assertEqual(status["state"], "succeeded", status)
        self.assertTrue(status["summary"]["readback_verified"])
        self.assertEqual(self.target.read_bytes(), self.data + b"!" * SECTOR_SIZE)
        with self.assertRaisesRegex(ImagingError, "missing or expired"):
            self.imager.start_restore(token)

    def test_restore_rejects_blocked_drive_and_invalid_image_sizes(self) -> None:
        self.image.write_bytes(self.data)
        self.backend.target = replace(self.backend.target, blocked_reason="System disk.")
        with self.assertRaisesRegex(ImagingError, "System disk"):
            self.imager.prepare_restore(str(self.target), str(self.image))
        self.backend.target = replace(self.backend.target, blocked_reason=None)
        with self.assertRaisesRegex(ImagingError, "sector size differs"):
            self.imager.prepare_restore(str(self.target), str(self.image), source_sector_size=4096)
        self.image.write_bytes(b"x")
        with self.assertRaisesRegex(ImagingError, "aligned"):
            self.imager.prepare_restore(str(self.target), str(self.image))
        self.image.write_bytes(self.original_target + b"x" * SECTOR_SIZE)
        with self.assertRaisesRegex(ImagingError, "larger"):
            self.imager.prepare_restore(str(self.target), str(self.image))
        self.assertEqual(self.target.read_bytes(), self.original_target)

    def test_restore_refuses_changed_image_before_writing(self) -> None:
        token = self.prepare()
        self.image.write_bytes(self.data + bytes(SECTOR_SIZE))
        self.imager.start_restore(token)
        status = self.finish()
        self.assertEqual(status["state"], "failed")
        self.assertIn("changed after confirmation", status["error"])
        self.assertEqual(self.target.read_bytes(), self.original_target)

    def test_restore_refuses_invalid_or_expired_confirmation(self) -> None:
        token = self.prepare()
        with self.assertRaises(ImagingError):
            self.imager.start_restore("incorrect")
        with (
            patch.object(imaging.time, "monotonic", return_value=time.monotonic() + 601),
            self.assertRaises(ImagingError),
        ):
            self.imager.start_restore(token)
        self.assertEqual(self.target.read_bytes(), self.original_target)

    def test_restore_reports_failed_readback(self) -> None:
        token = self.prepare()
        self.backend.corrupt_readback = True
        self.imager.start_restore(token)
        status = self.finish()
        self.assertEqual(status["state"], "failed")
        self.assertIn("Verification failed", status["error"])
        self.assertEqual(self.target.read_bytes(), self.data + b"!" * SECTOR_SIZE)

    def test_dump_does_not_replace_existing_image_even_if_created_during_copy(self) -> None:
        original_publish = imaging._publish_image

        def occupy_destination(staged: Path, destination: Path) -> None:
            destination.write_bytes(b"keep")
            original_publish(staged, destination)

        with patch.object(imaging, "_publish_image", side_effect=occupy_destination):
            self.imager.start_dump(str(self.source), str(self.image))
            self.assertEqual(self.finish()["state"], "failed")
        with self.assertRaisesRegex(ImagingError, "already exists"):
            self.imager.start_dump(str(self.source), str(self.image))
        self.assertEqual(self.image.read_bytes(), b"keep")
        self.assertEqual(list(self.directory.glob("*.partial")), [])

    def test_short_raw_read_never_publishes_an_image(self) -> None:
        self.source.write_bytes(bytes(SECTOR_SIZE))
        self.imager.start_dump(str(self.source), str(self.image))
        status = self.finish()
        self.assertEqual(status["state"], "failed")
        self.assertIn("Short read", status["error"])
        self.assertFalse(self.image.exists())
        self.assertEqual(list(self.directory.glob("*.partial")), [])

    def test_refuses_to_start_a_second_job_while_copying(self) -> None:
        copy = self.imager._dump
        release = threading.Event()

        def pause(job: imaging._Job) -> str:
            if not release.wait(timeout=5):
                raise RuntimeError("The test did not release the first job.")
            return copy(job)

        with patch.object(self.imager, "_dump", side_effect=pause):
            self.imager.start_dump(str(self.source), str(self.image))
            try:
                alternate = str(self.directory / "another.img")
                with self.assertRaisesRegex(ImagingError, "already running"):
                    self.imager.start_dump(str(self.source), alternate)
            finally:
                release.set()
            self.assertEqual(self.finish()["state"], "succeeded")


if __name__ == "__main__":
    unittest.main()
