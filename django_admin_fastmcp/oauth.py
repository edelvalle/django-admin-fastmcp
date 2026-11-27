"""The authorization server: Django views (SPEC.md section 8).

OAuth 2.1 authorization-code flow with PKCE. The consent page rides the admin
session cookie in the browser. Enforced, not optional: PKCE with S256 only,
exact `redirect_uri` match with loopback addresses allowed for CLI clients,
codes that expire in 60 seconds and burn on first use, and a reused code
revokes the grant it minted.

Registration is open to anyone, as RFC 7591 defines it, so nothing a client
says about itself is trusted. Its name is free text. The only fact that
matters is the address that receives the code, so that address is checked at
registration and again at authorize, and the consent page shows its host.
"""

import base64
import hashlib
import json
import re
import unicodedata
from urllib.parse import urlencode, urlsplit

from django.contrib.auth.views import redirect_to_login
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_deny
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods

from django_admin_fastmcp import conf
from django_admin_fastmcp.models import (
    SCOPE_ADMIN,
    McpAuthorizationCode,
    McpClient,
    McpToken,
    constant_time_compare,
    hash_secret,
    split_wire_token,
)

ALL_SCOPES = (SCOPE_ADMIN,)
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]", "::1")

# Limits on what an anonymous caller can store through `register`.
MAX_REGISTRATION_BYTES = 16 * 1024
MAX_REDIRECT_URIS = 10
# The sizes of the columns McpAuthorizationCode.redirect_uri and McpClient.name.
MAX_REDIRECT_URI_LENGTH = 500
MAX_CLIENT_NAME_LENGTH = 200
DEFAULT_CLIENT_NAME = "MCP client"

_HOST_NAME = re.compile(r"[a-z0-9]([a-z0-9.-]*[a-z0-9])?")
_HOST_IPV6 = re.compile(r"[0-9a-f:.]+")


# -- helpers ---------------------------------------------------------------


def _redirect_uri_problem(uri: str) -> str | None:
    """Why this redirect URI is refused, or None when it is accepted.

    `register` and `authorize` both ask. The second check matters: a client
    registered under older rules, or before ALLOWED_REDIRECT_HOSTS was set,
    must not get a code either.
    """
    if len(uri) > MAX_REDIRECT_URI_LENGTH:
        return f"is longer than {MAX_REDIRECT_URI_LENGTH} characters"
    # Non-ASCII is refused because a host with look-alike letters would show
    # on the consent page as a host the user trusts. urlsplit drops tabs and
    # newlines without a word, so the parsed host could differ from the stored one.
    if not uri.isascii() or any(char <= " " or char in "\\\x7f" for char in uri):
        return "has a space, a control character, a backslash or a non-ASCII character"
    try:
        parts = urlsplit(uri)
        host = parts.hostname or ""
        _ = parts.port  # raises on a port that is not a number
    except ValueError:
        return "is not a valid URI"
    if "#" in uri:
        return "has a fragment"
    if "@" in parts.netloc:
        return "has user information"
    if not (_HOST_NAME.fullmatch(host) or (":" in host and _HOST_IPV6.fullmatch(host))):
        return "has no host, or a host with a wildcard or another character that is not allowed"
    loopback = host in LOOPBACK_HOSTS
    if parts.scheme != "https" and not (parts.scheme == "http" and loopback):
        return "is not https and not a loopback http URI"
    allowed = conf.allowed_redirect_hosts()
    if allowed and not loopback and host not in allowed:
        return "has a host that this server does not allow"
    return None


def _clean_client_name(raw: object) -> str:
    """The client's name for itself, made safe to show and to store.

    Control and format characters go: a right-to-left override or a
    zero-width character can make one name look like another.
    """
    text = "".join(
        char for char in str(raw or "") if not unicodedata.category(char).startswith("C")
    )
    return " ".join(text.split())[:MAX_CLIENT_NAME_LENGTH] or DEFAULT_CLIENT_NAME


def _pkce_matches(challenge: str, verifier: str) -> bool:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    expected = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return constant_time_compare(challenge, expected)


def _token_error(error: str, description: str = "", status: int = 400) -> JsonResponse:
    body = {"error": error}
    if description:
        body["error_description"] = description
    return JsonResponse(body, status=status)


def _staff_or_login(request: HttpRequest) -> HttpResponse | None:
    """Return a redirect or denial for the browser, or None when staff."""
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path(), login_url=reverse("admin:login"))
    if not (request.user.is_active and request.user.is_staff):
        return HttpResponseForbidden("A staff account is required to authorize MCP clients.")
    return None


# -- endpoints --------------------------------------------------------------


