"""Device web authentication and bounded user-table backup reads.

Based on https://github.com/nicolas-fricke/ha-component-comelit-intercom
"""

from __future__ import annotations

import asyncio
import gzip
import io
import logging
import re
import tarfile
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Iterator

import aiohttp

from .exceptions import TokenExtractionError

_LOGGER = logging.getLogger(__name__)


_REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=60, connect=10)
MAX_BACKUP_BYTES = 16 * 1024 * 1024
MAX_EXPANDED_BYTES = 64 * 1024 * 1024
MAX_USERS_BYTES = 4 * 1024 * 1024
MAX_MEMBERS = 1000


async def login(session: aiohttp.ClientSession, base_url: str, password: str) -> None:
    """Authenticate against the device web UI.

    Sessions are IP-based: once authenticated from an address, subsequent
    requests from it are authorized.  Shared with user provisioning.
    """
    _LOGGER.debug("Logging in to %s", base_url)
    login_headers = {
        "Content-Type": "application/x-www-form-urlencoded",
        "Referer": f"{base_url}/",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    async with session.post(
        f"{base_url}/do-login.html",
        data={"l-pwd": password},
        headers=login_headers,
        timeout=_REQUEST_TIMEOUT,
    ) as resp:
        if resp.status != 200:
            raise TokenExtractionError(f"Login failed with status {resp.status}")
        login_content = await resp.text()
        if "Access granted" not in login_content:
            raise TokenExtractionError("Login failed — check password")

    _LOGGER.debug("Login successful")


async def download_latest_backup(session: aiohttp.ClientSession, base_url: str) -> bytes:
    """Create a fresh configuration backup and download it."""
    _LOGGER.debug("Creating backup")
    backup_headers = {
        "X-Requested-With": "XMLHttpRequest",
        "Referer": f"{base_url}/config-backup.html",
    }
    async with session.post(
        f"{base_url}/create-backup.html",
        headers=backup_headers,
        timeout=_REQUEST_TIMEOUT,
    ) as resp:
        create_response = await resp.text()
        if resp.status != 200 or "Backup successfully created" not in create_response:
            _LOGGER.error("Device backup creation failed (HTTP %d)", resp.status)
            raise TokenExtractionError("Backup creation failed")

    # Wait for the device to finish creating the backup file
    await asyncio.sleep(2)

    _LOGGER.debug("Listing backups")
    async with session.get(f"{base_url}/config-backup.html", timeout=_REQUEST_TIMEOUT) as resp:
        if resp.status != 200:
            raise TokenExtractionError(f"Backup page returned status {resp.status}")
        html = await resp.text()

    backup_files = re.findall(r"([0-9]+\.tar\.gz)", html)
    if not backup_files:
        raise TokenExtractionError("Device returned no configuration backup files")

    backup_files.sort(key=lambda name: int(name.split(".", 1)[0]))
    latest_backup = backup_files[-1]
    _LOGGER.debug("Using latest backup: %s", latest_backup)

    async with session.get(f"{base_url}/{latest_backup}", timeout=_REQUEST_TIMEOUT) as resp:
        if resp.status != 200:
            raise TokenExtractionError(f"Backup download failed with status {resp.status}")
        chunks = bytearray()
        async for chunk in resp.content.iter_chunked(64 * 1024):
            if len(chunks) + len(chunk) > MAX_BACKUP_BYTES:
                raise TokenExtractionError("Backup download exceeds the size limit")
            chunks.extend(chunk)
        archive_data = bytes(chunks)

    _LOGGER.debug("Downloaded %d bytes", len(archive_data))
    return bytes(archive_data)


def _iter_user_configs(archive_data: bytes) -> Iterator[str]:
    """Read exact users.cfg files with bounded outer and nested decompression."""
    if len(archive_data) > MAX_BACKUP_BYTES:
        raise TokenExtractionError("Backup exceeds the size limit")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(archive_data)) as compressed:
            expanded = compressed.read(MAX_EXPANDED_BYTES + 1)
        if len(expanded) > MAX_EXPANDED_BYTES:
            raise TokenExtractionError("Backup expands beyond the size limit")
        with tarfile.open(fileobj=io.BytesIO(expanded), mode="r:") as tar:
            for index, member in enumerate(tar):
                if index >= MAX_MEMBERS:
                    raise TokenExtractionError("Backup contains too many members")
                if PurePosixPath(member.name).name != "users.cfg" or not member.isfile():
                    continue
                if member.size > MAX_USERS_BYTES:
                    raise TokenExtractionError("users.cfg exceeds the size limit")
                source = tar.extractfile(member)
                if source is None:
                    continue
                with source:
                    raw = source.read(MAX_USERS_BYTES + 1)
                if raw[:2] == b"\x1f\x8b":
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as nested:
                        raw = nested.read(MAX_USERS_BYTES + 1)
                if len(raw) > MAX_USERS_BYTES:
                    raise TokenExtractionError("users.cfg expands beyond the size limit")
                yield raw.decode("utf-8", errors="replace")
    except (tarfile.TarError, OSError, EOFError) as err:
        raise TokenExtractionError("Failed to read backup archive") from err


def read_users_cfg(archive_data: bytes) -> str:
    """Return the bounded user table used when provisioning a dedicated identity."""
    for config in _iter_user_configs(archive_data):
        if "mspUsersMap" in config:
            return config
    raise TokenExtractionError("users.cfg with user slots not found in backup archive")
