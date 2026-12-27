"""
Safe, read-only HTTP method discovery for the Control Center.

Discovery strategy (strictly non-destructive — never sends POST/PUT/PATCH/DELETE):
1. OpenAPI / Swagger specification parsing (explicit ``spec_url`` or common
   same-origin spec paths such as ``/openapi.json``, ``/swagger.json``, ``/v2/api-docs``).
2. Read-only HTTP ``OPTIONS`` request with strict RFC ``Allow`` header parsing.
3. Honest ``unavailable`` fallback when neither source yields reliable methods.

Never infers method support from URL patterns alone, and never fabricates methods.
"""

from __future__ import annotations

import re
import urllib.parse
from datetime import UTC, datetime
from typing import Any

import httpx

from self_healing_api.utils.masking import SecretMasker

VALID_HTTP_METHODS: tuple[str, ...] = (
    "GET",
    "POST",
    "PUT",
    "PATCH",
    "DELETE",
    "HEAD",
    "OPTIONS",
)
_VALID_METHOD_SET = frozenset(VALID_HTTP_METHODS)
_COMMON_SPEC_PATHS: tuple[str, ...] = (
    "/openapi.json",
    "/swagger.json",
    "/v2/api-docs",
    "/demo/openapi.json",
)
_masker = SecretMasker()


def _iso_now() -> str:
    return datetime.now(UTC).astimezone().isoformat(timespec="milliseconds")


def parse_allow_header(header_value: str | None) -> list[str]:
    """
    Parse an RFC HTTP ``Allow`` header into unique, normalized valid method tokens.

    Rejects unknown/invalid method tokens and preserves canonical method order.
    """
    if not header_value or not isinstance(header_value, str):
        return []

    seen: set[str] = set()
    for raw_token in header_value.split(","):
        token = raw_token.strip().upper()
        if token in _VALID_METHOD_SET:
            seen.add(token)

    return [m for m in VALID_HTTP_METHODS if m in seen]


def _normalize_path(path: str) -> str:
    cleaned = path.strip() or "/"
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if len(cleaned) > 1:
        cleaned = cleaned.rstrip("/")
    return cleaned


def _extract_spec_base_path(spec: dict[str, Any]) -> str:
    # Swagger 2.0 basePath
    base_path = spec.get("basePath")
    if isinstance(base_path, str) and base_path.strip():
        return _normalize_path(base_path)

    # OpenAPI 3.x servers[0].url
    servers = spec.get("servers")
    if isinstance(servers, list) and servers and isinstance(servers[0], dict):
        server_url = servers[0].get("url")
        if isinstance(server_url, str) and server_url.strip():
            parsed = urllib.parse.urlparse(server_url)
            if parsed.path and parsed.path != "/":
                return _normalize_path(parsed.path)
    return ""


def _path_matches_template(target_path: str, spec_path: str) -> bool:
    """Return True if ``target_path`` matches an OpenAPI path template (e.g. ``/users/{id}``)."""
    norm_target = _normalize_path(target_path)
    norm_spec = _normalize_path(spec_path)
    if norm_target == norm_spec:
        return True
    if "{" not in norm_spec or "}" not in norm_spec:
        return False

    escaped_parts: list[str] = []
    pos = 0
    for match in re.finditer(r"\{[^{}]+\}", norm_spec):
        escaped_parts.append(re.escape(norm_spec[pos : match.start()]))
        escaped_parts.append(r"[^/]+")
        pos = match.end()
    escaped_parts.append(re.escape(norm_spec[pos:]))
    pattern = "^" + "".join(escaped_parts) + "$"
    return re.match(pattern, norm_target) is not None


def extract_methods_from_openapi(
    spec: dict[str, Any], target_path: str
) -> tuple[list[str], str | None]:
    """
    Extract documented HTTP methods for ``target_path`` from an OpenAPI / Swagger dict.

    Returns ``(methods, matched_spec_path)``. Returns ``([], None)`` when no matching
    path is documented or the specification structure is invalid.
    """
    if not isinstance(spec, dict):
        return [], None
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return [], None

    # Validate it looks like OpenAPI 3.x or Swagger 2.0
    is_openapi = isinstance(spec.get("openapi"), str)
    is_swagger = isinstance(spec.get("swagger"), str)
    if not (is_openapi or is_swagger):
        return [], None

    base_path = _extract_spec_base_path(spec)
    candidates = [_normalize_path(target_path)]
    if base_path and candidates[0].startswith(base_path):
        stripped = candidates[0][len(base_path) :] or "/"
        candidates.append(_normalize_path(stripped))

    # Prefer exact matches before template matches
    exact_match: tuple[list[str], str] | None = None
    template_match: tuple[list[str], str] | None = None

    for raw_spec_path, operations in paths.items():
        if not isinstance(raw_spec_path, str) or not isinstance(operations, dict):
            continue
        norm_spec_path = _normalize_path(raw_spec_path)
        methods_found: set[str] = set()
        for key in operations:
            if isinstance(key, str):
                upper_key = key.strip().upper()
                if upper_key in _VALID_METHOD_SET:
                    methods_found.add(upper_key)
        if not methods_found:
            continue
        ordered = [m for m in VALID_HTTP_METHODS if m in methods_found]

        if any(c == norm_spec_path for c in candidates):
            exact_match = (ordered, norm_spec_path)
            break
        if template_match is None and any(
            _path_matches_template(c, norm_spec_path) for c in candidates
        ):
            template_match = (ordered, norm_spec_path)

    if exact_match is not None:
        return exact_match
    if template_match is not None:
        return template_match
    return [], None


