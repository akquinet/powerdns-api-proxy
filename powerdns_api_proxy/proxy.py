import os
from contextlib import asynccontextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Literal

from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Request,
    Response,
)
from fastapi.openapi.docs import (
    get_swagger_ui_html,
    get_swagger_ui_oauth2_redirect_html,
)
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from prometheus_fastapi_instrumentator import Instrumentator, metrics
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.body_limit import RequestBodyLimitMiddleware

from powerdns_api_proxy.config import (
    check_pdns_config_allowed,
    check_pdns_search_allowed,
    check_pdns_statistics_allowed,
    check_pdns_tsigkeys_allowed,
    check_pdns_zone_admin,
    check_pdns_zone_allowed,
    dependency_check_token_defined,
    dependency_metrics_proxy_enabled,
    enforce_zone_attrs,
    ensure_rrsets_request_allowed,
    get_environment_for_token,
    get_only_pdns_zones_allowed,
    load_config,
)
from powerdns_api_proxy.exceptions import (
    InvalidPathParameterException,
    RessourceNotAllowedException,
    SearchNotAllowedException,
    ServerNotFoundException,
    UpstreamException,
    ZoneAdminNotAllowedException,
    ZoneNotAllowedException,
    ZoneReadOnlyException,
)
from powerdns_api_proxy.logging import logger
from powerdns_api_proxy.metrics import http_requests_total_environment
from powerdns_api_proxy.middleware import MAX_REQUEST_BODY_SIZE, AuditMiddleware
from powerdns_api_proxy.models import (
    ProxyConfigEnvironment,
    ProxyConfigZone,
    ResponseAllowed,
    ResponseZoneAllowed,
)
from powerdns_api_proxy.pdns import PDNSConnector, handle_pdns_response
from powerdns_api_proxy.utils import check_path_param_safe

if os.getenv("SENTRY_DSN"):
    import sentry_sdk
    from sentry_sdk.integrations.aiohttp import AioHttpIntegration
    from sentry_sdk.integrations.fastapi import FastApiIntegration

    sentry_sdk.init(
        traces_sample_rate=float(os.getenv("SENTRY_TRACES_SAMPLE_RATE") or 0.1),
        environment=os.getenv("ENVIRONMENT") or "DEV",
        integrations=[FastApiIntegration(), AioHttpIntegration()],
    )

# load config to verify it is valid
config = load_config()

pdns = PDNSConnector(
    config.pdns_api_url, config.pdns_api_token, config.pdns_api_verify_ssl
)


@asynccontextmanager
async def _startup(app: FastAPI):
    yield


OPENAPI_URL = "/openapi.json"
SWAGGER_UI_URL = "/static/swagger-ui"
SWAGGER_UI_OAUTH2_REDIRECT_URL = "/docs/oauth2-redirect"
SWAGGER_UI_DIR = Path(__file__).parent / "static" / "swagger-ui"

openapi_url: str | None = OPENAPI_URL if config.api_docs_enabled else None
app = FastAPI(
    title="PowerDNS API Proxy",
    version="0.1.0",
    lifespan=_startup,
    docs_url=None,
    redoc_url=None,
    openapi_url=openapi_url,
    swagger_ui_oauth2_redirect_url=SWAGGER_UI_OAUTH2_REDIRECT_URL,
)

if config.api_docs_enabled:
    app.mount(
        SWAGGER_UI_URL,
        StaticFiles(directory=SWAGGER_UI_DIR),
        name="swagger-ui",
    )

    @app.get("/docs", include_in_schema=False)
    async def swagger_ui():
        return get_swagger_ui_html(
            openapi_url=OPENAPI_URL,
            title=f"{app.title} - Swagger UI",
            swagger_js_url=f"{SWAGGER_UI_URL}/swagger-ui-bundle.js",
            swagger_css_url=f"{SWAGGER_UI_URL}/swagger-ui.css",
            swagger_favicon_url=f"{SWAGGER_UI_URL}/favicon-32x32.png",
            oauth2_redirect_url=SWAGGER_UI_OAUTH2_REDIRECT_URL,
        )

    @app.get(SWAGGER_UI_OAUTH2_REDIRECT_URL, include_in_schema=False)
    async def swagger_ui_redirect():
        return get_swagger_ui_oauth2_redirect_html()
