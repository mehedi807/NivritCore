import http.client
import ipaddress
import socket
import ssl
import time
from pathlib import Path
from urllib.parse import urlsplit

from app.core.config import WorkerSettings
from app.features.operations.storage import CHUNK_BYTES


class TransferError(Exception):
    pass


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host: str, address: str, timeout: int):
        super().__init__(host, port=443, timeout=timeout, context=ssl.create_default_context())
        self.address = address

    def connect(self) -> None:
        sock = socket.create_connection((self.address, 443), self.timeout)
        try:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class TimedUpload:
    def __init__(self, file, connection: PinnedHTTPSConnection, deadline: float):
        self.file = file
        self.connection = connection
        self.deadline = deadline

    def read(self, size: int) -> bytes:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TransferError("The upload exceeded the transfer timeout")
        if self.connection.sock is not None:
            self.connection.sock.settimeout(remaining)
        return self.file.read(size)


def target(url: str, settings: WorkerSettings) -> tuple[PinnedHTTPSConnection, str]:
    try:
        if any(ord(char) < 33 or ord(char) > 126 or char == "\\" for char in url):
            raise ValueError
        parsed = urlsplit(url)
        host = (parsed.hostname or "").rstrip(".")
        if (
            parsed.scheme != "https"
            or host not in settings.transfer_hosts
            or parsed.port not in (None, 443)
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise ValueError
    except ValueError:
        raise TransferError("Transfer URLs must use HTTPS on an allowed host") from None
    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    resolved = [ipaddress.ip_address(item[4][0]) for item in addresses]
    if not resolved or any(not address.is_global or address.is_multicast for address in resolved):
        raise TransferError("The transfer host must resolve to public IP addresses")
    address = addresses[0][4][0]
    request_path = parsed.path or "/"
    if parsed.query:
        request_path += "?" + parsed.query
    return PinnedHTTPSConnection(host, address, settings.transfer_timeout_seconds), request_path


def transfer_file(
    settings: WorkerSettings, url: str, path: Path, *, upload: bool
) -> None:
    try:
        connection, request_path = target(url, settings)
        deadline = time.monotonic() + settings.transfer_timeout_seconds
        try:
            if upload:
                with path.open("rb") as file:
                    connection.request(
                        "PUT", request_path, body=TimedUpload(file, connection, deadline),
                        headers={"Content-Length": str(path.stat().st_size)},
                    )
                response = connection.getresponse()
            else:
                connection.request("GET", request_path)
                response = connection.getresponse()
            if not 200 <= response.status < 300:
                raise TransferError(f"Transfer host returned HTTP {response.status}")
            if not upload:
                download(response, path, settings.max_file_bytes, deadline)
        finally:
            connection.close()
    except (OSError, http.client.HTTPException):
        raise TransferError("The transfer host could not be reached within the transfer limits") from None


def download(response, path: Path, limit: int, deadline: float) -> None:
    length = response.getheader("Content-Length")
    if length is not None and (not length.isdecimal() or int(length) > limit):
        raise ValueError("The imported file exceeds the size limit")
    size = 0
    with path.open("wb") as file:
        while chunk := response.read1(CHUNK_BYTES):
            size += len(chunk)
            if size > limit:
                raise ValueError("The imported file exceeds the size limit")
            if time.monotonic() >= deadline:
                raise TransferError("The download exceeded the transfer timeout")
            file.write(chunk)
    if length is not None and size != int(length):
        raise TransferError("The download ended before the file was complete")
