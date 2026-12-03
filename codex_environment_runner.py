#!/usr/bin/env python3
"""Minimal zero-dependency runner for Codex Web application deployment prompts."""

from __future__ import annotations

import argparse
import errno
import json
import os
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.9/3.10 fallback
    tomllib = None


RUNNER_VERSION = "2.1"

DEFAULT_HOST_PORT_START = 19400
DEFAULT_HOST_PORT_END = 19999
DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "AdminPass123!"

DASHSCOPE_DEFAULT_MODEL = "deepseek-v4.1-flash"
DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"
DASHSCOPE_ENV_KEY = "DASHSCOPE_API_KEY"
DASHSCOPE_CODEX_CONFIGS = (
    'model_provider="dashscope"',
    'model_providers.dashscope.name="DashScope"',
    f'model_providers.dashscope.base_url="{DASHSCOPE_BASE_URL}"',
    f'model_providers.dashscope.env_key="{DASHSCOPE_ENV_KEY}"',
    'model_providers.dashscope.wire_api="responses"',
    "model_providers.dashscope.requires_openai_auth=false",
)

MODE_PROMPT_FILES = {
    "pragmatic": "prompts/deploy-pragmatic.md",
    "all-in-one": "prompts/application-environment-all-in-one.md",
    "compose": "prompts/application-environment-compose.md",
}

CORE_PLACEHOLDERS = {
    "APPLICATION": "application",
    "VERSION": "version",
    "SOURCE_REPOSITORY": "source_repository",
    "COMMIT": "commit",
    "IMAGE_NAME": "image_name",
    "HOST_PORT": "host_port",
    "ADMIN_USERNAME": "admin_username",
    "ADMIN_PASSWORD": "admin_password",
}

OPTIONAL_PLACEHOLDERS = {
    "APP_TYPE": "app_type",
    "FRONTEND_REPOSITORY": "frontend_repository",
    "FRONTEND_COMMIT": "frontend_commit",
    "TARGET_PLATFORM": "target_platform",
    "APP_DIR": "app_dir",
    "application": "app_slug",
    "version": "version_slug",
}

ALL_PLACEHOLDERS = {**CORE_PLACEHOLDERS, **OPTIONAL_PLACEHOLDERS}

SENSITIVE_KEY_WORDS = ("key", "token", "secret", "password", "passwd", "auth")
SENSITIVE_KEY_EXEMPT = {"requires_openai_auth", "preferred_auth_method", "env_key"}


class RunnerError(RuntimeError):
    """Raised when the runner cannot prepare or execute a Codex run."""


def local_timestamp() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def resolve_path(value: str | Path, base_dir: Path) -> Path:
    path = Path(value).expanduser()
    return path if path.is_absolute() else (base_dir / path).resolve()


def slugify(value: str, *, allow_dot: bool = False) -> str:
    pattern = r"[^a-z0-9._-]+" if allow_dot else r"[^a-z0-9-]+"
    slug = re.sub(pattern, "-", value.strip().lower()).strip("-._")
    return slug or "app"


def default_target_platform() -> str:
    machine = platform.machine().lower()
    if machine in {"arm64", "aarch64"}:
        return "linux/arm64"
    return "linux/amd64"


def first_int(mapping: Mapping[str, Any], *keys: str) -> int:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            return int(value)
    return 0


def redact_secrets(text: str, secrets: Iterable[str]) -> str:
    if not text:
        return text
    result = text
    candidates: list[str] = []
    for secret in secrets:
        if not secret:
            continue
        candidates.append(secret)
        escaped = json.dumps(secret, ensure_ascii=False)[1:-1]
        if escaped and escaped != secret:
            candidates.append(escaped)
    for item in sorted(set(candidates), key=len, reverse=True):
        result = result.replace(item, "[REDACTED]")
    return result


def redact_codex_config_entry(entry: str) -> str:
    if "=" not in entry:
        return entry
    key, _ = entry.split("=", 1)
    leaf = key.strip().lower().split(".")[-1]
    if leaf not in SENSITIVE_KEY_EXEMPT and any(word in leaf for word in SENSITIVE_KEY_WORDS):
        return f"{key.strip()}=[REDACTED]"
    return entry


@dataclass
class TokenUsage:
    input_tokens: int = 0
    cached_input_tokens: int = 0
    cache_write_input_tokens: int = 0
    output_tokens: int = 0
    reasoning_output_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_mapping(cls, value: Any) -> "TokenUsage | None":
        if not isinstance(value, Mapping):
            return None

        input_details = value.get("input_tokens_details")
        output_details = value.get("output_tokens_details")
        cached = first_int(value, "cached_input_tokens", "cache_read_input_tokens")
        cache_write = first_int(value, "cache_write_input_tokens", "cache_creation_input_tokens")
        reasoning = first_int(value, "reasoning_output_tokens")
        if isinstance(input_details, Mapping):
            cached = cached or first_int(input_details, "cached_tokens", "cache_read_tokens")
            cache_write = cache_write or first_int(
                input_details, "cache_write_tokens", "cache_creation_tokens"
            )
        if isinstance(output_details, Mapping):
            reasoning = reasoning or first_int(output_details, "reasoning_tokens")

        usage = cls(
            input_tokens=first_int(value, "input_tokens", "prompt_tokens"),
            cached_input_tokens=cached,
            cache_write_input_tokens=cache_write,
            output_tokens=first_int(value, "output_tokens", "completion_tokens"),
            reasoning_output_tokens=reasoning,
            total_tokens=first_int(value, "total_tokens"),
        )
        if not any(
            (
                usage.input_tokens,
                usage.cached_input_tokens,
                usage.cache_write_input_tokens,
                usage.output_tokens,
                usage.reasoning_output_tokens,
                usage.total_tokens,
            )
        ):
            return None
        if usage.total_tokens == 0:
            usage.total_tokens = usage.input_tokens + usage.output_tokens
        return usage

    def add(self, other: "TokenUsage") -> None:
        self.input_tokens += other.input_tokens
        self.cached_input_tokens += other.cached_input_tokens
        self.cache_write_input_tokens += other.cache_write_input_tokens
        self.output_tokens += other.output_tokens
        self.reasoning_output_tokens += other.reasoning_output_tokens
        self.total_tokens += other.total_tokens

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_write_input_tokens": self.cache_write_input_tokens,
            "output_tokens": self.output_tokens,
            "reasoning_output_tokens": self.reasoning_output_tokens,
            "total_tokens": self.total_tokens,
        }


