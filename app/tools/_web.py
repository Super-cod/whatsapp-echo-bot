"""Shared web helpers: public-URL check (no localhost/LAN), HTML -> text."""
import asyncio
import ipaddress
import re
import socket
from html.parser import HTMLParser
from urllib.parse import urlparse

USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/130.0 Safari/537.36")


class BlockedURL(ValueError):
    pass


async def assert_public_url(url: str):
    """Refuse non-http(s) URLs and anything resolving to a private/loopback address, so the
    agent can't be tricked into reading this PC's admin pages or the local network."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise BlockedURL(f"Only public http(s) URLs are allowed: {url}")
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(p.hostname, None)
    except socket.gaierror as e:
        raise BlockedURL(f"Could not resolve {p.hostname}") from e
    for info in infos:
        if not is_public_ip(ipaddress.ip_address(info[4][0].split("%")[0])):
            raise BlockedURL(f"Refusing to access a local/private address: {p.hostname}")


_NAT64 = ipaddress.ip_network("64:ff9b::/96")


def is_public_ip(ip) -> bool:
    """True for addresses on the public internet. IPv6 addresses that just wrap an IPv4 address,
    i.e. NAT64 (64:ff9b::/96, used by many mobile/ISP networks such as Jio and Airtel) and
    IPv4-mapped (::ffff:a.b.c.d), are judged by the IPv4 address inside them."""
    if ip.version == 6:
        if ip in _NAT64:
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip.ipv4_mapped:
            ip = ip.ipv4_mapped
    return not (ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved
                or ip.is_multicast or ip.is_unspecified)


class _TextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript", "svg", "head", "template", "iframe"}
    BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section",
             "article", "header", "footer", "ul", "ol", "table", "pre", "blockquote"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts, self.skip, self.title, self._in_title = [], 0, "", False

    def handle_starttag(self, tag, attrs):
        if tag == "title":
            self._in_title = True
        if tag in self.SKIP:
            self.skip += 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag == "title":
            self._in_title = False
        if tag in self.SKIP and self.skip:
            self.skip -= 1
        elif tag in self.BLOCK:
            self.parts.append("\n")

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if not self.skip:
            self.parts.append(data)


def html_to_text(html: str) -> tuple[str, str]:
    p = _TextExtractor()
    try:
        p.feed(html)
    except Exception:
        pass
    text = "".join(p.parts)
    text = re.sub(r"[ \t\r\f\v]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return p.title.strip(), text.strip()
