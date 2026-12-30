# USB Imager

Save an entire USB disk to a local raw `.img` file or restore an image created by the plugin. The image includes the partition table, every partition, and all boot data stored on the disk, including EFI System Partitions. Dumps require free space for the full disk capacity and refuse to overwrite an existing file.

## Run in Claude Code or GitHub Copilot CLI

With [uv](https://docs.astral.sh/uv/getting-started/installation/) on `PATH`, run one of these commands from the repository root. The plugin loads for that session, and uv runs its Python dependencies in an isolated environment.

The MCP server requires Python 3.11 or newer. uv can provide a compatible interpreter.

| Client | Command |
|---|---|
| Claude Code | `claude --plugin-dir ./plugins/usb-imager` |
| GitHub Copilot CLI | `copilot --plugin-dir ./plugins/usb-imager` |

- **Windows.** Listing drives works in a regular session. Start the client from an Administrator terminal to create or restore an image. Close applications using the USB drive so the server can lock its volumes. The volumes are dismounted during restore.
- **Linux.** The client needs permission to open the USB block device. The plugin uses `lsblk` from util-linux. Unmount all partitions on the selected drive before imaging or restoring it.

## Create an image

Ask the agent to list connected USB disks, then choose the source and an absolute path to a new `.img` file. Save the file on a different disk. Keep the client open and leave the USB drive connected while the job runs. On success the agent reports the image path, byte size, SHA-256, elapsed time, and the source disk and partition information.

## Restore an image

Choose a USB target with at least as much capacity as the image and the same logical sector size as the source. Use the source's logical sector size from the dump summary to check the match. Check the disk identifier, model, and capacity the agent shows. Confirm the target and image before the agent starts writing. Restoring replaces the target's partition layout and overwrites existing data in the imaged range. The plugin rejects system disks and verifies the written bytes. Keep the USB drive connected until verification finishes.

A larger target retains the source partition sizes, and the bytes beyond the image remain untouched. A GPT image retains the backup partition table at its original location. After verification on Linux, safely unplug and reconnect the drive so the kernel reads the restored partition table. On Windows, safely eject and reconnect if the old partition layout is still visible.

## Tools

| Tool | What it does |
|---|---|
| `list_usb_drives` | Lists connected USB disks and their partitions. |
| `start_dump` | Starts copying a selected USB disk to an image. |
| `prepare_restore` | Checks the selected image and target, and returns a confirmation token. |
| `start_restore` | Starts an authorized restore and verifies the result. |
| `imaging_status` | Reports job progress, errors, or the completed summary. |

## Run the tests

Run the automated tests from the repository root. They use temporary files and simulated devices.

```sh
python -B -m unittest discover -s plugins/usb-imager/tests -v
```
