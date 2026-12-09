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
from kier_cli.movesense_bt.translations import probing_to_diff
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
    parse_imu_channels,
    parse_units,
    resolve_max_sensors,
    resolve_outdir,
    save_config,
    save_sensors,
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
        s["units"] = build_units(units, rate, channels)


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
        table.add_row(str(i), d["name"], sensor_position(d), d["mac"])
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
):
    """Hold sensors connected, then measure without disconnecting (so they never sleep).

    Waits for all sensors to connect (turn them on one by one; retries
    automatically), then press ENTER to start the measurement in the same
    process. With --duration N the recording runs a fixed N-second window;
    without it (or with --interactive) recording is toggled with SPACE and
    Q saves & quits. A sensor still off at ENTER simply contributes no data.
    """
    if duration is None and not interactive:
        interactive = True
        console.print("[dim]No --duration given — key-toggled recording: ENTER starts, SPACE pauses/resumes, Q saves & quits.[/dim]")
    if interactive and not (sys.stdin.isatty() and console.is_interactive):
        _error("study with key control needs an interactive terminal (run it in a real console, not a pipe)")
    selected = _select_sensors(names, max_sensors)
    _resolve_sensor_units(selected, units, rate, imu_channels)

    plan = ", ".join(f"[bold blue]{s['name']}[/bold blue] ({s['mac']})" for s in selected)
    mode = (
        f"ENTER starts, then SPACE toggles recording / Q quits"
        if interactive
        else f"ENTER starts a fixed {duration:g} s window"
    )
    if wait > 0:
        mode += f" · wait up to {wait:g} s for sensors"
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
    _save_metadata(out, meta)
    sessions, saved, events_path = run_study(
        selected,
        selected[0]["units"],
        out,
        console,
        wait=wait,
        duration=duration,
        interactive=interactive,
    )
    _finalize_metadata(out, meta, sessions, events_path)
    _print_summary(sessions, saved, out, events_path)


if __name__ == "__main__":
    app()
