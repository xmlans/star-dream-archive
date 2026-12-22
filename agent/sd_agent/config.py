"""Agent configuration, URL checks, and image/arg allowlists."""

from __future__ import annotations

import fnmatch
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

DEFAULT_IMAGE_ALLOWLIST = ("docker.io/webrecorder/browsertrix-crawler:*",)
DEFAULT_SOCKET_PROXY_URL = "http://socket-proxy:2375"
DEFAULT_REDIS_URL = "redis://redis:6379"
DEFAULT_GATEWAY_HOST = "http://agent:9000"
DEFAULT_CRAWL_NETWORK = "sd-crawl"
DEFAULT_DATA_DIR = "/data"

MAX_SLOTS = 16  # Redis DB indices 0..15

_SHELL_META_RE = re.compile(r"[;&|`$()<>\\\r\n\x00'\"\s]")
_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._:/,@=-]+$")
_SAFE_IMAGE_RE = re.compile(r"^[A-Za-z0-9._:/@-]+$")
_TRUTHY = frozenset({"1", "true", "yes", "on"})


class ConfigError(ValueError):
    """Base error for invalid agent config or allowlist violations."""


class InsecureUrlError(ConfigError):
    """Raised when SD_MAIN_URL is not HTTPS without explicit opt-in."""


class ImageNotAllowedError(ConfigError):
    """Raised when a task's crawlerImage is not in SD_IMAGE_ALLOWLIST."""


class InvalidCrawlerArgsError(ConfigError):
    """Raised when task crawler args violate the structured arg allowlist."""


def _is_truthy(val: str | None) -> bool:
    return bool(val and val.strip().lower() in _TRUTHY)


def validate_main_url(url: str, *, allow_insecure: bool = False) -> str:
    """Validate control-plane base URL; require https:// unless allow_insecure."""
    cleaned = url.strip().rstrip("/")
    if not cleaned:
        raise ConfigError("SD_MAIN_URL must not be empty")
    parsed = urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ("https", "http"):
        raise ConfigError(f"SD_MAIN_URL must use https:// or http://, got {scheme!r}")
    if not parsed.netloc:
        raise ConfigError("SD_MAIN_URL must include a hostname")
    if scheme != "https" and not allow_insecure:
        raise InsecureUrlError("SD_MAIN_URL must use https:// unless SD_AGENT_ALLOW_INSECURE=1")
    return cleaned


def parse_image_allowlist(raw: str | None) -> tuple[str, ...]:
    """Parse comma-separated glob patterns for SD_IMAGE_ALLOWLIST."""
    if raw is None or not raw.strip():
        return DEFAULT_IMAGE_ALLOWLIST
    patterns = tuple(p.strip() for p in raw.split(",") if p.strip())
    return patterns or DEFAULT_IMAGE_ALLOWLIST


def validate_crawler_image(image: str, allowlist: Sequence[str] = DEFAULT_IMAGE_ALLOWLIST) -> str:
    """Ensure crawlerImage is safe and matches at least one allowlist glob."""
    if not isinstance(image, str):
        raise ImageNotAllowedError("crawlerImage must be a string")
    candidate = image.strip()
    if not candidate or candidate != image:
        raise ImageNotAllowedError("crawlerImage must not be empty or padded")
    if not _SAFE_IMAGE_RE.match(candidate) or ".." in candidate:
        raise ImageNotAllowedError(f"crawlerImage contains invalid characters: {image!r}")
    for pattern in allowlist:
        if pattern and fnmatch.fnmatchcase(candidate, pattern):
            return candidate
    raise ImageNotAllowedError(f"crawlerImage {candidate!r} does not match SD_IMAGE_ALLOWLIST")