else:
    logger.info("Disabling API docs")


# Order matters: add_middleware() inserts at the start of the stack, so the
# body limit is added first and stays inside the audit middleware. The audit
# middleware then sees (and logs) the 413 it returns for oversized bodies.
app.add_middleware(RequestBodyLimitMiddleware, max_body_size=MAX_REQUEST_BODY_SIZE)
app.add_middleware(AuditMiddleware)

if config.metrics_enabled:
    instrumentator = Instrumentator(
        should_group_status_codes=False,
    )
    logger.info("Enabling metrics")
    instrumentator.add(metrics.default())
    instrumentator.add(http_requests_total_environment())
    instrumentator.instrument(app)

    if config.metrics_require_auth:
        logger.info("Enabling metrics authentication")
        instrumentator.expose(
            app, dependencies=[Depends(dependency_metrics_proxy_enabled)]
        )
    else:
        instrumentator.expose(app)
else:
    logger.info("Metrics are disabled")


# Patching HTTPException to be compatible with PowerDNS API errors
# https://doc.powerdns.com/authoritative/http-api/index.html#errors
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request, exc):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)


def dependency_path_params_safe(request: Request):
    """
    Rejects path parameters that would change the upstream URL.

    Path parameters are formatted into the upstream URL as is, so the value
    that was checked against the environment must be the value PowerDNS sees.
    PowerDNS only knows the server "localhost".
    """
    for name, value in request.path_params.items():
        if not check_path_param_safe(str(value)):
            logger.warning(f"Rejected path parameter {name}: {value!r}")
            raise InvalidPathParameterException(name)
    server_id = request.path_params.get("server_id")
    if server_id is not None and server_id != "localhost":
        raise ServerNotFoundException()


router_proxy = APIRouter(
    prefix="/info",
    tags=["Information"],
    dependencies=[Depends(dependency_check_token_defined)],
)
router_health = APIRouter(
    prefix="/health",
    tags=["Information"],
)
router_pdns = APIRouter(
    prefix="/api/v1",
    tags=["PowerDNS Ressources"],
    dependencies=[
        Depends(dependency_check_token_defined),
        Depends(dependency_path_params_safe),
    ],
)


async def resolve_zone_entry(
    environment: ProxyConfigEnvironment, server_id: str, zone_id: str
) -> ProxyConfigZone | None:
    """Resolve the zone entry that governs a single zone, or None.

    Returns None when no entry matches the name or the upstream attributes, so
    callers decide how to treat an unmatched zone. Errors from the upstream
    lookup (for example a 404 for an unknown zone) are propagated.

    The zone id is validated before it is interpolated into the upstream URL,
    so a caller cannot make the proxy request a different PowerDNS resource.
    """
    if not check_path_param_safe(zone_id):
        raise InvalidPathParameterException("zone_id")
    named, attr_only = environment.get_zone_candidates(zone_id)
    if not named and not attr_only:
        return None
    if named and not named[0].has_attribute_filter:
        return named[0]
    resp = await pdns.get(
        f"/api/v1/servers/{server_id}/zones/{zone_id}",
        params={"rrsets": "false"},
    )
    pdns_response = await handle_pdns_response(resp)
    pdns_response.raise_for_error()
    if not isinstance(pdns_response.data, dict):
        logger.error(f"We expected powerdns to return json: {pdns_response.data}")
        raise UpstreamException()
    return environment.get_zone_entry(zone_id, pdns_response.data)


