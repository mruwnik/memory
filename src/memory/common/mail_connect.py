"""IMAP and SMTP clients that check the mail server's address at dial time.

An account's server is checked when it is saved, but DNS can point it
elsewhere afterwards. These clients resolve the host once when connecting,
refuse it unless every address is public and not this instance's own (the
rule sync downloads follow), and dial an address they checked. TLS SNI and
certificate checks still use the hostname: imaplib and smtplib wrap the socket
with ``server_hostname`` set to the host they were given, for implicit TLS and
for STARTTLS alike.
"""

import imaplib
import logging
import smtplib
import socket
from dataclasses import replace

from memory.common import settings
from memory.common.safe_http import (
    GENERIC_REFUSAL,
    IPAddress,
    NetworkPolicy,
    own_host,
    public_policy,
    sync_stack_addresses,
)
from memory.common.ssrf import UnsafeURLError, resolve_hostname

logger = logging.getLogger(__name__)

MAIL_PORTS = frozenset({25, 143, 465, 587, 993})


class BlockedMailHost(ConnectionRefusedError):
    """A failed connection to callers. Its message never names the address."""

    def __init__(self, message: str = GENERIC_REFUSAL):
        super().__init__(message)


def mail_policy(port: int) -> NetworkPolicy:
    """The sync download policy, except that an operator who runs their mail
    server on this box may let mail ports reach the instance's own host. Only
    mail ports: other services bound there stay unreachable, and so does any
    stack service sharing its address."""
    policy = public_policy()
    if not (settings.MAIL_ALLOW_OWN_HOST and port in MAIL_PORTS):
        return policy
    return replace(policy, blocked_hosts=policy.blocked_hosts - {own_host()})


def public_addresses(host: str, port: int) -> list[IPAddress]:
    """Every address `host` resolves to; UnsafeURLError unless all are public
    and none is this instance's own (its hosts, the stack, blocked networks)."""
    addresses = list(dict.fromkeys(resolve_hostname(host)))
    policy = mail_policy(port)
    policy.check(host, addresses, sync_stack_addresses(policy.blocked_hosts))
    return addresses


def connect_public(host: str, port: int, timeout: float | None) -> socket.socket:
    """A TCP connection to one of `host`'s checked addresses."""
    try:
        addresses = public_addresses(host, port)
    except UnsafeURLError as e:
        logger.warning("refused to dial mail server %s:%s: %s", host, port, e)
        raise BlockedMailHost() from e
    last_error: OSError | None = None
    for address in addresses:
        try:
            return socket.create_connection((str(address), port), timeout)
        except OSError as e:
            last_error = e
    assert last_error is not None
    raise last_error


def socket_timeout(timeout: float | None) -> float | None:
    """imaplib passes None for "the default timeout"."""
    return socket.getdefaulttimeout() if timeout is None else timeout


class PublicIMAP4(imaplib.IMAP4):
    def _create_socket(self, timeout: float | None = None) -> socket.socket:
        return connect_public(self.host, self.port, socket_timeout(timeout))


class PublicIMAP4SSL(imaplib.IMAP4_SSL):
    def _create_socket(self, timeout: float | None = None) -> socket.socket:
        sock = connect_public(self.host, self.port, socket_timeout(timeout))
        return self.ssl_context.wrap_socket(sock, server_hostname=self.host)


class PublicSMTP(smtplib.SMTP):
    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        return connect_public(host, port, timeout)


class PublicSMTPSSL(smtplib.SMTP_SSL):
    def _get_socket(self, host: str, port: int, timeout: float) -> socket.socket:
        sock = connect_public(host, port, timeout)
        return self.context.wrap_socket(sock, server_hostname=host)