@dataclass
class UsageCollector:
    """Handle both current Codex turn events and older token_count events."""

    event_counts: Counter[str] = field(default_factory=Counter)
    turn_usages: list[TokenUsage] = field(default_factory=list)
    latest_total_usage: TokenUsage | None = None
    latest_last_usage: TokenUsage | None = None
    thread_id: str | None = None

    def consume(self, event: Mapping[str, Any]) -> None:
        event_type = event.get("type")
        if isinstance(event_type, str):
            self.event_counts[event_type] += 1
        if event_type == "thread.started":
            thread_id = event.get("thread_id")
            if isinstance(thread_id, str):
                self.thread_id = thread_id

        if event_type in {"turn.completed", "response.completed"}:
            usage = TokenUsage.from_mapping(event.get("usage"))
            if usage is not None:
                self.turn_usages.append(usage)
            return

        if event_type != "event_msg":
            return
        payload = event.get("payload")
        if not isinstance(payload, Mapping) or payload.get("type") != "token_count":
            return
        info = payload.get("info")
        if not isinstance(info, Mapping):
            return
        total = TokenUsage.from_mapping(info.get("total_token_usage"))
        last = TokenUsage.from_mapping(info.get("last_token_usage"))
        if total is not None:
            self.latest_total_usage = total
        if last is not None:
            self.latest_last_usage = last

    def final_usage(self) -> tuple[TokenUsage, str]:
        if self.turn_usages:
            result = TokenUsage()
            for usage in self.turn_usages:
                result.add(usage)
            return result, "turn.completed"
        if self.latest_total_usage is not None:
            return self.latest_total_usage, "event_msg.token_count.total_token_usage"
        if self.latest_last_usage is not None:
            return self.latest_last_usage, "event_msg.token_count.last_token_usage"
        return TokenUsage(), "unavailable"


def extract_main_prompt(template: str) -> str:
    """Extract the fenced block under '## 主提示词' if present; otherwise return template."""
    lines = template.splitlines()
    heading_idx: int | None = None
    for idx, line in enumerate(lines):
        if re.match(r"^\s*##\s*主提示词\s*$", line):
            heading_idx = idx
            break
    if heading_idx is None:
        return template

    fence_marker: str | None = None
    block_start: int | None = None
    for idx in range(heading_idx + 1, len(lines)):
        line = lines[idx]
        if block_start is None:
            if not line.strip():
                continue
            match = re.match(r"^(`{3,})[^\n]*$", line)
            if match:
                fence_marker = match.group(1)
                block_start = idx + 1
                continue
            if line.lstrip().startswith("## "):
                return template
        else:
            if fence_marker is not None and re.match(rf"^{re.escape(fence_marker)}\s*$", line):
                return "\n".join(lines[block_start:idx]).strip() + "\n"
    return template


def render_prompt(template: str, values: Mapping[str, str]) -> str:
    rendered = extract_main_prompt(template)
    resolved_values = dict(values)
    if "application" in resolved_values and "app_slug" not in resolved_values:
        resolved_values["app_slug"] = slugify(resolved_values["application"])
    if "version" in resolved_values and "version_slug" not in resolved_values:
        resolved_values["version_slug"] = slugify(resolved_values["version"], allow_dot=True)
    if "app_dir" not in resolved_values and "app_slug" in resolved_values:
        version_slug = resolved_values.get("version_slug", "default")
        resolved_values["app_dir"] = f"{resolved_values['app_slug']}_{version_slug}"

    for placeholder, value_key in ALL_PLACEHOLDERS.items():
        if value_key in resolved_values and resolved_values[value_key] is not None:
            rendered = rendered.replace(f"[{placeholder}]", str(resolved_values[value_key]))

    known_pattern = "|".join(re.escape(name) for name in ALL_PLACEHOLDERS)
    unresolved = sorted(set(re.findall(rf"\[(?:{known_pattern})\]", rendered)))
    if unresolved:
        raise RunnerError(f"Prompt contains unresolved placeholders: {', '.join(unresolved)}")
    return rendered


def normalize_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def terminate_process(process: subprocess.Popen[str]) -> None:
    if process.poll() is not None:
        return
    if os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGTERM)
            return
        except ProcessLookupError:
            return
    process.terminate()


def _shorten(text: str, limit: int = 100) -> str:
    compact = " ".join(text.split())
    if len(compact) <= limit:
        return compact
    return compact[: limit - 3] + "..."


def format_progress_line(
    event: Mapping[str, Any],
    elapsed_seconds: float,
    collector: UsageCollector,
) -> str | None:
    event_type = event.get("type")
    prefix = f"[codex +{elapsed_seconds:0.1f}s]"

    if event_type == "thread.started":
        thread_id = event.get("thread_id") or "unknown"
        return f"{prefix} thread started ({thread_id})"

    if event_type in {"turn.completed", "response.completed"}:
        usage, _ = collector.final_usage()
        turns = len(collector.turn_usages)
        return (
            f"{prefix} turn #{turns} completed | "
            f"in={usage.input_tokens} cached={usage.cached_input_tokens} "
            f"cache_write={usage.cache_write_input_tokens} "
            f"out={usage.output_tokens} reasoning={usage.reasoning_output_tokens} "
            f"total={usage.total_tokens}"
        )

    if event_type in {"turn.failed", "error"}:
        err = event.get("error") or event.get("message") or event
        if isinstance(err, Mapping):
            err = err.get("message") or json.dumps(err, ensure_ascii=False)
        return f"{prefix} {event_type}: {_shorten(str(err), 140)}"

    if event_type in {"item.started", "item.completed"}:
        item = event.get("item")
        if not isinstance(item, Mapping):
            return None
        item_type = str(item.get("type") or "")
        if item_type == "command_execution":
            cmd = _shorten(str(item.get("command") or ""), 90)
            if event_type == "item.started":
                return f"{prefix} run: {cmd}"
            exit_code = item.get("exit_code")
            return f"{prefix} done (exit={exit_code}): {cmd}"
        if item_type == "mcp_tool_call":
            tool = item.get("tool") or item.get("name") or "mcp"
            server = item.get("server")
            label = f"{server}.{tool}" if server else str(tool)
            status = item.get("status") or ("started" if event_type == "item.started" else "completed")
            return f"{prefix} tool {label} ({status})"
        if item_type == "agent_message" and event_type == "item.completed":
            text = item.get("text") or ""
            if text:
                return f"{prefix} agent: {_shorten(str(text), 110)}"
    return None


def parse_events(
    output: str,
    collector: UsageCollector,
    event_log: Path,
    secrets: Iterable[str] = (),
) -> int:
    sanitized = redact_secrets(output, secrets)
    parsed = 0
    with event_log.open("w", encoding="utf-8") as handle:
        handle.write(sanitized)
    for line in sanitized.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, Mapping):
            collector.consume(event)
            parsed += 1
    return parsed


def _strip_toml_comment(line: str) -> str:
    in_quote: str | None = None
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_quote == '"' and ch == "\\":
            escaped = True
            continue
        if ch in {'"', "'"}:
            if in_quote is None:
                in_quote = ch
            elif in_quote == ch:
                in_quote = None
        elif ch == "#" and in_quote is None:
            return line[:idx]
    return line


def _parse_toml_scalar(raw: str) -> Any:
    value = raw.strip()
    if value == "true":
        return True
    if value == "false":
        return False
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value[1:-1]
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1]
    return value


