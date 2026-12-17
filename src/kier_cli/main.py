"""kier-cli — collect data from Movesense sensors over BLE.

Register sensors once (``kier-cli scan`` or ``kier-cli add``), then stream
from one sensor with ``kier-cli measure``, from several sensors concurrently
with ``kier-cli measure-all``, or wait-and-record studies with
``kier-cli study``.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.panel import Panel
from rich.prompt import Prompt
from rich.table import Table

from kier_cli.measure import (
    build_units,
    format_units,
    new_outdir,
    run_hold,
    run_interactive_measurement,
    run_measurement,
    run_study,
    sanitize_filename,
)
from kier_cli.movesense_bt.connection import BLE_PROTOCOL
from kier_cli.movesense_bt.translations import UNIT_RATES, probing_to_diff
from kier_cli.registry import (
    CONFIG_DIR,
    CONFIG_FILE,
    DEFAULT_MAX_SENSORS,
    DEFAULT_OUTDIR,
    HARD_MAX_SENSORS,
    KNOWN_IMU_CHANNELS,
    KNOWN_UNITS,
    find_sensor,
    load_config,
    load_sensors,
    max_sensors_info,
    normalize_mac,
    outdir_info,
    bump_scheme,
    load_scheme,
    parse_imu_channels,
    parse_units,
    resolve_max_sensors,
    resolve_outdir,
    save_config,
    save_scheme,
    save_sensors,
    SCHEME_FILE,
    sensor_position,
    sensor_rate,
    sensor_units,
)

app = typer.Typer(
    name="kier-cli",
    help="Collect data from Movesense sensors over BLE — one sensor with "
    "[bold]measure[/bold], several at once with [bold]measure-all[/bold], "
    "or wait-and-record studies with [bold]study[/bold].",
    no_args_is_help=True,
    invoke_without_command=True,
    rich_markup_mode="rich",
    pretty_exceptions_enable=False,
)
console = Console()

RATE_CHOICES = ", ".join(sorted(probing_to_diff, key=int))

# Unambiguous alphabet (no 0/O, 1/I/L) for random participant IDs.
ID_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"


def new_participant_id() -> str:
    return "P-" + "".join(secrets.choice(ID_ALPHABET) for _ in range(8))

try:
    _HELP_MAX_SENSORS = resolve_max_sensors(None)
except ValueError:
    _HELP_MAX_SENSORS = DEFAULT_MAX_SENSORS


@app.callback()
def main_callback(
    version: bool = typer.Option(False, "--version", "-V", help="Show version and exit."),
):
    if version:
        try:
            from importlib.metadata import version as pkg_version

            console.print(f"kier-cli {pkg_version('kier-cli')}")
        except Exception:
            console.print("kier-cli (development version)")
        raise typer.Exit()


def _error(message: str, exit_code: int = 2) -> None:
    console.print(f"[red]Error:[/red] {message}")
    raise typer.Exit(exit_code)


def _register(name: str, mac: str) -> None:
    sensors = load_sensors()
    if find_sensor(sensors, name) is not None:
        _error(f"name '{name}' is already registered (use [bold]kier-cli forget {name}[/bold] first)")
    if any(d["mac"] == mac for d in sensors):
        _error(f"MAC {mac} is already registered as '{next(d['name'] for d in sensors if d['mac'] == mac)}'")
    sensors.append({"name": name, "mac": mac})
    save_sensors(sensors)
    console.print(f"[green]Registered[/green] [bold blue]{name}[/bold blue] at {mac}")


def _check_unit_rates(units: list[str], rate: str, label: str) -> None:
    """Reject a rate that is invalid for a single-unit sensor (firmware would
    clamp it silently). For mixed units the rate is resolved per unit at run
    time with a warning (see build_units)."""
    if len(units) == 1:
        allowed = UNIT_RATES.get(units[0])
        if allowed and rate not in allowed:
            _error(
                f"rate {rate} Hz is not valid for '{units[0]}' on {label} — "
                f"{units[0]} accepts only {', '.join(allowed)} Hz "
                "(firmware characteristics 0x2BE3/0x2BE4)"
            )


def _resolve_sensor_units(
    selected: list[dict], units_opt: Optional[str], rate_opt: Optional[str], imu_channels_opt: str
) -> None:
    """Attach a resolved unit spec to each selected sensor (in place).

    ``--units`` / ``--rate`` apply to all selected sensors; otherwise each
    sensor uses its own configured units and rate (``kier-cli modalities``).
    """
    try:
        channels = parse_imu_channels(imu_channels_opt)
        global_units = parse_units(units_opt) if units_opt is not None else None
    except ValueError as e:
        _error(str(e))
    for s in selected:
        rate = rate_opt if rate_opt is not None else sensor_rate(s)
        if rate not in probing_to_diff:
            _error(
                f"unknown rate '{rate}' for sensor '{s['name']}' — choose one of: {RATE_CHOICES}"
            )
        units = global_units if global_units is not None else sensor_units(s)
        _check_unit_rates(units, rate, f"sensor '{s['name']}'")
        s["units"] = build_units(units, rate, channels)
        for u in s["units"]:
            if u.get("requested_probing"):
                console.print(
                    f"[yellow]Warning:[/yellow] rate {u['requested_probing']} Hz is not valid for "
                    f"'{u['name']}' on '{s['name']}' — using {u['probing']} Hz "
                    f"({u['name']} accepts {', '.join(UNIT_RATES.get(u['name'], []))} Hz)"
                )


def _require_mac(selected: list[dict]) -> None:
    """Fail early if a selected sensor has no MAC assigned yet."""
    missing = [s["name"] for s in selected if not s.get("mac")]
    if missing:
        _error(
            f"sensor(s) {', '.join(missing)} have no MAC address — assign one with "
            f"[bold]kier-cli sensors remap <name> <mac>[/bold] (or [bold]kier-cli scan[/bold] / [bold]add[/bold])"
        )


def _select_sensors(names: Optional[list[str]], max_sensors_opt: Optional[int]) -> list[dict]:
    """Resolve which registered sensors to use, enforcing the concurrency limit."""
    try:
        limit = resolve_max_sensors(max_sensors_opt)
    except ValueError as e:
        _error(str(e))

    sensors = load_sensors()
    if not sensors:
        _error("no sensors registered yet — run [bold]kier-cli scan[/bold] first")

    if names:
        seen = set()
        selected = []
        for n in names:
            if n in seen:
                continue
            seen.add(n)
            sensor = find_sensor(sensors, n)
            if sensor is None:
                _error(f"no sensor named '{n}' — registered: {', '.join(d['name'] for d in sensors)}")
            selected.append(sensor)
    else:
        selected = sensors

    if not selected:
        _error("no sensors selected")
    _require_mac(selected)
    if len(selected) > limit:
        _error(
            f"cannot use {len(selected)} sensors at once — the limit is {limit}. "
            f"Pass at most {limit} names, or raise the limit with --max-sensors / "
            f"'kier-cli config set max-sensors N' (hard cap {HARD_MAX_SENSORS})."
        )
    if len(selected) > DEFAULT_MAX_SENSORS:
        console.print(
            f"[yellow]Warning:[/yellow] using {len(selected)} sensors at once may "
            "saturate the BLE link at high sampling rates."
        )
    return selected


def _resolve_duration(duration: Optional[float], interactive: bool) -> Optional[float]:
    if duration is None and not interactive:
        _error("duration is required unless --interactive is used")
    if interactive and not (sys.stdin.isatty() and console.is_interactive):
        _error("--interactive needs an interactive terminal (run it in a real console, not a pipe)")
    return duration


def _tool_version() -> str:
    try:
        from importlib.metadata import version as pkg_version

        return pkg_version("kier-cli")
    except Exception:
        return "dev"


def _build_metadata(run_mode: str, session: str, selected: list[dict], out: Path, settings: dict) -> dict:
    """Assemble the metadata.json content for a recording folder."""
    now = datetime.now(timezone.utc)
    return {
        "metadata_version": 1,
        "tool": "kier-cli",
        "tool_version": _tool_version(),
        "session": session,
        "mode": run_mode,
        "command": list(sys.argv),
        "started_at": now.isoformat(),
        "started_at_ms": int(now.timestamp() * 1000),
        "outdir": str(out),
        "protocol": BLE_PROTOCOL,
        "settings": settings,
        "sensors": [
            {
                "name": s["name"],
                "mac": s["mac"],
                "position": sensor_position(s),
                "units": s.get("units", []),
            }
            for s in selected
        ],
    }


def _save_metadata(out: Path, meta: dict) -> Path:
    path = out / "metadata.json"
    path.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    return path


def _finalize_metadata(out: Path, meta: dict, sessions, events_path=None) -> Path:
    """Fill in per-sensor results (status/samples/file/firmware) and re-save."""
    for s in sessions:
        entry = next((e for e in meta["sensors"] if e["name"] == s.name), None)
        if entry is None:
            continue
        entry["status"] = s.status
        entry["samples"] = s.sample_count()
        entry["firmware"] = s.firmware
        if s.error:
            entry["error"] = s.error
        csv_path = out / f"{sanitize_filename(s.name)}.csv"
        if csv_path.exists():
            entry["file"] = csv_path.name
    if events_path is not None:
        meta["events_file"] = events_path.name
    if (out / "labels.csv").exists():
        meta["labels_file"] = "labels.csv"
    meta["finished_at"] = datetime.now(timezone.utc).isoformat()
    return _save_metadata(out, meta)


def _run_measurement(
    selected: list[dict],
    units: list[dict],
    duration: Optional[float],
    outdir: Path,
    preconnect: float = 0.0,
    interactive: bool = False,
    run_mode: str = "measure-all",
    session: Optional[str] = None,
    settings_extra: Optional[dict] = None,
) -> None:
    plan = ", ".join(
        f"[bold blue]{s['name']}[/bold blue] ({s['mac']})" for s in selected
    )
    distinct = {tuple((u["name"], u["probing"]) for u in s.get("units", units)) for s in selected}
    if len(distinct) == 1:
        unit_desc = ", ".join(
            u["name"] + (f" @ {u['probing']} Hz" if u["name"] != "hr" else "") for u in units
        )
    else:
        unit_desc = "; ".join(
            f"{s['name']}: "
            + ", ".join(u["name"] + (f" @ {u['probing']} Hz" if u["name"] != "hr" else "") for u in s["units"])
            for s in selected
        )
    if interactive:
        mode = "[bold]SPACE[/bold] toggles recording on all sensors · [bold]q[/bold] saves & quits"
        if duration is not None:
            mode += f" · auto-stop after {duration:g} s"
    else:
        mode = f"shared window of {duration:g} s"
        if preconnect > 0:
            mode += f" after a {preconnect:g} s preconnect hold"
    console.print(
        Panel.fit(
            f"{plan}\n[dim]{unit_desc} — {mode}[/dim]",
            title="[bold]Measurement plan[/bold]",
            border_style="cyan",
        )
    )

    out = new_outdir(outdir)
    settings = {"duration_s": duration, "preconnect_s": preconnect, "interactive": interactive}
    if settings_extra:
        settings.update(settings_extra)
    meta = _build_metadata(run_mode, session or out.name, selected, out, settings)
    _save_metadata(out, meta)
    if interactive:
        sessions, saved, events_path = run_interactive_measurement(
            selected, units, out, console, duration
        )
    else:
        sessions, saved = run_measurement(
            selected, units, duration, out, console, preconnect=preconnect
        )
        events_path = None

    _finalize_metadata(out, meta, sessions, events_path)
    _print_summary(sessions, saved, out, events_path)


def _print_summary(sessions, saved, out: Path, events_path) -> None:
    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("Sensor", style="bold blue")
    table.add_column("Units")
    table.add_column("Status")
    table.add_column("Samples", justify="right")
    table.add_column("File")
    files = {
        s.name: out / f"{sanitize_filename(s.name)}.csv"
        for s in sessions
        if (out / f"{sanitize_filename(s.name)}.csv").exists()
    }
    for s in sessions:
        style = "green" if s.status == "done" else "red"
        file_cell = str(files.get(s.name, "")) if files.get(s.name) else "-"
        if s.error:
            file_cell = f"{s.error}"
        table.add_row(s.name, format_units(s.units), f"[{style}]{s.status}[/{style}]", str(s.sample_count()), file_cell)
    console.print(table)
    console.print(f"[bold]Saved {len(saved)} file(s) to[/bold] {out}")
    if events_path is not None:
        console.print(f"[bold]Saved markers to[/bold] {events_path}")

    if any(s.status != "done" for s in sessions):
        raise typer.Exit(1)


async def _discover(timeout: float) -> list[tuple]:
    """Scan for BLE devices as (device, rssi) pairs, across bleak versions.

    bleak >= 1.0 moved RSSI off BLEDevice onto the advertisement data
    (``discover(return_adv=True)``); older versions expose ``device.rssi``.
    """
    from bleak import BleakScanner

    try:
        result = await BleakScanner.discover(timeout=timeout, return_adv=True)
    except TypeError:  # very old bleak without return_adv
        result = await BleakScanner.discover(timeout=timeout)

    if isinstance(result, dict):  # address -> (BLEDevice, AdvertisementData)
        return [(dev, getattr(adv, "rssi", None)) for dev, adv in result.values()]
    return [(d, getattr(d, "rssi", None)) for d in result]


config_app = typer.Typer(
    help="View and change kier-cli settings.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(config_app, name="config")


@config_app.command("show")
def config_show():
    """Show current settings and where they come from."""
    limit, limit_source = max_sensors_info()
    outdir, outdir_source = outdir_info()
    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("Setting")
    table.add_column("Value")
    table.add_column("Source")
    table.add_row("max-sensors", str(limit), limit_source)
    table.add_row("outdir", str(outdir), outdir_source)
    console.print(table)
    console.print(f"[dim]config dir: {CONFIG_DIR} (sensors: {CONFIG_DIR / 'sensors.json'}, settings: {CONFIG_FILE})[/dim]")


@config_app.command("set")
def config_set(key: str, value: str):
    """Set a persistent setting, e.g. `kier-cli config set max-sensors 6` or `kier-cli config set outdir D:/data/study1`."""
    config = load_config()
    if key == "max-sensors":
        try:
            n = resolve_max_sensors(int(value))
        except ValueError as e:
            _error(str(e))
        config["max_sensors"] = n
        save_config(config)
        console.print(f"[green]Set[/green] max-sensors = {n} (saved to {CONFIG_FILE})")
        if n > DEFAULT_MAX_SENSORS:
            console.print(
                f"[yellow]Note:[/yellow] above {DEFAULT_MAX_SENSORS} concurrent streams the BLE link "
                "may drop packets at high sampling rates."
            )
    elif key == "outdir":
        if not value.strip():
            _error("outdir cannot be empty")
        config["outdir"] = value.strip()
        save_config(config)
        console.print(f"[green]Set[/green] outdir = {value.strip()} (saved to {CONFIG_FILE})")
    else:
        _error(f"unknown setting '{key}' — available settings: max-sensors, outdir")


scheme_app = typer.Typer(
    help="Define the study scheme: number-key labels (0-9) and pre-study questions. "
    "Every change bumps the scheme version; recordings reference it in metadata.json.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(scheme_app, name="scheme")


def _scheme_key(key: str) -> str:
    if not (len(key) == 1 and key.isdigit()):
        _error(f"key must be a single digit 0-9 (got '{key}')")
    return key


@scheme_app.command("show")
def scheme_show():
    """Show the current study scheme: name, version, key labels, questions."""
    scheme = load_scheme()
    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("Key", justify="right")
    table.add_column("Label")
    for k, v in sorted(scheme["labels"].items(), key=lambda kv: int(kv[0])):
        table.add_row(k, v)
    console.print(table)
    if scheme["questions"]:
        console.print("[bold]Questions asked before each study run:[/bold]")
        for i, q in enumerate(scheme["questions"], start=1):
            console.print(f"  {i}. {q}")
    else:
        console.print("[dim]No questions defined (kier-cli scheme ask '...').[/dim]")
    console.print(f"[dim]scheme '{scheme['name']}' v{scheme['version']} — stored in {SCHEME_FILE}[/dim]")


@scheme_app.command("new")
def scheme_new(name: str):
    """Start a fresh scheme (version 1) with the default label 0=baseline."""
    scheme = {"name": name, "version": 1, "labels": {"0": "baseline"}, "questions": []}
    save_scheme(scheme)
    console.print(f"[green]New scheme[/green] '{name}' v1 (label 0=baseline) — saved to {SCHEME_FILE}")


@scheme_app.command("label")
def scheme_label(key: str, label: list[str] = typer.Argument(..., help="Label text, e.g. 'walking'.")):
    """Bind a label to a number key (0-9): `kier-cli scheme label 1 walking`. Bumps the version."""
    key = _scheme_key(key)
    scheme = load_scheme()
    scheme["labels"][key] = " ".join(label)
    bump_scheme(scheme)
    save_scheme(scheme)
    console.print(f"[green]Set[/green] key {key} = '{scheme['labels'][key]}' — scheme '{scheme['name']}' now v{scheme['version']}")


@scheme_app.command("unlabel")
def scheme_unlabel(key: str):
    """Remove a label binding (key 0 cannot be removed — it is always present). Bumps the version."""
    key = _scheme_key(key)
    if key == "0":
        _error("label 0 is always present — rebind it instead: kier-cli scheme label 0 rest")
    scheme = load_scheme()
    if key not in scheme["labels"]:
        _error(f"no label bound to key {key}")
    removed = scheme["labels"].pop(key)
    bump_scheme(scheme)
    save_scheme(scheme)
    console.print(f"[green]Removed[/green] key {key} ('{removed}') — scheme '{scheme['name']}' now v{scheme['version']}")


@scheme_app.command("ask")
def scheme_ask(question: list[str] = typer.Argument(..., help="Question text asked before each study run.")):
    """Add a pre-study question: `kier-cli scheme ask 'Which setting was used?'`. Bumps the version."""
    scheme = load_scheme()
    q = " ".join(question)
    scheme["questions"].append(q)
    bump_scheme(scheme)
    save_scheme(scheme)
    console.print(f"[green]Added question[/green] #{len(scheme['questions'])}: '{q}' — scheme '{scheme['name']}' now v{scheme['version']}")


@scheme_app.command("unask")
def scheme_unask(index: int = typer.Argument(..., help="Question number (1-based, as shown by `scheme show`).")):
    """Remove a pre-study question by number. Bumps the version."""
    scheme = load_scheme()
    if not 1 <= index <= len(scheme["questions"]):
        _error(f"question number must be between 1 and {len(scheme['questions'])}")
    removed = scheme["questions"].pop(index - 1)
    bump_scheme(scheme)
    save_scheme(scheme)
    console.print(f"[green]Removed[/green] question {index} ('{removed}') — scheme '{scheme['name']}' now v{scheme['version']}")


@scheme_app.command("save")
def scheme_save(path: Path):
    """Export the current scheme to a JSON file (share/version it outside the CLI)."""
    scheme = load_scheme()
    path.write_text(json.dumps(scheme, indent=2), encoding="utf-8")
    console.print(f"[green]Saved[/green] scheme '{scheme['name']}' v{scheme['version']} to {path}")


@scheme_app.command("load")
def scheme_load(path: Path):
    """Load a scheme from a JSON file (use different schemes for different studies)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        _error(f"cannot load scheme file {path}: {e}")
    if not isinstance(data, dict):
        _error(f"scheme file {path} must contain a JSON object")
    scheme = {
        "name": str(data.get("name", path.stem)),
        "version": int(data.get("version", 1)),
        "labels": {str(k): str(v) for k, v in dict(data.get("labels") or {"0": "baseline"}).items()},
        "questions": [str(q) for q in (data.get("questions") or [])],
    }
    scheme["labels"].setdefault("0", "baseline")
    for k in scheme["labels"]:
        _scheme_key(k)
    save_scheme(scheme)
    console.print(f"[green]Loaded[/green] scheme '{scheme['name']}' v{scheme['version']} from {path} ({len(scheme['labels'])} labels, {len(scheme['questions'])} questions)")


