---
name: usb-imaging
description: List USB disks, save a whole USB disk to a raw image, or restore a USB disk from an image on Windows or Linux.
license: MIT
compatibility: Requires uv and permission to open the physical USB disk. Linux requires lsblk from util-linux.
---

# USB imaging

Use the `usb-imager` tools for disk imaging. Run one job at a time and use `imaging_status` to follow it to completion. Tell the user to keep the drive connected while a job is running.

- **Identify the disk.** Call `list_usb_drives`. Show the device path, model, capacity, and serial number if available. Ask the user to resolve any ambiguous selection. On Linux, ask the user to unmount all partitions on the selected drive before proceeding if needed.
- **Create an image.** Confirm the source and the absolute output `.img` path with the user if either is unclear. The output belongs on a different disk. Call `start_dump`. When the job completes, report the image path, exact byte count, SHA-256, elapsed time, source disk and logical sector size, and the partition details. Identify any EFI System Partition reported by the tool.
- **Prepare a restore.** Use an image created by the plugin and a user-selected USB disk with sufficient capacity and the same logical sector size as the source. Pass the source's logical sector size from the dump summary to `prepare_restore` when available. Ask the user to verify the sizes match if the source size is unknown. Show the image path and exact target disk path, model, capacity, and serial number if available. Tell the user that restoring overwrites the target's partition layout and existing data, and ask for explicit confirmation of that disk and image.
- **Start a restore only after confirmation.** Pass the token from `prepare_restore` to `start_restore` only after the user confirms the displayed target and image. If either changes or the token expires, prepare the restore again and ask for confirmation. Report success only after `imaging_status` reports completed verification.
- **Report errors.** If a tool refuses the drive or a job fails, relay the reported reason. If writing started before a restore failed, tell the user the target may be partially overwritten. Keep images local unless the user explicitly asks to share them.
