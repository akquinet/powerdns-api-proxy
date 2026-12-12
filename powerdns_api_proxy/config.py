import hashlib
import os
from functools import lru_cache
from pathlib import Path
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from yaml import safe_load

from powerdns_api_proxy.exceptions import (
    MetricsNotAllowedException,
    NotAuthorizedException,
    ZoneAttributeNotAllowedException,
)
from powerdns_api_proxy.logging import logger
from powerdns_api_proxy.models import (
    RRSET,
    ProxyConfig,
    ProxyConfigEnvironment,
    ProxyConfigZone,
    RRSETRequest,
)
from powerdns_api_proxy.utils import (
    check_record_in_regex,
    check_subzone,
    check_zones_equal,
)


@lru_cache(maxsize=1)
def load_config(path: Path | None = None) -> ProxyConfig:
    logger.info("Loading config")
    if not path:
        env_path = os.getenv("PROXY_CONFIG_PATH")
        if not env_path:
            raise ValueError("Could not get proxy config path")
        path = Path(env_path)
    with open(path) as f:
        data = safe_load(f)

    config = ProxyConfig(**data)

    return config


def token_defined(config: ProxyConfig, token: str) -> bool:
    sha512 = hashlib.sha512()
    sha512.update(token.encode())
    token_digest = sha512.digest().hex()

    if token_digest in config.token_env_map:
        logger.info(
            f'Authenticated environment "{config.token_env_map[token_digest].name}"'
        )
        return True
    return False


def check_token_defined(config: ProxyConfig, token: str):
    if not token_defined(config, token):
        raise NotAuthorizedException()


def dependency_check_token_defined(
    request: Request,
    X_API_Key: str | None = Header(default=None, description="API Key for the proxy."),
):
    if X_API_Key is None:
        raise NotAuthorizedException()
    check_token_defined(load_config(), X_API_Key)
    # Authoritative success signal for the failed authentication rate limiter.
    request.state.token_authenticated = True


security = HTTPBasic()


def dependency_metrics_proxy_enabled(
    credentials: Annotated[HTTPBasicCredentials, Depends(security)],
):
    username = credentials.username
    password = credentials.password

    try:
        environment = get_environment_for_token(load_config(), password)
        if not environment.name == username:
            raise NotAuthorizedException()
        if not environment.metrics_proxy:
            raise MetricsNotAllowedException()
    except ValueError:
        raise NotAuthorizedException()


def get_environment_for_token(
    config: ProxyConfig, token: str
) -> ProxyConfigEnvironment:
    """
    Returns:
        ProxyConfigEnvironment: The environment for the given token.
    Raises:
        ValueError: If no environment is found for the given token.
    """
    sha512 = hashlib.sha512()
    sha512.update(token.encode())
    token_digest = sha512.digest().hex()

    if token_digest in config.token_env_map:
        return config.token_env_map[token_digest]

    raise ValueError("Could not find a environment for the given token")


def get_only_pdns_zones_allowed(
    environment: ProxyConfigEnvironment, pdns_zones: list[dict]
) -> list[dict]:
    filtered = []
    if environment.global_read_only:
        return pdns_zones

    for zone in pdns_zones:
        if environment.get_zone_entry(zone["name"], zone) is not None:
            filtered.append(zone)
    return filtered


def check_pdns_zone_allowed(environment: ProxyConfigEnvironment, zone: str) -> bool:
    """Returns True if zone is allowed in the environment"""
    return environment.global_read_only or (
        environment.get_zone_entry(zone) is not None
    )


def check_pdns_zone_admin(environment: ProxyConfigEnvironment, zone: str) -> bool:
    entry = environment.get_zone_entry(zone)
    return entry is not None and entry.admin


def enforce_zone_attrs(zone: ProxyConfigZone, payload: dict) -> None:
    """Force the zone attributes that the environment fixes on the payload.

    `kind`, `account` and `catalog` are forwarded to PowerDNS by the create and
    update handlers. If the matching zone entry pins one of them, the client
    value is replaced by the configured value so the zone always lands in the
    context the environment is allowed to manage.

    `Slave` zones make PowerDNS run AXFR against the configured `masters`, so
    they are only accepted when the zone entry names them.
    """
    for attr in ("kind", "account", "catalog"):
        configured = getattr(zone, attr)
        if configured:
            payload[attr] = configured

    if str(payload.get("kind", "Native")).lower() == "slave":
        if not zone.masters:
            raise ZoneAttributeNotAllowedException(
                "Slave zones require 'masters' in the configuration"
            )
        payload["masters"] = zone.masters


def check_pdns_search_allowed(
    environment: ProxyConfigEnvironment, query: str, object_type: str
) -> bool:
    return bool(environment.global_search)


def check_rrset_allowed(zone: ProxyConfigZone, rrset: RRSET) -> bool:
    if zone.read_only:
        return False

    if zone.all_records:
        return True

    if (
        not zone.regex
        and not check_zones_equal(rrset["name"], zone.name)
        and not check_subzone(rrset["name"], zone.name)
    ):
        logger.debug("RRSET not allowed, because zone does not match")
        return False

    for record in zone.records:
        if check_zones_equal(rrset["name"], record):
            return True

    for regex in zone.regex_records:
        if check_record_in_regex(rrset["name"], regex):
            return True

    return bool(check_acme_record_allowed(zone, rrset))


def check_acme_record_allowed(zone: ProxyConfigZone, rrset: RRSET) -> bool:
    if zone.all_records:
        logger.debug("ACME challenge allowed, because all records are allowed")
        return True

    if not zone.services.acme:
        logger.info("Service ACME is not activated")
        return False

    for record in zone.records:
        if check_zones_equal(f"_acme-challenge.{record}", rrset["name"]):
            logger.info(f"ACME challenge for record {record} is allowed")
            return True

    return False


def check_pdns_tsigkeys_allowed(environment: ProxyConfigEnvironment) -> bool:
    return bool(environment.global_tsigkeys)


def check_pdns_config_allowed(environment: ProxyConfigEnvironment) -> bool:
    return environment.global_config


def check_pdns_statistics_allowed(environment: ProxyConfigEnvironment) -> bool:
    return environment.global_statistics


def ensure_rrsets_request_allowed(zone: ProxyConfigZone, request: RRSETRequest) -> bool:
    """Raises HTTPException if RRSET is not allowed"""
    if zone.read_only:
        logger.info("RRSET update not allowed with read only token")
        raise HTTPException(403, "RRSET update not allowed with read only token")
    for rrset in request["rrsets"]:
        if not check_rrset_allowed(zone, rrset):
            logger.info(f"RRSET {rrset['name']} not allowed in zone {zone.name}")
            raise HTTPException(403, f"RRSET {rrset['name']} not allowed")
        logger.info(f"RRSET {rrset['name']} allowed")
    return True
