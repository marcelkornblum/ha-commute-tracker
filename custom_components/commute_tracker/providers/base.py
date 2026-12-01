"""Base abstractions, caching layer, and dynamic registry for transit providers."""

import asyncio
import importlib
import inspect
import logging
import pkgutil
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Sequence
from pathlib import Path
from typing import Any, ClassVar, TypeVar

import aiohttp

from custom_components.commute_tracker.models import (
    CorridorStop,
    DeparturePrediction,
    LineStatus,
    RouteConfig,
    RouteTelemetry,
    TransitMode,
)

_LOGGER = logging.getLogger(__name__)

T = TypeVar("T")


class DebouncedCache:
    """In-flight request coalescer and time-to-live cache."""

    def __init__(self, ttl_seconds: float = 20.0) -> None:
        """Initialise debounced cache.

        :param ttl_seconds: Time to live for cached responses in seconds.
        """
        self._ttl_seconds = ttl_seconds
        self._cache: dict[str, tuple[float, Any]] = {}
        self._inflight: dict[str, asyncio.Future[Any]] = {}
        self._lock = asyncio.Lock()

    async def async_get_or_set(
        self,
        key: str,
        fetch_callable: Callable[[], Awaitable[T]],
        ttl_seconds: float | None = None,
        cache_none: bool = True,
    ) -> T:
        """Retrieve existing cached value or execute fetcher with coalescing."""
        now = time.monotonic()
        effective_ttl = self._ttl_seconds if ttl_seconds is None else float(ttl_seconds)

        if key in self._cache:
            timestamp, cached_val = self._cache[key]
            if now - timestamp < effective_ttl:
                return cached_val  # type: ignore[no-any-return]

        async with self._lock:
            if key in self._cache:
                timestamp, cached_val = self._cache[key]
                if now - timestamp < effective_ttl:
                    return cached_val  # type: ignore[no-any-return]

            if key in self._inflight:
                future = self._inflight[key]
            else:
                loop = asyncio.get_running_loop()
                future = loop.create_future()
                self._inflight[key] = future
                asyncio.create_task(
                    self._execute_fetch(
                        key=key,
                        future=future,
                        fetch_callable=fetch_callable,
                        cache_none=cache_none,
                    )
                )

        result = await future
        return result  # type: ignore[no-any-return]

    async def _execute_fetch(
        self,
        key: str,
        future: asyncio.Future[Any],
        fetch_callable: Callable[[], Awaitable[T]],
        cache_none: bool = True,
    ) -> None:
        """Execute underlying fetcher and resolve in-flight future."""
        try:
            val = await fetch_callable()
            if val is not None or cache_none:
                now = time.monotonic()
                self._cache[key] = (now, val)
            if not future.done():
                future.set_result(val)
        except BaseException as err:
            if not future.done():
                future.set_exception(err)
        finally:
            async with self._lock:
                self._inflight.pop(key, None)

    def invalidate(self, key: str) -> None:
        """Invalidate a specific cache key.

        :param key: Cache key to invalidate.
        """
        self._cache.pop(key, None)

    def clear(self) -> None:
        """Clear all cached entries."""
        self._cache.clear()


UNKNOWN_LINE_STATUS = LineStatus()