async def enforce_zone_attr_filters(
    environment: ProxyConfigEnvironment, server_id: str, zone_id: str
) -> ProxyConfigZone:
    """Resolve and enforce the zone entry for a single zone.

    Returns the selected zone entry. Entries that match by name are preferred.
    Attribute filters require the upstream zone, so it is fetched once when the
    first matching entry carries a filter or when no named entry matches.
    Raises ZoneNotAllowedException when no entry matches.

    Callers skip this check for reads in global_read_only environments
    (see get_zone_metadata).
    """
    env_zone = await resolve_zone_entry(environment, server_id, zone_id)
    if env_zone is None:
        logger.info(f"Zone {zone_id} not allowed for environment {environment.name}")
        raise ZoneNotAllowedException()
    return env_zone


async def enforce_cryptokeys_access(
    environment: ProxyConfigEnvironment, server_id: str, zone_id: str
) -> None:
    """Enforce attribute filters and the cryptokeys permission for a zone."""
    if environment.global_cryptokeys:
        return
    zone = await enforce_zone_attr_filters(environment, server_id, zone_id)
    if not zone.cryptokeys:
        logger.info(f"CryptoKeys not allowed for environment {environment.name}")
        raise ZoneNotAllowedException()


@app.head("/", include_in_schema=False)
@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def hello():
    if config.index_enabled:
        return config.index_html
    else:
        return HTMLResponse(status_code=404)


@router_health.get("", status_code=HTTPStatus.OK)
async def health():
    """Liveness probe. Does not call upstream and requires no authentication."""
    return {"status": "ok"}


@router_health.get(
    "/pdns",
    status_code=HTTPStatus.OK,
    dependencies=[Depends(dependency_check_token_defined)],
)
async def health_upstream_pdns_api(response: Response):
    """Checks connection to Upstream PowerDNS API."""
    logger.info("Checking upstream pdns api health")
    req = await pdns.get("/api/v1/servers")
    response.status_code = req.status
    data = {"details": "Upstream PowerDNS API seems to work :)"}
    if req.status != 200:
        data = {"details": "Something is wrong :(. Please help me!"}
        response.status_code = 500
    return data


@router_proxy.get(
    "/allowed",
    response_model=ResponseAllowed,
)
async def get_allowed_ressources(X_API_Key: str = Header()):
    """Retrieve allowed requests for the given token."""
    logger.info("Checking allowed ressources for given api key")
    environment = get_environment_for_token(config, X_API_Key)
    return ResponseAllowed(zones=environment.zones)


@router_proxy.get(
    "/zone-allowed",
    response_model=ResponseZoneAllowed,
)
async def get_zone_allowed(zone: str, X_API_Key: str = Header()):
    """
    Check if the given zone is allowed for the given token.
    Also returns the zone config that allows the zone.

    In global_read_only environments every zone is readable, so the answer is
    based on configuration only. Otherwise, when the matching entry filters by
    `kind`, `account` or `catalog`, the zone is fetched from PowerDNS to check
    those attributes.
    """
    logger.debug("Checking if zone is allowed for given api key")
    environment = get_environment_for_token(config, X_API_Key)
    if environment.global_read_only:
        named, attr_only = environment.get_zone_candidates(zone)
        zone_config = None
        if named:
            zone_config = named[0]
        elif attr_only:
            zone_config = attr_only[0]
        return ResponseZoneAllowed(zone=zone, allowed=True, config=zone_config)
    try:
        zone_config = await resolve_zone_entry(environment, "localhost", zone)
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        zone_config = None
    return ResponseZoneAllowed(
        zone=zone, allowed=zone_config is not None, config=zone_config
    )


@app.get("/api", dependencies=[Depends(dependency_check_token_defined)])
async def api_root():
    """Returns the version and a info that this is a proxy."""
    return [
        {
            "url": "/api/v1",
            "version": 1,
            "compatibility": "PowerDNS API Proxy, PowerDNS API v1",
        }
    ]


@router_pdns.get("/servers")
async def get_servers():
    """
    Retrieve a list of servers which can be used.

    <https://doc.powerdns.com/authoritative/http-api/server.html>
    """
    req = await pdns.get("/api/v1/servers")
    pdns_response = await handle_pdns_response(req)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get("/servers/{server_id}")
