"""Persistent registry of Movesense sensors.

Sensors are stored as JSON in a per-user config directory so the CLI works
from any working directory. The directory can be overridden with the
``KIER_CLI_CONFIG_DIR`` environment variable (useful for tests and portable
setups). A legacy ``pickledList`` file in the current directory is migrated
automatically on first load.
"""

from __future__ import annotations

import json
import os
import pickle
import re
from datetime import datetime, timezone
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("KIER_CLI_CONFIG_DIR", Path.home() / ".kier-cli"))
SENSORS_FILE = CONFIG_DIR / "sensors.json"
CONFIG_FILE = CONFIG_DIR / "config.json"
SCHEME_FILE = CONFIG_DIR / "scheme.json"
LEGACY_PICKLE = Path("pickledList")

# Concurrent-stream limit: 4 is the comfortable default for one BLE adapter at
# high sample rates; 8 is a hard cap because more concurrent GATT streams than
# that are unreliable over a single adapter.
DEFAULT_MAX_SENSORS = 4
HARD_MAX_SENSORS = 8

# Data units a sensor can record. IMU is one BLE characteristic but carries
# accelerometer + gyroscope + magnetometer.
KNOWN_UNITS = ("ecg", "imu", "hr")
KNOWN_IMU_CHANNELS = ("acc", "gyro", "mag")
DEFAULT_UNITS = ["ecg"]
DEFAULT_RATE = "250"  # Hz; must be one of translations.probing_to_diff

DEFAULT_OUTDIR = "measurements"

DEFAULT_CONFIG = {"max_sensors": DEFAULT_MAX_SENSORS, "outdir": DEFAULT_OUTDIR}

_MAC_RE = re.compile(r"^([0-9A-Fa-f]{2}[:-]){5}[0-9A-Fa-f]{2}$")


def _split_spec(spec: str | list[str]) -> list[str]:
    """Split 'ecg,imu' and ['ecg,imu'] / ['ecg', 'imu'] alike into tokens."""
    items = [spec] if isinstance(spec, str) else list(spec)
    parts = []
    for item in items:
        parts += [p.strip().lower() for p in re.split(r"[,\s]+", str(item)) if p.strip()]
    return parts


def parse_units(spec: str | list[str]) -> list[str]:
    """Parse a unit spec like 'ecg,imu' into a validated, de-duplicated list."""
    parts = _split_spec(spec)
    unknown = [p for p in parts if p not in KNOWN_UNITS]
    if unknown:
        raise ValueError(f"unknown unit(s) {unknown} — choose from: {', '.join(KNOWN_UNITS)}")
    if not parts:
        raise ValueError(f"no units given — choose from: {', '.join(KNOWN_UNITS)}")
    # de-dupe, keep canonical order
    return [u for u in KNOWN_UNITS if u in parts]


def parse_imu_channels(spec: str | list[str]) -> list[str]:
    """Parse an IMU channel spec like 'acc,gyro' into a validated list."""
    parts = _split_spec(spec)
    unknown = [p for p in parts if p not in KNOWN_IMU_CHANNELS]
    if unknown:
        raise ValueError(
            f"unknown IMU channel(s) {unknown} — choose from: {', '.join(KNOWN_IMU_CHANNELS)}"
        )
    if not parts:
        raise ValueError(f"no IMU channels given — choose from: {', '.join(KNOWN_IMU_CHANNELS)}")
    return [c for c in KNOWN_IMU_CHANNELS if c in parts]


def normalize_mac(mac: str) -> str:
    """Validate a MAC address and return it in canonical AA:BB:CC:DD:EE:FF form."""
    if not _MAC_RE.match(mac.strip()):
        raise ValueError(
            f"'{mac}' is not a valid MAC address (expected format AA:BB:CC:DD:EE:FF)"
        )
    return mac.strip().replace("-", ":").upper()


def load_sensors() -> list[dict]:
    """Load the registered sensors, migrating the legacy pickle file if needed."""
    if SENSORS_FILE.exists():
        try:
            data = json.loads(SENSORS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, OSError):
            return []
        return []

    if LEGACY_PICKLE.exists():
        try:
            with open(LEGACY_PICKLE, "rb") as dbfile:
                legacy = pickle.load(dbfile)
            sensors = [
                {"name": str(d["name"]), "mac": normalize_mac(str(d["mac"]))}
                for d in legacy
                if isinstance(d, dict) and "name" in d and "mac" in d
            ]
            save_sensors(sensors)
            os.replace(LEGACY_PICKLE, LEGACY_PICKLE.with_suffix(".migrated"))
            return sensors
        except Exception:
            return []

    return []


