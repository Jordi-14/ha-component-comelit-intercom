"""Real device web/backup contracts, with bounded in-memory parsing."""

import gzip
import io
import logging
import tarfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.comelit_intercom import device_web as web
from custom_components.comelit_intercom.exceptions import TokenExtractionError

TABLE = b'mspUsersMap.0.1 = 6:4:"Home Assistant 12345678" 9:4:"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"\n'


def archive(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, value in files:
            info = tarfile.TarInfo(name)
            info.size = len(value)
            tar.addfile(info, io.BytesIO(value))
    return out.getvalue()


def response(*, status=200, text="", data=b""):
    value = MagicMock(status=status, text=AsyncMock(return_value=text))
    value.__aenter__ = AsyncMock(return_value=value)
    value.__aexit__ = AsyncMock(return_value=False)

    async def chunks(size):
        yield data

    value.content.iter_chunked = chunks
    return value


def test_exact_user_table_is_selected_without_extracting_an_arbitrary_token():
    data = archive([("facerecognitionusers.cfg", b"wrong"), ("nested/users.cfg", TABLE)])
    assert web.read_users_cfg(data).encode() == TABLE


def test_nested_gzip_user_table_is_supported():
    assert web.read_users_cfg(archive([("users.cfg", gzip.compress(TABLE))])).encode() == TABLE


@pytest.mark.parametrize("data", [b"not an archive", gzip.compress(b"not a tar")])
def test_corrupt_backup_is_rejected(data):
    with pytest.raises(TokenExtractionError):
        web.read_users_cfg(data)


def test_links_are_not_followed_and_no_paths_are_extracted(tmp_path):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        link = tarfile.TarInfo("users.cfg")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        tar.addfile(link)
    with pytest.raises(TokenExtractionError, match="not found"):
        web.read_users_cfg(out.getvalue())
    assert not list(tmp_path.iterdir())


def test_outer_and_inner_expansion_are_bounded(monkeypatch):
    data = archive([("users.cfg", gzip.compress(b"mspUsersMap" + b"x" * 1000))])
    monkeypatch.setattr(web, "MAX_USERS_BYTES", 128)
    with pytest.raises(TokenExtractionError, match="size limit"):
        web.read_users_cfg(data)
    monkeypatch.setattr(web, "MAX_EXPANDED_BYTES", 64)
    with pytest.raises(TokenExtractionError, match="size limit"):
        web.read_users_cfg(data)


def test_member_scan_is_bounded(monkeypatch):
    monkeypatch.setattr(web, "MAX_MEMBERS", 2)
    with pytest.raises(TokenExtractionError, match="too many"):
        web.read_users_cfg(archive([("a", b""), ("b", b""), ("users.cfg", TABLE)]))


async def test_login_sends_password_without_logging_it(caplog):
    caplog.set_level(logging.DEBUG)
    session = MagicMock(post=MagicMock(return_value=response(text="Access granted")))
    await web.login(session, "http://192.0.2.10:8080", "private-password")
    assert session.post.call_args.kwargs["data"] == {"l-pwd": "private-password"}
    assert "private-password" not in caplog.text


@pytest.mark.parametrize("status,text", [(403, "Access granted"), (200, "Access denied")])
async def test_failed_login_is_explicit(status, text):
    session = MagicMock(post=MagicMock(return_value=response(status=status, text=text)))
    with pytest.raises(TokenExtractionError, match="Login failed"):
        await web.login(session, "http://192.0.2.10:8080", "private-password")


async def test_backup_uses_numeric_order_and_a_bounded_download():
    session = MagicMock()
    session.post.return_value = response(text="Backup successfully created")
    session.get.side_effect = [response(text="9.tar.gz 10.tar.gz"), response(data=b"backup")]
    with patch("custom_components.comelit_intercom.device_web.asyncio.sleep", new=AsyncMock()):
        assert await web.download_latest_backup(session, "http://192.0.2.10:8080") == b"backup"
    assert session.get.call_args_list[-1].args[0].endswith("/10.tar.gz")


async def test_backup_errors_do_not_dump_page_contents(caplog):
    secret = "private-device-page"
    session = MagicMock(post=MagicMock(return_value=response(status=500, text=secret)))
    with pytest.raises(TokenExtractionError):
        await web.download_latest_backup(session, "http://192.0.2.10:8080")
    assert secret not in caplog.text


async def test_backup_download_limit_is_enforced(monkeypatch):
    monkeypatch.setattr(web, "MAX_BACKUP_BYTES", 3)
    session = MagicMock()
    session.post.return_value = response(text="Backup successfully created")
    session.get.side_effect = [response(text="10.tar.gz"), response(data=b"too large")]
    with (
        patch("custom_components.comelit_intercom.device_web.asyncio.sleep", new=AsyncMock()),
        pytest.raises(TokenExtractionError, match="size limit"),
    ):
        await web.download_latest_backup(session, "http://192.0.2.10:8080")
