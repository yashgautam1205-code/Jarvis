import asyncio
import socket

import pytest

from app.security.public_network import (
    PublicAddressProxy,
    PublicOnlyNetworkBackend,
    resolve_public_addresses,
)
from app.tools.web_tools import _validate_public_page_url


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.1.2.3",
        "172.16.0.1",
        "192.168.1.1",
        "169.254.10.20",
        "192.0.2.1",
        "::1",
        "fc00::1",
        "fe80::1",
        "2001:db8::1",
        "::ffff:127.0.0.1",
    ],
)
def test_private_loopback_link_local_and_reserved_addresses_are_rejected(address):
    assert resolve_public_addresses(address, 443) == []


def test_localhost_names_and_mixed_dns_answers_are_rejected(monkeypatch):
    assert resolve_public_addresses("localhost", 80) == []
    assert resolve_public_addresses("localhost.localdomain", 80) == []
    monkeypatch.setattr(
        "app.security.public_network.socket.getaddrinfo",
        lambda *_args, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", 443)),
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("10.0.0.8", 443)),
        ],
    )
    assert resolve_public_addresses("mixed.example", 443) == []


@pytest.mark.asyncio
async def test_dns_rebinding_between_validation_and_connect_is_blocked(monkeypatch):
    dns_answers = iter(["8.8.8.8", "127.0.0.1"])

    def rebinding_dns(_host, port, **_kwargs):
        return [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (next(dns_answers), port))
        ]

    monkeypatch.setattr("app.security.public_network.socket.getaddrinfo", rebinding_dns)
    valid, _reason = await _validate_public_page_url("https://rebinding.example/resource")
    assert valid is True

    class NoConnectBackend:
        connected = False

        async def connect_tcp(self, **_kwargs):
            self.connected = True
            raise AssertionError("Private DNS answer must be rejected before connecting")

    backend = PublicOnlyNetworkBackend()
    no_connect = NoConnectBackend()
    backend._backend = no_connect
    with pytest.raises(OSError, match="public IP"):
        await backend.connect_tcp("rebinding.example", 443, timeout=1)
    assert no_connect.connected is False


@pytest.mark.asyncio
async def test_public_dns_answer_is_the_address_actually_connected(monkeypatch):
    monkeypatch.setattr(
        "app.security.public_network.socket.getaddrinfo",
        lambda _host, port, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("8.8.8.8", port))
        ],
    )

    class CaptureBackend:
        host = None

        async def connect_tcp(self, **kwargs):
            self.host = kwargs["host"]
            return object()

    backend = PublicOnlyNetworkBackend()
    capture = CaptureBackend()
    backend._backend = capture
    result = await backend.connect_tcp("pinned.example", 443, timeout=1)
    assert result is not None
    assert capture.host == "8.8.8.8"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/",
        "http://10.0.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[fc00::1]/",
    ],
)
async def test_page_url_validator_rejects_private_ipv4_ipv6_and_metadata_targets(url):
    valid, _reason = await _validate_public_page_url(url)
    assert valid is False


@pytest.mark.asyncio
async def test_public_address_proxy_blocks_private_dns_result(monkeypatch):
    monkeypatch.setattr(
        "app.security.public_network.socket.getaddrinfo",
        lambda _host, port, **_kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", ("169.254.169.254", port))
        ],
    )
    async with PublicAddressProxy() as proxy:
        port = int(proxy.address.rsplit(":", 1)[1])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"CONNECT metadata.internal:443 HTTP/1.1\r\n"
            b"Host: metadata.internal:443\r\n\r\n"
        )
        await writer.drain()
        response = await asyncio.wait_for(reader.readline(), timeout=2)
        assert response.startswith(b"HTTP/1.1 403")
        writer.close()
        await writer.wait_closed()
