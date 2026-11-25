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
_ORIGIN_FORMAT = re.compile(r"https://(?:[A-Za-z0-9.-]+|\[[0-9a-fA-F:]+\])(?::[0-9]+)?")


def runtime_directory() -> Path:
    root = os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share"
    return Path(root) / "3dsmax-mcp" / "web"


def _installation_id() -> str | None:
    if os.name != "nt":
        return None
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\3dsmax-mcp",
            access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
        ) as key:
            value, kind = winreg.QueryValueEx(key, "InstallId")
    except FileNotFoundError:
        return None
    if kind != winreg.REG_SZ or not re.fullmatch(r"[0-9a-fA-F]{32}", value):
        raise ValueError("Invalid web installation ID in the Windows registry")
    return value.lower()


def auth_database() -> Path:
    install_id = _installation_id()
    filename = f"auth-{install_id}.sqlite3" if install_id else "auth.sqlite3"
    return runtime_directory() / filename


def _normalize_origin(value: str) -> str:
    if not _ORIGIN_FORMAT.fullmatch(value):
        raise ValueError("allowed_origins entries must be HTTPS origins without paths or wildcards")
    origin = urlsplit(value)
    host = origin.hostname or ""
    if ":" in host:
        host = f"[{ipaddress.IPv6Address(host).compressed}]"
    elif not all(_DNS_LABEL.fullmatch(label) for label in host.rstrip(".").split(".")):
        raise ValueError("allowed_origins contains an invalid HTTPS hostname")
    port = origin.port
    if port == 0:
        raise ValueError("allowed_origins requires a nonzero port")
    return f"https://{host}" if port in (None, 443) else f"https://{host}:{port}"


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
        _normalize_origin(origin.strip()) for origin in entries.split(",") if origin.strip()
    ))