sensors_app = typer.Typer(
    help="Share sensor setups between machines: export/import the registry as "
    "portable roles (name/position/units/rate) and remap MACs to local hardware.",
    no_args_is_help=True,
    rich_markup_mode="rich",
)
app.add_typer(sensors_app, name="sensors")


@sensors_app.command("save")
def sensors_save(
    path: Path,
    with_mac: bool = typer.Option(False, "--with-mac", help="Include MAC addresses (hardware-specific). Default exports portable roles only."),
):
    """Export the registered sensors to a JSON file.

    Without --with-mac the file contains only roles (name, position, units,
    rate) — share it with a colleague, who then loads it and assigns her own
    MACs with `kier-cli sensors remap`.
    """
    sensors = load_sensors()
    if not sensors:
        _error("no sensors registered yet — nothing to export")
    data = []
    for d in sensors:
        entry = {
            "name": d["name"],
            "position": sensor_position(d),
            "units": sensor_units(d),
            "rate": sensor_rate(d),
        }
        if with_mac:
            entry["mac"] = d.get("mac", "")
        data.append(entry)
    path.write_text(json.dumps({"sensors": data}, indent=2), encoding="utf-8")
    mac_note = "with MACs" if with_mac else "without MACs (portable)"
    console.print(f"[green]Saved[/green] {len(data)} sensor(s) {mac_note} to {path}")