def save_sensors(sensors: list[dict]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SENSORS_FILE.write_text(json.dumps(sensors, indent=2), encoding="utf-8")


def find_sensor(sensors: list[dict], name: str) -> dict | None:
    return next((d for d in sensors if d["name"] == name), None)


def load_config() -> dict:
    """Load CLI settings, falling back to defaults for missing/invalid values."""
    config = dict(DEFAULT_CONFIG)
    if CONFIG_FILE.exists():
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in DEFAULT_CONFIG:
                    if key in data:
                        config[key] = data[key]
        except (json.JSONDecodeError, OSError):
            pass
    try:
        config["max_sensors"] = int(config["max_sensors"])
    except (TypeError, ValueError):
        config["max_sensors"] = DEFAULT_MAX_SENSORS
    return config


def save_config(config: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_FILE.write_text(json.dumps(config, indent=2), encoding="utf-8")


def _parse_max_sensors(raw, source: str) -> int:
    try:
        n = int(raw)
    except (TypeError, ValueError):
        raise ValueError(f"max-sensors must be a whole number (got {raw!r} from {source})")
    if not 1 <= n <= HARD_MAX_SENSORS:
        raise ValueError(
            f"max-sensors must be between 1 and {HARD_MAX_SENSORS} "
            f"(got {n} from {source}) — more concurrent BLE streams than that "
            "are unreliable on a single adapter"
        )
    return n


def resolve_max_sensors(cli_value: int | None = None) -> int:
    """Effective concurrent-sensor limit: CLI flag > env var > config file > default."""
    if cli_value is not None:
        return _parse_max_sensors(cli_value, "--max-sensors")
    env = os.environ.get("KIER_CLI_MAX_SENSORS")
    if env not in (None, ""):
        return _parse_max_sensors(env, "KIER_CLI_MAX_SENSORS")
    return _parse_max_sensors(load_config()["max_sensors"], "config file")


def max_sensors_info() -> tuple[int, str]:
    """Effective limit plus a human-readable source label."""
    if os.environ.get("KIER_CLI_MAX_SENSORS") not in (None, ""):
        return resolve_max_sensors(None), "KIER_CLI_MAX_SENSORS env var"
    if CONFIG_FILE.exists():
        return resolve_max_sensors(None), "config file"
    return resolve_max_sensors(None), "default"


def resolve_outdir(cli_value=None) -> Path:
    """Effective output directory: CLI flag > env var > config file > default."""
    if cli_value is not None:
        return Path(cli_value)
    env = os.environ.get("KIER_CLI_OUTDIR")
    if env:
        return Path(env)
    return Path(load_config().get("outdir", DEFAULT_OUTDIR))


def outdir_info() -> tuple[Path, str]:
    """Effective output directory plus a human-readable source label."""
    env = os.environ.get("KIER_CLI_OUTDIR")
    if env:
        return resolve_outdir(None), "KIER_CLI_OUTDIR env var"
    if CONFIG_FILE.exists():
        return resolve_outdir(None), "config file"
    return resolve_outdir(None), "default"


def sensor_units(sensor: dict) -> list[str]:
    """Configured units for a sensor entry, falling back to the default."""
    units = sensor.get("units")
    if not units:
        return list(DEFAULT_UNITS)
    return parse_units(units)


def sensor_rate(sensor: dict) -> str:
    """Configured sampling rate (Hz) for a sensor entry, falling back to the default."""
    return str(sensor.get("rate", DEFAULT_RATE))


def sensor_position(sensor: dict) -> str:
    """Body position label of a sensor entry, falling back to its name."""
    return str(sensor.get("position") or sensor["name"])


# --- study scheme -----------------------------------------------------------
# A scheme defines the number-key labels (0-9, key 0 is always present) and
# the questions asked before each study run. Every mutation bumps ``version``
# so recordings can reference the exact scheme revision they used.
DEFAULT_SCHEME = {
    "name": "default",
    "version": 1,
    "labels": {"0": "baseline"},
    "questions": [],
}


def load_scheme() -> dict:
    """Load the study scheme, falling back to defaults for missing/invalid parts."""
    scheme = {
        "name": DEFAULT_SCHEME["name"],
        "version": DEFAULT_SCHEME["version"],
        "labels": dict(DEFAULT_SCHEME["labels"]),
        "questions": list(DEFAULT_SCHEME["questions"]),
    }
    if SCHEME_FILE.exists():
        try:
            data = json.loads(SCHEME_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                if isinstance(data.get("name"), str):
                    scheme["name"] = data["name"]
                if isinstance(data.get("version"), int):
                    scheme["version"] = data["version"]
                if isinstance(data.get("labels"), dict):
                    scheme["labels"] = {str(k): str(v) for k, v in data["labels"].items()}
                if isinstance(data.get("questions"), list):
                    scheme["questions"] = [str(q) for q in data["questions"]]
        except (json.JSONDecodeError, OSError):
            pass
    scheme["labels"].setdefault("0", "baseline")  # key 0 is always present
    return scheme


def save_scheme(scheme: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    SCHEME_FILE.write_text(json.dumps(scheme, indent=2), encoding="utf-8")


def bump_scheme(scheme: dict) -> None:
    """Increment the scheme version and timestamp it (called on every change)."""
    scheme["version"] = int(scheme.get("version", 1)) + 1
    scheme["updated_at"] = datetime.now(timezone.utc).isoformat()
