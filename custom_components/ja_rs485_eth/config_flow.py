"""Config flow for the JA-RS485 integration."""

from __future__ import annotations

import logging
import re
import time
from typing import Any

import serial
import voluptuous as vol
from serial.tools import list_ports

from homeassistant import config_entries
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    FileSelector,
    FileSelectorConfig,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import open_port
from .flink_import import FlinkImport, PG_KIND, compress_ranges, parse_flink_export
from .const import (
    CONF_ACCESS_CODE,
    CONF_ALLOW_PG_CONTROL,
    CONF_CONTROL_MODE,
    CONF_IMPULSE_PGS,
    CONF_NAMES,
    CONF_CONTROL_PGS,
    CONF_CONTROL_SECTIONS,
    CONF_PERIPHERALS,
    CONF_PG_OUTPUTS,
    CONF_PORT,
    CONF_RESYNC_MINUTES,
    DEFAULT_RESYNC_MINUTES,
    MAX_RESYNC_MINUTES,
    MIN_RESYNC_MINUTES,
    CONF_SECTIONS,
    CONTROL_FULL,
    CONTROL_MODES,
    DOMAIN,
    MAX_PERIPHERAL,
    MAX_PG,
    MAX_SECTION,
)

# JA-121T code format: "1234" or with a user prefix "1*1234". Restricting the
# charset here also guarantees the code can never smuggle extra commands onto
# the serial line.
CODE_RE = re.compile(r"^\d{1,4}(\*\d{1,8})?$|^\d{1,8}$")

VALIDATE_TIMEOUT_S = 5.0

_LOGGER = logging.getLogger(__name__)


class CannotConnect(Exception):
    """Serial port cannot be opened or communication failed."""


class InvalidAuth(Exception):
    """The panel rejected the access code."""


class NoResponse(Exception):
    """Port opened but the JA-121T did not answer."""


class UnexpectedData(Exception):
    """Data arrived but did not match the JA-121T terminal protocol."""


def _list_serial_ports() -> list[SelectOptionDict]:
    options = []
    for info in sorted(list_ports.comports(), key=lambda p: p.device):
        label = info.device
        if info.description and info.description != "n/a":
            label = f"{info.device} — {info.description}"
        options.append(SelectOptionDict(value=info.device, label=label))
    return options


def _validate_connection(port: str, access_code: str) -> None:
    """Open the port, query STATE and check the panel's answer (executor job).

    The query is sent without the access code (reads need none), so the
    validation leaves no entry in the panel event log. The code itself is
    only format-checked here; the panel checks it on the first action.
    """
    try:
        ser = open_port(port, 1, 2)
    except (serial.SerialException, OSError, ValueError) as err:
        _LOGGER.warning("Cannot open serial port %s: %s", port, err)
        raise CannotConnect(str(err)) from err

    try:
        ser.reset_input_buffer()
        ser.write(b"STATE\n")
        ser.flush()
        deadline = time.monotonic() + VALIDATE_TIMEOUT_S
        seen: list[str] = []
        while time.monotonic() < deadline:
            raw = ser.readline()
            if not raw:
                continue
            line = raw.decode("ascii", errors="ignore").strip()
            seen.append(line or repr(raw))
            if line.startswith("STATE ") or line == "OK":
                return  # valid answer to our STATE query
            if "NO_ACCESS" in line:
                _LOGGER.warning("JA-121T on %s rejected the access code", port)
                raise InvalidAuth
            if line.startswith("ERROR"):
                _LOGGER.warning("JA-121T on %s answered: %s", port, line)
                raise InvalidAuth
            # Any other line (spontaneous report) — keep listening.
        if seen:
            _LOGGER.warning(
                "Port %s carries data that does not match the JA-121T terminal "
                "protocol (module in U1-A mode? swapped A/B wires? wrong device?). "
                "Received: %s",
                port,
                seen[:10],
            )
            raise UnexpectedData
        _LOGGER.warning(
            "No answer from JA-121T on %s within %.0f s — check wiring (A/B, GND), "
            "the selected port and that the module's RS-485 side is powered",
            port,
            VALIDATE_TIMEOUT_S,
        )
        raise NoResponse
    except (serial.SerialException, OSError) as err:
        _LOGGER.warning("Communication on %s failed: %s", port, err)
        raise CannotConnect(str(err)) from err
    finally:
        ser.close()