# Explicit structured crawler argument allowlist (key -> (cli_flag, kind, spec))
# Kinds:
#   "int": (min_val, max_val)
#   "float": (min_val, max_val)
#   "bool": None  (adds flag when True, omits when False)
#   "str": compiled regex or None
ALLOWED_CRAWLER_ARGS: dict[str, tuple[str, str, Any]] = {
    "workers": ("--workers", "int", (1, 64)),
    "sizeLimit": ("--sizeLimit", "int", (0, 10**14)),
    "timeLimit": ("--timeLimit", "int", (0, 10**8)),
    "maxPageLimit": ("--maxPageLimit", "int", (0, 10**9)),
    "diskUtilization": ("--diskUtilization", "int", (0, 100)),
    "rateLimitInterruptCount": ("--rateLimitInterruptCount", "int", (0, 10**6)),
    "pageLoadTimeout": ("--pageLoadTimeout", "int", (0, 86400)),
    "behaviorTimeout": ("--behaviorTimeout", "int", (0, 86400)),
    "delay": ("--delay", "float", (0.0, 3600.0)),
    "generateWACZ": ("--generateWACZ", "bool", None),
    "logErrorsToRedis": ("--logErrorsToRedis", "bool", None),
    "logBehaviorsToRedis": ("--logBehaviorsToRedis", "bool", None),
    "writePagesToRedis": ("--writePagesToRedis", "bool", None),
    "restartsOnError": ("--restartsOnError", "bool", None),
    "headless": ("--headless", "bool", None),
    "saveProfile": ("--saveProfile", "bool", None),
    "logging": ("--logging", "str", re.compile(r"^[A-Za-z0-9,_-]+$")),
    "text": ("--text", "str", re.compile(r"^[A-Za-z0-9,_-]+$")),
    "collection": ("--collection", "str", re.compile(r"^[A-Za-z0-9._-]+$")),
    "screenshot": ("--screenshot", "str", re.compile(r"^[A-Za-z0-9,_-]+$")),
    "saveState": ("--saveState", "str", re.compile(r"^(never|always|wait)$")),
    "behaviors": ("--behaviors", "str", re.compile(r"^[A-Za-z0-9,_-]+$")),
    "waitUntil": ("--waitUntil", "str", re.compile(r"^[A-Za-z0-9,_-]+$")),
}

ALLOWED_TASK_ENV_KEYS = frozenset(
    {
        "STORE_PATH",
        "STORE_FILENAME",
        "WARC_PREFIX",
        "STORE_USER",
        "CRAWL_ID",
    }
)

_SAFE_PROFILE_KEY_RE = re.compile(r"^[A-Za-z0-9._@/-]+$")


