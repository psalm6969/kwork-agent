"""One bounded HTTPS request. PublicResearch owns robots rules and per-host pacing."""
import json
import sys
from urllib.parse import urlsplit

from .research import PublicResearch, ResearchError


def main():
    trace = None
    try:
        url, limit, diagnostic = json.loads(sys.stdin.buffer.read(16385))
        if type(limit) is not int or not 1 <= limit <= 8 << 20:
            raise ResearchError("Invalid page budget")
        reader = PublicResearch({urlsplit(url).hostname})
        reader.page_budget = limit
        parsed = reader._validate(url)
        if diagnostic is True:
            import research_network as network
            from unittest.mock import patch
            trace = network.current.row = {"stage": "DNS"}
            with patch.object(network.socket, "create_connection", network.tcp), \
                    patch.object(network.ssl.SSLContext, "wrap_socket", network.tls):
                status, mime, body = reader._download(parsed)
        else:
            status, mime, body = reader._download(parsed)
    except (ResearchError, ValueError, TypeError) as exc:
        status, mime, body = None, str(exc), b""
    sys.stdout.buffer.write(json.dumps([status, mime, trace]).encode() + b"\n" + body)


if __name__ == "__main__":
    main()
