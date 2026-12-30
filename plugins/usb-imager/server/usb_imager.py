# /// script
# requires-python = ">=3.11"
# dependencies = ["fastmcp==4.2.12"]
# ///
"""Stdio MCP tools for imaging whole USB disks."""

from __future__ import annotations

import sys

from fastmcp import FastMCP

from imaging import DiskBackend, Imager


def make_server(backend: DiskBackend) -> FastMCP:
    """Create the USB imager MCP server."""
    imager = Imager(backend)
    server = FastMCP(
        "usb-imager",
        instructions="Handle all image files locally. Get the user's explicit approval of the "
        "exact target disk and image after prepare_restore and before start_restore.",
    )

    @server.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
    def list_usb_drives() -> list[dict[str, object]]:
        """List whole USB disks, partitions, and any reasons a disk is blocked."""
        return imager.list_drives()

    @server.tool(
        annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
    )
    def start_dump(drive: str, image_path: str) -> dict[str, object]:
        """Copy a listed USB disk to a new absolute local .img path and return job status."""
        return imager.start_dump(drive, image_path)

    @server.tool(
        annotations={"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
    )
    def prepare_restore(
        drive: str, image_path: str, source_sector_size: int | None = None
    ) -> dict[str, object]:
        """Check the image and target. Supply the source's logical sector size if known."""
        return imager.prepare_restore(drive, image_path, source_sector_size)

    @server.tool(
        annotations={"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False}
    )
    def start_restore(confirmation_token: str) -> dict[str, object]:
        """Erase the confirmed target, restore the raw image, and verify bytes by reading back."""
        return imager.start_restore(confirmation_token)

    @server.tool(annotations={"readOnlyHint": True, "openWorldHint": False})
    def imaging_status() -> dict[str, object]:
        """Return progress or the finished imaging result, including the dump summary."""
        return imager.status()

    return server


def main() -> None:
    if sys.platform == "win32":
        import windows_usb as backend
    elif sys.platform == "linux":
        import linux_usb as backend
    else:
        raise SystemExit("USB imaging supports Windows and Linux.")
    make_server(backend).run(transport="stdio", show_banner=False)


if __name__ == "__main__":
    main()
