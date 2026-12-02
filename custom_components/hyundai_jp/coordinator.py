"""Japan vehicle polling, commands, camera state and diagnostics."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
import datetime as dt
from datetime import timedelta
import logging
import time
from typing import Any, Literal, TypeVar

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_PIN,
    CONF_SCAN_INTERVAL,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from ._api import (
    ClimateRequestOptions,
    POIInfo,
    ScheduleChargingClimateRequestOptions,
    SVMDetails,
    Token,
    VehicleManager,
    WindowRequestOptions,
)
from ._api.const import ORDER_STATUS, WINDOW_STATE
from ._api.exceptions import (
    APIError,
    AuthenticationError,
    BluelinkError,
    RateLimitingError,
    RequestTimeoutError,
    UnsupportedControlError,
)
from .command_state import PendingCommandTracker
from .const import (
    CONF_ENABLE_GEOLOCATION_ENTITY,
    CONF_FORCE_REFRESH_INTERVAL,
    CONF_NO_FORCE_REFRESH_HOUR_FINISH,
    CONF_NO_FORCE_REFRESH_HOUR_START,
    CONF_TOKEN,
    CONF_USE_EMAIL_WITH_GEOCODE_API,
    DEFAULT_ENABLE_GEOLOCATION_ENTITY,
    DEFAULT_FORCE_REFRESH_INTERVAL,
    DEFAULT_NO_FORCE_REFRESH_HOUR_FINISH,
    DEFAULT_NO_FORCE_REFRESH_HOUR_START,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_USE_EMAIL_WITH_GEOCODE_API,
    DOMAIN,
    OffPeakChargingMode,
)
from .svm_cache import SVMImageCache

_LOGGER = logging.getLogger(__name__)

# Sent by set_svm_dewarp and consumed by the SVM image entities.
SIGNAL_SVM_RENDER = DOMAIN + "_{}_svm_render"
PollMode = Literal["check", "cached", "force"]
_T = TypeVar("_T")


def _restore_token(data: object, username: str) -> Token | None:
    """Fall back to sign-in for missing, malformed or mismatched sessions."""
    if (
        not isinstance(data, dict)
        or data.get("username") != username
        or not isinstance(data.get("access_token"), str)
        or not data["access_token"]
        or not isinstance(data.get("valid_until"), str)
    ):
        return None
    try:
        return Token.from_dict(data)
    except ValueError:
        return None


class _ConfirmedCommandRefreshError(HomeAssistantError):
    """A successful service result could not be followed by updated telemetry."""

    action_submitted = True
    request_rejected = False


class _ClimateRestartNotSubmittedError(HomeAssistantError):
    """The stop stage may have run, but the requested target was never sent."""

    action_submitted = False
    request_rejected = True


class _UnconfirmedCommandError(HomeAssistantError):
    """A submitted command has a known, unsuccessful confirmation outcome."""

    action_submitted = True
    request_rejected = False


type HyundaiJPConfigEntry = ConfigEntry[JapanDataUpdateCoordinator]


class JapanDataUpdateCoordinator(DataUpdateCoordinator[None]):
    """Manage Japan commands, polling, camera state and completion tracking."""

    _POST_COMMAND_WATCH_SECONDS = 120
    _POST_COMMAND_POLL_INTERVAL_SECONDS = 2

    def __init__(self, hass: HomeAssistant, config_entry: HyundaiJPConfigEntry) -> None:
        """Initialize."""
        self._initialize_runtime_state()

        username = config_entry.data[CONF_USERNAME]
        self.vehicle_manager = VehicleManager(
            username=username,
            password=config_entry.data[CONF_PASSWORD],
            pin=config_entry.data[CONF_PIN],
            geocode_api_enable=config_entry.options.get(
                CONF_ENABLE_GEOLOCATION_ENTITY, DEFAULT_ENABLE_GEOLOCATION_ENTITY
            ),
            geocode_api_use_email=config_entry.options.get(
                CONF_USE_EMAIL_WITH_GEOCODE_API, DEFAULT_USE_EMAIL_WITH_GEOCODE_API
            ),
            token=_restore_token(config_entry.data.get(CONF_TOKEN), username),
        )
        self.scan_interval: int = (
            config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL) * 60
        )
        self.force_refresh_interval: int = (
            config_entry.options.get(
                CONF_FORCE_REFRESH_INTERVAL, DEFAULT_FORCE_REFRESH_INTERVAL
            )
            * 60
        )
        self.no_force_refresh_hour_start: int = config_entry.options.get(
            CONF_NO_FORCE_REFRESH_HOUR_START, DEFAULT_NO_FORCE_REFRESH_HOUR_START
        )
        self.no_force_refresh_hour_finish: int = config_entry.options.get(
            CONF_NO_FORCE_REFRESH_HOUR_FINISH, DEFAULT_NO_FORCE_REFRESH_HOUR_FINISH
        )

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
            update_interval=timedelta(
                seconds=min(self.scan_interval, self.force_refresh_interval)
            ),
        )
        _LOGGER.debug(
            "%s - Polling configured: scan_interval=%ds, "
            "force_refresh_interval=%ds, update_interval=%ds, "
            "no_force_refresh_hours=%d-%d",
            DOMAIN,
            self.scan_interval,
            self.force_refresh_interval,
            min(self.scan_interval, self.force_refresh_interval),
            self.no_force_refresh_hour_start,
            self.no_force_refresh_hour_finish,
        )

    def _initialize_runtime_state(self) -> None:
        """Create owned state before scheduling any vehicle or camera work."""
        self._action_lock = asyncio.Lock()
        self._closing = False
        self._shutdown_task: asyncio.Task[None] | None = None
        self._api_jobs: set[asyncio.Future[Any]] = set()
        self._svm = SVMImageCache()
        self._failed_vehicles: set[str] = set()
        self._vehicle_failures: dict[str, int] = {}
        self._pending_commands = PendingCommandTracker(self._notify_pending_change)
        self._force_refresh_failures: dict[str, int] = {}
        self._force_refresh_retry_at: dict[str, float] = {}
        self._post_command_watch_tasks: dict[str, asyncio.Task[None]] = {}
        self._post_command_watch_deadlines: dict[str, float] = {}
        self._post_command_watch_diagnostics: dict[str, dict[str, Any]] = {}

    @callback
    def _notify_pending_change(self) -> None:
        """Publish progress without treating a cached poll as successful."""
        self.async_update_listeners()

    @callback
    def async_update_listeners(self) -> None:
        self._pending_commands.observe(self.vehicle_manager.vehicles)
        super().async_update_listeners()

    def get_pending_target(self, vehicle_id: str, actuator: str) -> bool | None:
        return self._pending_commands.target(vehicle_id, actuator)

    def get_pending_status(self, vehicle_id: str, actuator: str) -> str | None:
        return self._pending_commands.phase(vehicle_id, actuator)

    def get_pending_command_diagnostics(self) -> list[dict[str, Any]]:
        return self._pending_commands.diagnostics()

    async def _async_api_job(self, target: Callable[..., _T], *args: Any) -> _T:
        """Keep executor work owned until completion, even if its caller cancels."""
        if self._closing:
            raise HomeAssistantError("The integration is shutting down")
        job = asyncio.ensure_future(self.hass.async_add_executor_job(target, *args))
        self._api_jobs.add(job)
        job.add_done_callback(self._api_job_finished)
        return await asyncio.shield(job)

    @callback
    def _api_job_finished(self, job: asyncio.Future[Any]) -> None:
        self._api_jobs.discard(job)
        if not job.cancelled():
            job.exception()

    async def _async_close_manager(self) -> None:
        async with self._action_lock:
            await asyncio.gather(*self._api_jobs, return_exceptions=True)
            await self.hass.async_add_executor_job(self.vehicle_manager.close)

    async def _async_poll_data(self) -> None:
        """Update data via library. Called by update_coordinator periodically.

        Allow to update for the first time without further checking
        Allow force update, if time diff between latest update and `now` is greater than force refresh delta
        """
        _LOGGER.debug(
            "%s - _async_update_data called, scan_interval=%ds, force_refresh_interval=%ds",
            DOMAIN,
            self.scan_interval,
            self.force_refresh_interval,
        )
        try:
            await self.async_check_and_refresh_token()
        except AuthenticationError as AuthError:
            raise ConfigEntryAuthFailed(AuthError) from AuthError
        except RateLimitingError as err:
            raise UpdateFailed(
                "Bluelink request limit reached; delaying the next poll",
                retry_after=2 * 60 * 60,
            ) from err
        except Exception as err:
            # Transient API errors must be surfaced as UpdateFailed rather than
            # propagating as unexpected exceptions.  HA's update coordinator
            # counts unexpected exceptions and cancels the config entry after
            # enough consecutive failures, which makes all entities permanently
            # unavailable until the integration is manually reloaded.
            # Raising UpdateFailed(retry_after=60) keeps entities temporarily
            # unavailable and schedules an automatic retry after 60 seconds
            # instead of waiting for the next full poll interval.
            # See: https://github.com/Hyundai-Kia-Connect/kia_uvo/issues/1538
            raise UpdateFailed(
                f"Token refresh failed, will retry in 60s: {err}",
                retry_after=60,
            ) from err
        current_hour = dt_util.now().hour

        in_force_window = (
            (self.no_force_refresh_hour_start <= self.no_force_refresh_hour_finish)
            and (
                current_hour < self.no_force_refresh_hour_start
                or current_hour >= self.no_force_refresh_hour_finish
            )
        ) or (
            (self.no_force_refresh_hour_start >= self.no_force_refresh_hour_finish)
            and (
                current_hour < self.no_force_refresh_hour_start
                and current_hour >= self.no_force_refresh_hour_finish
            )
        )

        await self._async_poll_vehicles(mode="check" if in_force_window else "cached")

    async def _async_update_all_unlocked(self) -> None:
        """Update vehicle data."""
        await self.async_check_and_refresh_token()
        await self._async_poll_vehicles(mode="cached")
        self.async_set_updated_data(self.data)

    async def _async_force_update_all_unlocked(self) -> None:
        """Force refresh vehicle data and update it."""
        await self.async_check_and_refresh_token()
        try:
            await self._async_poll_vehicles(mode="force")
        finally:
            # Publish successful vehicles even when another refresh failed.
            self.async_set_updated_data(self.data)

    async def _async_poll_vehicles(self, *, mode: PollMode) -> None:
        """Poll each vehicle on its own so one failing vehicle can't fail all.

        APIError is vehicle-scoped. Rate limiting and unknown exceptions are
        account-scoped and raise UpdateFailed so Home Assistant backs off.
        """
        failed: set[str] = set()
        auth_recovered = False
        for vehicle_id in list(self.vehicle_manager.vehicles):
            try:
                try:
                    await self._async_poll_vehicle(vehicle_id, mode=mode)
                except AuthenticationError:
                    await self._async_api_job(
                        self.vehicle_manager.invalidate_access_token
                    )
                    if mode == "force" or auth_recovered:
                        # Never replay a forced refresh, and refresh at most
                        # once per account poll even if several cars reject it.
                        raise
                    auth_recovered = True
                    try:
                        await self.async_check_and_refresh_token()
                    except AuthenticationError as err:
                        raise ConfigEntryAuthFailed(
                            "Bluelink authentication could not be renewed"
                        ) from err
                    # Recovery only repeats a cached read, never a car wake-up.
                    await self._async_poll_vehicle(vehicle_id, mode="cached")
            except AuthenticationError as err:
                failed.add(vehicle_id)
                self._record_vehicle_failure(vehicle_id, err)
            except ConfigEntryAuthFailed:
                raise
            except RateLimitingError as err:
                raise UpdateFailed(
                    f"Rate limited by the API: {err}", retry_after=2 * 60 * 60
                ) from err
            except APIError as err:
                failed.add(vehicle_id)
                self._record_vehicle_failure(vehicle_id, err)
            except Exception as err:
                # UpdateFailed is logged without a traceback.
                _LOGGER.exception("%s - Error communicating with API", DOMAIN)
                raise UpdateFailed(f"Error communicating with API: {err}") from err
            else:
                vehicle = self.vehicle_manager.vehicles[vehicle_id]
                if vehicle.enabled:
                    self._record_vehicle_success(vehicle_id)
        active = self.vehicle_manager.vehicles.keys()
        self._failed_vehicles.intersection_update(active)
        for vehicle_id in list(self._vehicle_failures):
            if vehicle_id not in active:
                del self._vehicle_failures[vehicle_id]
        for state in (self._force_refresh_failures, self._force_refresh_retry_at):
            for vehicle_id in list(state):
                if vehicle_id not in active:
                    del state[vehicle_id]
        if failed and mode == "force":
            raise HomeAssistantError(
                "Fresh vehicle status could not be retrieved for "
                f"{len(failed)} vehicle(s); cached status is not refresh confirmation"
            )
        if (
            failed
            and len(failed) == len(self.vehicle_manager.vehicles)
            and auth_recovered
        ):
            raise UpdateFailed(
                "Vehicle status was rejected after renewing authentication"
            )

    async def _async_poll_vehicle(self, vehicle_id: str, *, mode: PollMode) -> None:
        """Update one vehicle, falling back to the cached state if a force fails."""
        if mode == "check" and time.monotonic() < self._force_refresh_retry_at.get(
            vehicle_id, 0
        ):
            mode = "cached"
        try:
            if mode == "check":
                await self._async_api_job(
                    self.vehicle_manager.check_and_force_update_vehicle,
                    self.force_refresh_interval,
                    vehicle_id,
                )
            elif mode == "force":
                await self._async_api_job(
                    self.vehicle_manager.force_refresh_vehicle_state, vehicle_id
                )
            else:
                await self._async_api_job(
                    self.vehicle_manager.update_vehicle_with_cached_state, vehicle_id
                )
        except AuthenticationError, RateLimitingError:
            raise
        except Exception as err:
            if mode in ("cached", "force"):
                raise
            failures = self._force_refresh_failures.get(vehicle_id, 0) + 1
            self._force_refresh_failures[vehicle_id] = failures
            delay = min(15 * 60 * 2 ** min(failures - 1, 3), 2 * 60 * 60)
            self._force_refresh_retry_at[vehicle_id] = time.monotonic() + delay
            _LOGGER.warning(
                "%s - Periodic force refresh failed (%s); using cached status "
                "and delaying the next wake-up by %ss",
                DOMAIN,
                type(err).__name__,
                delay,
            )
            await self._async_api_job(
                self.vehicle_manager.update_vehicle_with_cached_state, vehicle_id
            )
        else:
            if mode != "cached":
                self._force_refresh_failures.pop(vehicle_id, None)
                self._force_refresh_retry_at.pop(vehicle_id, None)

    def _record_vehicle_success(self, vehicle_id: str) -> None:
        """A successful state read recovers this car, not the whole account."""
        self._failed_vehicles.discard(vehicle_id)
        self._vehicle_failures.pop(vehicle_id, None)

    def _record_vehicle_failure(self, vehicle_id: str, err: Exception) -> None:
        self._failed_vehicles.add(vehicle_id)
        self._log_vehicle_failure(vehicle_id, err)

    def _publish_vehicle_state(self) -> None:
        """Publish local recovery without clearing an account error/backoff."""
        if self.last_update_success:
            self.async_set_updated_data(self.data)
        else:
            self.async_update_listeners()

    async def _async_read_vehicle_state(
        self, vehicle_id: str, reader: Callable[[str], None]
    ) -> None:
        """Record the outcome of one state read; never replay a command."""
        vehicle = self.vehicle_manager.get_vehicle(vehicle_id)
        try:
            await self._async_run_executor_job(reader, vehicle_id)
        except AuthenticationError, RateLimitingError:
            # Account failures retain their existing handling and are never
            # interpreted as successful state reads or retried here.
            raise
        except Exception as err:
            self._record_vehicle_failure(vehicle_id, err)
            raise
        else:
            if vehicle.enabled:
                self._record_vehicle_success(vehicle_id)

    def _log_vehicle_failure(self, vehicle_id: str, err: Exception) -> None:
        vehicle = self.vehicle_manager.vehicles[vehicle_id]
        failures = self._vehicle_failures.get(vehicle_id, 0) + 1
        self._vehicle_failures[vehicle_id] = failures
        _LOGGER.warning(
            "%s - Failed to update %s (%s): %s: %s",
            DOMAIN,
            vehicle.name,
            vehicle_id,
            type(err).__name__,
            err,
        )
        if failures == 3:
            # A vehicle the backend no longer serves (e.g. a sold car) fails
            # every poll; stop polling it by disabling the device in HA.
            _LOGGER.warning(
                "%s - Vehicle %s (%s) failed %s state reads in a row. If the backend "
                "no longer serves it, disable its device in Home Assistant "
                "to stop polling it.",
                DOMAIN,
                vehicle.name,
                vehicle_id,
                failures,
            )

    def vehicle_available(self, vehicle_id: str) -> bool:
        """Return False if the vehicle's last poll failed."""
        return vehicle_id not in self._failed_vehicles

    async def async_supports_svm(self, vehicle_id: str) -> bool:
        """Return whether the given vehicle supports SVM.

        Read the profile capability cached on the vehicle; no request is needed.
        """
        vehicle = self.vehicle_manager.vehicles.get(vehicle_id)
        if vehicle is None:
            return False
        return bool(vehicle.supports.svm)

    def svm_dewarp_enabled(self, vehicle_id: str) -> bool:
        """Return the per-vehicle SVM fisheye dewarp preference."""
        return self._svm.dewarp_enabled(vehicle_id)

    def set_svm_dewarp(self, vehicle_id: str, enabled: bool) -> None:
        """Set the per-vehicle SVM fisheye dewarp preference."""
        self._svm.set_dewarp(vehicle_id, enabled)
        # The render key changes with the toggle, but captured_at does not —
        # without this signal the image proxy keeps serving the pre-toggle
        # image until the next capture.
        async_dispatcher_send(self.hass, SIGNAL_SVM_RENDER.format(vehicle_id))

    def get_cached_svm_details(self, vehicle_id: str) -> SVMDetails | None:
        """Return cached SVM details for a vehicle, or None if not yet fetched."""
        return self._svm.get_details(vehicle_id)

    @callback
    def _sync_vehicle_enabled_states(self) -> None:
        """Stop polling vehicles whose device the user disabled in HA."""
        config_entry = self.config_entry
        assert config_entry is not None
        registry = dr.async_get(self.hass)
        for vehicle_id, vehicle in self.vehicle_manager.vehicles.items():
            device = registry.async_get_device_by_identifier(
                (DOMAIN, vehicle_id), config_entry.entry_id
            )
            if device is None and vehicle.VIN:
                device = registry.async_get_device_by_identifier(
                    (DOMAIN, f"vin:{vehicle.VIN}"), config_entry.entry_id
                )
            if device is not None and device.disabled:
                self.vehicle_manager.disable_vehicle(vehicle_id)
            else:
                self.vehicle_manager.enable_vehicle(vehicle_id)

    async def async_start_climate_default(self, vehicle_id: str) -> None:
        """Start climate with default options (API fills sensible defaults)."""
        await self.async_start_climate(vehicle_id, ClimateRequestOptions())

    @staticmethod
    def _schedule_for_departure(
        departure_num: int,
        departure: ScheduleChargingClimateRequestOptions.DepartureOptions,
    ) -> ScheduleChargingClimateRequestOptions:
        """Select one slot without copying stale telemetry into other fields."""
        if type(departure_num) is not int or departure_num not in (1, 2):
            raise ValueError("Departure must be 1 or 2")
        return ScheduleChargingClimateRequestOptions(
            first_departure=departure if departure_num == 1 else None,
            second_departure=departure if departure_num == 2 else None,
        )

    async def async_set_schedule_charge_enabled(
        self, vehicle_id: str, enabled: bool
    ) -> None:
        """Toggle scheduled charging without replacing departure settings."""
        await self.async_schedule_charging_and_climate(
            vehicle_id, ScheduleChargingClimateRequestOptions(charging_enabled=enabled)
        )

    async def async_set_off_peak_charge_only_enabled(
        self, vehicle_id: str, enabled: bool
    ) -> None:
        """Change only the off-peak priority flag."""
        await self.async_schedule_charging_and_climate(
            vehicle_id,
            ScheduleChargingClimateRequestOptions(off_peak_charge_only_enabled=enabled),
        )

    async def async_set_off_peak_charging(
        self,
        vehicle_id: str,
        *,
        mode: OffPeakChargingMode | None = None,
        start: dt.time | None = None,
        end: dt.time | None = None,
    ) -> None:
        """Change only the requested mode and/or off-peak window fields."""
        options = ScheduleChargingClimateRequestOptions(
            off_peak_start_time=start, off_peak_end_time=end
        )
        if mode is not None:
            options.charging_enabled = mode is not OffPeakChargingMode.OFF
            if mode is not OffPeakChargingMode.OFF:
                options.off_peak_charge_only_enabled = mode is OffPeakChargingMode.TIME
        await self.async_schedule_charging_and_climate(vehicle_id, options)

    async def async_set_departure_enabled(
        self, vehicle_id: str, departure_num: int, enabled: bool
    ) -> None:
        """Toggle one departure; explicitly enable its reservation when needed."""
        options = self._schedule_for_departure(
            departure_num,
            ScheduleChargingClimateRequestOptions.DepartureOptions(enabled=enabled),
        )
        if enabled:
            options.charging_enabled = True
        await self.async_schedule_charging_and_climate(vehicle_id, options)

    async def async_set_departure_climate_enabled(
        self, vehicle_id: str, departure_num: int, enabled: bool
    ) -> None:
        """Change climate for one departure, preserving the other slot."""
        options = self._schedule_for_departure(
            departure_num,
            ScheduleChargingClimateRequestOptions.DepartureOptions(
                climate_enabled=enabled
            ),
        )
        await self.async_schedule_charging_and_climate(vehicle_id, options)

    async def async_set_departure_defrost(
        self, vehicle_id: str, departure_num: int, enabled: bool
    ) -> None:
        """Change defrost for one departure, preserving the other slot."""
        options = self._schedule_for_departure(
            departure_num,
            ScheduleChargingClimateRequestOptions.DepartureOptions(defrost=enabled),
        )
        await self.async_schedule_charging_and_climate(vehicle_id, options)

    async def _async_save_token(self) -> None:
        """Persist the latest token into the config entry."""
        config_entry = self.config_entry
        assert config_entry is not None
        token = self.vehicle_manager.token
        if token is None:
            return
        new_token = token.to_dict()
        # Only update if token actually changed
        if new_token and new_token != config_entry.data.get(CONF_TOKEN):
            updated_data = {**config_entry.data, CONF_TOKEN: new_token}
            self.hass.config_entries.async_update_entry(config_entry, data=updated_data)

    def _ensure_not_closing(self) -> None:
        if self._closing:
            raise HomeAssistantError("The integration is shutting down")

    @asynccontextmanager
    async def _async_region_operation(self) -> AsyncIterator[None]:
        self._ensure_not_closing()
        if self._action_lock.locked():
            raise HomeAssistantError("Another vehicle operation is in progress")
        async with self._action_lock:
            yield

    async def _async_complete_operation(self, operation: Awaitable[_T]) -> _T:
        """Finish Japan work before propagating cancellation to its lock owner."""
        task = asyncio.ensure_future(operation)
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
            except asyncio.CancelledError:
                if task.cancelled():
                    raise
                cancelled = True
            except Exception:
                if cancelled:
                    raise asyncio.CancelledError from None
                raise
            else:
                if cancelled:
                    raise asyncio.CancelledError
                return result

    async def _async_run_executor_job(
        self, target: Callable[..., _T], *args: Any
    ) -> _T:
        """Drain non-cancellable executor work before releasing Japan's lock."""
        return await self._async_complete_operation(self._async_api_job(target, *args))

    async def async_shutdown(self) -> None:
        """Share one shielded cleanup across explicit and HA unload callbacks."""
        self._closing = True
        self._pending_commands.close()
        shutdown = self._shutdown_task
        if shutdown is None:
            shutdown = self._shutdown_task = asyncio.create_task(
                self._async_shutdown_resources(), name="Hyundai Bluelink JP shutdown"
            )
        await self._async_complete_operation(shutdown)

    async def _async_shutdown_resources(self) -> None:
        """Stop scheduling and drain work before releasing owned resources."""
        errors: list[tuple[str, BaseException]] = []

        async def cleanup(stage: str, operation: Awaitable[None]) -> bool:
            try:
                await operation
            except (Exception, asyncio.CancelledError) as err:
                errors.append((stage, err))
                _LOGGER.warning(
                    "Japan shutdown %s failed (%s)", stage, type(err).__name__[:64]
                )
                return False
            return True

        await cleanup("polling", super().async_shutdown())
        await cleanup("state watchers", self._async_stop_post_command_state_watchers())
        if not await cleanup("vehicle manager", self._async_close_manager()):
            # The manager normally owns API cleanup. If it fails before doing
            # so, still attempt to release the already-created API resources.
            await cleanup("vehicle API", self._async_close_api())
        if errors:
            stage, error = errors[0]
            if isinstance(error, asyncio.CancelledError):
                raise error from None
            # HA also invokes this method directly from its unload callback.
            # Keep vendor exception text out of that task's error logger.
            raise HomeAssistantError(
                f"Japan shutdown {stage} failed ({type(error).__name__[:64]})"
            ) from None

    async def _async_close_api(self) -> None:
        async with self._action_lock:
            close = getattr(self.vehicle_manager.api, "close", None)
            if callable(close):
                await self._async_complete_operation(
                    self.hass.async_add_executor_job(close)
                )

    async def _async_update_data(self) -> None:
        if self._closing:
            return
        if self._action_lock.locked():
            return
        async with self._action_lock:
            await self._async_update_data_unlocked()

    async def _async_update_data_unlocked(self) -> None:
        await self._async_complete_operation(self._async_poll_data())

    async def async_update_all(self) -> None:
        """Update vehicle data while preserving Japan's operation lock."""
        async with self._async_region_operation():
            await self._async_complete_operation(self._async_update_all_unlocked())

    async def async_force_update_all(self) -> None:
        """Force refresh vehicle data while preserving Japan's operation lock."""
        self._ensure_not_closing()
        async with self._async_region_operation():
            await self._async_complete_operation(
                self._async_force_update_all_unlocked()
            )

    async def async_force_refresh_vehicle(self, vehicle_id: str) -> None:
        """Force refresh a single vehicle's state."""
        self._ensure_not_closing()
        async with self._async_region_operation():
            await self.async_check_and_refresh_token()
            try:
                await self._async_read_vehicle_state(
                    vehicle_id, self.vehicle_manager.force_refresh_vehicle_state
                )
            finally:
                self._publish_vehicle_state()

    def get_svm_image_updated_at(self, vehicle_id: str) -> dt.datetime | None:
        """Return the capture time, or local receipt time when GPS time is absent."""
        return self._svm.updated_at(vehicle_id)

    def _cache_svm_details(self, vehicle_id: str, details: SVMDetails) -> None:
        """Store a completed capture and invalidate previous rendered views."""
        self._svm.store(vehicle_id, details)

    async def async_get_svm_details(self, vehicle_id: str) -> SVMDetails:
        """Fetch the latest cached SVM image and metadata from the API."""
        details = await self._async_run_executor_job(
            self.vehicle_manager.get_svm_details, vehicle_id
        )
        self._cache_svm_details(vehicle_id, details)
        return details

    async def async_request_svm_capture(self, vehicle_id: str) -> SVMDetails:
        """Trigger a fresh SVM capture and update the cached details."""
        self._ensure_not_closing()
        async with self._async_region_operation():
            return await self._async_complete_operation(
                self._async_capture_svm_locked(vehicle_id)
            )

    async def _async_capture_svm_locked(self, vehicle_id: str) -> SVMDetails:
        """Complete capture and cache updates even if the initiating task stops."""
        await self.async_check_and_refresh_token()
        details = await self._async_run_executor_job(
            self.vehicle_manager.request_svm_capture,
            vehicle_id,
            True,  # acknowledged_warning — capture is always a user-initiated action
        )
        self._cache_svm_details(vehicle_id, details)
        self.async_set_updated_data(self.data)
        return details

    async def async_get_svm_views(self, vehicle_id: str) -> dict[str, bytes] | None:
        """Render cached camera views through this coordinator's owned executor."""
        return await self._svm.async_render_views(
            vehicle_id, self._async_run_executor_job
        )

    def get_svm_render_diagnostics(self) -> list[dict[str, Any]]:
        """Return local render outcomes without images or vehicle identifiers."""
        return self._svm.render_diagnostics()

    async def async_check_and_refresh_token(self) -> None:
        """Refresh token if needed via library."""
        await self._async_run_executor_job(self.vehicle_manager.check_and_refresh_token)
        await self._async_save_token()
        self._sync_vehicle_enabled_states()

    def _post_command_watch_clock(self) -> float:
        return asyncio.get_running_loop().time()

    async def _async_wait_for_post_command_poll(self, seconds: float) -> None:
        await asyncio.sleep(seconds)

    def _start_post_command_state_watch(self, vehicle_id: str) -> None:
        """Watch only already-received MQTT data; never poll or wake the car."""
        if (
            self._closing
            or vehicle_id not in self.vehicle_manager.vehicles
            or not self.vehicle_manager.vehicles[vehicle_id].enabled
        ):
            return
        self._post_command_watch_deadlines[vehicle_id] = (
            self._post_command_watch_clock() + self._POST_COMMAND_WATCH_SECONDS
        )
        existing = self._post_command_watch_tasks.get(vehicle_id)
        if existing is not None and not existing.done():
            return
        self._post_command_watch_diagnostics[vehicle_id] = {
            "state": "watching",
            "poll_count": 0,
            "updates_applied": 0,
            "read_errors": 0,
            "last_result": "awaiting_telemetry",
        }
        task = self.hass.async_create_background_task(
            self._async_watch_post_command_state(vehicle_id),
            "Japan passive vehicle-state watcher",
            eager_start=False,
        )
        self._post_command_watch_tasks[vehicle_id] = task

    async def _async_watch_post_command_state(self, vehicle_id: str) -> None:
        diagnostic = self._post_command_watch_diagnostics[vehicle_id]
        try:
            while not self._closing:
                remaining = (
                    self._post_command_watch_deadlines[vehicle_id]
                    - self._post_command_watch_clock()
                )
                if remaining <= 0:
                    diagnostic["state"] = "finished"
                    return
                if self._action_lock.locked():
                    diagnostic["last_result"] = "operation_busy"
                else:
                    async with self._action_lock:
                        if self._closing:
                            return
                        vehicle = self.vehicle_manager.vehicles.get(vehicle_id)
                        if vehicle is None:
                            diagnostic["last_result"] = "vehicle_removed"
                            return
                        if not vehicle.enabled:
                            diagnostic["last_result"] = "vehicle_disabled"
                            return
                        reader = self.vehicle_manager.apply_cached_mqtt_state
                        diagnostic["poll_count"] += 1
                        try:
                            changed = await self._async_run_executor_job(
                                reader, vehicle_id
                            )
                        except Exception:
                            diagnostic["read_errors"] += 1
                            diagnostic["last_result"] = "reader_error"
                            self._failed_vehicles.add(vehicle_id)
                            self._vehicle_failures[vehicle_id] = (
                                self._vehicle_failures.get(vehicle_id, 0) + 1
                            )
                            if diagnostic["read_errors"] == 1:
                                _LOGGER.warning(
                                    "Japan passive state update could not be applied"
                                )
                            self.async_update_listeners()
                        else:
                            diagnostic["last_result"] = (
                                "newer_telemetry_applied"
                                if changed is True
                                else "no_new_telemetry"
                            )
                            if changed is True:
                                diagnostic["updates_applied"] += 1
                                self._record_vehicle_success(vehicle_id)
                                self._publish_vehicle_state()
                remaining = (
                    self._post_command_watch_deadlines[vehicle_id]
                    - self._post_command_watch_clock()
                )
                if remaining > 0:
                    await self._async_wait_for_post_command_poll(
                        min(self._POST_COMMAND_POLL_INTERVAL_SECONDS, remaining)
                    )
        finally:
            if diagnostic["state"] == "watching":
                diagnostic["state"] = "stopped"
            if self._post_command_watch_tasks.get(vehicle_id) is asyncio.current_task():
                self._post_command_watch_tasks.pop(vehicle_id, None)
                self._post_command_watch_deadlines.pop(vehicle_id, None)

    async def _async_stop_post_command_state_watchers(self) -> None:
        tasks = list(self._post_command_watch_tasks.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def get_post_command_state_diagnostics(self) -> list[dict[str, Any]]:
        """Expose only bounded counters, not vehicle identifiers or payloads."""
        return [
            dict(value)
            for value in list(self._post_command_watch_diagnostics.values())[:10]
        ]

    def _check_command_confirmation(self, status: ORDER_STATUS | None) -> None:
        """Accept a service receipt without mislabelling it vehicle confirmation."""
        if status not in (ORDER_STATUS.SUCCESS, ORDER_STATUS.ACCEPTED):
            reason = {
                ORDER_STATUS.FAILED: "the service reported failure",
                ORDER_STATUS.TIMEOUT: "no matching completion reply arrived before timeout",
                ORDER_STATUS.PENDING: "completion is still pending",
            }.get(
                status if status is not None else ORDER_STATUS.UNKNOWN,
                "the completion status is unknown",
            )
            error = _UnconfirmedCommandError(
                "The vehicle command was sent but successful completion was not confirmed: "
                + reason
            )
            error.request_rejected = status == ORDER_STATUS.FAILED
            raise error

    async def _async_refresh_command_state(
        self, vehicle_id: str, status: ORDER_STATUS | None
    ) -> None:
        """Read only the commanded car, independently of its service receipt."""
        try:
            await self._async_read_vehicle_state(
                vehicle_id, self.vehicle_manager.update_vehicle_with_cached_state
            )
        except Exception as err:
            if status in (ORDER_STATUS.SUCCESS, ORDER_STATUS.ACCEPTED):
                message = (
                    "The service accepted the request, but updated vehicle state could not be retrieved"
                    if status == ORDER_STATUS.ACCEPTED
                    else "The vehicle command completed, but updated telemetry could not be retrieved"
                )
                raise _ConfirmedCommandRefreshError(message) from err
            _LOGGER.warning("Cached status refresh after unconfirmed command failed")
        finally:
            self._publish_vehicle_state()

    async def async_await_action_and_refresh(
        self, vehicle_id: str, action_id: str
    ) -> None:
        """Read a local service receipt, then update state without another command."""
        status = None
        try:
            status = await self._async_run_executor_job(
                self.vehicle_manager.check_action_status,
                vehicle_id,
                action_id,
            )
            self._pending_commands.receipt(vehicle_id, action_id, status)
            self._check_command_confirmation(status)
        finally:
            try:
                await self._async_refresh_command_state(vehicle_id, status)
            finally:
                if (
                    status == ORDER_STATUS.ACCEPTED
                    or self._pending_commands.has_pending(vehicle_id)
                ):
                    self._start_post_command_state_watch(vehicle_id)

    async def _async_send_action(
        self,
        vehicle_id: str,
        action_fn: Callable[[], Any],
        error_label: str,
        *,
        pending_actuator: str | None = None,
        pending_target: bool | None = None,
    ) -> None:
        """Send a vehicle action, wait for completion, and refresh data.

        Serializes actions with a lock to prevent DuplicateRequestError
        from the Hyundai API when commands overlap. If another action is
        already in progress, raises HomeAssistantError immediately so
        the user gets a clear message instead of a mysterious long wait.
        """
        self._ensure_not_closing()
        if self._action_lock.locked():
            _LOGGER.warning(
                "Vehicle action '%s' rejected: another action is already in progress",
                error_label,
            )
            raise HomeAssistantError(
                "Another vehicle action is in progress. "
                "Please wait for it to complete and try again."
            )
        async with self._action_lock:
            if pending_actuator is not None and pending_target is not None:
                self._pending_commands.begin(
                    self.vehicle_manager.get_vehicle(vehicle_id),
                    pending_actuator,
                    pending_target,
                )
            try:
                await self._async_complete_operation(
                    self._async_send_action_locked(
                        vehicle_id,
                        action_fn,
                        error_label,
                        pending_actuator,
                    )
                )
            except Exception:
                if (
                    pending_actuator is not None
                    and self._pending_commands.phase(vehicle_id, pending_actuator)
                    == "submitting"
                ):
                    self._pending_commands.failed(vehicle_id, pending_actuator)
                raise

    async def _async_send_action_locked(
        self,
        vehicle_id: str,
        action_fn: Callable[[], Any],
        error_label: str,
        pending_actuator: str | None = None,
    ) -> None:
        """Hold the caller's operation lock through submission and confirmation."""
        await self.async_check_and_refresh_token()
        try:
            action_id = await self._async_run_executor_job(action_fn)
        except RequestTimeoutError as err:
            if err.action_submitted is False:
                if pending_actuator is not None:
                    self._pending_commands.failed(vehicle_id, pending_actuator)
                raise HomeAssistantError(
                    "The command could not be submitted; authentication or "
                    "connection setup timed out"
                ) from err
            if pending_actuator is not None:
                self._pending_commands.unknown(vehicle_id, pending_actuator)
                self._start_post_command_state_watch(vehicle_id)
            raise HomeAssistantError(
                "The service response timed out; vehicle execution is unknown. "
                "Check the vehicle state before retrying."
            ) from err
        except UnsupportedControlError as err:
            if pending_actuator is not None:
                self._pending_commands.failed(vehicle_id, pending_actuator)
            raise HomeAssistantError(
                f"Vehicle does not support this action: {err}"
            ) from err
        except AuthenticationError as err:
            # The next explicit request may renew credentials, but this
            # control submission is never automatically repeated.
            self.vehicle_manager.invalidate_access_token()
            if pending_actuator is not None:
                self._pending_commands.failed(vehicle_id, pending_actuator)
            raise HomeAssistantError(f"Failed to {error_label}: {err}") from err
        except (RateLimitingError, ValueError) as err:
            if pending_actuator is not None:
                self._pending_commands.failed(vehicle_id, pending_actuator)
            raise HomeAssistantError(f"Failed to {error_label}: {err}") from err
        except Exception as err:
            if pending_actuator is not None:
                if isinstance(err, BluelinkError) and (
                    err.request_rejected or err.action_submitted is False
                ):
                    self._pending_commands.failed(vehicle_id, pending_actuator)
                else:
                    self._pending_commands.unknown(vehicle_id, pending_actuator)
                    self._start_post_command_state_watch(vehicle_id)
            raise HomeAssistantError(f"Failed to {error_label}: {err}") from err
        if pending_actuator is not None:
            self._pending_commands.submitted(vehicle_id, pending_actuator, action_id)
        try:
            await self.async_await_action_and_refresh(vehicle_id, action_id)
        except _ConfirmedCommandRefreshError, _UnconfirmedCommandError:
            raise
        except Exception as err:
            raise HomeAssistantError(
                "The vehicle command was sent but successful completion was not confirmed"
            ) from err

    async def async_lock_vehicle(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.lock(vehicle_id),
            "lock vehicle",
            pending_actuator="door_lock",
            pending_target=True,
        )

    async def async_unlock_vehicle(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.unlock(vehicle_id),
            "unlock vehicle",
            pending_actuator="door_lock",
            pending_target=False,
        )

    async def async_toggle_charge_port(self, vehicle_id: str) -> None:
        """Choose one port action from reported state, retaining command guards."""
        self._ensure_not_closing()
        is_open = self.vehicle_manager.get_vehicle(
            vehicle_id
        ).ev_charge_port_door_is_open
        if is_open is None:
            raise HomeAssistantError(
                "Charge port position is unknown. Refresh status before toggling it."
            )
        # These methods enter the action lock before yielding, and the pending
        # tracker rejects another request until fresh telemetry confirms it.
        if is_open:
            await self.async_close_charge_port(vehicle_id)
        else:
            await self.async_open_charge_port(vehicle_id)

    async def async_open_charge_port(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.open_charge_port(vehicle_id),
            "open charge port",
            pending_actuator="charge_port",
            pending_target=True,
        )

    async def async_close_charge_port(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.close_charge_port(vehicle_id),
            "close charge port",
            pending_actuator="charge_port",
            pending_target=False,
        )

    async def async_start_climate(
        self, vehicle_id: str, climate_options: ClimateRequestOptions
    ) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.start_climate(vehicle_id, climate_options),
            "start climate",
        )

    _CLIMATE_RESTART_DELAY_SECONDS = 5

    async def _async_wait_for_climate_restart(self) -> None:
        """Preserve the app-confirmed pause without holding an executor thread."""
        await asyncio.sleep(self._CLIMATE_RESTART_DELAY_SECONDS)

    async def async_change_climate_temperature(
        self, vehicle_id: str, climate_options: ClimateRequestOptions
    ) -> None:
        """Own validation, stop, pause and restart as one serialized operation."""
        self._ensure_not_closing()
        async with self._async_region_operation():
            options = replace(climate_options)
            await self._async_complete_operation(
                self._async_change_climate_temperature_locked(vehicle_id, options)
            )

    async def _async_change_climate_temperature_locked(
        self, vehicle_id: str, options: ClimateRequestOptions
    ) -> None:
        try:
            await self._async_run_executor_job(
                self.vehicle_manager.validate_climate_options, vehicle_id, options
            )
        except (ValueError, UnsupportedControlError) as err:
            raise HomeAssistantError(
                f"Cannot change climate temperature: {err}"
            ) from None
        try:
            await self._async_send_action_locked(
                vehicle_id,
                lambda: self.vehicle_manager.stop_climate(vehicle_id),
                "stop climate",
            )
        except _ConfirmedCommandRefreshError as err:
            raise _ClimateRestartNotSubmittedError(
                "The climate stop request was accepted, but its updated state "
                "could not be retrieved. Restart was not sent; check vehicle status."
            ) from err
        except HomeAssistantError as err:
            raise _ClimateRestartNotSubmittedError(
                "The climate stop outcome was not confirmed. Restart was not sent; "
                "check vehicle status before retrying."
            ) from err
        try:
            await self._async_wait_for_climate_restart()
            self._ensure_not_closing()
            await self._async_send_action_locked(
                vehicle_id,
                lambda: self.vehicle_manager.start_climate(vehicle_id, options),
                "start climate",
            )
        except HomeAssistantError as err:
            raise HomeAssistantError(
                "The climate stop request was accepted, but the restart outcome "
                "was not confirmed. Check vehicle status before retrying."
            ) from err

    async def async_stop_climate(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.stop_climate(vehicle_id),
            "stop climate",
        )

    async def async_start_charge(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.start_charge(vehicle_id),
            "start charge",
        )

    async def async_stop_charge(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.stop_charge(vehicle_id),
            "stop charge",
        )

    async def async_set_charge_limits(self, vehicle_id: str, ac: int, dc: int) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_charge_limits(vehicle_id, ac, dc),
            "set charge limits",
        )

    async def async_set_charging_current(self, vehicle_id: str, level: int) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_charging_current(vehicle_id, level),
            "set charging current",
        )

    async def async_schedule_charging_and_climate(
        self, vehicle_id: str, schedule_options: ScheduleChargingClimateRequestOptions
    ) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.schedule_charging_and_climate(
                vehicle_id, schedule_options
            ),
            "schedule charging and climate",
        )

    async def async_start_hazard_lights(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.start_hazard_lights(vehicle_id),
            "start hazard lights",
        )

    async def async_start_hazard_lights_and_horn(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.start_hazard_lights_and_horn(vehicle_id),
            "start hazard lights and horn",
        )

    async def async_start_valet_mode(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.start_valet_mode(vehicle_id),
            "start valet mode",
        )

    async def async_stop_valet_mode(self, vehicle_id: str) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.stop_valet_mode(vehicle_id),
            "stop valet mode",
        )

    async def async_set_v2l_limit(self, vehicle_id: str, limit: int) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_vehicle_to_load_discharge_limit(
                vehicle_id, limit
            ),
            "set V2L limit",
        )

    async def async_set_windows(
        self, vehicle_id: str, windowOptions: WindowRequestOptions
    ) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_windows_state(vehicle_id, windowOptions),
            "set windows",
        )

    async def async_set_navigation(
        self, vehicle_id: str, poi_list: list[POIInfo]
    ) -> None:
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_navigation(vehicle_id, poi_list),
            "set navigation",
        )

    def _window_options(
        self, vehicle_id: str, state: WINDOW_STATE
    ) -> WindowRequestOptions:
        vehicle = self.vehicle_manager.vehicles[vehicle_id]
        positions = vehicle.supports.supported_window_positions
        if positions is None:
            positions = ("front_left", "front_right", "back_left", "back_right")
        return WindowRequestOptions(
            front_left=state if "front_left" in positions else None,
            front_right=state if "front_right" in positions else None,
            back_left=state if "back_left" in positions else None,
            back_right=state if "back_right" in positions else None,
        )

    async def async_open_all_windows(self, vehicle_id: str) -> None:
        options = self._window_options(vehicle_id, WINDOW_STATE.OPEN)
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_windows_state(vehicle_id, options),
            "open all windows",
        )

    async def async_close_all_windows(self, vehicle_id: str) -> None:
        options = self._window_options(vehicle_id, WINDOW_STATE.CLOSED)
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_windows_state(vehicle_id, options),
            "close all windows",
        )

    async def async_vent_all_windows(self, vehicle_id: str) -> None:
        options = self._window_options(vehicle_id, WINDOW_STATE.VENTILATION)
        await self._async_send_action(
            vehicle_id,
            lambda: self.vehicle_manager.set_windows_state(vehicle_id, options),
            "vent all windows",
        )
