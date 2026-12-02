"""Proxmox VE API client wrapper around proxmoxer."""

from __future__ import annotations

import warnings
from typing import Any

import requests
import urllib3
from proxmoxer import ProxmoxAPI
from proxmoxer.core import ResourceException

from .config import ConnectionConfig
from .errors import PveApiError
from .formatting import redact_value


class PveClient:
    """Thin ergonomic wrapper over proxmoxer.ProxmoxAPI."""

    def __init__(self, config: ConnectionConfig, *, api: Any | None = None) -> None:
        self.config = config
        if config.verify_ssl is False:
            warnings.filterwarnings(
                "ignore", category=urllib3.exceptions.InsecureRequestWarning
            )
            urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

        if api is not None:
            self.api = api
        else:
            self.api = ProxmoxAPI(
                config.host,
                port=config.port,
                user=config.user,
                token_name=config.token_name,
                token_value=config.token_value,
                verify_ssl=config.verify_ssl,
                timeout=config.http_timeout,
                backend="https",
            )

    def normalize_path(self, path: str) -> str:
        clean = path.strip()
        for prefix in ("/api2/json/", "api2/json/"):
            if clean.startswith(prefix):
                clean = clean[len(prefix) :]
                break
        return clean.strip("/")

    def request(
        self,
        method: str,
        path: str,
        params: dict[str, Any] | None = None,
    ) -> Any:
        """Execute a GET/POST/PUT/DELETE request against a PVE API path."""
        verb = method.strip().upper()
        clean_path = self.normalize_path(path)
        resource = self.api(clean_path) if clean_path else self.api
        kwargs = dict(params or {})

        try:
            if verb == "GET":
                return resource.get(**kwargs)
            if verb == "POST":
                return resource.post(**kwargs)
            if verb == "PUT":
                return resource.put(**kwargs)
            if verb == "DELETE":
                return resource.delete(**kwargs)
            raise PveApiError(f"Unsupported HTTP method: {verb}")
        except PveApiError:
            raise
        except ResourceException as exc:
            status_code = getattr(exc, "status_code", None)
            content = getattr(exc, "content", None)
            errors = getattr(exc, "errors", None)
            msg = redact_value(str(exc), self.config.secrets)
            detail: dict[str, Any] = {}
            if content:
                detail["content"] = redact_value(content, self.config.secrets)
            if errors:
                detail["errors"] = redact_value(errors, self.config.secrets)
            raise PveApiError(
                f"PVE API {verb} /{clean_path} failed: {msg}",
                status_code=status_code,
                detail=detail or None,
            ) from exc
        except requests.exceptions.SSLError as exc:
            msg = redact_value(str(exc), self.config.secrets)
            raise PveApiError(
                f"TLS verification failed for {self.config.host}:{self.config.port}: {msg}",
                detail={"tls_mode": self.config.tls_mode},
            ) from exc
        except requests.exceptions.RequestException as exc:
            msg = redact_value(str(exc), self.config.secrets)
            raise PveApiError(
                f"Network error calling PVE API {verb} /{clean_path}: {msg}"
            ) from exc

    def get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("GET", path, params)

    def post(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("POST", path, params)

    def put(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("PUT", path, params)

    def delete(self, path: str, params: dict[str, Any] | None = None) -> Any:
        return self.request("DELETE", path, params)