def _is_valid_http_url(url: str) -> bool:
    parsed = urllib.parse.urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _fetch_openapi_methods(
    client: httpx.Client,
    target_url: str,
    spec_url: str | None,
) -> tuple[list[str], str | None, str | None, str | None]:
    """
    Attempt read-only OpenAPI/Swagger lookup.

    Returns ``(methods, matched_path, used_spec_url, error_note)``.
    """
    parsed = urllib.parse.urlparse(target_url)
    origin = f"{parsed.scheme}://{parsed.netloc}"
    target_path = parsed.path or "/"

    candidate_specs: list[str] = []
    if spec_url and spec_url.strip():
        cleaned = spec_url.strip()
        if not _is_valid_http_url(cleaned):
            return (
                [],
                None,
                None,
                "Invalid OpenAPI specification URL (must be http:// or https://).",
            )
        candidate_specs.append(cleaned)
    else:
        for sp in _COMMON_SPEC_PATHS:
            if sp == "/demo/openapi.json" and not target_path.startswith("/demo/"):
                continue
            candidate_specs.append(f"{origin}{sp}")

    last_error: str | None = None
    for s_url in candidate_specs:
        try:
            resp = client.get(s_url, headers={"Accept": "application/json"})
        except httpx.TimeoutException:
            last_error = f"OpenAPI spec request timed out ({_masker.mask_url(s_url)})"
            continue
        except httpx.RequestError as exc:
            last_error = f"OpenAPI spec network error: {type(exc).__name__}"
            continue

        if resp.status_code != 200:
            if spec_url:
                last_error = f"OpenAPI spec returned HTTP {resp.status_code}"
            continue

        try:
            spec_obj = resp.json()
        except ValueError:
            if spec_url:
                last_error = "OpenAPI spec URL did not return valid JSON."
            continue

        if not isinstance(spec_obj, dict):
            if spec_url:
                last_error = "OpenAPI spec JSON root must be an object."
            continue

        methods, matched = extract_methods_from_openapi(spec_obj, target_path)
        if methods:
            return methods, matched, _masker.mask_url(s_url), None
        if spec_url:
            last_error = (
                f"Endpoint path '{target_path}' was not found in the "
                "provided OpenAPI specification."
            )

    return [], None, None, last_error


