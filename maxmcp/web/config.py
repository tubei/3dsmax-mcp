"""Configuration for the browser-facing service."""

from __future__ import annotations

import configparser
import ipaddress
import os
import re
from pathlib import Path
from urllib.parse import urlsplit


HOST = "127.0.0.1"
DEFAULT_PORT = 9765
_TEMPLATE = Path(__file__).resolve().parents[1] / "assets" / "mcp_config.ini"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_ORIGIN_FORMAT = re.compile(r"https?://(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?")


def runtime_directory() -> Path:
    root = os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share"
    return Path(root) / "3dsmax-mcp" / "web"


def _loopback_host(host: str) -> bool:
    if host in ("localhost", "[::1]"):
        return True
    try:
        return ipaddress.IPv4Address(host).is_loopback
    except ipaddress.AddressValueError:
        return False


def normalize_origin(value: str) -> str:
    if not _ORIGIN_FORMAT.fullmatch(value):
        raise ValueError("allowed_origins entries must be HTTP or HTTPS origins without paths or wildcards")
    origin = urlsplit(value)
    host = origin.hostname or ""
    if ":" in host:
        host = f"[{ipaddress.IPv6Address(host).compressed}]"
    elif not all(_DNS_LABEL.fullmatch(label) for label in host.rstrip(".").split(".")):
        raise ValueError("allowed_origins contains an invalid hostname")
    if origin.scheme == "http" and not _loopback_host(host):
        raise ValueError("HTTP origins in allowed_origins must use a loopback address or localhost")
    port = origin.port
    if port == 0:
        raise ValueError("allowed_origins requires a nonzero port")
    default_port = 80 if origin.scheme == "http" else 443
    authority = host if port in (None, default_port) else f"{host}:{port}"
    return f"{origin.scheme}://{authority}"


def _read_config(config: Path | None, template: Path) -> configparser.ConfigParser:
    config = config if config is not None else runtime_directory().parent / "mcp_config.ini"
    parser = configparser.ConfigParser(interpolation=None)
    for path in (template, config):
        try:
            with path.open(encoding="utf-8") as stream:
                parser.read_file(stream, source=str(path))
        except FileNotFoundError:
            continue
        except configparser.Error as exc:
            raise ValueError(f"Cannot parse {path.name}: {exc}") from exc
    return parser


def load_port(config: Path | None = None, template: Path = _TEMPLATE) -> int:
    value = _read_config(config, template).get("web", "port", fallback=str(DEFAULT_PORT))
    if not re.fullmatch(r"[0-9]{1,5}", value) or not 1 <= int(value) <= 65535:
        raise ValueError("[web] port must be an integer from 1 to 65535")
    return int(value)


def load_origins(config: Path | None = None, template: Path = _TEMPLATE) -> tuple[str, ...]:
    parser = _read_config(config, template)
    entries = parser.get("web", "allowed_origins", fallback="")
    return tuple(dict.fromkeys(
        normalize_origin(origin.strip()) for origin in entries.split(",") if origin.strip()
    ))
