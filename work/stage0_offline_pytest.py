"""Run pytest with Internet access disabled while retaining Windows asyncio loopback."""

from ipaddress import ip_address
import socket
import sys

import pytest


def local(host):
    if host is None or host == 'localhost':
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


getaddrinfo = socket.getaddrinfo
connect = socket.socket.connect
connect_ex = socket.socket.connect_ex


def guarded_lookup(host, *args, **kwargs):
    if not local(host):
        raise AssertionError('An offline test tried to resolve an external address')
    return getaddrinfo(host, *args, **kwargs)


def guard_connect(original):
    def guarded(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6) and not local(address[0]):
            raise AssertionError('An offline test tried to connect to an external address')
        return original(sock, address)
    return guarded


socket.getaddrinfo = guarded_lookup
socket.socket.connect = guard_connect(connect)
socket.socket.connect_ex = guard_connect(connect_ex)
sys.exit(pytest.main(sys.argv[1:]))
