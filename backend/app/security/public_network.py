"""Public-only DNS resolution and connection-pinned HTTP transport support."""

import asyncio
import ipaddress
import socket
from urllib.parse import urlsplit

import httpcore
import httpx
from httpcore._backends.auto import AutoBackend

DNS_TIMEOUT_SECONDS = 2.5


def _is_public_address(value: str) -> bool:
    try:
        address = ipaddress.ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_global


def resolve_public_addresses(host: str, port: int) -> list[str]:
    normalized_host = host.rstrip(".").lower()
    if normalized_host in {"localhost", "localhost.localdomain"}:
        return []
    try:
        parsed_ip = ipaddress.ip_address(normalized_host)
        raw_addresses = [parsed_ip.compressed]
    except ValueError:
        try:
            records = socket.getaddrinfo(
                normalized_host,
                port,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
        except (OSError, ValueError):
            return []
        raw_addresses = list(dict.fromkeys(record[4][0] for record in records))
    if not raw_addresses or any(not _is_public_address(address) for address in raw_addresses):
        return []
    return raw_addresses


async def resolve_public_addresses_async(host: str, port: int) -> list[str]:
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(resolve_public_addresses, host, port),
            timeout=DNS_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        return []


class PublicOnlyNetworkBackend:
    """Resolve and connect to the same checked IP, preserving HTTP Host and TLS SNI."""

    def __init__(self) -> None:
        self._backend = AutoBackend()

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options=None,
    ):
        addresses = await resolve_public_addresses_async(host, port)
        if not addresses:
            raise OSError("Destination did not resolve exclusively to public IP addresses")
        errors: list[OSError] = []
        for address in addresses:
            try:
                return await self._backend.connect_tcp(
                    host=address,
                    port=port,
                    timeout=timeout,
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except (OSError, TimeoutError) as exc:
                errors.append(exc)
        raise OSError("Could not connect to a validated public address") from errors[-1]

    async def connect_unix_socket(self, path: str, timeout: float | None = None, socket_options=None):
        raise OSError("Unix sockets are not allowed for public HTTP requests")

    async def sleep(self, seconds: float) -> None:
        await self._backend.sleep(seconds)


class PublicOnlyHTTPTransport(httpx.AsyncHTTPTransport):
    def __init__(self) -> None:
        super().__init__(trust_env=False)
        self._pool._network_backend = PublicOnlyNetworkBackend()


class PublicAddressProxy:
    """Loopback HTTP proxy that pins each CONNECT/HTTP request to checked DNS results."""

    def __init__(self) -> None:
        self._server: asyncio.AbstractServer | None = None
        self.address: str | None = None

    async def __aenter__(self):
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", 0)
        socket_info = self._server.sockets[0].getsockname()
        self.address = f"http://127.0.0.1:{socket_info[1]}"
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream_writer = None
        tunnel_established = False
        try:
            request_line = await asyncio.wait_for(reader.readline(), timeout=5)
            if len(request_line) > 8192:
                return
            parts = request_line.decode("latin-1").strip().split(" ", 2)
            if len(parts) != 3:
                return
            method, target, version = parts
            headers: list[tuple[str, str]] = []
            total_header_bytes = 0
            while True:
                line = await asyncio.wait_for(reader.readline(), timeout=5)
                total_header_bytes += len(line)
                if total_header_bytes > 65536:
                    return
                if line in {b"\r\n", b"\n", b""}:
                    break
                decoded = line.decode("latin-1").strip()
                if ":" not in decoded:
                    return
                name, value = decoded.split(":", 1)
                headers.append((name.strip(), value.strip()))

            if method.upper() == "CONNECT":
                host, port = self._parse_authority(target, 443)
                if port != 443:
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                addresses = await resolve_public_addresses_async(host, port)
                if not addresses:
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                    return
                upstream_reader, upstream_writer = await asyncio.wait_for(
                    asyncio.open_connection(addresses[0], port),
                    timeout=10,
                )
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                tunnel_established = True
                await self._relay(reader, writer, upstream_reader, upstream_writer)
                return

            parsed = urlsplit(target)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname:
                writer.write(b"HTTP/1.1 400 Bad Request\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            if port not in {80, 443} or parsed.username or parsed.password:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            addresses = await resolve_public_addresses_async(parsed.hostname, port)
            if not addresses:
                writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
                await writer.drain()
                return
            upstream_reader, upstream_writer = await asyncio.wait_for(
                asyncio.open_connection(addresses[0], port),
                timeout=10,
            )
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"
            writer_upstream = [
                (name, value)
                for name, value in headers
                if name.lower() not in {"connection", "proxy-connection", "proxy-authorization"}
            ]
            writer_upstream.append(("Connection", "close"))
            upstream_writer.write(f"{method} {path} {version}\r\n".encode("latin-1"))
            for name, value in writer_upstream:
                upstream_writer.write(f"{name}: {value}\r\n".encode("latin-1"))
            upstream_writer.write(b"\r\n")
            await self._forward_body(reader, upstream_writer, headers)
            await upstream_writer.drain()
            while chunk := await upstream_reader.read(65536):
                writer.write(chunk)
                await writer.drain()
        except (asyncio.TimeoutError, OSError, ValueError, UnicodeError):
            if not tunnel_established:
                try:
                    writer.write(b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\n\r\n")
                    await writer.drain()
                except OSError:
                    pass
        finally:
            if upstream_writer:
                upstream_writer.close()
                try:
                    await upstream_writer.wait_closed()
                except OSError:
                    pass
            writer.close()
            try:
                await writer.wait_closed()
            except OSError:
                pass

    @staticmethod
    def _parse_authority(authority: str, default_port: int) -> tuple[str, int]:
        parsed = urlsplit(f"//{authority}")
        if not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Invalid proxy authority")
        return parsed.hostname, parsed.port or default_port

    @staticmethod
    async def _forward_body(
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        headers: list[tuple[str, str]],
    ) -> None:
        header_map = {name.lower(): value for name, value in headers}
        content_length = header_map.get("content-length")
        if content_length:
            size = int(content_length)
            if size < 0 or size > 10_000_000:
                raise ValueError("Request body exceeds proxy limit")
            writer.write(await reader.readexactly(size))
            return
        if header_map.get("transfer-encoding", "").lower() == "chunked":
            while True:
                line = await reader.readline()
                writer.write(line)
                size = int(line.split(b";", 1)[0].strip(), 16)
                if size == 0:
                    while trailer := await reader.readline():
                        writer.write(trailer)
                        if trailer in {b"\r\n", b"\n"}:
                            return
                writer.write(await reader.readexactly(size + 2))

    @staticmethod
    async def _relay(
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        async def copy(source: asyncio.StreamReader, destination: asyncio.StreamWriter) -> None:
            while data := await source.read(65536):
                destination.write(data)
                await destination.drain()

        directions = {
            asyncio.create_task(copy(client_reader, upstream_writer)),
            asyncio.create_task(copy(upstream_reader, client_writer)),
        }
        done, pending = await asyncio.wait(directions, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*done, *pending, return_exceptions=True)
