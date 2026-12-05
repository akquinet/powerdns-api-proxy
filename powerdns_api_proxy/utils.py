import re
from urllib.parse import unquote

SENSITIVE_PATH_SEGMENTS = {"cryptokeys", "tsigkeys"}


def is_sensitive_path(path: str) -> bool:
    """Checks if path points at a cryptokey or tsigkey endpoint.

    Matches on path segments rather than substrings, so a zone named
    e.g. "tsigkeys.example.com" is not mistaken for the /tsigkeys endpoint.
    """
    return any(segment in SENSITIVE_PATH_SEGMENTS for segment in path.split("/"))


# Path parameters are forwarded into the upstream URL by string formatting, so
# only characters that the HTTP client cannot reinterpret may be passed on.
# Anything outside this allowlist would be reinterpreted as a query, fragment,
# path separator or percent-escape, and the request would hit a different
# resource than the one the permission check was made for.
#
# Besides the raw characters PowerDNS allows in zone/key names, PowerDNS encodes
# any other byte of a zone id as "=XX" (uppercase hex, see apiZoneIdToName /
# apiNameToId in ws-api.cc), so those escapes have to be accepted as well. The
# \w is unicode-aware, so IDN names (utf-8 or punycode) and wildcard zones pass.
SAFE_PATH_PARAM_PATTERN = re.compile(r"(?:[\w.*-]|=[0-9A-F]{2})+\Z")


def check_path_param_safe(value: str) -> bool:
    """Checks that a path parameter can be forwarded to PowerDNS as is."""
    if value in ("", ".", ".."):
        return False
    return SAFE_PATH_PARAM_PATTERN.fullmatch(value) is not None


def decode_zone_id(zone_id: str) -> str:
    """Decodes the PowerDNS "=XX" escapes of a zone id into the name it denotes.

    PowerDNS's apiZoneIdToName (ws-api.cc) turns "=XX" (uppercase hex) into the
    raw byte, so "example=2Ecom" and "example.com" address the same zone
    upstream but are different strings to a raw-string matcher. Permission
    checks must run on the name PowerDNS sees, otherwise an encoded id can slip
    past a restrictive named entry and fall through to a broader one.

    Mapping "=" to "%" and reusing urllib's percent-decoder gives the same
    bytes and the same UTF-8 handling. Callers must have validated the id with
    check_path_param_safe first, so every "=" is followed by two hex digits.
    Undecodable bytes become U+FFFD, which never matches a configured name.
    """
    return unquote(zone_id.replace("=", "%"))


def check_subzone(zone: str, main_zone: str) -> bool:
    """Checks if `zone` is a subzone of `main_zone` (or equal to it)."""
    zone = zone.rstrip(".")
    main_zone = main_zone.rstrip(".")
    return zone == main_zone or zone.endswith("." + main_zone)


def check_zone_in_regex(zone: str, regex: str) -> bool:
    """Checks if zone fully matches regex"""
    return re.fullmatch(regex, zone.rstrip(".")) is not None


def check_record_in_regex(record: str, regex: str) -> bool:
    """Checks if record fully matches regex"""
    return re.fullmatch(regex, record.rstrip(".")) is not None


def check_zones_equal(zone1: str, zone2: str) -> bool:
    """Checks if zones equal with or without trailing dot"""
    return zone1.rstrip(".") == zone2.rstrip(".")