def _validate_safe_str(name: str, value: Any, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not value:
        raise InvalidCrawlerArgsError(f"Argument {name!r} must be a non-empty string")
    if value.startswith("-"):
        raise InvalidCrawlerArgsError(f"Argument {name!r} must not start with '-'")
    if _SHELL_META_RE.search(value) or not pattern.match(value):
        raise InvalidCrawlerArgsError(f"Argument {name!r} contains disallowed characters")
    return value


def validate_and_build_crawler_args(
    args: Mapping[str, Any] | None,
    *,
    config_path: str = "/crawls/crawl-config.json",
    redis_store_url: str,
    redis_dedupe_url: str | None = None,
    profile_key: str | None = None,
    store_path: str | None = None,
) -> list[str]:
    """Validate structured crawler args and return a safe argv list (no shell)."""
    if args is None:
        args_map: Mapping[str, Any] = {}
    elif isinstance(args, Mapping):
        args_map = args
    else:
        raise InvalidCrawlerArgsError("args must be a mapping")

    if not config_path or _SHELL_META_RE.search(config_path) or ".." in config_path:
        raise InvalidCrawlerArgsError("Invalid config_path")
    if (
        not redis_store_url
        or _SHELL_META_RE.search(redis_store_url)
        or not redis_store_url.startswith(("redis://", "rediss://"))
    ):
        raise InvalidCrawlerArgsError("Invalid redis_store_url")

    argv: list[str] = [
        "crawl",
        "--config",
        config_path,
        "--redisStoreUrl",
        redis_store_url,
    ]

    # Built by this agent. A task can only ask for dedupe, not say where.
    if redis_dedupe_url is not None:
        if _SHELL_META_RE.search(redis_dedupe_url) or not redis_dedupe_url.startswith("redis://"):
            raise InvalidCrawlerArgsError("Invalid redis_dedupe_url")
        argv.extend(["--redisDedupeUrl", redis_dedupe_url])

    if profile_key is not None:
        if (
            not isinstance(profile_key, str)
            or not profile_key
            or ".." in profile_key
            or profile_key.startswith(("/", "-"))
            or _SHELL_META_RE.search(profile_key)
            or not _SAFE_PROFILE_KEY_RE.match(profile_key)
        ):
            raise InvalidCrawlerArgsError("Invalid profile_key")
        clean_store_path = store_path.strip("/") if isinstance(store_path, str) else ""
        if clean_store_path and profile_key.startswith(clean_store_path + "/"):
            profile_name = profile_key[len(clean_store_path) + 1 :]
        elif "/" in profile_key:
            profile_name = profile_key.split("/", 1)[1]
        else:
            profile_name = profile_key
        if not profile_name:
            raise InvalidCrawlerArgsError("Invalid profile_key")
        argv.extend(["--profile", f"@{profile_name}"])

    for key, value in args_map.items():
        if not isinstance(key, str) or key not in ALLOWED_CRAWLER_ARGS:
            raise InvalidCrawlerArgsError(f"Disallowed crawler arg: {key!r}")
        flag, kind, spec = ALLOWED_CRAWLER_ARGS[key]

        if value is None:
            continue

        if kind == "bool":
            if not isinstance(value, bool):
                raise InvalidCrawlerArgsError(f"Argument {key!r} must be a boolean")
            if key == "saveProfile" and value and profile_key is None:
                raise InvalidCrawlerArgsError("saveProfile requires a profile_key on the task")
            if value:
                argv.append(flag)
        elif kind == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise InvalidCrawlerArgsError(f"Argument {key!r} must be an integer")
            min_val, max_val = spec
            if value < min_val or value > max_val:
                raise InvalidCrawlerArgsError(
                    f"Argument {key!r} out of range [{min_val}, {max_val}]"
                )
            argv.extend([flag, str(value)])
        elif kind == "float":
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise InvalidCrawlerArgsError(f"Argument {key!r} must be numeric")
            min_val, max_val = spec
            if value < min_val or value > max_val:
                raise InvalidCrawlerArgsError(
                    f"Argument {key!r} out of range [{min_val}, {max_val}]"
                )
            argv.extend([flag, str(value)])
        elif kind == "str":
            cleaned = _validate_safe_str(key, value, spec)
            argv.extend([flag, cleaned])

    return argv


def sanitize_task_env(env: Mapping[str, Any] | None) -> dict[str, str]:
    """Filter task environment variables to the safe allowlist."""
    if not env:
        return {}
    clean: dict[str, str] = {}
    for key, val in env.items():
        if key not in ALLOWED_TASK_ENV_KEYS or val is None:
            continue
        sval = str(val)
        if "\x00" in sval or "\n" in sval or "\r" in sval:
            raise InvalidCrawlerArgsError(f"Invalid control characters in env {key!r}")
        if key == "STORE_PATH" and (".." in sval or sval.startswith("/")):
            raise InvalidCrawlerArgsError("Invalid STORE_PATH")
        clean[key] = sval
    return clean


@dataclass(frozen=True)
class AgentConfig:
    """Validated runtime configuration for the Star Dream agent."""

    main_url: str
    registration_code: str = ""
    allow_insecure: bool = False
    data_dir: Path = Path(DEFAULT_DATA_DIR)
    image_allowlist: tuple[str, ...] = DEFAULT_IMAGE_ALLOWLIST
    slots: int = 1
    region: str | None = None
    socket_proxy_url: str = DEFAULT_SOCKET_PROXY_URL
    redis_url: str = DEFAULT_REDIS_URL
    gateway_host: str = DEFAULT_GATEWAY_HOST
    gateway_port: int = 9000
    dedupe_port: int = 6380
    crawl_network: str = DEFAULT_CRAWL_NETWORK
    agent_version: str = "0.1.0"

    def __post_init__(self) -> None:
        validated_url = validate_main_url(self.main_url, allow_insecure=self.allow_insecure)
        object.__setattr__(self, "main_url", validated_url)
        if self.slots < 1 or self.slots > MAX_SLOTS:
            raise ConfigError(f"SD_SLOTS must be between 1 and {MAX_SLOTS}")
        if self.gateway_port < 1 or self.gateway_port > 65535:
            raise ConfigError("SD_GATEWAY_PORT must be between 1 and 65535")
        if (
            self.dedupe_port < 1
            or self.dedupe_port > 65535
            or self.dedupe_port == self.gateway_port
        ):
            raise ConfigError("SD_DEDUPE_PORT must be between 1 and 65535 and not SD_GATEWAY_PORT")

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> AgentConfig:
        """Load and validate configuration from environment variables."""
        source = os.environ if env is None else env
        allow_insecure = _is_truthy(source.get("SD_AGENT_ALLOW_INSECURE"))
        main_url = source.get("SD_MAIN_URL", "")
        slots_raw = source.get("SD_SLOTS", "1").strip() or "1"
        try:
            slots = int(slots_raw)
        except ValueError as exc:
            raise ConfigError(f"Invalid SD_SLOTS value: {slots_raw!r}") from exc

        port_raw = source.get("SD_GATEWAY_PORT", "9000").strip() or "9000"
        try:
            gateway_port = int(port_raw)
        except ValueError as exc:
            raise ConfigError(f"Invalid SD_GATEWAY_PORT value: {port_raw!r}") from exc

        dedupe_raw = source.get("SD_DEDUPE_PORT", "6380").strip() or "6380"
        try:
            dedupe_port = int(dedupe_raw)
        except ValueError as exc:
            raise ConfigError(f"Invalid SD_DEDUPE_PORT value: {dedupe_raw!r}") from exc

        region_raw = source.get("SD_REGION")
        region = region_raw.strip() if region_raw and region_raw.strip() else None

        return cls(
            main_url=main_url,
            registration_code=source.get("SD_REGISTRATION_CODE", "").strip(),
            allow_insecure=allow_insecure,
            data_dir=Path(source.get("SD_DATA_DIR", DEFAULT_DATA_DIR).strip() or DEFAULT_DATA_DIR),
            image_allowlist=parse_image_allowlist(source.get("SD_IMAGE_ALLOWLIST")),
            slots=slots,
            region=region,
            socket_proxy_url=(
                source.get("SD_SOCKET_PROXY_URL", DEFAULT_SOCKET_PROXY_URL).strip()
                or DEFAULT_SOCKET_PROXY_URL
            ),
            redis_url=(source.get("SD_REDIS_URL", DEFAULT_REDIS_URL).strip() or DEFAULT_REDIS_URL),
            gateway_host=(
                source.get("SD_GATEWAY_HOST", DEFAULT_GATEWAY_HOST).strip().rstrip("/")
                or DEFAULT_GATEWAY_HOST
            ),
            gateway_port=gateway_port,
            dedupe_port=dedupe_port,
            crawl_network=(
                source.get("SD_CRAWL_NETWORK", DEFAULT_CRAWL_NETWORK).strip()
                or DEFAULT_CRAWL_NETWORK
            ),
            agent_version=(source.get("SD_AGENT_VERSION", "0.1.0").strip() or "0.1.0"),
        )