@sensors_app.command("load")
def sensors_load(path: Path):
    """Import sensors from a JSON file (from `kier-cli sensors save`).

    Merges by name: existing sensors keep their local MAC and get the file's
    position/units/rate; new sensors are created with an empty MAC — assign
    them with `kier-cli sensors remap <name> <mac>`.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        _error(f"cannot load sensor file {path}: {e}")
    entries = data.get("sensors") if isinstance(data, dict) else data
    if not isinstance(entries, list):
        _error(f"sensor file {path} must contain a list under 'sensors'")
    sensors = load_sensors()
    added, updated, skipped = [], [], []
    for e in entries:
        if not isinstance(e, dict) or "name" not in e:
            skipped.append(str(e))
            continue
        name = str(e["name"])
        fields = {}
        if "position" in e:
            fields["position"] = str(e["position"])
        if "units" in e:
            try:
                fields["units"] = parse_units(e["units"])
            except ValueError as err:
                _error(f"sensor '{name}' in {path}: {err}")
        if "rate" in e:
            rate = str(e["rate"])
            if rate not in probing_to_diff:
                _error(f"sensor '{name}' in {path}: unknown rate '{rate}' — choose one of: {RATE_CHOICES}")
            fields["rate"] = rate
        mac = str(e.get("mac") or "")
        if mac:
            try:
                mac = normalize_mac(mac)
            except ValueError as err:
                _error(f"sensor '{name}' in {path}: {err}")
        existing = find_sensor(sensors, name)
        if existing is not None:
            existing.update(fields)  # roles only — a local MAC assignment is never overwritten
            updated.append(name)
        else:
            entry = {"name": name, "mac": "", **fields}
            if mac and not any(d.get("mac") == mac for d in sensors):
                entry["mac"] = mac
            sensors.append(entry)
            added.append(name)
    save_sensors(sensors)
    console.print(f"[green]Loaded[/green] {len(added) + len(updated)} sensor(s) from {path}"
                  + (f" — added: {', '.join(added)}" if added else "")
                  + (f" — updated: {', '.join(updated)}" if updated else ""))
    unassigned = [d["name"] for d in sensors if not d.get("mac")]
    if unassigned:
        console.print(f"[yellow]No MAC yet:[/yellow] {', '.join(unassigned)} — assign with [bold]kier-cli sensors remap <name> <mac>[/bold]")


@sensors_app.command("remap")
def sensors_remap(name: str, mac: str):
    """Point a registered sensor name at a (different) MAC address.

    Keeps the name, position, units and rate — use when hardware is replaced
    or when a colleague loads your exported setup on her machine.
    """
    try:
        mac = normalize_mac(mac)
    except ValueError as e:
        _error(str(e))
    sensors = load_sensors()
    sensor = find_sensor(sensors, name)
    if sensor is None:
        _error(f"no sensor named '{name}' — registered: {', '.join(d['name'] for d in sensors)}")
    conflict = next((d for d in sensors if d.get("mac") == mac and d["name"] != name), None)
    if conflict is not None:
        _error(f"MAC {mac} is already registered as '{conflict['name']}'")
    sensor["mac"] = mac
    save_sensors(sensors)
    console.print(f"[green]Remapped[/green] [bold blue]{name}[/bold blue] → {mac}")


@app.command()
def scan(
    timeout: float = typer.Option(6.0, "--timeout", "-t", help="BLE scan duration in seconds."),
):
    """Discover nearby Movesense sensors and register one interactively."""
    try:
        import bleak  # noqa: F401
    except ImportError:
        _error("the 'bleak' package is not installed — reinstall kier-cli with its dependencies", 1)

    with console.status("[bold green]Scanning for BLE devices..."):
        try:
            scanned = asyncio.run(_discover(timeout))
        except Exception as e:
            _error(f"BLE scan failed: {e!r} (is Bluetooth on?)", 1)

    found = {}
    for d, rssi in scanned:
        if d.name and "movesense" in d.name.lower():
            found[d.address] = (d, rssi)
    found = dict(sorted(found.items()))

    if not found:
        console.print("[yellow]No Movesense devices found.[/yellow] Check that the sensors are charged and in range.")
        return

    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("#", justify="right")
    table.add_column("Name", style="bold blue")
    table.add_column("MAC")
    table.add_column("RSSI", justify="right")
    for i, (d, rssi) in enumerate(found.values(), start=1):
        table.add_row(str(i), d.name, d.address, str(rssi) if rssi is not None else "-")
    console.print(table)

    if not console.is_interactive:
        console.print("[dim]Non-interactive session — register manually with: kier-cli add <name> <mac>[/dim]")
        return

    choices = [str(i) for i in range(1, len(found) + 1)] + ["q"]
    pick = Prompt.ask("Select a device to register (number)", choices=choices, default="q")
    if pick == "q":
        return
    device = list(found.values())[int(pick) - 1][0]
    default_name = re.sub(r"\s+", "-", device.name)
    name = Prompt.ask("Name for this sensor", default=default_name)
    try:
        mac = normalize_mac(device.address)
    except ValueError as e:
        _error(str(e))
    _register(name, mac)


@app.command()
def add(name: str, mac: str):
    """Register a sensor by name and MAC address (e.g. AA:BB:CC:DD:EE:FF)."""
    try:
        mac = normalize_mac(mac)
    except ValueError as e:
        _error(str(e))
    _register(name, mac)


@app.command()
def forget(name: str):
    """Remove a previously registered sensor."""
    sensors = load_sensors()
    if find_sensor(sensors, name) is None:
        _error(f"no sensor named '{name}' is registered")
    if console.is_interactive and not typer.confirm(f"Remove sensor '{name}'?"):
        console.print("[dim]Aborted.[/dim]")
        raise typer.Exit()
    save_sensors([d for d in sensors if d["name"] != name])
    console.print(f"[green]Removed[/green] [bold blue]{name}[/bold blue]")


@app.command("list")
def list_sensors():
    """List all registered sensors."""
    sensors = load_sensors()
    if not sensors:
        console.print(
            Panel.fit(
                "No sensors registered yet.\nRun [bold]kier-cli scan[/bold] to discover one, "
                "or [bold]kier-cli add <name> <mac>[/bold] to add it manually.",
                title="[bold]Registered sensors[/bold]",
                border_style="yellow",
            )
        )
        return
    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("#", justify="right")
    table.add_column("Name", style="bold blue")
    table.add_column("Position")
    table.add_column("MAC")
    for i, d in enumerate(sensors, start=1):
        mac = d["mac"] if d.get("mac") else "[yellow](no MAC — sensors remap)[/yellow]"
        table.add_row(str(i), d["name"], sensor_position(d), mac)
    console.print(table)


@app.command()
def modalities(
    name: Optional[str] = typer.Argument(None, help="Sensor name (omit to list all sensors)."),
    units: Optional[list[str]] = typer.Argument(None, help="Units to set for the sensor, e.g. 'ecg,imu' or 'ecg imu hr'."),
    rate: Optional[str] = typer.Option(None, "--rate", "-r", help=f"Also set the sensor's sampling rate in Hz. One of: {RATE_CHOICES}."),
):
    """Show or set which data units (ecg, imu, hr) and sampling rate each sensor uses.

    Examples: `kier-cli modalities` lists all sensors; `kier-cli modalities
    chest ecg,imu --rate 500` sets chest to record ECG + IMU at 500 Hz;
    `kier-cli modalities chest` shows one sensor. `measure`/`measure-all
    --units ... --rate ...` override this per run.
    """
    sensors = load_sensors()
    if name is None:
        if units is not None or rate is not None:
            _error("pass a sensor name to set units/rate, e.g. [bold]kier-cli modalities chest ecg,imu --rate 500[/bold]")
        if not sensors:
            _error("no sensors registered yet — run [bold]kier-cli scan[/bold] first")
        table = Table(show_header=True, header_style="bold cyan")
        table.add_column("Name", style="bold blue")
        table.add_column("Position")
        table.add_column("MAC")
        table.add_column("Units")
        table.add_column("Rate", justify="right")
        for d in sensors:
            table.add_row(d["name"], sensor_position(d), d["mac"], ", ".join(sensor_units(d)), sensor_rate(d) + " Hz")
        console.print(table)
        return
    sensor = find_sensor(sensors, name)
    if sensor is None:
        _error(f"no sensor named '{name}' — see [bold]kier-cli list[/bold]")
    if units is None and rate is None:
        console.print(
            f"[bold blue]{name}[/bold blue] records: {', '.join(sensor_units(sensor))} "
            f"at {sensor_rate(sensor)} Hz"
        )
        return
    changed = []
    if units is not None:
        try:
            parsed = parse_units(units)
        except ValueError as e:
            _error(str(e))
        sensor["units"] = parsed
        changed.append(f"units = {', '.join(parsed)}")
    if rate is not None:
        if rate not in probing_to_diff:
            _error(f"unknown rate '{rate}' — choose one of: {RATE_CHOICES}")
        sensor["rate"] = rate
        changed.append(f"rate = {rate} Hz")
    if changed:
        # validate the resulting combination (e.g. ecg@500 -> imu must be rejected)
        _check_unit_rates(sensor_units(sensor), sensor_rate(sensor), f"sensor '{name}'")
    save_sensors(sensors)
    console.print(f"[green]Set[/green] [bold blue]{name}[/bold blue]: {'; '.join(changed)}")


@app.command()
def position(
    name: str,
    value: Optional[str] = typer.Argument(None, help="New position label (omit to show the current one)."),
):
    """Show or set a sensor's body position label (e.g. torso, left-arm).

    The position is stored with the sensor and written into every recording's
    metadata.json, so each CSV can be traced back to where the sensor was worn.
    Defaults to the sensor's name.
    """
    sensors = load_sensors()
    sensor = find_sensor(sensors, name)
    if sensor is None:
        _error(f"no sensor named '{name}' — see [bold]kier-cli list[/bold]")
    if value is None:
        console.print(f"[bold blue]{name}[/bold blue] position: {sensor_position(sensor)}")
        return
    sensor["position"] = value.strip()
    save_sensors(sensors)
    console.print(f"[green]Set[/green] [bold blue]{name}[/bold blue] position = {value.strip()}")


@app.command()
def measure(
    name: str,
    duration: Optional[float] = typer.Argument(None, help="Measurement duration in seconds (omit when using --interactive)."),
    preconnect: float = typer.Option(0.0, "--preconnect", help="Seconds to connect and hold the sensor before the measurement window starts (keeps it awake)."),
    interactive: bool = typer.Option(False, "--interactive", "-i", help="Toggle recording with SPACE, save & quit with Q."),
    units: Optional[str] = typer.Option(None, "--units", "-u", help=f"Data units to record, comma-separated: {', '.join(KNOWN_UNITS)} (default: the sensor's configured units, initially 'ecg')."),
    imu_channels: str = typer.Option("acc,gyro,mag", "--imu-channels", help=f"IMU channels to save when imu is enabled: {', '.join(KNOWN_IMU_CHANNELS)}."),
    rate: Optional[str] = typer.Option(None, "--rate", "-r", help=f"Sampling rate in Hz for this sensor. One of: {RATE_CHOICES} (default: the sensor's configured rate, initially 250)."),
    outdir: Optional[Path] = typer.Option(None, "--outdir", "-o", help=f"Output directory (overrides configured outdir, default '{DEFAULT_OUTDIR}')."),
    session: Optional[str] = typer.Option(None, "--session", "-s", help="Session label stored in the recording's metadata.json (default: the recording folder name)."),
):
    """Measure a single registered sensor.

    With DURATION, records a fixed shared window. With --interactive, runs
    until you press Q and lets you start/stop recording with SPACE.
    """
    sensors = load_sensors()
    sensor = find_sensor(sensors, name)
    if sensor is None:
        _error(f"no sensor named '{name}' — see [bold]kier-cli list[/bold]")
    _require_mac([sensor])
    duration = _resolve_duration(duration, interactive)
    _resolve_sensor_units([sensor], units, rate, imu_channels)
    _run_measurement([sensor], sensor["units"], duration, resolve_outdir(outdir), preconnect=preconnect, interactive=interactive, run_mode="measure", session=session)


@app.command(name="measure-all")
def measure_all(
    duration: Optional[float] = typer.Argument(None, help="Measurement duration in seconds (omit when using --interactive)."),
    names: Optional[list[str]] = typer.Argument(
        None, help=f"Sensors to stream concurrently (default: all registered, max {_HELP_MAX_SENSORS})."
    ),
    max_sensors: Optional[int] = typer.Option(
        None,
        "--max-sensors",
        "-m",
        help=f"Concurrent sensor limit for this run (overrides config; hard cap {HARD_MAX_SENSORS}).",
    ),
    preconnect: float = typer.Option(0.0, "--preconnect", help="Seconds to connect and hold ALL sensors before the measurement window starts (keeps them awake)."),
    interactive: bool = typer.Option(False, "--interactive", "-i", help="Toggle recording on all sensors with SPACE, save & quit with Q."),
    units: Optional[str] = typer.Option(None, "--units", "-u", help=f"Data units for ALL selected sensors, comma-separated: {', '.join(KNOWN_UNITS)} (default: each sensor's configured units)."),
    imu_channels: str = typer.Option("acc,gyro,mag", "--imu-channels", help=f"IMU channels to save when imu is enabled: {', '.join(KNOWN_IMU_CHANNELS)}."),
    rate: Optional[str] = typer.Option(None, "--rate", "-r", help=f"Sampling rate in Hz for ALL selected sensors, one of: {RATE_CHOICES} (default: each sensor's configured rate, initially 250)."),
    outdir: Optional[Path] = typer.Option(None, "--outdir", "-o", help=f"Output directory (overrides configured outdir, default '{DEFAULT_OUTDIR}')."),
    session: Optional[str] = typer.Option(None, "--session", "-s", help="Session label stored in the recording's metadata.json (default: the recording folder name)."),
):
    """Stream from multiple registered sensors concurrently.

    With DURATION, all sensors record inside one shared wall-clock window: a
    sensor that connects late contributes fewer samples inside the same
    window (none if it never connects), and CSV timestamps are absolute so
    files align across sensors. The concurrent limit defaults to the
    configured max-sensors (4 unless changed via `kier-cli config set
    max-sensors N` or `--max-sensors`).

    Use --preconnect SECONDS to connect and hold all sensors first, and
    --interactive to start/stop recording manually with SPACE (Q to save &
    quit) — useful for studies. Which units each sensor records is set with
    `kier-cli modalities <name> ecg,imu`; override all of them per run with
    --units.
    """
    duration = _resolve_duration(duration, interactive)
    selected = _select_sensors(names, max_sensors)
    _resolve_sensor_units(selected, units, rate, imu_channels)
    fallback_units = selected[0]["units"]
    _run_measurement(
        selected,
        fallback_units,
        duration,
        resolve_outdir(outdir),
        preconnect=preconnect,
        interactive=interactive,
        run_mode="measure-all",
        session=session,
        settings_extra={"max_sensors": resolve_max_sensors(max_sensors)},
    )


@app.command()
def hold(
    names: Optional[list[str]] = typer.Argument(
        None, help=f"Sensors to hold connected (default: all registered, max {_HELP_MAX_SENSORS})."
    ),
    max_sensors: Optional[int] = typer.Option(
        None,
        "--max-sensors",
        "-m",
        help=f"Concurrent sensor limit for this run (overrides config; hard cap {HARD_MAX_SENSORS}).",
    ),
    wait: float = typer.Option(
        0.0,
        "--wait",
        "-w",
        help="Seconds to keep retrying sensors that are not on yet (0 = until Ctrl+C). Turn them on one by one.",
    ),
):
    """Connect to sensors and keep them awake (they sleep when unconnected) until Ctrl+C.

    Sensors that are not on yet are retried every few seconds, so you can turn
    them on one by one while hold is running. See `kier-cli study` to measure
    right after holding, without disconnecting.
    """
    selected = _select_sensors(names, max_sensors)
    _resolve_sensor_units(selected, None, None, "acc,gyro,mag")  # for display in the live table
    plan = ", ".join(f"[bold blue]{s['name']}[/bold blue] ({s['mac']})" for s in selected)
    console.print(
        Panel.fit(
            f"{plan}\n[dim]Ctrl+C to release[/dim]",
            title="[bold]Hold mode[/bold]",
            border_style="cyan",
        )
    )
    sessions = run_hold(selected, console, wait=wait)
    table = Table(show_header=True, header_style="bold cyan")
    table.add_column("Sensor", style="bold blue")
    table.add_column("Units")
    table.add_column("Status")
    table.add_column("Error", overflow="fold")
    for s in sessions:
        style = "green" if s.status == "done" else "red"
        table.add_row(s.name, format_units(s.units), f"[{style}]{s.status}[/{style}]", s.error or "")
    console.print(table)


@app.command()
def study(
    names: Optional[list[str]] = typer.Argument(
        None, help=f"Sensors to use (default: all registered, max {_HELP_MAX_SENSORS})."
    ),
    max_sensors: Optional[int] = typer.Option(
        None,
        "--max-sensors",
        "-m",
        help=f"Concurrent sensor limit for this run (overrides config; hard cap {HARD_MAX_SENSORS}).",
    ),
    wait: float = typer.Option(
        0.0,
        "--wait",
        "-w",
        help="Seconds to wait for all sensors to connect (0 = until you press ENTER or Ctrl+C).",
    ),
    duration: Optional[float] = typer.Option(
        None, "--duration", "-d", help="Fixed measurement window in seconds after ENTER. Omit for key-toggled recording."
    ),
    interactive: bool = typer.Option(
        False, "--interactive", "-i", help="After ENTER: SPACE toggles recording on all sensors, Q saves & quits."
    ),
    units: Optional[str] = typer.Option(None, "--units", "-u", help=f"Data units for ALL selected sensors, comma-separated: {', '.join(KNOWN_UNITS)} (default: each sensor's configured units)."),
    imu_channels: str = typer.Option("acc,gyro,mag", "--imu-channels", help=f"IMU channels to save when imu is enabled: {', '.join(KNOWN_IMU_CHANNELS)}."),
    rate: Optional[str] = typer.Option(None, "--rate", "-r", help=f"Sampling rate in Hz for ALL selected sensors, one of: {RATE_CHOICES} (default: each sensor's configured rate, initially 250)."),
    outdir: Optional[Path] = typer.Option(None, "--outdir", "-o", help=f"Output directory (overrides configured outdir, default '{DEFAULT_OUTDIR}')."),
    session: Optional[str] = typer.Option(None, "--session", "-s", help="Session label stored in the recording's metadata.json (default: the recording folder name)."),
    participant: Optional[str] = typer.Option(None, "--participant", "-p", help="Participant ID stored in metadata.json (default: randomly generated, e.g. P-3KQ9XW2M)."),
    scheme_file: Optional[Path] = typer.Option(None, "--scheme-file", help="JSON study scheme (labels + questions) for this run; default: the stored scheme (kier-cli scheme ...)."),
):
    """Hold sensors connected, then measure without disconnecting (so they never sleep).

    Waits for all sensors to connect (turn them on one by one; retries
    automatically), then press ENTER to start the measurement in the same
    process. With --duration N the recording runs a fixed N-second window;
    without it (or with --interactive) recording is toggled with SPACE and
    Q saves & quits. Number keys 0-9 switch labels from the study scheme
    (key 0 is always present); segments land in labels.csv on the same ms
    timeline as the data. A sensor still off at ENTER simply contributes no
    data. Scheme questions are asked before recording and notes after it;
    both plus the scheme name/version are stored in metadata.json.
    """
    if duration is None and not interactive:
        interactive = True
        console.print("[dim]No --duration given — key-toggled recording: ENTER starts, SPACE pauses/resumes, Q saves & quits.[/dim]")
    if interactive and not (sys.stdin.isatty() and console.is_interactive):
        _error("study with key control needs an interactive terminal (run it in a real console, not a pipe)")
    selected = _select_sensors(names, max_sensors)
    _resolve_sensor_units(selected, units, rate, imu_channels)

    if scheme_file is not None:
        try:
            data = json.loads(Path(scheme_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as e:
            _error(f"cannot load scheme file {scheme_file}: {e}")
        if not isinstance(data, dict):
            _error(f"scheme file {scheme_file} must contain a JSON object")
        scheme = {
            "name": str(data.get("name", Path(scheme_file).stem)),
            "version": int(data.get("version", 1)),
            "labels": {str(k): str(v) for k, v in dict(data.get("labels") or {"0": "baseline"}).items()},
            "questions": [str(q) for q in (data.get("questions") or [])],
        }
        scheme["labels"].setdefault("0", "baseline")
    else:
        scheme = load_scheme()
    if participant is None:
        participant = new_participant_id()
    labels = dict(scheme["labels"])
    answers: dict[str, str] = {}
    tty = sys.stdin.isatty() and console.is_interactive
    if scheme["questions"] and tty:
        console.print("[bold]Study questions[/bold] [dim](answers are stored in metadata.json)[/dim]")
        for q in scheme["questions"]:
            answers[q] = Prompt.ask(f"[cyan]{q}[/cyan]", default="")

    plan = ", ".join(f"[bold blue]{s['name']}[/bold blue] ({s['mac']})" for s in selected)
    mode = (
        f"ENTER starts, then SPACE toggles recording / Q quits"
        if interactive
        else f"ENTER starts a fixed {duration:g} s window"
    )
    if wait > 0:
        mode += f" · wait up to {wait:g} s for sensors"
    console.print(f"[bold]Participant:[/bold] {participant} [dim](stored in metadata.json)[/dim]")
    console.print(
        Panel.fit(
            f"{plan}\n[dim]{mode}[/dim]",
            title="[bold]Study mode[/bold]",
            border_style="cyan",
        )
    )

    out = new_outdir(resolve_outdir(outdir))
    meta = _build_metadata(
        "study",
        session or out.name,
        selected,
        out,
        {
            "duration_s": duration,
            "wait_s": wait,
            "interactive": interactive,
            "max_sensors": resolve_max_sensors(max_sensors),
        },
    )
    meta["participant_id"] = participant
    meta["study_scheme"] = {
        "name": scheme["name"],
        "version": scheme["version"],
        "labels": labels,
        "questions": scheme["questions"],
        "answers": answers,
    }
    _save_metadata(out, meta)
    sessions, saved, events_path = run_study(
        selected,
        selected[0]["units"],
        out,
        console,
        wait=wait,
        duration=duration,
        interactive=interactive,
        labels=labels,
    )
    if tty:
        notes = Prompt.ask("[cyan]Notes for this recording (optional)[/cyan]", default="")
        if notes.strip():
            meta["notes"] = notes.strip()
            (out / "notes.txt").write_text(notes.strip() + "\n", encoding="utf-8")
    _finalize_metadata(out, meta, sessions, events_path)
    _print_summary(sessions, saved, out, events_path)


if __name__ == "__main__":
    app()