class TransitProvider(ABC):
    """Abstract base class for all transit provider plugins."""

    provider_id: ClassVar[str]
    supported_modes: ClassVar[set[TransitMode]]
    base_url: ClassVar[str] = ""
    is_internal: ClassVar[bool] = False
    credential_fields: ClassVar[tuple[str, ...]] = ()

    def __init__(
        self,
        session: Any = None,
        cache: DebouncedCache | None = None,
        **kwargs: Any,
    ) -> None:
        """Initialise provider with optional HTTP session and cache."""
        self._session = session
        self._cache = cache or DebouncedCache()
        self._kwargs = kwargs

    def attach_session(self, session: Any) -> None:
        """Attach a shared HTTP client session if one is not already configured."""
        if session is not None and self._session is None:
            self._session = session

    def get_default_headers(self) -> dict[str, str]:
        """Return default HTTP headers for API requests."""
        return {
            "User-Agent": "HomeAssistant-CommuteTracker/1.0",
            "Accept": "application/json",
        }

    def get_default_params(self) -> dict[str, Any]:
        """Return default query parameters to attach to API requests."""
        return {}

    async def async_fetch_json(
        self,
        endpoint_or_url: str,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Fetch and decode JSON payload with session pooling and header/param hooks.

        :param endpoint_or_url: Relative API path or full HTTP(S) URL.
        :param params: Optional request query parameters.
        :param headers: Optional request HTTP headers.
        :return: Decoded JSON response (dict or list).
        :raises aiohttp.ClientResponseError: If the remote server returns an HTTP error.
        """
        if endpoint_or_url.startswith(("http://", "https://")):
            url = endpoint_or_url
        else:
            base = self.base_url.rstrip("/")
            endpoint = endpoint_or_url.lstrip("/")
            url = f"{base}/{endpoint}"

        merged_headers = {**self.get_default_headers(), **(headers or {})}
        merged_params = {**self.get_default_params(), **(params or {})}
        request_params = merged_params if merged_params else None

        if self._session is not None:
            async with self._session.get(
                url, headers=merged_headers, params=request_params
            ) as response:
                response.raise_for_status()
                return await response.json()

        async with aiohttp.ClientSession() as session:
            async with session.get(
                url, headers=merged_headers, params=request_params
            ) as response:
                response.raise_for_status()
                return await response.json()

    async def async_cached_fetch(
        self,
        cache_key: str,
        fetch_callable: Callable[[], Awaitable[T]],
        ttl_seconds: float | None = None,
        cache_none: bool = True,
    ) -> T:
        """Fetch with in-flight debouncing and TTL caching."""
        return await self._cache.async_get_or_set(
            key=cache_key,
            fetch_callable=fetch_callable,
            ttl_seconds=ttl_seconds,
            cache_none=cache_none,
        )

    def clean_stop_name(self, raw_name: str) -> str:
        """Normalise verbose station names into clean display labels."""
        return raw_name.strip()

    def format_route_label(self, line: str, mode: TransitMode) -> str:
        """Format a transit line identifier into a user-facing route label."""
        return line

    def parse_location_progress(
        self,
        departure: DeparturePrediction,
        corridor_stops: list[str],
        stop_names: dict[str, str],
        at_stop_threshold_seconds: int = 45,
    ) -> tuple[str, float] | None:
        """Derive corridor location and progress from provider-specific text."""
        return None

    @property
    def stop_code_guidance(self) -> str:
        """Guidance for users on locating station names or stop identifiers."""
        return "Enter the detailed station name or transit authority stop identifier."

    def adapt_line_status(
        self, raw_payload: Any, mode: TransitMode = TransitMode.BUS
    ) -> LineStatus:
        """Adapt raw vendor status payload into normalised LineStatus."""
        return UNKNOWN_LINE_STATUS

    def build_route_telemetry(
        self,
        route: RouteConfig,
        departures: list[DeparturePrediction],
        line_status: LineStatus | None = None,
        corridor_departures: dict[str, list[DeparturePrediction]] | None = None,
        stop_names: dict[str, str] | None = None,
        active_vehicle_id: str | None = None,
        stop_lead_seconds: dict[str, int] | None = None,
        route_label: str | None = None,
    ) -> RouteTelemetry:
        """Assemble normalised RouteTelemetry domain model."""
        lead_vid = (
            active_vehicle_id
            if active_vehicle_id is not None
            else (departures[0].vehicle_id if departures else None)
        )
        resolved_label = (
            route_label
            if route_label is not None
            else self.format_route_label(line=route.line, mode=route.mode)
        )
        return RouteTelemetry(
            route_id=route.route_id,
            line_id=route.line,
            mode=route.mode,
            departures=departures,
            corridor_departures=corridor_departures or {},
            stop_names=stop_names or {},
            stop_lead_seconds=stop_lead_seconds or {},
            active_vehicle_id=lead_vid,
            line_status=line_status or UNKNOWN_LINE_STATUS,
            route_label=resolved_label,
        )

    async def async_fetch_line_status(self, line_id: str, mode: TransitMode) -> Any:
        """Fetch raw operational line status from provider API."""
        raise NotImplementedError

    async def async_get_line_status(
        self, line_id: str, mode: TransitMode
    ) -> LineStatus:
        """Retrieve operational line status with debounced caching."""
        cache_key = f"{self.provider_id}_status_{line_id}"

        async def _fetch() -> LineStatus:
            try:
                raw = await self.async_fetch_line_status(line_id=line_id, mode=mode)
                if raw is None:
                    return UNKNOWN_LINE_STATUS
                return self.adapt_line_status(raw_payload=raw, mode=mode)
            except NotImplementedError:
                return UNKNOWN_LINE_STATUS
            except Exception as err:
                _LOGGER.warning(
                    "Failed to fetch line status for %s:%s: %s",
                    self.provider_id,
                    line_id,
                    err,
                )
                return UNKNOWN_LINE_STATUS

        return await self.async_cached_fetch(cache_key=cache_key, fetch_callable=_fetch)

    async def async_validate_line(self, line_id: str, mode: TransitMode) -> bool:
        """Validate whether a line identifier is recognised by the provider."""
        return True

    async def async_validate_stop(
        self,
        line_id: str,
        stop_id_or_name: str,
        mode: TransitMode,
    ) -> tuple[bool, str | None, str | None]:
        """Validate whether a stop is recognised along a line."""
        return True, stop_id_or_name, stop_id_or_name

    async def async_get_corridor_stops(
        self,
        line_id: str,
        boarding_stop: str,
        mode: TransitMode = TransitMode.BUS,
        direction: str = "all",
        target_time_window_seconds: int | None = None,
        alighting_stop: str | None = None,
    ) -> list[CorridorStop]:
        """Discover and order upstream corridor stops leading to the boarding stop."""
        return []

    async def async_get_corridor_lead_times(
        self,
        line_id: str,
        corridor_stops: list[str],
        boarding_stop: str | None = None,
    ) -> dict[str, int]:
        """Return scheduled lead seconds per corridor stop when supported."""
        return {}

    async def async_resolve_stop_names(self, stop_ids: Sequence[str]) -> dict[str, str]:
        """Resolve stop identifiers to human-readable stop names when supported."""
        return {}

    async def async_search_stops(
        self,
        query: str,
        line_id: str | None = None,
        mode: TransitMode | None = None,
    ) -> list[CorridorStop]:
        """Search for candidate stops matching a name or stop identifier."""
        return []

    @abstractmethod
    async def async_get_telemetry(self, route: RouteConfig) -> RouteTelemetry:
        """Retrieve live telemetry and predictions for a configured route."""


class HttpAdaptorMixin:
    """Optional HTTP fetching and payload adaptation hooks for REST transit APIs."""

    def adapt_departures(
        self,
        raw_payload: Any,
        target_stop: str | None = None,
        line_id: str | None = None,
        **kwargs: Any,
    ) -> list[DeparturePrediction]:
        """Adapt raw vendor departures payload into sorted predictions."""
        raise NotImplementedError

    def adapt_journey(
        self,
        raw_payload: Any,
        origin: str,
        destination: str,
        reference_time_iso: str | None = None,
    ) -> list[DeparturePrediction]:
        """Adapt raw vendor journey payload into sorted predictions."""
        raise NotImplementedError

    def adapt_stop_names(self, raw_payload: Any) -> dict[str, str]:
        """Extract mapping of stop identifier to clean station name."""
        raise NotImplementedError

    async def async_fetch_line_arrivals(self, line_id: str, mode: TransitMode) -> Any:
        """Fetch arrival predictions across an entire line."""
        raise NotImplementedError

    async def async_fetch_stop_arrivals(
        self,
        stop_id: str,
        line_id: str | None = None,
        mode: TransitMode = TransitMode.BUS,
    ) -> Any:
        """Fetch arrival predictions for a specific stop or station."""
        raise NotImplementedError

    async def async_fetch_journey(
        self, origin: str, destination: str, mode: TransitMode
    ) -> Any:
        """Fetch point-to-point journey or itinerary plans."""
        raise NotImplementedError

    async def async_fetch_route_sequence(
        self, line_id: str, direction: str = "all"
    ) -> Any:
        """Fetch raw route sequence or station list for a line."""
        raise NotImplementedError

    async def async_fetch_timetable(
        self, line_id: str, from_stop_id: str
    ) -> dict[str, Any] | None:
        """Fetch scheduled timetable for a line from an origin stop point."""
        raise NotImplementedError

    def parse_route_sequences(
        self, sequence_payload: dict[str, Any] | list[Any]
    ) -> list[list[CorridorStop]]:
        """Parse provider sequence payload into normalised branches of CorridorStop."""
        raise NotImplementedError


class ProviderValidationError(TypeError):
    """Raised when a transit provider class fails contract validation."""


def _freeze_credential_value(value: Any) -> Any:
    """Convert nested credential values into hashable structures for cache keys."""
    if isinstance(value, dict):
        return tuple(
            sorted((str(k), _freeze_credential_value(v)) for k, v in value.items())
        )
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_credential_value(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(_freeze_credential_value(v) for v in value)
    return value


class TransitProviderRegistry:
    """Dynamic discovery and lifecycle registry for transit providers."""

    def __init__(
        self,
        cache: DebouncedCache | None = None,
        session: Any = None,
    ) -> None:
        """Initialise registry with shared caching layer and optional HTTP session."""
        self._providers: dict[str, type[TransitProvider]] = {}
        self._instances: dict[
            tuple[str, tuple[tuple[str, Any], ...]], TransitProvider
        ] = {}
        self._default_credentials: dict[str, dict[str, Any]] = {}
        self._cache = cache or DebouncedCache()
        self._session = session
        self._discovered: bool = False

    def attach_session(self, session: Any) -> None:
        """Attach a shared HTTP client session if one is not already configured."""
        if session is None or self._session is not None:
            return
        self._session = session
        for instance in self._instances.values():
            instance.attach_session(session=session)

    @property
    def registered_provider_ids(self) -> set[str]:
        """Return set of registered provider identifiers."""
        return set(self._providers.keys())

    @property
    def consumer_provider_ids(self) -> set[str]:
        """Return registered provider IDs suitable for consumer UI setup."""
        return {
            pid
            for pid, provider_cls in self._providers.items()
            if not provider_cls.is_internal
        }

    @property
    def consumer_credential_fields(self) -> tuple[str, ...]:
        """Return deduplicated credential field names across consumer providers."""
        seen: list[str] = []
        for pid in sorted(self.consumer_provider_ids):
            for field_name in self._providers[pid].credential_fields:
                if field_name not in seen:
                    seen.append(field_name)
        return tuple(seen)

    @property
    def all_credential_fields(self) -> set[str]:
        """Return all declared credential field names across registered providers."""
        return {
            field_name
            for provider_cls in self._providers.values()
            for field_name in provider_cls.credential_fields
        }

    @classmethod
    def validate_provider(cls, provider_cls: type[Any]) -> None:
        """Validate whether a provider class satisfies the plugin contract.

        Checks:
        1. Subclass of TransitProvider and not TransitProvider itself.
        2. Non-abstract concrete implementation.
        3. Non-empty string provider_id.
        4. Non-empty set of TransitMode instances for supported_modes.
        5. Required callable methods present:
           - async_get_line_status
           - async_get_telemetry

        :param provider_cls: Class to inspect and validate.
        :raises ProviderValidationError: If any contract requirement is violated.
        """
        if not isinstance(provider_cls, type):
            msg = (
                f"Expected provider class to be a type, got "
                f"{type(provider_cls).__name__}"
            )
            raise ProviderValidationError(msg)

        if (
            not issubclass(provider_cls, TransitProvider)
            or provider_cls is TransitProvider
        ):
            msg = (
                f"{provider_cls.__name__} must be a concrete subclass of "
                f"TransitProvider"
            )
            raise ProviderValidationError(msg)

        if inspect.isabstract(provider_cls):
            abstract_methods = ", ".join(
                sorted(getattr(provider_cls, "__abstractmethods__", set()))
            )
            msg = (
                f"{provider_cls.__name__} has unimplemented abstract methods: "
                f"{abstract_methods}"
            )
            raise ProviderValidationError(msg)

        provider_id = getattr(provider_cls, "provider_id", None)
        if not isinstance(provider_id, str) or not provider_id.strip():
            msg = (
                f"{provider_cls.__name__} must define a non-empty string 'provider_id'"
            )
            raise ProviderValidationError(msg)

        supported_modes = getattr(provider_cls, "supported_modes", None)
        if not isinstance(supported_modes, (set, frozenset)) or not supported_modes:
            msg = (
                f"{provider_cls.__name__} must define a non-empty set for "
                f"'supported_modes'"
            )
            raise ProviderValidationError(msg)

        if not all(isinstance(m, TransitMode) for m in supported_modes):
            msg = (
                f"All members of {provider_cls.__name__}.supported_modes "
                f"must be TransitMode instances"
            )
            raise ProviderValidationError(msg)

        for method_name in (
            "async_get_line_status",
            "async_get_telemetry",
        ):
            method = getattr(provider_cls, method_name, None)
            if not callable(method):
                msg = (
                    f"{provider_cls.__name__} missing required callable method "
                    f"'{method_name}'"
                )
                raise ProviderValidationError(msg)

    @classmethod
    def is_valid_provider(cls, provider_cls: type[Any]) -> bool:
        """Check if a provider class satisfies contract without raising errors.

        :param provider_cls: Class to inspect.
        :return: True if valid, False otherwise.
        """
        try:
            cls.validate_provider(provider_cls=provider_cls)
            return True
        except ProviderValidationError:
            return False

    def register(self, provider_cls: type[TransitProvider]) -> type[TransitProvider]:
        """Register a provider class with the registry.

        :param provider_cls: Subclass of TransitProvider.
        :return: The registered class.
        :raises ProviderValidationError: If the provider fails contract validation.
        """
        self.validate_provider(provider_cls=provider_cls)
        self._providers[provider_cls.provider_id] = provider_cls
        return provider_cls

    def configure_provider(
        self, provider_id: str, **credentials: Any
    ) -> TransitProvider:
        """Commit default credentials for a provider and return its instance."""
        if provider_id not in self._providers:
            raise KeyError(f"Unknown transit provider: {provider_id}")

        cred_kwargs = {
            key: value
            for key, value in credentials.items()
            if key != "session" and value is not None
        }
        self._default_credentials[provider_id] = dict(cred_kwargs)
        return self.get_provider(provider_id=provider_id, **cred_kwargs)

    def get_provider(self, provider_id: str, **kwargs: Any) -> TransitProvider:
        """Retrieve or instantiate a provider keyed by identifier and credentials."""
        if provider_id not in self._providers:
            raise KeyError(f"Unknown transit provider: {provider_id}")

        explicit_session = kwargs.get("session")
        cred_kwargs = {
            key: value
            for key, value in kwargs.items()
            if key != "session" and value is not None
        }
        effective_creds = (
            cred_kwargs
            if cred_kwargs
            else self._default_credentials.get(provider_id, {})
        )

        fingerprint = tuple(
            sorted(
                (key, _freeze_credential_value(value))
                for key, value in effective_creds.items()
            )
        )
        cache_key = (provider_id, fingerprint)

        if cache_key not in self._instances or explicit_session is not None:
            provider_cls = self._providers[provider_id]
            init_kwargs: dict[str, Any] = dict(effective_creds)
            resolved_session = (
                explicit_session if explicit_session is not None else self._session
            )
            if resolved_session is not None:
                init_kwargs["session"] = resolved_session
            instance = provider_cls(cache=self._cache, **init_kwargs)
            if explicit_session is None:
                self._instances[cache_key] = instance
            return instance

        return self._instances[cache_key]

    def discover_providers(self, force: bool = False) -> None:
        """Dynamically discover and register providers located in this package.

        :param force: If True, re-scan and register providers even if already
            discovered.
        """
        if self._discovered and not force:
            return

        package_dir = Path(__file__).parent
        package_name = "custom_components.commute_tracker.providers"

        for _, module_name, _ in pkgutil.iter_modules([str(package_dir)]):
            if module_name in {"base", "__init__"}:
                continue
            full_module_name = f"{package_name}.{module_name}"
            module = importlib.import_module(full_module_name)
            for attribute_name in dir(module):
                attr = getattr(module, attribute_name)
                if (
                    isinstance(attr, type)
                    and issubclass(attr, TransitProvider)
                    and self.is_valid_provider(provider_cls=attr)
                ):
                    self.register(provider_cls=attr)

        self._discovered = True

    async def async_discover_providers(self, force: bool = False) -> None:
        """Asynchronously discover providers using the default executor thread.

        :param force: If True, re-scan and register providers even if already
            discovered.
        """
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, self.discover_providers, force)