def _clean_id_list(values: list[str], max_value: int, min_value: int = 1) -> list[str]:
    """Normalize user tokens into "N" / "N-M" entries within the valid range.

    Accepts single numbers ("5"), ranges ("8-20") and whole pasted lists
    ("1-6 8-20, 25") in any custom_value chip; invalid parts are dropped.
    """
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in values:
        normalized = re.sub(r"\s*-\s*", "-", str(raw).strip())
        for part in re.split(r"[\s,;]+", normalized):
            match = re.fullmatch(r"(\d+)(?:-(\d+))?", part) if part else None
            if not match:
                continue
            lo = int(match.group(1))
            hi = int(match.group(2)) if match.group(2) else lo
            if lo > hi:
                lo, hi = hi, lo
            lo, hi = max(lo, min_value), min(hi, max_value)
            if lo > hi:
                continue
            token = str(lo) if lo == hi else f"{lo}-{hi}"
            if token not in seen:
                seen.add(token)
                tokens.append(token)
    return sorted(tokens, key=lambda t: int(t.split("-")[0]))


class JaRs485ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Config flow for JA-RS485-ETH (Jablotron JA-121T)."""

    VERSION = 2

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        return JaRs485OptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            port = user_input[CONF_PORT].strip()
            access_code = user_input[CONF_ACCESS_CODE].strip()

            if not CODE_RE.match(access_code):
                errors[CONF_ACCESS_CODE] = "invalid_code_format"
            else:
                await self.async_set_unique_id(port)
                self._abort_if_unique_id_configured()
                try:
                    await self.hass.async_add_executor_job(
                        _validate_connection, port, access_code
                    )
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except NoResponse:
                    errors["base"] = "no_response"
                except UnexpectedData:
                    errors["base"] = "unexpected_data"
                else:
                    return self.async_create_entry(
                        title=f"JA-121T ({port})",
                        data={CONF_PORT: port, CONF_ACCESS_CODE: access_code},
                    )

        ports = await self.hass.async_add_executor_job(_list_serial_ports)
        schema = vol.Schema(
            {
                vol.Required(CONF_PORT): SelectSelector(
                    SelectSelectorConfig(
                        options=ports,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_ACCESS_CODE): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema, errors=errors)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Change the serial port and/or access code of an existing entry."""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        if entry is None:
            return self.async_abort(reason="unknown")
        errors: dict[str, str] = {}

        if user_input is not None:
            port = user_input[CONF_PORT].strip()
            access_code = user_input[CONF_ACCESS_CODE].strip()

            if not CODE_RE.match(access_code):
                errors[CONF_ACCESS_CODE] = "invalid_code_format"
            else:
                for other in self._async_current_entries():
                    if other.entry_id != entry.entry_id and (
                        other.unique_id == port or other.data.get(CONF_PORT) == port
                    ):
                        return self.async_abort(reason="already_configured")
                # Release the port held by the running client so the
                # validation query does not compete for the serial line.
                await self.hass.config_entries.async_unload(entry.entry_id)
                try:
                    await self.hass.async_add_executor_job(
                        _validate_connection, port, access_code
                    )
                except CannotConnect:
                    errors["base"] = "cannot_connect"
                except InvalidAuth:
                    errors["base"] = "invalid_auth"
                except NoResponse:
                    errors["base"] = "no_response"
                except UnexpectedData:
                    errors["base"] = "unexpected_data"
                else:
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={CONF_PORT: port, CONF_ACCESS_CODE: access_code},
                        title=f"JA-121T ({port})",
                        unique_id=port,
                    )
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                if not errors:
                    return self.async_abort(reason="reconfigure_successful")

        ports = await self.hass.async_add_executor_job(_list_serial_ports)
        current_port = entry.data.get(CONF_PORT, "")
        if current_port and all(option["value"] != current_port for option in ports):
            ports.insert(0, SelectOptionDict(value=current_port, label=current_port))
        schema = vol.Schema(
            {
                vol.Required(CONF_PORT, default=current_port): SelectSelector(
                    SelectSelectorConfig(
                        options=ports,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Required(CONF_ACCESS_CODE): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
            }
        )
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors
        )


FILE_SECTIONS = "file_sections"
FILE_PGS = "file_pgs"
FILE_PERIPHERALS = "file_peripherals"
APPLY_PG_CONFIG = "apply_pg_config"


def _read_uploaded_export(hass, file_id: str) -> FlinkImport | None:
    """Open, read and parse one uploaded export (blocking — executor only)."""
    with process_uploaded_file(hass, file_id) as path:
        return parse_flink_export(path.read_bytes())


class JaRs485OptionsFlow(config_entries.OptionsFlow):
    """Options: entity filters/permissions and F-Link name import."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        return self.async_show_menu(
            step_id="init", menu_options=["basic", "import_flink"]
        )

    async def async_step_import_flink(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Import names (and PG configuration) from F-Link CSV/TXT exports."""
        errors: dict[str, str] = {}
        if user_input is not None:
            imports = []
            for key in (FILE_SECTIONS, FILE_PGS, FILE_PERIPHERALS):
                file_id = user_input.get(key)
                if not file_id:
                    continue
                try:
                    parsed = await self.hass.async_add_executor_job(
                        _read_uploaded_export, self.hass, file_id
                    )
                except (OSError, ValueError):
                    parsed = None
                if parsed is None or (not parsed.names and not parsed.used):
                    errors["base"] = "invalid_file"
                    break
                imports.append(parsed)
            if not errors and not imports:
                errors["base"] = "no_files"
            if not errors:
                options = dict(self.config_entry.options)
                names = {
                    kind: dict(values)
                    for kind, values in (options.get(CONF_NAMES) or {}).items()
                }
                for parsed in imports:
                    bucket = names.setdefault(parsed.kind, {})
                    bucket.update(
                        {str(pos): name for pos, name in parsed.names.items()}
                    )
                    if parsed.kind == PG_KIND and user_input.get(APPLY_PG_CONFIG, True):
                        if parsed.used:
                            options[CONF_PG_OUTPUTS] = compress_ranges(parsed.used)
                        options[CONF_IMPULSE_PGS] = compress_ranges(parsed.impulse)
                options[CONF_NAMES] = names
                return self.async_create_entry(data=options)

        schema = vol.Schema(
            {
                vol.Optional(FILE_SECTIONS): FileSelector(
                    FileSelectorConfig(accept=".csv,.txt")
                ),
                vol.Optional(FILE_PGS): FileSelector(
                    FileSelectorConfig(accept=".csv,.txt")
                ),
                vol.Optional(FILE_PERIPHERALS): FileSelector(
                    FileSelectorConfig(accept=".csv,.txt")
                ),
                vol.Optional(APPLY_PG_CONFIG, default=True): BooleanSelector(),
            }
        )
        return self.async_show_form(
            step_id="import_flink", data_schema=schema, errors=errors
        )

    async def async_step_basic(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        if user_input is not None:
            control_mode = user_input.get(CONF_CONTROL_MODE, CONTROL_FULL)
            if control_mode not in CONTROL_MODES:
                control_mode = CONTROL_FULL
            return self.async_create_entry(
                # Merge over existing options so keys managed by other steps
                # (e.g. imported names) survive an edit of the filters.
                data={
                    **dict(self.config_entry.options),
                    CONF_SECTIONS: _clean_id_list(
                        user_input.get(CONF_SECTIONS, []), MAX_SECTION
                    ),
                    CONF_PG_OUTPUTS: _clean_id_list(
                        user_input.get(CONF_PG_OUTPUTS, []), MAX_PG
                    ),
                    CONF_PERIPHERALS: _clean_id_list(
                        user_input.get(CONF_PERIPHERALS, []),
                        MAX_PERIPHERAL,
                        min_value=0,
                    ),
                    CONF_IMPULSE_PGS: _clean_id_list(
                        user_input.get(CONF_IMPULSE_PGS, []), MAX_PG
                    ),
                    CONF_CONTROL_MODE: control_mode,
                    CONF_CONTROL_SECTIONS: _clean_id_list(
                        user_input.get(CONF_CONTROL_SECTIONS, []), MAX_SECTION
                    ),
                    CONF_ALLOW_PG_CONTROL: bool(
                        user_input.get(CONF_ALLOW_PG_CONTROL, True)
                    ),
                    CONF_CONTROL_PGS: _clean_id_list(
                        user_input.get(CONF_CONTROL_PGS, []), MAX_PG
                    ),
                    CONF_RESYNC_MINUTES: int(
                        min(
                            MAX_RESYNC_MINUTES,
                            max(
                                MIN_RESYNC_MINUTES,
                                user_input.get(
                                    CONF_RESYNC_MINUTES, DEFAULT_RESYNC_MINUTES
                                ),
                            ),
                        )
                    ),
                }
            )

        client = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
        options = self.config_entry.options
        current_sections = list(options.get(CONF_SECTIONS) or [])
        current_pgs = list(options.get(CONF_PG_OUTPUTS) or [])
        current_prf = list(options.get(CONF_PERIPHERALS) or [])

        # Offer everything the panel currently reports plus already-selected
        # tokens (which may be ranges like "8-20").
        def _by_start(token: str) -> int:
            return int(str(token).split("-")[0])

        known_sections = [str(s) for s in client.get_section_ids()] if client else []
        known_pgs = [str(p) for p in client.get_pg_ids()] if client else []
        known_prf = [str(p) for p in client.get_peripheral_ids()] if client else []
        section_options = sorted(set(known_sections) | set(current_sections), key=_by_start)
        pg_options = sorted(set(known_pgs) | set(current_pgs), key=_by_start)
        prf_options = sorted(set(known_prf) | set(current_prf), key=_by_start)

        schema = vol.Schema(
            {
                vol.Optional(CONF_SECTIONS, default=current_sections): SelectSelector(
                    SelectSelectorConfig(
                        options=section_options,
                        multiple=True,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_PG_OUTPUTS, default=current_pgs): SelectSelector(
                    SelectSelectorConfig(
                        options=pg_options,
                        multiple=True,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(CONF_PERIPHERALS, default=current_prf): SelectSelector(
                    SelectSelectorConfig(
                        options=prf_options,
                        multiple=True,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_IMPULSE_PGS,
                    default=list(options.get(CONF_IMPULSE_PGS) or []),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=pg_options,
                        multiple=True,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_CONTROL_MODE,
                    default=options.get(CONF_CONTROL_MODE, CONTROL_FULL),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=CONTROL_MODES,
                        translation_key="control_mode",
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_CONTROL_SECTIONS,
                    default=list(options.get(CONF_CONTROL_SECTIONS) or []),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=section_options,
                        multiple=True,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_ALLOW_PG_CONTROL,
                    default=options.get(CONF_ALLOW_PG_CONTROL, True),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_CONTROL_PGS,
                    default=list(options.get(CONF_CONTROL_PGS) or []),
                ): SelectSelector(
                    SelectSelectorConfig(
                        options=pg_options,
                        multiple=True,
                        custom_value=True,
                        mode=SelectSelectorMode.DROPDOWN,
                    )
                ),
                vol.Optional(
                    CONF_RESYNC_MINUTES,
                    default=options.get(CONF_RESYNC_MINUTES, DEFAULT_RESYNC_MINUTES),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=MIN_RESYNC_MINUTES,
                        max=MAX_RESYNC_MINUTES,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
            }
        )
        return self.async_show_form(step_id="basic", data_schema=schema)
