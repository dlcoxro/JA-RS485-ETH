# Changelog

## 0.3.3-eth.3 (JA-RS485-ETH fork)

- No duplicate entities on an options reload. The platform listeners are removed only after `async_unload_entry`
  returns, while the reader thread keeps signalling updates; the old listeners saw the new options (e.g. a PG just
  made impulse) and added the entities the new setup adds again ("does not generate unique IDs ... already exists").
  The client is now marked as closing before the platforms unload, and the sync callbacks stop adding entities.

## 0.3.3-eth.2 (JA-RS485-ETH fork)

- Liveness window tied to the resync interval (interval + 90 s; reconnect after 2 x interval + 90 s) instead of a
  fixed 60 s / 180 s: the periodic `OK` and spontaneous PRFSTATE lines are not guaranteed, so quiet periods of a few
  minutes made all entities flap to unavailable.

## 0.3.3-eth.1 (JA-RS485-ETH fork)

- Port may be a pyserial URL (`socket://IP:port`) for RS-485 to Ethernet converters.
- Read queries (STATE, PGSTATE, PRFSTATE, FLAGS) sent without the access code: no entries in the panel event log.
  Setup validation also runs without the code.
- Connection sensor and entity availability follow the data from the JA-121T (60 s window); the link is reopened
  after 180 s of silence. Heartbeat `OK` lines are kept out of the diagnostics line buffer.
- FLAGS queried on connect and at every resync.
- Resync interval configurable in options (1-30 min, default 5).
- Domain renamed to `ja_rs485_eth`; manifest points to the fork.

## 0.3.3

- Dropped the `pyserial` requirement from the manifest: Home Assistant 2026.11
  ships pyserial as a core dependency and the hassfest validation now rejects
  custom integrations that list core dependencies themselves. Minimum Home
  Assistant version is therefore 2026.11.0 — installations on older versions
  keep working on 0.3.2, which still installs pyserial on its own.

## 0.3.2

- Removed an obsolete installation screenshot left over from the original
  prototype repository; full repository sweep found no other leftovers
  (no dead imports, translation keys in parity across languages).

## 0.3.1

Review fixes from the HACS default-store submission:

- The uploaded F-Link export is now opened and read in an executor thread
  instead of the event loop (relevant on slow storage such as SD cards).
- The installation screenshot moved out of `custom_components/` to `docs/`
  so it is no longer installed on every system.

## 0.3.0

- **F-Link CSV/TXT import** — a new "Import from F-Link" step in the integration
  options. Upload the Sections / PG outputs / Devices page exports (any order —
  the file type is detected from the header, Czech and English exports and
  Windows-1250/UTF-8/UTF-16 encodings supported) and the entities get their real
  names. Manual renames in HA stay on top. The PG export can also configure the
  integration: the Function column sets the impulse-PG (button) list and hides
  unused outputs (Function = Off).
- Options steps reorganised into a menu (filters & permissions / F-Link import);
  editing one step no longer discards options managed by the other.

## 0.2.0

- **Impulse PG buttons** — PGs configured as impulse in F-Link can be listed in the
  integration options and become stateless `button` entities (press = PGON) instead
  of switches.
- **Device triggers** — intruder / fire / panic / any alarm (optionally filtered to
  a section) can now be picked directly in the UI automation editor.
- `CHANGELOG.md` added.

## 0.1.2

First public release (HACS default-store submission).

- Alarm control panel per section (SET / SETP / UNSET) with entry/exit delay and
  triggered states.
- Switch per PG output (instant push updates), diagnostic sensor per section.
- Peripheral (detector) binary sensors decoded from PRFSTATE — informational only
  (the panel broadcasts detector states only every ~10 s); route detectors through
  PG outputs for automations.
- Options: entity visibility filters, control permissions mirroring F-Link code
  rights, range input (e.g. `8-20`).
- Reconfigure flow, `ja_rs485_alarm` events, bus connection sensor, diagnostics
  download (access code redacted).
- Robust threaded serial client: automatic reconnect with backoff,
  half-duplex-aware query spacing, full state resync every 5 minutes.
- Brand icon/logo served locally by Home Assistant 2026.3+.

## 0.1.1

Internal pre-release: full rewrite of the original prototype — working JA-121T
protocol (access-code prefixed commands, STATE/PG/PRFSTATE/flag parsing), fixed
integration setup, config flow with connection validation.