@require_http_methods(["GET"])
def metadata(request: HttpRequest) -> JsonResponse:
    """Authorization server metadata (RFC 8414)."""
    issuer = request.build_absolute_uri("/").rstrip("/")
    absolute = request.build_absolute_uri
    return JsonResponse(
        {
            "issuer": issuer,
            "authorization_endpoint": absolute(reverse("django_admin_fastmcp:authorize")),
            "token_endpoint": absolute(reverse("django_admin_fastmcp:token")),
            "registration_endpoint": absolute(reverse("django_admin_fastmcp:register")),
            "revocation_endpoint": absolute(reverse("django_admin_fastmcp:revoke")),
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256"],
            "token_endpoint_auth_methods_supported": ["none"],
            "scopes_supported": list(ALL_SCOPES),
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
def register(request: HttpRequest) -> JsonResponse:
    """Dynamic client registration (RFC 7591). Public clients only, PKCE."""
    too_large = _token_error(
        "invalid_client_metadata",
        f"request body over {MAX_REGISTRATION_BYTES // 1024} KiB",
        status=413,
    )
    # The header first, so a large body is refused before it is read.
    declared_length = request.META.get("CONTENT_LENGTH") or "0"
    if not declared_length.isdigit() or int(declared_length) > MAX_REGISTRATION_BYTES:
        return too_large
    body = request.body
    if len(body) > MAX_REGISTRATION_BYTES:
        return too_large
    try:
        payload = json.loads(body or b"{}")
    except (ValueError, RecursionError):
        return _token_error("invalid_client_metadata", "request body is not JSON")
    if not isinstance(payload, dict):
        return _token_error("invalid_client_metadata", "request body is not a JSON object")

    redirect_uris = payload.get("redirect_uris") or []
    if not isinstance(redirect_uris, list) or not redirect_uris:
        return _token_error("invalid_redirect_uri", "redirect_uris is required")
    if len(redirect_uris) > MAX_REDIRECT_URIS:
        return _token_error("invalid_redirect_uri", f"more than {MAX_REDIRECT_URIS} redirect_uris")
    for uri in redirect_uris:
        if not isinstance(uri, str):
            return _token_error("invalid_redirect_uri", "each redirect URI must be a string")
        problem = _redirect_uri_problem(uri)
        if problem is not None:
            return _token_error("invalid_redirect_uri", f"{uri[:100]!r} {problem}")

    client = McpClient.objects.create(
        name=_clean_client_name(payload.get("client_name")),
        redirect_uris=redirect_uris,
    )
    return JsonResponse(
        {
            "client_id": client.client_id,
            "client_id_issued_at": int(client.created_at.timestamp()),
            "client_name": client.name,
            "redirect_uris": client.redirect_uris,
            "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
        },
        status=201,
    )


@xframe_options_deny
@require_http_methods(["GET", "POST"])
def authorize(request: HttpRequest) -> HttpResponse:
    """The login-gated consent page.

    GET shows the consent form. POST (with CSRF protection) mints the code
    and redirects back to the client. Errors in client identity or redirect
    URI render locally and never redirect, per OAuth 2.1 security guidance.

    The page must never show in a frame of another site, where a disguised
    click could approve a client. The header is set here, so the protection
    does not depend on the project's middleware.
    """
    denial = _staff_or_login(request)
    if denial is not None:
        return denial

    params = request.POST if request.method == "POST" else request.GET
    client = McpClient.objects.filter(client_id=params.get("client_id", "")).first()
    if client is None:
        return HttpResponseBadRequest("unknown client_id")
    redirect_uri = params.get("redirect_uri", "")
    if redirect_uri not in client.redirect_uris:
        return HttpResponseBadRequest("redirect_uri is not registered for this client")
    problem = _redirect_uri_problem(redirect_uri)
    if problem is not None:
        # The reason only. The URI is the caller's text and is not echoed.
        return HttpResponseBadRequest(f"redirect_uri {problem}")

    state = params.get("state", "")

    def _redirect_error(error: str) -> HttpResponseRedirect:
        query = {"error": error}
        if state:
            query["state"] = state
        return HttpResponseRedirect(f"{redirect_uri}?{urlencode(query)}")

    if params.get("response_type") != "code":
        return _redirect_error("unsupported_response_type")
    code_challenge = params.get("code_challenge", "")
    if not code_challenge or params.get("code_challenge_method") != "S256":
        return _redirect_error("invalid_request")

    # Requested scopes are ignored on purpose: there is only one, and what a
    # grant may do is decided by the user's admin permissions, not by scopes.
    resource = params.get("resource", "")

    if request.method == "GET":
        redirect_parts = urlsplit(redirect_uri)
        return render(
            request,
            "django_admin_fastmcp/authorize.html",
            {
                "client": client,
                # Host and port. The check above refused user information.
                "redirect_host": redirect_parts.netloc.lower(),
                "redirect_uri": redirect_uri,
                "redirect_is_loopback": redirect_parts.hostname in LOOPBACK_HOSTS,
                "redirect_is_listed": redirect_parts.hostname in conf.allowed_redirect_hosts(),
                "params": {
                    "response_type": "code",
                    "client_id": client.client_id,
                    "redirect_uri": redirect_uri,
                    "scope": SCOPE_ADMIN,
                    "state": state,
                    "code_challenge": code_challenge,
                    "code_challenge_method": "S256",
                    "resource": resource,
                },
            },
        )

    if params.get("decision") != "approve":
        return _redirect_error("access_denied")

    code = McpAuthorizationCode.mint(
        client=client,
        user=request.user,
        scopes=[SCOPE_ADMIN],
        redirect_uri=redirect_uri,
        code_challenge=code_challenge,
        resource=resource,
    )
    query = {"code": code}
    if state:
        query["state"] = state
    return HttpResponseRedirect(f"{redirect_uri}?{urlencode(query)}")


@csrf_exempt
@require_http_methods(["POST"])
def token(request: HttpRequest) -> JsonResponse:
    """Code and refresh-token exchange."""
    grant_type = request.POST.get("grant_type", "")
    if grant_type == "authorization_code":
        return _exchange_code(request)
    if grant_type == "refresh_token":
        return _exchange_refresh(request)
    return _token_error("unsupported_grant_type", grant_type or "missing grant_type")


def _exchange_code(request: HttpRequest) -> JsonResponse:
    code = McpAuthorizationCode.find(request.POST.get("code", ""))
    if code is None:
        return _token_error("invalid_grant", "unknown code")
    if code.used_at is not None:
        # A replayed code revokes the grant it minted.
        if code.token is not None:
            code.token.revoke()
        return _token_error("invalid_grant", "code already used")
    if code.expires_at < timezone.now():
        return _token_error("invalid_grant", "code expired")
    if request.POST.get("client_id", "") != code.client.client_id:
        return _token_error("invalid_grant", "client_id mismatch")
    if request.POST.get("redirect_uri", "") != code.redirect_uri:
        return _token_error("invalid_grant", "redirect_uri mismatch")
    verifier = request.POST.get("code_verifier", "")
    if not verifier or not _pkce_matches(code.code_challenge, verifier):
        return _token_error("invalid_grant", "PKCE verification failed")

    grant, access_wire, refresh_wire = McpToken.issue(
        user=code.user,
        client=code.client,
        scopes=code.scopes,
        resource=code.resource,
    )
    code.used_at = timezone.now()
    code.token = grant
    code.save(update_fields=["used_at", "token"])
    return _token_response(grant, access_wire, refresh_wire)


def _exchange_refresh(request: HttpRequest) -> JsonResponse:
    wire = request.POST.get("refresh_token", "")
    parts = split_wire_token(wire)
    if parts is None or parts[0] != "damfr":
        return _token_error("invalid_grant", "malformed refresh token")
    _, prefix, secret = parts
    grant = McpToken.objects.filter(refresh_prefix=prefix).select_related("user").first()
    if grant is None:
        return _token_error("invalid_grant", "unknown refresh token")
    if not constant_time_compare(hash_secret(secret, grant.salt), grant.refresh_hash):
        return _token_error("invalid_grant", "refresh token verification failed")
    if grant.is_revoked or grant.refresh_expires_at < timezone.now():
        return _token_error("invalid_grant", "refresh token expired or revoked")
    if not (grant.user.is_active and grant.user.is_staff):
        return _token_error("invalid_grant", "user is no longer staff")
    if request.POST.get("client_id", "") != grant.client.client_id:
        return _token_error("invalid_grant", "client_id mismatch")

    access_wire, refresh_wire = grant.rotate()
    return _token_response(grant, access_wire, refresh_wire)


def _token_response(grant: McpToken, access_wire: str, refresh_wire: str) -> JsonResponse:
    expires_in = int((grant.access_expires_at - timezone.now()).total_seconds())
    return JsonResponse(
        {
            "access_token": access_wire,
            "token_type": "Bearer",
            "expires_in": max(expires_in, 0),
            "refresh_token": refresh_wire,
            "scope": " ".join(grant.scopes),
        }
    )


@csrf_exempt
@require_http_methods(["POST"])
def revoke(request: HttpRequest) -> HttpResponse:
    """Token revocation (RFC 7009). Always 200, so callers cannot probe."""
    parts = split_wire_token(request.POST.get("token", ""))
    if parts is not None:
        marker, prefix, secret = parts
        field = "access" if marker == "damf" else "refresh"
        grant = McpToken.objects.filter(**{f"{field}_prefix": prefix}).first()
        if grant is not None and constant_time_compare(
            hash_secret(secret, grant.salt), getattr(grant, f"{field}_hash")
        ):
            grant.revoke()
    return HttpResponse(status=200)
