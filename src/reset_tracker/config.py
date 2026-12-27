import math
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .diagnostics import remember_secret, remember_webhook
from .models import http_url, sample_event
from .providers import PROVIDERS
from .templates import PRESETS, RenderError, WebhookConfig, render_request


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Settings:
    user_agent: str
    database_path: Path
    webhooks: tuple[WebhookConfig, ...]
    providers: tuple[str, ...] = ("codex_reset",)
    interval_seconds: int = 600
    request_timeout_seconds: float = 20
    confirmation_dedup_window_seconds: int = 1800
    confirmation_interval_seconds: int = 120


def _expand(value: str) -> str:
    def replace(match: re.Match) -> str:
        name = match.group(1)
        if name not in os.environ:
            raise ConfigError(f"missing environment variable: {name}")
        value = os.environ[name]
        remember_secret(value)
        return value

    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", replace, value)


def _string(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{field} must be a nonempty string")
    return value


def _keys(value: dict, allowed: set[str], context: str) -> None:
    if value.keys() - allowed:
        raise ConfigError(f"unknown field in {context}")


def _headers(headers: object) -> dict[str, str]:
    if not isinstance(headers, dict):
        raise ConfigError("webhook.headers must be a string table")
    expanded_headers = {}
    for key, value in headers.items():
        if not re.fullmatch(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+", key):
            raise ConfigError("invalid webhook header name")
        value = _expand(_string(value, "webhook header"))
        if any(ord(char) < 32 or ord(char) > 126 for char in value):
            raise ConfigError("webhook header must contain printable ASCII")
        expanded_headers[key] = value
    return expanded_headers


def _timezone(value: object) -> str:
    name = _expand(_string(value, "timezone"))
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError, OSError) as exc:
        raise ConfigError("timezone must be a valid IANA name such as Asia/Shanghai") from exc
    return name


def _webhook(entry: object, directory: Path, default_timezone: str) -> WebhookConfig:
    if not isinstance(entry, dict):
        raise ConfigError("each webhook must be a TOML table")
    _keys(
        entry,
        {
            "id",
            "url",
            "preset",
            "method",
            "headers",
            "body_format",
            "body_template",
            "template_file",
            "timezone",
        },
        "webhook",
    )
    webhook_id = _string(entry.get("id"), "webhook.id")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", webhook_id):
        raise ConfigError("webhook.id must use 1-100 letters, digits, underscores or hyphens")
    try:
        url = http_url(_expand(_string(entry.get("url"), "webhook.url")))
    except ValueError as exc:
        raise ConfigError(f"invalid URL for webhook {webhook_id}") from exc
    preset = entry.get("preset", "generic_json")
    if not isinstance(preset, str) or preset not in {*PRESETS, "custom"}:
        raise ConfigError("webhook preset must be generic_json, discord or custom")
    method = _string(entry.get("method", "POST"), "webhook.method").upper()
    if not re.fullmatch(r"[A-Z]+", method) or (preset == "discord" and method != "POST"):
        raise ConfigError("invalid webhook method (Discord requires POST)")
    headers = entry.get("headers", {})
    expanded_headers = _headers(headers)
    body_format = entry.get("body_format", "json")
    if body_format not in ("json", "text") or (preset != "custom" and body_format != "json"):
        raise ConfigError("body_format must be json or text; presets require json")
    template = entry.get("body_template")
    template_file = entry.get("template_file")
    if template is not None and template_file is not None:
        raise ConfigError("choose exactly one body_template/template_file")
    if template_file is not None:
        template_path = Path(_expand(_string(template_file, "template_file")))
        template = (directory / template_path).read_text(encoding="utf-8")
    elif template is not None:
        template = _string(template, "body_template")
    elif preset == "custom":
        raise ConfigError("custom webhook requires a body_template/template_file")
    webhook = WebhookConfig(
        id=webhook_id,
        url=url,
        preset=preset,
        method=method,
        headers=expanded_headers,
        body_format=body_format,
        body_template=template,
        timezone=_timezone(entry["timezone"]) if "timezone" in entry else default_timezone,
    )
    remember_webhook(webhook.url, webhook.headers)
    try:
        render_request(webhook, sample_event(), "2026-01-01T12:00:00.000000Z")
    except RenderError as exc:
        raise ConfigError(f"invalid template for webhook {webhook_id}") from exc
    return webhook


def load_config(path: str | Path) -> Settings:
    path = Path(path).resolve()
    try:
        with path.open("rb") as config_file:
            data = tomllib.load(config_file)
        _keys(
            data,
            {
                "user_agent",
                "database_path",
                "providers",
                "interval_seconds",
                "confirmation_interval_seconds",
                "request_timeout_seconds",
                "confirmation_dedup_window_seconds",
                "timezone",
                "webhooks",
            },
            "configuration",
        )
        user_agent = _expand(_string(data.get("user_agent"), "user_agent"))
        if (
            not re.match(r"^[^\s/]+/[^\s]+ ", user_agent)
            or not re.search(r"\(\+(?:https?://[^\s)]+|mailto:[^\s@)]+@[^\s@)]+)\)", user_agent)
            or any(ord(char) < 32 or ord(char) > 126 for char in user_agent)
        ):
            raise ConfigError(
                "user_agent must identify project/version and a (+URL or +mailto:email)"
            )
        interval = data.get("interval_seconds", Settings.interval_seconds)
        if type(interval) is not int or interval < 60:
            raise ConfigError("interval_seconds must be an integer of at least 60")
        confirmation_interval = data.get(
            "confirmation_interval_seconds", Settings.confirmation_interval_seconds
        )
        if type(confirmation_interval) is not int or confirmation_interval < 60:
            raise ConfigError("confirmation_interval_seconds must be an integer of at least 60")
        timeout = data.get("request_timeout_seconds", Settings.request_timeout_seconds)
        if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout <= 0:
            raise ConfigError("request_timeout_seconds must be a positive finite number")
        dedup_window = data.get(
            "confirmation_dedup_window_seconds", Settings.confirmation_dedup_window_seconds
        )
        if type(dedup_window) is not int or dedup_window < 0:
            raise ConfigError("confirmation_dedup_window_seconds must be a nonnegative integer")
        providers = data.get("providers", list(Settings.providers))
        if (
            not isinstance(providers, list)
            or not providers
            or any(not isinstance(item, str) or item not in PROVIDERS for item in providers)
            or len(set(providers)) != len(providers)
        ):
            raise ConfigError("providers must be a nonempty list of unique registered provider IDs")
        database = Path(
            _expand(
                _string(data.get("database_path", "data/reset-tracker.sqlite3"), "database_path")
            )
        )
        if not database.is_absolute():
            database = path.parent / database
        default_timezone = _timezone(data.get("timezone", WebhookConfig.timezone))
        entries = data.get("webhooks")
        if not isinstance(entries, list) or not entries:
            raise ConfigError("configure at least one webhook")
        webhooks = []
        for entry in entries:
            webhook = _webhook(entry, path.parent, default_timezone)
            if any(existing.id == webhook.id for existing in webhooks):
                raise ConfigError("webhook IDs must be unique")
            webhooks.append(webhook)
        return Settings(
            user_agent=user_agent,
            database_path=database,
            webhooks=tuple(webhooks),
            providers=tuple(providers),
            interval_seconds=interval,
            confirmation_interval_seconds=confirmation_interval,
            request_timeout_seconds=float(timeout),
            confirmation_dedup_window_seconds=dedup_window,
        )
    except ConfigError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        # Do not echo TOML values, URLs, credentials or template contents.
        raise ConfigError("could not read or parse configuration/template files") from exc