def _fetch_options_methods(
    client: httpx.Client, target_url: str
) -> tuple[list[str], str | None, int | None, str | None]:
    """
    Send a read-only OPTIONS request and parse RFC ``Allow`` (preferred) or
    CORS ``Access-Control-Allow-Methods`` (explicitly labeled as CORS policy).

    Returns ``(methods, header_kind, status_code, error_note)`` where
    ``header_kind`` is ``"allow"``, ``"cors"``, or ``None``.
    """
    try:
        resp = client.options(target_url)
    except httpx.TimeoutException:
        return [], None, None, "OPTIONS request timed out."
    except httpx.RequestError as exc:
        return [], None, None, f"OPTIONS request failed ({type(exc).__name__})."

    # Prefer endpoint-specific RFC Allow header
    allow_methods = parse_allow_header(resp.headers.get("allow"))
    if allow_methods:
        return allow_methods, "allow", resp.status_code, None

    # Fallback: check Access-Control-Allow-Methods from plain OPTIONS
    cors_methods = parse_allow_header(resp.headers.get("access-control-allow-methods"))
    if cors_methods:
        return cors_methods, "cors", resp.status_code, None

    # Some servers (e.g. JSONPlaceholder) only return Access-Control-Allow-Methods on preflight
    if resp.status_code not in (401, 403, 405):
        parsed = urllib.parse.urlparse(target_url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        try:
            pre_resp = client.options(
                target_url,
                headers={
                    "Origin": origin,
                    "Access-Control-Request-Method": "GET",
                },
            )
            pre_allow = parse_allow_header(pre_resp.headers.get("allow"))
            if pre_allow:
                return pre_allow, "allow", pre_resp.status_code, None
            pre_cors = parse_allow_header(pre_resp.headers.get("access-control-allow-methods"))
            if pre_cors:
                return pre_cors, "cors", pre_resp.status_code, None
        except httpx.RequestError:
            pass

    if resp.status_code in (401, 403):
        return (
            [],
            None,
            resp.status_code,
            f"OPTIONS rejected (HTTP {resp.status_code}; auth may be required).",
        )
    if resp.status_code == 405:
        return [], None, resp.status_code, "Server does not allow OPTIONS (HTTP 405)."
    return (
        [],
        None,
        resp.status_code,
        f"OPTIONS returned HTTP {resp.status_code} without Allow or CORS method headers.",
    )


def detect_http_methods(
    url: str,
    *,
    spec_url: str | None = None,
    timeout_s: float = 3.0,
) -> dict[str, Any]:
    """
    Safely discover supported HTTP methods for ``url``.

    Strictly non-destructive: only sends read-only ``GET`` (for OpenAPI spec JSON)
    and ``OPTIONS`` requests. Never sends ``POST``, ``PUT``, ``PATCH``, or ``DELETE``.
    """
    cleaned_url = (url or "").strip()
    masked_url = _masker.mask_url(cleaned_url)
    detected_at = _iso_now()

    if not _is_valid_http_url(cleaned_url):
        return {
            "url": masked_url,
            "status": "unavailable",
            "methods": [],
            "source": "Detection Unavailable",
            "source_code": "unavailable",
            "matched_path": None,
            "spec_url": None,
            "options_status": None,
            "options_methods": [],
            "warning": None,
            "reason": "URL must be a valid http:// or https:// endpoint.",
            "detected_at": detected_at,
        }

    timeout_cap = max(0.5, min(float(timeout_s), 10.0))
    timeout = httpx.Timeout(
        connect=timeout_cap, read=timeout_cap, write=timeout_cap, pool=timeout_cap
    )

    with httpx.Client(timeout=timeout, follow_redirects=True, verify=True) as client:
        oa_methods, matched_path, used_spec_url, oa_err = _fetch_openapi_methods(
            client, cleaned_url, spec_url
        )
        opt_methods, opt_kind, opt_status, opt_err = _fetch_options_methods(client, cleaned_url)

    if oa_methods:
        warning: str | None = None
        if opt_methods and opt_kind == "allow" and set(opt_methods) != set(oa_methods):
            warning = (
                f"OPTIONS Allow header ({', '.join(opt_methods)}) differs from "
                f"OpenAPI specification ({', '.join(oa_methods)})."
            )
        return {
            "url": masked_url,
            "status": "detected",
            "methods": oa_methods,
            "source": "OpenAPI / Swagger Specification",
            "source_code": "openapi",
            "matched_path": matched_path,
            "spec_url": used_spec_url,
            "options_status": opt_status,
            "options_methods": opt_methods,
            "warning": warning,
            "reason": None,
            "detected_at": detected_at,
        }

    if opt_methods:
        if opt_kind == "cors":
            source = "OPTIONS Response (CORS Policy)"
            source_code = "options_cors"
            warning_parts: list[str] = [
                "From Access-Control-Allow-Methods (CORS policy); "
                "individual endpoints may only support a subset."
            ]
        else:
            source = "OPTIONS Response"
            source_code = "options"
            warning_parts = ["OPTIONS Allow headers may be incomplete for some APIs."]
        if oa_err:
            warning_parts.append(oa_err)
        return {
            "url": masked_url,
            "status": "detected",
            "methods": opt_methods,
            "source": source,
            "source_code": source_code,
            "matched_path": None,
            "spec_url": None,
            "options_status": opt_status,
            "options_methods": opt_methods,
            "warning": " ".join(warning_parts),
            "reason": None,
            "detected_at": detected_at,
        }

    reasons = [r for r in (oa_err, opt_err) if r]
    return {
        "url": masked_url,
        "status": "unavailable",
        "methods": [],
        "source": "Detection Unavailable",
        "source_code": "unavailable",
        "matched_path": None,
        "spec_url": _masker.mask_url(spec_url.strip()) if spec_url and spec_url.strip() else None,
        "options_status": opt_status,
        "options_methods": [],
        "warning": "Supported methods could not be confirmed automatically. Use manual selection.",
        "reason": (
            " | ".join(reasons)
            if reasons
            else "No OpenAPI specification or Allow header available."
        ),
        "detected_at": detected_at,
    }
