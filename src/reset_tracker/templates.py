from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime

import httpx
from jinja2 import StrictUndefined
from jinja2.sandbox import SandboxedEnvironment

from .models import ResetEvent, parse_timestamp

PRESETS = {
    "generic_json": "Normalized event and detection timestamp as JSON",
    "discord": "Discord rich embed with source attribution and mentions disabled",
}


@dataclass(frozen=True)
class WebhookConfig:
    id: str
    url: str
    preset: str = "generic_json"
    method: str = "POST"
    headers: dict[str, str] | None = None
    body_format: str = "json"
    body_template: str | None = None


class RenderError(Exception):
    pass


@dataclass(frozen=True)
class RenderedRequest:
    method: str
    url: str
    headers: dict[str, str]
    body: bytes


_environment = SandboxedEnvironment(undefined=StrictUndefined, autoescape=False)
_environment.globals.clear()

_BUILTIN_TEMPLATES = {
    "discord": """
{
  "embeds": [
    {
      "title": {{ {
        "forecast": "🔄 Codex reset forecast",
        "confirmed": "✅ Codex reset confirmed",
        "banked": "🎟️ Codex banked reset"
      }.get(event.kind, "Codex reset " ~ event.kind) | tojson }},
      "url": {{ event.url | tojson }},
      "description": {{ event.summary | limit_utf16(4096) | tojson }},
      "color": 5793266,
      "fields": [
        {
          "name": {{ ("Source" if event.kind == "banked" else "Announcement") | tojson }},
          "value": {{ event.url | limit_utf16(500) | tojson }}
        },
        {
          "name": "Data",
          "value": {{ event.source_url | limit_utf16(250) | tojson }}
        },
        {
          "name": "Announced at",
          "value": {{ event.announced_at | discord_time | tojson }}
        }
        {% if event.probability is not none %},
        {
          "name": "Signal probability",
          "value": {{ ("%g%%" | format(event.probability)) | tojson }},
          "inline": true
        }
        {% endif %}
        {% if event.window_label %},
        {
          "name": "Forecast window",
          "value": {{ event.window_label | limit_utf16(500) | tojson }}
        }
        {% endif %}
        {% if event.expected_at is not none %},
        {
          "name": "Expected by",
          "value": {{ event.expected_at | discord_time | tojson }}
        }
        {% endif %}
        {% if event.effective_at is not none %},
        {
          "name": "Reset effective at",
          "value": {{ event.effective_at | discord_time | tojson }}
        }
        {% endif %}
        {% if event.banked_state is not none %},
        {
          "name": "Banked reset status",
          "value": {{ event.banked_state | tojson }}
        }
        {% endif %}
        {% if event.banked_source is not none %},
        {
          "name": "Reported by",
          "value": {{ (
            "Tracker monitoring accounts" if event.banked_source == "observed"
            else event.banked_source | limit_utf16(150)
          ) | tojson }}
        }
        {% endif %}
      ]
    }
  ],
  "allowed_mentions": {"parse": []}
}
""",
    "generic_json": """
{"event": {{ event | tojson }}, "detected_at": {{ detected_at | tojson }}}
""",
}


def _limit(value: str, units: int) -> str:
    # Count UTF-16 units, including two units for astral Unicode characters.
    return value.encode("utf-16-le")[: units * 2].decode("utf-16-le", errors="ignore")


def _display_time(value: str) -> str:
    """Legacy plain-text filter for custom templates."""
    return datetime.fromisoformat(value).strftime("%Y-%m-%d %H:%M:%S")


def _discord_time(value: str) -> str:
    return f"<t:{int(parse_timestamp(value).timestamp())}:f>"


_environment.filters["discord_time"] = _discord_time
_environment.filters["limit_utf16"] = _limit
_environment.filters["display_time"] = _display_time


def render_request(webhook: WebhookConfig, event: ResetEvent, detected_at: str) -> RenderedRequest:
    context = event.to_dict()
    try:
        template = webhook.body_template
        if template is None:
            # Keep cadence estimates available to existing custom templates only.
            context.pop("probability_24h", None)
            context.pop("probability_48h", None)
            template = _BUILTIN_TEMPLATES.get(webhook.preset, "")
        rendered = _environment.from_string(template).render(
            event=context, detected_at=detected_at, timezone="UTC"
        )
    except Exception as exc:
        # Template expressions can raise Python exceptions outside Jinja's hierarchy.
        raise RenderError("webhook body could not be rendered") from exc

    headers = httpx.Headers(webhook.headers or {})
    url = webhook.url
    try:
        if webhook.body_format == "text":
            headers.setdefault("Content-Type", "text/plain; charset=utf-8")
            return RenderedRequest(webhook.method, url, dict(headers), rendered.encode("utf-8"))
        payload = json.loads(rendered)
        if not isinstance(payload, dict):
            raise ValueError("webhook body must render to a JSON object")
        if webhook.preset == "discord":
            url = str(httpx.URL(url).copy_set_param("wait", "true"))
            payload.setdefault("allowed_mentions", {"parse": []})
        headers.setdefault("Content-Type", "application/json")
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return RenderedRequest(webhook.method, url, dict(headers), body)
    except (ValueError, TypeError, RecursionError, OverflowError) as exc:
        raise RenderError("webhook body could not be rendered") from exc
