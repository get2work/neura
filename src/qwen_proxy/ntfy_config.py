"""Validate the optional alert label and the secret ntfy endpoint without resolving the host."""

import ipaddress
import re
import unicodedata

# Match the raw input: URL parsers can discard controls, empty ports and empty queries.
_ENDPOINT = re.compile(
    r"https://([a-z0-9.-]{1,253}|\[[0-9a-f:.]{2,45}\])(?::([0-9]{1,5}))?/[a-z0-9_-]{1,64}",
    re.ASCII | re.IGNORECASE,
)
_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII | re.IGNORECASE)
# An address in a computer's name, with whatever stands between its parts. Rather too much than too little: such a name is only left out.
_ADDRESS = re.compile(r"""
    (?<![0-9])[0-9]{1,3}(?:[^0-9a-z][0-9]{1,3}){3}(?![0-9])              # IPv4: 10-0-0-5
    | [0-9a-f]{2}(?:[^0-9a-z][0-9a-f]{2}){3}(?![0-9a-z])                 # the same in hex: 0a-00-00-05
    | (?<!laptop-)(?=[0-9]*[a-f])[0-9a-f]{8}(?![0-9a-z])                 # 0a000005; Windows makes up LAPTOP-1A2B3C4D
    | [0-9a-f]{1,4}(?:[^0-9a-z][0-9a-f]{1,4}){5}                         # IPv6 in full, or a MAC
    | (?<![0-9a-z])[0-9a-f]{1,4}[-_:]{2}(?:[0-9a-f]{1,4})?(?![0-9a-z])   # IPv6 cut short: 2001-db8--1
    | [0-9a-f]{4}(?:[^0-9a-z][0-9a-f]{4}){2}                             # a MAC: 001a.2b3c.4d5e
    | [0-9a-f]{6}[^0-9a-z]?[0-9a-f]{6}                                   # 001a2b-3c4d5e, 001a2b3c4d5e
    """, re.IGNORECASE | re.VERBOSE)


def _valid_host(host: str) -> bool:
    try:
        if host.startswith("["):
            ipaddress.IPv6Address(host[1:-1])
        elif re.fullmatch(r"[0-9]+|0[xX][0-9a-fA-F]+", host.rsplit(".", 1)[-1]):
            # Do not let abbreviated, octal or out-of-range addresses pass as DNS names.
            ipaddress.IPv4Address(host)
        else:
            return all(_LABEL.fullmatch(label) for label in host.split("."))
    except ValueError:
        return False
    return True


def validate_device(value: str) -> str:
    """Only printable ASCII goes in the Title header."""
    if value == "":
        return ""
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_. -]{1,32}", value) or not value.strip():
        raise ValueError("use 1-32 ASCII letters, digits, spaces, hyphens, underscores or dots, or leave empty")
    return value


def clean_device(name: str) -> str:
    """A computer's name as a label: without its network, accents and what a label cannot have; "" when that leaves no name."""
    # A network can name a computer after its address (ip-10-0-0-5), which must not leave this computer, nor a part of it.
    if _ADDRESS.search(unicodedata.normalize("NFKD", name)):
        return ""
    plain = unicodedata.normalize("NFKD", name.split(".", 1)[0]).encode("ascii", "ignore").decode("ascii")
    label = re.sub(r"[^A-Za-z0-9_. -]", "", plain).strip("_. -")[:32].rstrip("_. -")
    return label if re.search("[A-Za-z]", label) else ""


def validate_topic(value: str) -> str:
    """Accept an empty setting or exactly one HTTPS topic, preserving its case."""
    if value == "":
        return ""
    match = _ENDPOINT.fullmatch(value) if isinstance(value, str) else None
    if not match or not _valid_host(match[1]) or not 1 <= int(match[2] or 443) <= 65535:
        raise ValueError("expected an HTTPS ntfy URL with one topic (1-64 letters, digits, underscores or hyphens)")
    return value