async def get_server(server_id: str):
    """
    Retrieve a specific server.

    <https://doc.powerdns.com/authoritative/http-api/server.html>
    """
    resp = await pdns.get(f"/api/v1/servers/{server_id}")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get(
    "/servers/{server_id}/config",
)
async def get_configuration(server_id: str, X_API_Key: str = Header()):
    """
    Retrieve a list of configuration items for the server.

    Requires global_config permission.
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_config_allowed(environment):
        raise RessourceNotAllowedException()

    resp = await pdns.get(f"/api/v1/servers/{server_id}/config")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get(
    "/servers/{server_id}/config/{config_setting_name}",
)
async def get_configuration_setting(
    server_id: str, config_setting_name: str, X_API_Key: str = Header()
):
    """
    Retrieve a single configuration setting.

    Requires global_config permission.
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_config_allowed(environment):
        raise RessourceNotAllowedException()

    resp = await pdns.get(f"/api/v1/servers/{server_id}/config/{config_setting_name}")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get(
    "/servers/{server_id}/statistics",
)
async def get_statistics(server_id: str, X_API_Key: str = Header()):
    """
    Retrieve a list of statistics about the server.

    Requires global_statistics permission.

    <https://doc.powerdns.com/authoritative/http-api/statistics.html#get--servers-server_id-statistics>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_statistics_allowed(environment):
        raise RessourceNotAllowedException()

    resp = await pdns.get(f"/api/v1/servers/{server_id}/statistics")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get(
    "/servers/{server_id}/zones",
)
async def get_zones(
    request: Request,
    server_id: str,
    X_API_Key: str = Header(),
):
    """
    Retrieve a list of zones that exist and belong to this account.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#get--servers-server_id-zones>
    """
    environment = get_environment_for_token(config, X_API_Key)
    resp = await pdns.get(
        f"/api/v1/servers/{server_id}/zones", dict(request.query_params)
    )
    pdns_response = await handle_pdns_response(resp)

    status_code = pdns_response.raise_for_error()

    if isinstance(pdns_response.data, list):
        filtered_data = get_only_pdns_zones_allowed(environment, pdns_response.data)
        return JSONResponse(content=filtered_data, status_code=status_code)
    else:
        logger.error(
            f"We expected powerdns to return json, it returned a string: {pdns_response.data}"
        )
        raise UpstreamException()


@router_pdns.post("/servers/{server_id}/zones")
async def create_zone(request: Request, server_id: str, X_API_Key: str = Header()):
    """
    Create a new zone.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#post--servers-server_id-zones>
    """
    payload = await request.json()
    logger.info(f'Zone creation request data: "{payload}"')
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_zone_allowed(environment, payload["name"]):
        raise ZoneNotAllowedException()
    if not check_pdns_zone_admin(environment, payload["name"]):
        raise ZoneAdminNotAllowedException()
    zone = environment.get_zone_entry(payload["name"])
    if zone is not None:
        enforce_zone_attrs(zone, payload)
    resp = await pdns.post(f"/api/v1/servers/{server_id}/zones", payload)
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()

    # POST typically returns 201 Created
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get(
    "/servers/{server_id}/zones/{zone_id}",
)
async def get_zone_metadata(
    request: Request,
    server_id: str,
    zone_id: str,
    X_API_Key: str = Header(),
):
    """
    Retrieve zone metadata.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#get--servers-server_id-zones-zone_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not environment.global_read_only:
        await enforce_zone_attr_filters(environment, server_id, zone_id)
    resp = await pdns.get(
        f"/api/v1/servers/{server_id}/zones/{zone_id}",
        params=dict(request.query_params),
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.put("/servers/{server_id}/zones/{zone_id}")
async def update_zone_metadata(
    request: Request,
    server_id: str,
    zone_id: str,
    X_API_Key: str = Header(),
):
    """
    Update zone metadata.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#put--servers-server_id-zones-zone_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    zone = await enforce_zone_attr_filters(environment, server_id, zone_id)
    if not zone.admin:
        raise ZoneAdminNotAllowedException()
    payload = await request.json()
    enforce_zone_attrs(zone, payload)
    resp = await pdns.put(
        f"/api/v1/servers/{server_id}/zones/{zone_id}", payload=payload
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()

    if status_code == HTTPStatus.NO_CONTENT:
        return Response(status_code=HTTPStatus.NO_CONTENT)

    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.patch("/servers/{server_id}/zones/{zone_id}")
async def update_zone_rrset(
    request: Request,
    server_id: str,
    zone_id: str,
    X_API_Key: str = Header(),
):
    """
    Update RRSets of a zone.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#patch--servers-server_id-zones-zone_id>
    """
    logger.debug(f"Update RRSet request for {zone_id}")
    environment = get_environment_for_token(config, X_API_Key)
    zone = await enforce_zone_attr_filters(environment, server_id, zone_id)
    ensure_rrsets_request_allowed(zone, await request.json())
    resp = await pdns.patch(
        f"/api/v1/servers/{server_id}/zones/{zone_id}",
        payload=await request.json(),
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()

    if status_code == HTTPStatus.NO_CONTENT:
        return Response(status_code=HTTPStatus.NO_CONTENT)

    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.delete("/servers/{server_id}/zones/{zone_id}")
async def delete_zone(server_id: str, zone_id: str, X_API_Key: str = Header()):
    """
    Delete a zone immediately.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#delete--servers-server_id-zones-zone_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    zone = await enforce_zone_attr_filters(environment, server_id, zone_id)
    if not zone.admin:
        raise ZoneNotAllowedException()
    resp = await pdns.delete(f"/api/v1/servers/{server_id}/zones/{zone_id}")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()

    # DELETE operations often return 204 No Content
    if status_code == HTTPStatus.NO_CONTENT:
        return Response(status_code=HTTPStatus.NO_CONTENT)

    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.put("/servers/{server_id}/zones/{zone_id}/notify")
async def zone_notification(server_id: str, zone_id: str, X_API_Key: str = Header()):
    """
    Queue a zone for notification to replicas.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#put--servers-server_id-zones-zone_id-notify>
    """
    environment = get_environment_for_token(config, X_API_Key)
    zone = await enforce_zone_attr_filters(environment, server_id, zone_id)
    if zone.read_only:
        logger.info(f"Zone {zone_id} is read only for environment {environment.name}")
        raise ZoneReadOnlyException()
    resp = await pdns.put(f"/api/v1/servers/{server_id}/zones/{zone_id}/notify")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()

    # PUT operations often return 204 No Content
    if status_code == HTTPStatus.NO_CONTENT:
        return Response(status_code=HTTPStatus.NO_CONTENT)

    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.put("/servers/{server_id}/zones/{zone_id}/rectify")
async def zone_rectification(
    response: Response, server_id: str, zone_id: str, X_API_Key: str = Header()
):
    """
    Rectify the zone data.

    <https://doc.powerdns.com/authoritative/http-api/zone.html#put--servers-server_id-zones-zone_id-rectify>
    """
    environment = get_environment_for_token(config, X_API_Key)
    zone = await enforce_zone_attr_filters(environment, server_id, zone_id)
    if zone.read_only:
        logger.info(f"Zone {zone_id} is read only for environment {environment.name}")
        raise ZoneReadOnlyException()
    resp = await pdns.put(f"/api/v1/servers/{server_id}/zones/{zone_id}/rectify")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()

    # PUT operations often return 204 No Content
    if status_code == HTTPStatus.NO_CONTENT:
        return Response(status_code=HTTPStatus.NO_CONTENT)

    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get("/servers/{server_id}/search-data")
async def search_data(
    server_id: str,
    q: str,
    max: int | None = None,
    object_type: Literal["all", "zone", "record", "comment"] = "all",
    X_API_Key: str = Header(),
):
    """
    Search the data inside PowerDNS

    Search the data inside PowerDNS for search_term
    and return at most max_results.
    This includes zones, records and comments.

    The * character can be used in search_term as a wildcard character
    and the ? character can be used as a wildcard for a single character.

    <https://doc.powerdns.com/authoritative/http-api/search.html>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_search_allowed(environment, q, object_type):
        logger.info(
            f'Search "{q}" with object_type "{object_type}" is not allowed '
            f"for environment {environment.name}"
        )
        raise SearchNotAllowedException()

    search_params: dict[str, str | int] = {"q": q, "object_type": object_type}
    if max is not None:
        search_params["max"] = max
    resp = await pdns.get(
        f"/api/v1/servers/{server_id}/search-data", params=search_params
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get("/servers/{server_id}/zones/{zone_id}/cryptokeys")
async def list_cryptokeys(server_id: str, zone_id: str, X_API_Key: str = Header()):
    """
    Get all CryptoKeys for a zone, except the private key.

    <https://doc.powerdns.com/authoritative/http-api/cryptokey.html#get--servers-server_id-zones-zone_id-cryptokeys>
    """
    environment = get_environment_for_token(config, X_API_Key)
    await enforce_cryptokeys_access(environment, server_id, zone_id)
    resp = await pdns.get(f"/api/v1/servers/{server_id}/zones/{zone_id}/cryptokeys")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.post("/servers/{server_id}/zones/{zone_id}/cryptokeys")
async def create_cryptokey(
    request: Request, server_id: str, zone_id: str, X_API_Key: str = Header()
):
    """
    Creates a Cryptokey.

    This method adds a new key to a zone.

    <https://doc.powerdns.com/authoritative/http-api/cryptokey.html#post--servers-server_id-zones-zone_id-cryptokeys>
    """
    environment = get_environment_for_token(config, X_API_Key)
    await enforce_cryptokeys_access(environment, server_id, zone_id)
    resp = await pdns.post(
        f"/api/v1/servers/{server_id}/zones/{zone_id}/cryptokeys",
        payload=await request.json(),
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get("/servers/{server_id}/zones/{zone_id}/cryptokeys/{cryptokey_id}")
async def fetch_cryptokey(
    server_id: str, zone_id: str, cryptokey_id: str, X_API_Key: str = Header()
):
    """
    Returns all data about the CryptoKey, including the private key.

    <https://doc.powerdns.com/authoritative/http-api/cryptokey.html#get--servers-server_id-zones-zone_id-cryptokeys-cryptokey_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    await enforce_cryptokeys_access(environment, server_id, zone_id)
    resp = await pdns.get(
        f"/api/v1/servers/{server_id}/zones/{zone_id}/cryptokeys/{cryptokey_id}"
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.put("/servers/{server_id}/zones/{zone_id}/cryptokeys/{cryptokey_id}")
async def update_cryptokey(
    request: Request,
    server_id: str,
    zone_id: str,
    cryptokey_id: str,
    X_API_Key: str = Header(),
):
    """
    This method (de)activates a key from zone_name specified by cryptokey_id.

    <https://doc.powerdns.com/authoritative/http-api/cryptokey.html#put--servers-server_id-zones-zone_id-cryptokeys-cryptokey_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    await enforce_cryptokeys_access(environment, server_id, zone_id)
    resp = await pdns.put(
        f"/api/v1/servers/{server_id}/zones/{zone_id}/cryptokeys/{cryptokey_id}",
        payload=await request.json(),
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.delete("/servers/{server_id}/zones/{zone_id}/cryptokeys/{cryptokey_id}")
async def delete_cryptokey(
    server_id: str, zone_id: str, cryptokey_id: str, X_API_Key: str = Header()
):
    """
    This method deletes a key specified by cryptokey_id.

    <https://doc.powerdns.com/authoritative/http-api/cryptokey.html#delete--servers-server_id-zones-zone_id-cryptokeys-cryptokey_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    await enforce_cryptokeys_access(environment, server_id, zone_id)
    resp = await pdns.delete(
        f"/api/v1/servers/{server_id}/zones/{zone_id}/cryptokeys/{cryptokey_id}"
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get("/servers/{server_id}/tsigkeys")
async def list_tsigkeys(server_id: str, X_API_Key: str = Header()):
    """
    Get all TSIGKeys on the server, except the actual key.

    <https://doc.powerdns.com/authoritative/http-api/tsigkey.html#get--servers-server_id-tsigkeys>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_tsigkeys_allowed(environment):
        logger.info(f"TSIGKeys not allowed for environment {environment.name}")
        raise ZoneNotAllowedException()
    resp = await pdns.get(f"/api/v1/servers/{server_id}/tsigkeys")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.get("/servers/{server_id}/tsigkeys/{tsigkey_id}")
async def fetch_tsigkey(server_id: str, tsigkey_id: str, X_API_Key: str = Header()):
    """
    Get a specific TSIGKeys on the server, including the actual key.

    <https://doc.powerdns.com/authoritative/http-api/tsigkey.html#get--servers-server_id-tsigkeys-tsigkey_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_tsigkeys_allowed(environment):
        logger.info(f"TSIGKeys not allowed for environment {environment.name}")
        raise ZoneNotAllowedException()
    resp = await pdns.get(f"/api/v1/servers/{server_id}/tsigkeys/{tsigkey_id}")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.post("/servers/{server_id}/tsigkeys")
async def create_tsigkey(request: Request, server_id: str, X_API_Key: str = Header()):
    """
    Add a TSIG key.

    This methods add a new TSIGKey. The actual key can be generated by the server or
    be provided by the client.

    <https://doc.powerdns.com/authoritative/http-api/tsigkey.html#post--servers-server_id-tsigkeys>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_tsigkeys_allowed(environment):
        logger.info(f"TSIGKeys not allowed for environment {environment.name}")
        raise ZoneNotAllowedException()
    resp = await pdns.post(
        f"/api/v1/servers/{server_id}/tsigkeys", payload=await request.json()
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.put("/servers/{server_id}/tsigkeys/{tsigkey_id}")
async def update_tsigkey(
    request: Request,
    server_id: str,
    tsigkey_id: str,
    X_API_Key: str = Header(),
):
    """
    The TSIGKey at tsigkey_id can be changed in multiple ways:

    * Changing the Name, this will remove the key with tsigkey_id after adding.
    * Changing the Algorithm
    * Changing the Key

    Only the relevant fields have to be provided in the request body.

    <https://doc.powerdns.com/authoritative/http-api/tsigkey.html#put--servers-server_id-tsigkeys-tsigkey_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_tsigkeys_allowed(environment):
        logger.info(f"TSIGKeys not allowed for environment {environment.name}")
        raise ZoneNotAllowedException()
    resp = await pdns.put(
        f"/api/v1/servers/{server_id}/tsigkeys/{tsigkey_id}",
        payload=await request.json(),
    )
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


@router_pdns.delete("/servers/{server_id}/tsigkeys/{tsigkey_id}")
async def delete_tsigkey(server_id: str, tsigkey_id: str, X_API_Key: str = Header()):
    """
    Delete the TSIGKey with tsigkey_id.

    <https://doc.powerdns.com/authoritative/http-api/tsigkey.html#delete--servers-server_id-tsigkeys-tsigkey_id>
    """
    environment = get_environment_for_token(config, X_API_Key)
    if not check_pdns_tsigkeys_allowed(environment):
        logger.info(f"TSIGKeys not allowed for environment {environment.name}")
        raise ZoneNotAllowedException()
    resp = await pdns.delete(f"/api/v1/servers/{server_id}/tsigkeys/{tsigkey_id}")
    pdns_response = await handle_pdns_response(resp)
    status_code = pdns_response.raise_for_error()
    return JSONResponse(content=pdns_response.data, status_code=status_code)


app.include_router(router_proxy)
app.include_router(router_pdns)
app.include_router(router_health)