def load_codex_config_summary(config_path: Path) -> dict[str, Any]:
    """Parse ~/.codex/config.toml safely without ever returning secret values."""
    summary: dict[str, Any] = {
        "exists": config_path.is_file(),
        "path": str(config_path),
        "model": None,
        "model_provider": None,
        "providers": {},
    }
    if not config_path.is_file():
        return summary

    raw_text = config_path.read_text(encoding="utf-8", errors="replace")
    if tomllib is not None:
        try:
            data = tomllib.loads(raw_text)
        except Exception:
            data = {}
        if isinstance(data, Mapping):
            if isinstance(data.get("model"), str):
                summary["model"] = data["model"]
            if isinstance(data.get("model_provider"), str):
                summary["model_provider"] = data["model_provider"]
            providers = data.get("model_providers")
            if isinstance(providers, Mapping):
                for name, cfg in providers.items():
                    if not isinstance(cfg, Mapping):
                        continue
                    has_inline_cred = any(
                        bool(cfg.get(k))
                        for k in ("experimental_bearer_token", "bearer_token", "api_key")
                    )
                    env_key = cfg.get("env_key") if isinstance(cfg.get("env_key"), str) else None
                    summary["providers"][str(name)] = {
                        "name": cfg.get("name") or str(name),
                        "base_url": cfg.get("base_url"),
                        "requires_openai_auth": bool(cfg.get("requires_openai_auth", True)),
                        "has_credentials": bool(
                            has_inline_cred or (env_key and os.environ.get(env_key))
                        ),
                        "env_key": env_key,
                    }
            return summary

    section: str | None = None
    providers_map: dict[str, dict[str, Any]] = {}
    for raw_line in raw_text.splitlines():
        line = _strip_toml_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            if section.startswith("model_providers."):
                pname = section.split(".", 1)[1].strip().strip('"').strip("'")
                providers_map.setdefault(
                    pname,
                    {
                        "name": pname,
                        "base_url": None,
                        "requires_openai_auth": True,
                        "has_credentials": False,
                        "env_key": None,
                    },
                )
            continue
        if "=" not in line:
            continue
        key, raw_val = line.split("=", 1)
        key = key.strip().strip('"').strip("'")
        val = _parse_toml_scalar(raw_val)
        if section is None:
            if key == "model" and isinstance(val, str):
                summary["model"] = val
            elif key == "model_provider" and isinstance(val, str):
                summary["model_provider"] = val
        elif section.startswith("model_providers."):
            pname = section.split(".", 1)[1].strip().strip('"').strip("'")
            pinfo = providers_map[pname]
            if key == "name" and isinstance(val, str):
                pinfo["name"] = val
            elif key == "base_url" and isinstance(val, str):
                pinfo["base_url"] = val
            elif key == "requires_openai_auth" and isinstance(val, bool):
                pinfo["requires_openai_auth"] = val
            elif key == "env_key" and isinstance(val, str):
                pinfo["env_key"] = val
                if os.environ.get(val):
                    pinfo["has_credentials"] = True
            elif key in {"experimental_bearer_token", "bearer_token", "api_key"} and val:
                pinfo["has_credentials"] = True
    summary["providers"] = providers_map
    return summary


class _TrackStoreAction(argparse.Action):
    """Store action that also records which CLI flags were explicitly provided."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: Any,
        option_string: str | None = None,
    ) -> None:
        setattr(namespace, self.dest, values)
        explicit = getattr(namespace, "_explicit_args", None)
        if explicit is None:
            explicit = set()
            setattr(namespace, "_explicit_args", explicit)
        explicit.add(self.dest)


def parse_repository_url(raw_url: str) -> dict[str, str | None]:
    """Parse a Git repository URL and infer application name and optional ref (/tree/<ref>)."""
    cleaned = raw_url.strip()
    if not cleaned:
        return {"source_repository": "", "application": None, "ref": None}

    parsed = urllib.parse.urlsplit(cleaned)
    if parsed.scheme in {"http", "https", "ssh", "git"} and parsed.netloc:
        segments = [seg for seg in parsed.path.split("/") if seg]
        # GitHub / Gitee style: /owner/repo/tree/<ref...>
        if len(segments) >= 4 and segments[2] == "tree":
            owner, repo = segments[0], segments[1]
            clean_repo = repo[:-4] if repo.endswith(".git") else repo
            ref = "/".join(segments[3:])
            return {
                "source_repository": f"{parsed.scheme}://{parsed.netloc}/{owner}/{clean_repo}",
                "application": clean_repo or None,
                "ref": ref or None,
            }
        # GitHub / Gitee style: /owner/repo/commit/<sha>
        if len(segments) >= 4 and segments[2] == "commit":
            owner, repo = segments[0], segments[1]
            clean_repo = repo[:-4] if repo.endswith(".git") else repo
            ref = segments[3]
            return {
                "source_repository": f"{parsed.scheme}://{parsed.netloc}/{owner}/{clean_repo}",
                "application": clean_repo or None,
                "ref": ref or None,
            }
        # GitLab style: /group/.../repo/-/tree/<ref...>
        if "-" in segments:
            dash_idx = segments.index("-")
            if dash_idx >= 2 and dash_idx + 2 < len(segments) and segments[dash_idx + 1] == "tree":
                repo_segments = list(segments[:dash_idx])
                repo = repo_segments[-1]
                clean_repo = repo[:-4] if repo.endswith(".git") else repo
                repo_segments[-1] = clean_repo
                ref = "/".join(segments[dash_idx + 2 :])
                return {
                    "source_repository": f"{parsed.scheme}://{parsed.netloc}/" + "/".join(repo_segments),
                    "application": clean_repo or None,
                    "ref": ref or None,
                }

        # Standard repository URL (strip trailing slashes; infer app from basename without .git)
        base_url = cleaned.rstrip("/")
        if parsed.query or parsed.fragment:
            base_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
        app_name: str | None = None
        if segments:
            repo = segments[-1]
            app_name = (repo[:-4] if repo.endswith(".git") else repo) or None
        return {
            "source_repository": base_url,
            "application": app_name,
            "ref": None,
        }

    # SCP-style git URL (e.g. git@github.com:owner/repo.git) or bare path/name
    base_url = cleaned.rstrip("/")
    path_part = base_url.split(":", 1)[1] if (":" in base_url and "://" not in base_url) else base_url
    segments = [seg for seg in path_part.split("/") if seg]
    app_name = None
    if segments:
        repo = segments[-1]
        app_name = (repo[:-4] if repo.endswith(".git") else repo) or None
    return {
        "source_repository": base_url,
        "application": app_name,
        "ref": None,
    }


def is_port_available(port: int, host: str = "127.0.0.1") -> bool:
    """Return True if TCP port can be bound cleanly without colliding with active listeners."""
    hosts_to_check = ("127.0.0.1", "0.0.0.0") if host == "127.0.0.1" else (host,)
    for bind_host in hosts_to_check:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind((bind_host, port))
        except OSError:
            return False
        finally:
            sock.close()
    if host == "127.0.0.1" and getattr(socket, "has_ipv6", False):
        sock6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        try:
            sock6.bind(("::1", port))
        except OSError as exc:
            if exc.errno in (errno.EADDRINUSE, errno.EACCES):
                return False
        finally:
            sock6.close()
    return True


def find_free_port(
    start: int = DEFAULT_HOST_PORT_START,
    end: int = DEFAULT_HOST_PORT_END,
    host: str = "127.0.0.1",
) -> int:
    """Scan [start, end] upward and return the first free TCP port on host."""
    for port in range(start, end + 1):
        if is_port_available(port, host=host):
            return port
    raise RunnerError(f"No free TCP port available on {host} in range {start}-{end}.")


def compute_billing_tokens(usage: TokenUsage | Mapping[str, Any] | None) -> int:
    """Compute effective uncached billing tokens: max(0, input - cached_input) + output."""
    if usage is None:
        return 0
    if isinstance(usage, TokenUsage):
        input_tokens = usage.input_tokens
        cached = usage.cached_input_tokens
        output_tokens = usage.output_tokens
    else:
        input_tokens = first_int(usage, "input_tokens")
        cached = first_int(usage, "cached_input_tokens")
        output_tokens = first_int(usage, "output_tokens")
    return max(0, input_tokens - cached) + output_tokens


def format_duration(seconds: float | int | None) -> str:
    if seconds is None:
        return "n/a"
    total = float(seconds)
    if total < 60:
        return f"{total:.1f}s"
    rounded = int(round(total))
    if rounded < 3600:
        mins, secs = divmod(rounded, 60)
        return f"{total:.1f}s ({mins}m {secs:02d}s)"
    hours, rem = divmod(rounded, 3600)
    mins, secs = divmod(rem, 60)
    return f"{total:.1f}s ({hours}h {mins:02d}m {secs:02d}s)"


def load_deployment_info(path_or_dir: Path) -> tuple[dict[str, Any] | None, Path | None]:
    """Load deployment_info.json from an app directory or direct JSON file path."""
    candidate = path_or_dir / "deployment_info.json" if path_or_dir.is_dir() else path_or_dir
    if not candidate.is_file():
        return None, None
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    return data, candidate.resolve()


def find_latest_run_record(record_dir: Path, output_dir: Path) -> tuple[dict[str, Any] | None, Path | None]:
    """Find the most recent run record matching output_dir (by workdir + app_dir)."""
    if not record_dir.is_dir():
        return None, None
    resolved_output = output_dir.resolve()
    target_parent = resolved_output.parent
    target_app_dir = resolved_output.name
    for record_path in sorted(record_dir.glob("*.json"), reverse=True):
        try:
            rec = json.loads(record_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(rec, dict):
            continue
        params = rec.get("parameters")
        if not isinstance(params, Mapping):
            continue
        if params.get("app_dir") != target_app_dir:
            continue
        rec_workdir = params.get("workdir")
        if isinstance(rec_workdir, str):
            try:
                if Path(rec_workdir).resolve() != target_parent:
                    continue
            except OSError:
                continue
        return rec, record_path.resolve()
    return None, None


def format_deployment_summary(
    deployment_info: Mapping[str, Any] | None,
    *,
    output_dir: str | Path | None = None,
    status: str | None = None,
    duration_seconds: float | None = None,
    token_usage: TokenUsage | Mapping[str, Any] | None = None,
    record_file: str | Path | None = None,
    event_log: str | Path | None = None,
    application: str | None = None,
    error: str | None = None,
) -> str:
    """Format a concise, human-readable deployment summary block."""
    info = deployment_info if isinstance(deployment_info, Mapping) else {}

    app_name = info.get("application") or application or "unknown"
    version = info.get("version")
    app_label = f"{app_name} ({version})" if version else str(app_name)

    info_status = info.get("status")
    if info_status and status and status != "succeeded":
        status_label = f"{status} (deployment: {info_status})"
    else:
        status_label = str(info_status or status or "unknown")

    lines = [
        "==================== Deployment Summary ====================",
        f"Application:       {app_label}",
        f"Status:            {status_label}",
    ]

    method = info.get("deployment_method")
    if method:
        lines.append(f"Deployment Method: {method}")

    base_url = info.get("base_url")
    if base_url:
        lines.append(f"URL:               {base_url}")

    login_url = info.get("login_url")
    if login_url:
        lines.append(f"Login URL:         {login_url}")

    accounts = info.get("accounts")
    if isinstance(accounts, list) and accounts:
        lines.append("Accounts:")
        for acct in accounts:
            if not isinstance(acct, Mapping):
                continue
            role = acct.get("role") or "user"
            username = acct.get("username") or acct.get("email") or "(unspecified)"
            pw = acct.get("password")
            pw_part = f"  password={pw}" if pw is not None else ""
            lines.append(f"  - [{role}] username={username}{pw_part}")
    elif info and info.get("auth_required") is False:
        lines.append("Accounts:          none (no authentication required)")

    start_cmd = info.get("start_command")
    if start_cmd:
        lines.append(f"Start Command:     {start_cmd}")

    stop_cmd = info.get("stop_command")
    if stop_cmd:
        lines.append(f"Stop Command:      {stop_cmd}")

    verification = info.get("verification")
    if isinstance(verification, Mapping):
        flags = [
            f"{key}={str(verification[key]).lower()}"
            for key in ("http_ok", "browser_verified", "login_verified")
            if isinstance(verification.get(key), bool)
        ]
        if flags:
            lines.append(f"Verification:      {', '.join(flags)}")

    if output_dir is not None:
        lines.append(f"Output Directory:  {output_dir}")
        if not info:
            lines.append("Deployment Info:   not found (deployment_info.json was not created)")

    if duration_seconds is not None:
        lines.append(f"Duration:          {format_duration(duration_seconds)}")

    if token_usage is not None:
        if isinstance(token_usage, TokenUsage):
            in_tok = token_usage.input_tokens
            cached_tok = token_usage.cached_input_tokens
            cache_write_tok = token_usage.cache_write_input_tokens
            out_tok = token_usage.output_tokens
            reasoning_tok = token_usage.reasoning_output_tokens
            total_tok = token_usage.total_tokens
        else:
            in_tok = first_int(token_usage, "input_tokens")
            cached_tok = first_int(token_usage, "cached_input_tokens")
            cache_write_tok = first_int(token_usage, "cache_write_input_tokens")
            out_tok = first_int(token_usage, "output_tokens")
            reasoning_tok = first_int(token_usage, "reasoning_output_tokens")
            total_tok = first_int(token_usage, "total_tokens")
        billing_tok = compute_billing_tokens(token_usage)
        detail_parts = [f"in={in_tok:,}", f"cached={cached_tok:,}"]
        if cache_write_tok:
            detail_parts.append(f"cache_write={cache_write_tok:,}")
        detail_parts.append(f"out={out_tok:,}")
        if reasoning_tok:
            detail_parts.append(f"reasoning={reasoning_tok:,}")
        lines.append(
            f"Tokens:            billing={billing_tok:,} | total={total_tok:,} ({', '.join(detail_parts)})"
        )

    if record_file is not None:
        lines.append(f"Run Record:        {record_file}")
    if event_log is not None:
        lines.append(f"Events Log:        {event_log}")
    if error:
        lines.append(f"Error:             {error}")

    lines.append("============================================================")
    return "\n".join(lines)


def print_deployment_summary(
    deployment_info: Mapping[str, Any] | None,
    *,
    file: Any = None,
    **kwargs: Any,
) -> str:
    summary = format_deployment_summary(deployment_info, **kwargs)
    print(summary, file=file or sys.stdout)
    return summary


def _has_explicit_model_provider_config(args: argparse.Namespace) -> bool:
    for item in getattr(args, "codex_config", None) or []:
        if "=" in item and item.split("=", 1)[0].strip() == "model_provider":
            return True
    return False


def resolved_model_provider(args: argparse.Namespace) -> str | None:
    explicit_flags = getattr(args, "_explicit_args", set())
    provider = getattr(args, "model_provider", None)
    if "model_provider" in explicit_flags:
        return provider or None
    if provider:
        return provider
    if _has_explicit_model_provider_config(args):
        return None
    env_provider = os.environ.get("CODEX_MODEL_PROVIDER")
    if env_provider:
        return env_provider
    if os.environ.get(DASHSCOPE_ENV_KEY):
        return "dashscope"
    return None


def resolve_codex_configs(args: argparse.Namespace) -> list[str]:
    configs: list[str] = []
    provider = resolved_model_provider(args)
    if provider == "dashscope":
        configs.extend(DASHSCOPE_CODEX_CONFIGS)
    elif provider:
        configs.append(f"model_provider={json.dumps(provider)}")
    for item in getattr(args, "codex_config", None) or []:
        if item:
            configs.append(item)
    return configs


def effective_model(args: argparse.Namespace) -> str | None:
    explicit_flags = getattr(args, "_explicit_args", set())
    model = getattr(args, "model", None)
    if "model" in explicit_flags:
        return model or None
    if model:
        return model
    env_model = os.environ.get("CODEX_MODEL")
    if env_model:
        return env_model
    if resolved_model_provider(args) == "dashscope":
        return DASHSCOPE_DEFAULT_MODEL
    return None


def effective_model_provider(args: argparse.Namespace, config_summary: Mapping[str, Any]) -> str | None:
    provider = config_summary.get("model_provider")
    for entry in resolve_codex_configs(args):
        if "=" not in entry:
            continue
        k, v = entry.split("=", 1)
        if k.strip() == "model_provider":
            parsed = _parse_toml_scalar(v)
            if isinstance(parsed, str):
                provider = parsed
    return provider if isinstance(provider, str) else None


def resolve_prompt_file(args: argparse.Namespace, repo_root: Path) -> Path:
    if args.prompt_file is not None:
        cwd_candidate = resolve_path(args.prompt_file, Path.cwd())
        if cwd_candidate.is_file():
            return cwd_candidate
        return resolve_path(args.prompt_file, repo_root)
    rel = MODE_PROMPT_FILES[args.mode]
    return resolve_path(rel, repo_root)


def run_check(args: argparse.Namespace, repo_root: Path) -> int:
    ok = True
    print(f"runner_version={RUNNER_VERSION}")
    print(f"python={platform.python_version()} ({default_target_platform()})")

    # 1. Codex CLI binary
    executable = shutil.which(args.codex_bin) or (
        args.codex_bin if Path(args.codex_bin).exists() else None
    )
    if executable is None:
        print(f"[FAIL] codex binary not found: {args.codex_bin}")
        ok = False
    else:
        try:
            ver = subprocess.run(
                [executable, "--version"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            ver_text = (
                (ver.stdout or ver.stderr).strip().splitlines()[0]
                if (ver.stdout or ver.stderr).strip()
                else "unknown"
            )
            print(f"[OK]   codex: {executable} ({ver_text})")
        except Exception as exc:
            print(f"[FAIL] codex version check failed: {exc}")
            ok = False

    # 2. Codex config / provider auth (never prints secrets)
    codex_home = Path(os.environ.get("CODEX_HOME", "~/.codex")).expanduser()
    cfg = load_codex_config_summary(codex_home / "config.toml")
    providers: dict[str, dict[str, Any]] = cfg.get("providers", {})
    active_provider = effective_model_provider(args, cfg)
    custom_no_openai_auth = [
        name for name, info in providers.items() if info.get("requires_openai_auth") is False
    ]

    if cfg["exists"]:
        provider_desc = (
            ", ".join(
                f"{name}({info.get('base_url') or 'no-url'}, openai_auth={info.get('requires_openai_auth')}, creds={'yes' if info.get('has_credentials') else 'no'})"
                for name, info in providers.items()
            )
            or "none"
        )
        print(
            f"[INFO] codex config: {cfg['path']} | default_model={cfg.get('model') or 'unset'} | "
            f"active_provider={active_provider or 'default'} | providers=[{provider_desc}]"
        )

    auth_ok = False
    if active_provider == "dashscope":
        has_dashscope_key = bool(os.environ.get(DASHSCOPE_ENV_KEY))
        model_name = effective_model(args) or DASHSCOPE_DEFAULT_MODEL
        if has_dashscope_key:
            auth_ok = True
            print(
                f"[OK]   auth: built-in dashscope preset ready "
                f"(model={model_name}, env={DASHSCOPE_ENV_KEY}=set, wire_api=responses)"
            )
        else:
            print(f"[FAIL] auth: dashscope preset selected but {DASHSCOPE_ENV_KEY} is not set")
    elif active_provider and active_provider in providers:
        info = providers[active_provider]
        if info.get("requires_openai_auth") is False:
            auth_ok = True
            print(
                f"[OK]   auth: custom provider '{active_provider}' configured "
                f"(requires_openai_auth=false, creds={'yes' if info.get('has_credentials') else 'no'})"
            )
    if not auth_ok and active_provider != "dashscope" and custom_no_openai_auth:
        auth_ok = True
        print(
            f"[OK]   auth: custom provider(s) with requires_openai_auth=false available: "
            f"{', '.join(custom_no_openai_auth)}"
        )
    if not auth_ok and active_provider != "dashscope" and os.environ.get(DASHSCOPE_ENV_KEY):
        auth_ok = True
        print(
            f"[OK]   auth: {DASHSCOPE_ENV_KEY} is set (use --model-provider dashscope for {DASHSCOPE_DEFAULT_MODEL})"
        )
    if not auth_ok and active_provider != "dashscope" and os.environ.get("OPENAI_API_KEY"):
        auth_ok = True
        print("[OK]   auth: OPENAI_API_KEY is set")
    if not auth_ok and active_provider != "dashscope" and executable is not None:
        try:
            login = subprocess.run(
                [executable, "login", "status"],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            if login.returncode == 0:
                auth_ok = True
                print("[OK]   auth: codex login status is authenticated")
            else:
                print(
                    "[FAIL] auth: no authenticated OpenAI session or custom provider (requires_openai_auth=false) found"
                )
        except Exception as exc:
            print(f"[FAIL] auth: codex login status check failed: {exc}")
    if not auth_ok:
        ok = False

    # 3. Docker daemon
    docker_bin = shutil.which("docker")
    if docker_bin is None:
        print("[FAIL] docker binary not found in PATH")
        ok = False
    else:
        try:
            info_proc = subprocess.run(
                [docker_bin, "info", "--format", "{{.ServerVersion}} ({{.OSType}}/{{.Architecture}})"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            if info_proc.returncode == 0:
                print(f"[OK]   docker: {info_proc.stdout.strip()}")
            else:
                err_line = (info_proc.stderr or info_proc.stdout).strip().splitlines()
                msg = err_line[0] if err_line else f"exit code {info_proc.returncode}"
                print(f"[FAIL] docker daemon unavailable: {msg}")
                ok = False
        except Exception as exc:
            print(f"[FAIL] docker check failed: {exc}")
            ok = False

    # 4. Prompt template
    prompt_file = resolve_prompt_file(args, repo_root)
    if prompt_file.is_file():
        print(f"[OK]   prompt ({args.mode}): {prompt_file}")
    else:
        print(f"[FAIL] prompt file missing: {prompt_file}")
        ok = False

    return 0 if ok else 1


def make_parser(repo_root: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "One-command Web application deployment runner powered by Codex CLI "
            "(zero third-party dependencies)."
        ),
        epilog=(
            "Examples:\n"
            "  webcrafter-lite https://github.com/ZongXR/SuperMarket\n"
            "  webcrafter-lite https://github.com/ZongXR/SuperMarket/tree/ef4f8ef -p 19410\n"
            "  webcrafter-lite --show supermarket_ef4f8ef\n"
            "  webcrafter-lite --check"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "repo_url",
        nargs="?",
        default=None,
        help="Source repository URL (e.g. https://github.com/owner/repo or .../tree/<ref>)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Check Codex CLI, auth/providers, Docker, and prompt template",
    )
    parser.add_argument(
        "--show",
        "--info",
        dest="show_target",
        metavar="APP_DIR_OR_JSON",
        default=None,
        help="Display deployment summary for an existing app directory or deployment_info.json",
    )
    parser.add_argument(
        "--json",
        dest="json_output",
        action="store_true",
        help="Print a single machine-readable JSON object (combining run record and deployment info)",
    )
    parser.add_argument(
        "--mode",
        choices=tuple(MODE_PROMPT_FILES.keys()),
        default="pragmatic",
        help="Prompt preset (default: pragmatic)",
    )
    parser.add_argument(
        "--application",
        default=None,
        help="Application name (default: inferred from repository URL)",
    )
    parser.add_argument(
        "--version",
        action=_TrackStoreAction,
        default="default",
        help="Application version or tag label (default: <ref> from /tree/<ref>, else default)",
    )
    parser.add_argument(
        "--source-repository",
        default=None,
        help="Source repository URL (optional when positional repo_url is provided)",
    )
    parser.add_argument(
        "--commit",
        action=_TrackStoreAction,
        default="HEAD",
        help="Source commit or branch (default: <ref> from /tree/<ref>, else HEAD)",
    )
    parser.add_argument(
        "--image-name",
        default=None,
        help="Image name without tag (default: yorem/<app-slug>)",
    )
    parser.add_argument(
        "-p",
        "--port",
        "--host-port",
        dest="host_port",
        action=_TrackStoreAction,
        default=None,
        help=(
            f"Host port exposed by the application "
            f"(default: auto-select free TCP port from {DEFAULT_HOST_PORT_START}-{DEFAULT_HOST_PORT_END})"
        ),
    )
    parser.add_argument(
        "--admin-username",
        default=DEFAULT_ADMIN_USERNAME,
        help=f"Initial administrator username (default: {DEFAULT_ADMIN_USERNAME})",
    )
    parser.add_argument(
        "--admin-password",
        action=_TrackStoreAction,
        default=None,
        help=f"Initial administrator password (default: $CODEX_ADMIN_PASSWORD or {DEFAULT_ADMIN_PASSWORD})",
    )
    parser.add_argument("--app-type", default="完整 Web 应用", help="Expected application type")
    parser.add_argument("--frontend-repository", default="无", help="Separate frontend repository URL if any")
    parser.add_argument("--frontend-commit", default="无", help="Separate frontend commit if any")
    parser.add_argument(
        "--target-platform",
        default=default_target_platform(),
        help="Target platform (default: host arch)",
    )
    parser.add_argument(
        "--app-dir",
        default=None,
        help="Target app output directory name (default: <app-slug>_<version>)",
    )
    parser.add_argument(
        "--prompt-file",
        type=Path,
        default=None,
        help="Custom prompt template path (overrides --mode)",
    )
    parser.add_argument(
        "--workdir",
        action=_TrackStoreAction,
        type=Path,
        default=repo_root,
        help=f"Output working directory (default: {repo_root})",
    )
    parser.add_argument(
        "--record-dir",
        action=_TrackStoreAction,
        type=Path,
        default=repo_root / "runs",
        help=f"Directory for run records and logs (default: {repo_root / 'runs'})",
    )
    parser.add_argument("--codex-bin", default=os.environ.get("CODEX_BIN") or "codex")
    parser.add_argument(
        "--model",
        action=_TrackStoreAction,
        default=None,
        help=f"Model name (default: $CODEX_MODEL, or {DASHSCOPE_DEFAULT_MODEL} when using dashscope)",
    )
    parser.add_argument(
        "--model-provider",
        action=_TrackStoreAction,
        default=None,
        help=(
            'Provider shorthand: "dashscope" expands to DashScope Responses API + '
            f"{DASHSCOPE_DEFAULT_MODEL} (auto-selected when {DASHSCOPE_ENV_KEY} is set); "
            'other names emit -c model_provider="<name>"'
        ),
    )
    parser.add_argument(
        "-c",
        "--codex-config",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help='Repeatable Codex -c config override (for example: -c \'model_provider="custom"\')',
    )
    parser.add_argument(
        "--sandbox",
        choices=("read-only", "workspace-write", "danger-full-access"),
        default=os.environ.get("CODEX_SANDBOX") or "danger-full-access",
        help="Codex sandbox policy (default: danger-full-access)",
    )
    parser.add_argument(
        "--approval",
        choices=("untrusted", "on-request", "never"),
        default=os.environ.get("CODEX_APPROVAL") or "never",
        help="Approval policy (default: never)",
    )
    parser.add_argument(
        "--timeout-seconds",
        type=float,
        default=6 * 60 * 60,
        help="Maximum run time; use 0 to disable the timeout.",
    )
    parser.add_argument("--validate-only", action="store_true", help="Validate inputs without starting Codex")
    return parser


def require_admin_password(args: argparse.Namespace) -> str:
    if getattr(args, "admin_password", None):
        return str(args.admin_password)
    env_pw = os.environ.get("CODEX_ADMIN_PASSWORD")
    if env_pw:
        return env_pw
    return DEFAULT_ADMIN_PASSWORD


def build_command(args: argparse.Namespace, workdir: Path, last_message: Path) -> list[str]:
    command = [args.codex_bin]
    for entry in resolve_codex_configs(args):
        command.extend(["-c", entry])
    command.extend(
        [
            "--ask-for-approval",
            args.approval,
            "exec",
            "--json",
            "--skip-git-repo-check",
            "--cd",
            str(workdir),
            "--sandbox",
            args.sandbox,
            "--output-last-message",
            str(last_message),
        ]
    )
    model = effective_model(args)
    if model:
        command.extend(["--model", model])
    command.append("-")
    return command


def sanitize_command_for_log(command: list[str], secrets: Iterable[str]) -> list[str]:
    sanitized: list[str] = []
    redact_next_config = False
    for token in command:
        if redact_next_config:
            sanitized.append(redact_secrets(redact_codex_config_entry(token), secrets))
            redact_next_config = False
        elif token == "-c":
            sanitized.append(token)
            redact_next_config = True
        else:
            sanitized.append(redact_secrets(token, secrets))
    return sanitized


def safe_parameters(
    args: argparse.Namespace,
    prompt_file: Path,
    workdir: Path,
    image_name: str,
    app_dir: str,
    *,
    password_provided: bool | None = None,
) -> dict[str, Any]:
    provider = resolved_model_provider(args)
    pw_provided = bool(password_provided) if password_provided is not None else bool(args.admin_password)
    return {
        "mode": args.mode,
        "application": args.application,
        "version": args.version,
        "source_repository": args.source_repository,
        "commit": args.commit,
        "image_name": image_name,
        "host_port": args.host_port,
        "app_type": args.app_type,
        "frontend_repository": args.frontend_repository,
        "frontend_commit": args.frontend_commit,
        "target_platform": args.target_platform,
        "app_dir": app_dir,
        "admin_username": args.admin_username,
        "admin_password_provided": pw_provided,
        "prompt_file": str(prompt_file),
        "workdir": str(workdir),
        "model": effective_model(args) or "Codex configuration default",
        "model_provider": provider or "Codex configuration default",
        "codex_config": [redact_codex_config_entry(item) for item in resolve_codex_configs(args)],
        "sandbox": args.sandbox,
        "approval": args.approval,
    }


def _resolve_workdir_and_records(args: argparse.Namespace, repo_root: Path) -> tuple[Path, Path]:
    explicit = getattr(args, "_explicit_args", set())
    workdir_base = Path.cwd() if "workdir" in explicit else repo_root
    record_base = Path.cwd() if "record_dir" in explicit else repo_root
    workdir = resolve_path(args.workdir, workdir_base)
    record_dir = resolve_path(args.record_dir, record_base)
    return workdir, record_dir


def resolve_run_inputs(args: argparse.Namespace, repo_root: Path) -> dict[str, Any]:
    """Resolve positional URL, inferred defaults, free port, paths, and sanitized Namespace."""
    pos_url = getattr(args, "repo_url", None)
    flag_url = getattr(args, "source_repository", None)
    if pos_url and flag_url and pos_url.strip().rstrip("/") != flag_url.strip().rstrip("/"):
        raise RunnerError(
            "Provide either positional repo_url or --source-repository, not two different URLs."
        )
    raw_url = flag_url or pos_url
    if not raw_url:
        raise RunnerError(
            "Missing source repository URL. Usage: webcrafter-lite <github_url> (or --source-repository URL)."
        )

    parsed_repo = parse_repository_url(raw_url)
    source_repository = parsed_repo["source_repository"]
    if not source_repository:
        raise RunnerError(f"Invalid source repository URL: {raw_url}")

    application = args.application or parsed_repo["application"]
    if not application:
        raise RunnerError(
            f"Could not infer application name from repository URL ({raw_url}); pass --application."
        )

    explicit = getattr(args, "_explicit_args", set())
    version = args.version
    commit = args.commit
    inferred_ref = parsed_repo["ref"]
    if inferred_ref:
        if "version" not in explicit and version == "default":
            version = inferred_ref
        if "commit" not in explicit and commit == "HEAD":
            commit = inferred_ref

    port_auto_selected = False
    if args.host_port is None:
        port_num = find_free_port()
        port_auto_selected = True
    else:
        try:
            port_num = int(str(args.host_port))
        except ValueError as exc:
            raise RunnerError(f"Invalid --host-port value: {args.host_port}") from exc
        if not (1 <= port_num <= 65535):
            raise RunnerError(f"--host-port out of range (1-65535): {port_num}")

    password = require_admin_password(args)
    prompt_file = resolve_prompt_file(args, repo_root)
    workdir, record_dir = _resolve_workdir_and_records(args, repo_root)

    app_slug = slugify(application)
    version_slug = slugify(version, allow_dot=True)
    image_name = args.image_name or f"yorem/{app_slug}"
    app_dir = args.app_dir or f"{app_slug}_{version_slug}"

    resolved_args = argparse.Namespace(**vars(args))
    resolved_args.application = application
    resolved_args.version = version
    resolved_args.source_repository = source_repository
    resolved_args.commit = commit
    resolved_args.host_port = str(port_num)

    return {
        "args": resolved_args,
        "application": application,
        "version": version,
        "source_repository": source_repository,
        "commit": commit,
        "port_num": port_num,
        "port_auto_selected": port_auto_selected,
        "password": password,
        "prompt_file": prompt_file,
        "workdir": workdir,
        "record_dir": record_dir,
        "app_slug": app_slug,
        "version_slug": version_slug,
        "image_name": image_name,
        "app_dir": app_dir,
    }


def run_show(args: argparse.Namespace, repo_root: Path) -> int:
    """Display deployment summary for an existing app directory or deployment_info.json."""
    target_raw = args.show_target
    if not target_raw:
        raise RunnerError("Provide an app directory or deployment_info.json path to --show.")

    workdir, record_dir = _resolve_workdir_and_records(args, repo_root)
    raw_path = Path(target_raw).expanduser()
    candidates: list[Path] = []
    if raw_path.is_absolute():
        candidates.append(raw_path)
    else:
        candidates.append((Path.cwd() / raw_path).resolve())
        candidates.append((workdir / raw_path).resolve())

    deployment_info: dict[str, Any] | None = None
    info_path: Path | None = None
    for candidate in candidates:
        deployment_info, info_path = load_deployment_info(candidate)
        if deployment_info is not None and info_path is not None:
            break

    if deployment_info is None or info_path is None:
        raise RunnerError(f"Could not find valid deployment_info.json for: {target_raw}")

    output_dir = info_path.parent
    matched_record, matched_record_path = find_latest_run_record(record_dir, output_dir)
    duration_seconds = matched_record.get("duration_seconds") if matched_record else None
    token_usage = matched_record.get("token_usage") if matched_record else None
    event_log = (
        (matched_record.get("artifacts") or {}).get("events_log")
        if isinstance(matched_record, Mapping)
        else None
    )

    if getattr(args, "json_output", False):
        payload = {
            "output_dir": str(output_dir),
            "deployment_info_path": str(info_path),
            "deployment_info": deployment_info,
            "record_file": str(matched_record_path) if matched_record_path else None,
            "record": matched_record,
            "billing_tokens": compute_billing_tokens(token_usage) if token_usage else None,
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    print_deployment_summary(
        deployment_info,
        output_dir=output_dir,
        duration_seconds=duration_seconds,
        token_usage=token_usage,
        record_file=matched_record_path,
        event_log=event_log,
    )
    return 0


def stream_codex_process(
    command: list[str],
    workdir: Path,
    prompt: str,
    event_log: Path,
    collector: UsageCollector,
    timeout_seconds: float,
    secrets: Iterable[str],
    started_clock: float,
) -> tuple[int | None, bool, int, str | None]:
    """Run Codex CLI, stream live progress to stderr, and write redacted events to event_log."""
    timed_out = False
    parsed_events = 0
    error_message: str | None = None
    exit_code: int | None = None

    process = subprocess.Popen(
        command,
        cwd=workdir,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        start_new_session=(os.name == "posix"),
    )

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        terminate_process(process)

    timer: threading.Timer | None = None
    if timeout_seconds > 0:
        timer = threading.Timer(timeout_seconds, _on_timeout)
        timer.daemon = True
        timer.start()

    def _feed_stdin() -> None:
        if process.stdin is None:
            return
        try:
            process.stdin.write(prompt)
            process.stdin.flush()
        except BrokenPipeError:
            pass
        finally:
            try:
                process.stdin.close()
            except OSError:
                pass

    stdin_thread = threading.Thread(target=_feed_stdin, daemon=True)
    stdin_thread.start()

    try:
        with event_log.open("w", encoding="utf-8") as handle:
            assert process.stdout is not None
            for raw_line in process.stdout:
                safe_line = redact_secrets(raw_line, secrets)
                handle.write(safe_line)
                handle.flush()
                stripped = safe_line.strip()
                if not stripped:
                    continue
                try:
                    event = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(event, Mapping):
                    collector.consume(event)
                    parsed_events += 1
                    progress = format_progress_line(
                        event,
                        time.perf_counter() - started_clock,
                        collector,
                    )
                    if progress:
                        print(redact_secrets(progress, secrets), file=sys.stderr, flush=True)
    finally:
        if timer is not None:
            timer.cancel()
        stdin_thread.join(timeout=5)
        exit_code = process.wait()

    if timed_out:
        error_message = f"Codex run exceeded {timeout_seconds:g} seconds."
    return exit_code, timed_out, parsed_events, error_message


def run(args: argparse.Namespace, repo_root: Path) -> int:
    if args.check:
        return run_check(args, repo_root)
    if getattr(args, "show_target", None):
        return run_show(args, repo_root)

    resolved = resolve_run_inputs(args, repo_root)
    resolved_args: argparse.Namespace = resolved["args"]
    application: str = resolved["application"]
    version: str = resolved["version"]
    source_repository: str = resolved["source_repository"]
    commit: str = resolved["commit"]
    port_num: int = resolved["port_num"]
    port_auto_selected: bool = resolved["port_auto_selected"]
    password: str = resolved["password"]
    prompt_file: Path = resolved["prompt_file"]
    workdir: Path = resolved["workdir"]
    record_dir: Path = resolved["record_dir"]
    app_slug: str = resolved["app_slug"]
    version_slug: str = resolved["version_slug"]
    image_name: str = resolved["image_name"]
    app_dir: str = resolved["app_dir"]

    if not prompt_file.is_file():
        raise RunnerError(f"Prompt file does not exist: {prompt_file}")
    if not workdir.is_dir():
        raise RunnerError(f"Working directory does not exist: {workdir}")

    secrets = (password,)
    values = {
        "application": application,
        "version": version,
        "source_repository": source_repository,
        "commit": commit,
        "image_name": image_name,
        "host_port": str(port_num),
        "admin_username": resolved_args.admin_username,
        "admin_password": password,
        "app_type": resolved_args.app_type,
        "frontend_repository": resolved_args.frontend_repository,
        "frontend_commit": resolved_args.frontend_commit,
        "target_platform": resolved_args.target_platform,
        "app_dir": app_dir,
        "app_slug": app_slug,
        "version_slug": version_slug,
    }
    prompt = render_prompt(prompt_file.read_text(encoding="utf-8"), values)
    command = build_command(resolved_args, workdir, record_dir / "pending-last-message.md")
    if resolved_args.validate_only:
        safe_cmd = sanitize_command_for_log(command[:-1] + ["-"], secrets)
        params = safe_parameters(
            resolved_args,
            prompt_file,
            workdir,
            image_name,
            app_dir,
            password_provided=True,
        )
        if getattr(resolved_args, "json_output", False):
            print(
                json.dumps(
                    {
                        "validated": True,
                        "port_auto_selected": port_auto_selected,
                        "prompt_chars": len(prompt),
                        "parameters": params,
                        "codex_command": safe_cmd,
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0
        port_note = f"{port_num} (auto-selected)" if port_auto_selected else str(port_num)
        print(f"Application: {application} (version={version}, commit={commit})")
        print(f"Repository: {source_repository}")
        print(
            f"Mode: {resolved_args.mode} | Provider: {params['model_provider']} | Model: {params['model']}"
        )
        print(f"Sandbox: {resolved_args.sandbox} | Approval: {resolved_args.approval}")
        print(f"Prompt: {prompt_file} ({len(prompt)} chars rendered)")
        print(f"Working directory: {workdir}")
        print(f"App dir: {app_dir} | Image: {image_name}:{version} | Port: {port_note}")
        print("Codex command: " + " ".join(safe_cmd))
        print("Validation passed; Codex was not started.")
        return 0

    record_dir.mkdir(parents=True, exist_ok=True)
    run_id = datetime.now().astimezone().strftime("%Y%m%d-%H%M%S-%f")
    event_log = record_dir / f"{run_id}.events.log"
    record_file = record_dir / f"{run_id}.json"
    last_message = record_dir / f"{run_id}.last-message.md"
    command = build_command(resolved_args, workdir, last_message)
    started_at = local_timestamp()
    started_clock = time.perf_counter()
    collector = UsageCollector()
    status = "failed"
    exit_code: int | None = None
    timed_out = False
    parsed_events = 0
    error_message: str | None = None

    executable = shutil.which(resolved_args.codex_bin) or (
        resolved_args.codex_bin if Path(resolved_args.codex_bin).exists() else None
    )
    if executable is None:
        error_message = f"Codex executable not found: {resolved_args.codex_bin}"
        event_log.write_text("", encoding="utf-8")
    else:
        command[0] = executable
        try:
            exit_code, timed_out, parsed_events, error_message = stream_codex_process(
                command=command,
                workdir=workdir,
                prompt=prompt,
                event_log=event_log,
                collector=collector,
                timeout_seconds=resolved_args.timeout_seconds,
                secrets=secrets,
                started_clock=started_clock,
            )
        except OSError as exc:
            error_message = f"Could not start Codex: {exc}"
            event_log.write_text("", encoding="utf-8")

    if last_message.is_file():
        redacted_msg = redact_secrets(
            last_message.read_text(encoding="utf-8", errors="replace"), secrets
        )
        last_message.write_text(redacted_msg, encoding="utf-8")

    finished_at = local_timestamp()
    duration = round(time.perf_counter() - started_clock, 3)
    usage, usage_source = collector.final_usage()
    billing_tokens = compute_billing_tokens(usage)
    if not timed_out and exit_code == 0 and error_message is None:
        status = "succeeded"

    output_dir = workdir / app_dir
    deployment_info, deployment_info_path = load_deployment_info(output_dir)

    safe_error = redact_secrets(error_message, secrets) if error_message else None
    safe_cmd_record = sanitize_command_for_log(command[:-1] + ["<prompt-from-stdin>"], secrets)
    record = {
        "schema_version": 2,
        "runner_version": RUNNER_VERSION,
        "status": status,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": duration,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "error": safe_error,
        "parameters": safe_parameters(
            resolved_args,
            prompt_file,
            workdir,
            image_name,
            app_dir,
            password_provided=True,
        ),
        "codex_command": safe_cmd_record,
        "thread_id": collector.thread_id,
        "event_count": parsed_events,
        "event_types": dict(collector.event_counts),
        "token_usage": {
            **usage.as_dict(),
            "billing_tokens": billing_tokens,
            "source": usage_source,
        },
        "artifacts": {
            "events_log": str(event_log),
            "last_message": str(last_message) if last_message.exists() else None,
            "deployment_info": str(deployment_info_path) if deployment_info_path else None,
        },
    }
    record_file.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if getattr(resolved_args, "json_output", False):
        combined = {
            "record": record,
            "record_file": str(record_file),
            "output_dir": str(output_dir),
            "deployment_info_path": str(deployment_info_path) if deployment_info_path else None,
            "deployment_info": deployment_info,
            "billing_tokens": billing_tokens,
        }
        print(json.dumps(combined, ensure_ascii=False, indent=2))
    else:
        print_deployment_summary(
            deployment_info,
            output_dir=output_dir,
            status=status,
            duration_seconds=duration,
            token_usage=usage,
            record_file=record_file,
            event_log=event_log,
            application=application,
            error=safe_error,
        )
    if safe_error:
        print(f"error={safe_error}", file=sys.stderr)
    return 0 if status == "succeeded" else (exit_code if exit_code not in (None, 0) else 1)


def main() -> int:
    repo_root = Path(__file__).resolve().parent
    parser = make_parser(repo_root)
    args = parser.parse_args()
    try:
        return run(args, repo_root)
    except RunnerError as exc:
        parser.error(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
