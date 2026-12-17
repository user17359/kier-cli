"""Concurrent multi-sensor measurement orchestration.

Three modes, all sharing one :class:`SensorSession` per sensor (own BLE
client, own subscriptions, own data storage) so several sensors can stream
concurrently via ``asyncio.gather``:

- fixed window (``orchestrate``): every sensor records inside the same
  wall-clock window of ``duration`` seconds; ``preconnect`` optionally
  connects and holds all sensors first (they sleep when not connected);
- hold (``orchestrate_hold``): connect and keep sensors awake until Ctrl+C;
- interactive (``orchestrate_interactive``): connect, then let the user
  toggle recording on/off with a key; events are logged with absolute
  timestamps so they align with the sample CSVs.

A rich Live dashboard shows per-sensor status while running. Results are
saved as one CSV per sensor in the output directory. The BLE backend is
injectable so the whole pipeline can be exercised without hardware.
"""

from __future__ import annotations

import asyncio
import csv
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from rich.console import Console, Group
from rich.live import Live
from rich.progress import BarColumn, Progress, TextColumn, TimeElapsedColumn
from rich.table import Table

from kier_cli.movesense_bt.connection import MovesenseConnection, imu_column_indices

# Extra seconds past the measurement window to let in-flight BLE operations
# (connect / subscribe / disconnect) finish before sessions are cancelled.
STOP_GRACE = 5.0

# Upper bound for a connect phase (bleak's own connect timeout + grace).
CONNECT_BOUND = 15.0

# Delay between connection retries while waiting for sensors to be turned on.
RETRY_DELAY = 3.0

FINAL_STATES = ("done", "error", "cancelled")

_STATUS_STYLE = {
    "pending": "dim",
    "connecting": "yellow",
    "connected": "cyan",
    "waiting": "yellow dim",
    "subscribing": "yellow",
    "streaming": "green",
    "reconnecting": "yellow bold",
    "stopping": "blue",
    "done": "green bold",
    "error": "red bold",
    "cancelled": "red",
}


@dataclass
class SensorSession:
    """Runtime state of one sensor stream."""

    name: str
    mac: str
    status: str = "pending"
    error: str | None = None
    firmware: str | None = None  # best-effort Device Information read, for metadata
    client: object | None = None
    conn: MovesenseConnection | None = None
    units: list[dict] | None = None  # per-sensor override of the global units
    stopping: bool = False
    skip_connect: bool = False  # set by study mode: never connected, don't retry
    _reconnect_task: asyncio.Task | None = field(default=None, repr=False)

    def sample_count(self) -> int:
        return self.conn.sample_count() if self.conn else 0


class BleBackend:
    """Real BLE operations; bleak is imported lazily inside the methods."""

    async def connect(self, address: str, disconnected_callback=None):
        from kier_cli.movesense_bt import client as ble_client

        return await ble_client.connect(address, disconnected_callback)

    async def disconnect(self, client) -> None:
        from kier_cli.movesense_bt import client as ble_client

        await ble_client.disconnect(client)

    async def reconnect(self, client, resubscribe, on_status) -> bool:
        from kier_cli.movesense_bt import client as ble_client

        return await ble_client.reconnect(client, resubscribe, on_status)

    async def read_firmware(self, client) -> str | None:
        from kier_cli.movesense_bt import client as ble_client

        return await ble_client.read_firmware(client)


def build_units(units: list[str], rate: str, imu_channels: list[str] | None = None) -> list[dict]:
    """Translate a unit list into the subscription spec.

    The rate is resolved per unit (ECG and IMU have disjoint allowed sets on
    the firmware); when clamped, the requested value is kept as
    ``requested_probing`` so the caller can warn and metadata can record it.
    """
    from kier_cli.movesense_bt.translations import resolve_unit_rate

    spec = []
    for u in units:
        probing, clamped = resolve_unit_rate(u, rate)
        d = {"name": u, "probing": probing}
        if clamped:
            d["requested_probing"] = rate
        if u == "imu" and imu_channels:
            d["channels"] = list(imu_channels)
        spec.append(d)
    return spec


def sanitize_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "sensor"


def _now_ms() -> int:
    """Wall-clock timestamp in ms — same scale as the sensor CSV timestamps."""
    return int(datetime.now().timestamp() * 1000)


# ---------------------------------------------------------------------------
# session lifecycle
# ---------------------------------------------------------------------------

def _on_disconnect(session: SensorSession, stop_event: asyncio.Event, backend: BleBackend):
    def callback(client):
        # Ignore disconnects we initiated ourselves.
        if session.stopping or stop_event.is_set():
            return
        session.status = "reconnecting"
        session._reconnect_task = asyncio.create_task(_reconnect(session, backend))

    return callback


async def _connect_only(session: SensorSession, backend: BleBackend, stop_event: asyncio.Event) -> None:
    if session.client is not None:
        session.status = "connected"
        return
    try:
        session.status = "connecting"
        session.client = await backend.connect(
            session.mac, _on_disconnect(session, stop_event, backend)
        )
        session.status = "connected"
        session.error = None  # clear any error from a previous failed attempt
        try:
            session.firmware = await backend.read_firmware(session.client)
        except Exception:
            session.firmware = None  # metadata only; never fail a connect over this
    except asyncio.CancelledError:
        session.status = "cancelled"
        raise
    except Exception as e:  # noqa: BLE001
        session.status = "error"
        session.error = repr(e)


async def _reconnect(session: SensorSession, backend: BleBackend) -> None:
    async def resubscribe_if_streaming(client):
        # Only re-arm notifications if this session is currently subscribed;
        # a paused (interactive) or holding session just reconnects.
        if session.conn is not None and session.conn.subscriptions:
            await session.conn.resubscribe(client)

    ok = await backend.reconnect(
        session.client, resubscribe_if_streaming, on_status=lambda s: setattr(session, "status", s)
    )
    if ok:
        session.status = "streaming" if (session.conn and session.conn.subscriptions) else "connected"
    elif session.status != "cancelled":
        session.status = "error"
        session.error = "lost connection, all reconnect attempts failed"


async def _shutdown(session: SensorSession, backend: BleBackend) -> None:
    session.stopping = True
    session.status = "stopping"
    if session._reconnect_task is not None and not session._reconnect_task.done():
        session._reconnect_task.cancel()
    if session.conn is not None:
        await session.conn.unsubscribe(session.client)
    await backend.disconnect(session.client)


async def _best_effort_cleanup(session: SensorSession, backend: BleBackend) -> None:
    if session._reconnect_task is not None and not session._reconnect_task.done():
        session._reconnect_task.cancel()
    if session.client is not None:
        try:
            if session.conn is not None:
                await session.conn.unsubscribe(session.client)
        except Exception:
            pass
        try:
            await backend.disconnect(session.client)
        except Exception:
            pass


async def run_session(
    session: SensorSession,
    units: list[dict],
    deadline: float,
    stop_event: asyncio.Event,
    backend: BleBackend,
) -> None:
    """Stream one sensor until the shared wall-clock ``deadline``.

    If the session was already connected during a preconnect phase, the
    existing client is reused. A sensor that connects late simply records
    fewer samples inside the same window.
    """
    conn = MovesenseConnection(session.name)
    session.conn = conn
    units = session.units or units

    try:
        if session.client is None:
            if session.skip_connect:
                return  # already marked as not-connected before the window
            await _connect_only(session, backend, stop_event)
            if session.client is None:
                return  # connect failed; status/error already set

        session.status = "subscribing"
        await conn.subscribe(session.client, units)
        session.status = "streaming"

        remaining = deadline - time.monotonic()
        if remaining > 0:
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=remaining)
            except asyncio.TimeoutError:
                pass  # shared measurement window elapsed

        await _shutdown(session, backend)
        session.status = "done"

    except asyncio.CancelledError:
        session.stopping = True
        session.status = "cancelled"
        await _best_effort_cleanup(session, backend)
        raise
    except Exception as e:  # noqa: BLE001 - report per-sensor failure, keep others running
        session.stopping = True
        session.status = "error"
        session.error = repr(e)
        await _best_effort_cleanup(session, backend)


# ---------------------------------------------------------------------------
# dashboard
# ---------------------------------------------------------------------------

def _status_cell(status: str) -> str:
    style = _STATUS_STYLE.get(status, "white")
    return f"[{style}]{status}[/{style}]"


def format_units(units) -> str:
    """Compact ``ecg@250, imu@250, hr`` description of a unit spec.

    Accepts the dicts produced by :func:`build_units` as well as plain unit
    names (as stored in the registry before a run resolves them).
    """
    if not units:
        return "-"
    parts = []
    for u in units:
        if isinstance(u, dict):
            name = str(u.get("name", "?"))
            probing = u.get("probing")
            parts.append(name if name == "hr" or not probing else f"{name}@{probing}")
        else:
            parts.append(str(u))
    return ", ".join(parts)


def build_dashboard(
    sessions: list[SensorSession],
    progress: Progress | None,
    task_id,
    elapsed: float,
    duration: float | None,
    header=None,
) -> Group:
    parts = []
    if header is not None:
        text = header()
        if text:
            parts.append(text)
    if progress is not None and duration is not None:
        progress.update(task_id, completed=min(elapsed, duration))
        parts.append(progress)

    table = Table(show_header=True, header_style="bold cyan", expand=True)
    table.add_column("Sensor", style="bold blue", no_wrap=True)
    table.add_column("MAC", no_wrap=True)
    table.add_column("Units", no_wrap=True)
    table.add_column("Status")
    table.add_column("Samples", justify="right")
    table.add_column("Avg rate", justify="right")
    table.add_column("Error", overflow="fold")

    for s in sessions:
        rate = f"{s.sample_count() / elapsed:.1f}/s" if elapsed > 0 else "-"
        table.add_row(s.name, s.mac, format_units(s.units), _status_cell(s.status), str(s.sample_count()), rate, s.error or "")

    parts.append(table)
    return Group(*parts)


async def _dashboard(
    sessions: list[SensorSession],
    duration: float | None,
    start: float,
    console: Console,
    stop_event: asyncio.Event | None = None,
    header=None,
) -> None:
    progress = None
    task_id = None
    if duration is not None:
        progress = Progress(
            TextColumn("[bold blue]{task.description}"),
            BarColumn(),
            TextColumn("{task.completed:.0f}/{task.total:.0f}s"),
            TimeElapsedColumn(),
            console=console,
        )
        task_id = progress.add_task("measuring", total=duration)

    with Live(console=console, refresh_per_second=4) as live:
        while True:
            if stop_event is not None and stop_event.is_set():
                break
            if all(s.status in FINAL_STATES for s in sessions):
                break
            if duration is not None and time.monotonic() - start > duration + 15:
                break  # safety net
            elapsed = time.monotonic() - start
            live.update(build_dashboard(sessions, progress, task_id, elapsed, duration, header))
            await asyncio.sleep(0.25)
        elapsed = time.monotonic() - start
        live.update(build_dashboard(sessions, progress, task_id, elapsed, duration, header))


# ---------------------------------------------------------------------------
# mode 1: fixed shared window (with optional preconnect/hold phase)
# ---------------------------------------------------------------------------

async def _connect_all(sessions: list[SensorSession], console: Console, backend: BleBackend, stop_event: asyncio.Event) -> None:
    """Connect every session in parallel, showing a live status table."""
    dash = asyncio.create_task(
        _dashboard(
            sessions,
            None,
            time.monotonic(),
            console,
            header=lambda: "[bold cyan]Connecting sensors (they stay awake while connected)...[/bold cyan]",
        )
    )
    tasks = [asyncio.create_task(_connect_only(s, backend, stop_event)) for s in sessions]
    try:
        await asyncio.wait_for(
            asyncio.shield(asyncio.gather(*tasks, return_exceptions=True)), timeout=CONNECT_BOUND
        )
    except asyncio.TimeoutError:
        pass
    finally:
        for t in tasks:
            if not t.done():
                t.cancel()
        dash.cancel()
        await asyncio.gather(*tasks, dash, return_exceptions=True)


async def _wait_connect_all(
    sessions: list[SensorSession],
    console: Console,
    backend: BleBackend,
    stop_event: asyncio.Event,
    wait: float = 0.0,
    key_queue: asyncio.Queue | None = None,
) -> str:
    """Connect pending sessions, retrying until all are connected.

    Returns "all" when everything is connected, "timeout" after ``wait``
    seconds (0 = wait forever), or "enter" if ENTER/SPACE was pressed in
    ``key_queue`` (start with whoever is connected). Failed attempts are
    retried every RETRY_DELAY seconds, so sensors can be turned on one by one.
    """
    start = time.monotonic()
    header = (
        "[bold cyan]Connecting...[/bold cyan] [dim]retrying — ENTER = start with whoever is connected[/dim]"
        if key_queue is not None
        else "[bold cyan]Connecting sensors (they stay awake while connected)...[/bold cyan]"
    )
    dash = asyncio.create_task(
        _dashboard(sessions, None, start, console, stop_event=stop_event, header=lambda: header)
    )
    try:
        while not stop_event.is_set():
            pending = [s for s in sessions if s.client is None]
            if pending:
                await asyncio.gather(
                    *(_connect_only(s, backend, stop_event) for s in pending),
                    return_exceptions=True,
                )
                for s in pending:
                    if s.client is None and s.status == "error":
                        s.status = "waiting"  # will be retried; not a final state
                pending = [s for s in sessions if s.client is None]
            if not pending and key_queue is None:
                return "all"
            if wait > 0 and time.monotonic() - start > wait:
                for s in sessions:
                    if s.client is None:
                        s.status = "error"
                        s.error = f"not connected within {wait:g} s"
                        s.skip_connect = True
                return "timeout"
            try:
                if key_queue is not None:
                    # with keys, ENTER is the start signal — wait for it even
                    # when everything is already connected
                    ch = await asyncio.wait_for(key_queue.get(), timeout=RETRY_DELAY)
                    if ch in ("\r", "\n", " "):
                        return "enter"
                else:
                    await asyncio.wait_for(stop_event.wait(), timeout=RETRY_DELAY)
            except asyncio.TimeoutError:
                pass
        return "cancelled"
    finally:
        dash.cancel()
        await asyncio.gather(dash, return_exceptions=True)


async def orchestrate(
    sessions: list[SensorSession],
    units: list[dict],
    duration: float,
    console: Console,
    backend: BleBackend | None = None,
    preconnect: float = 0.0,
) -> None:
    """Run all sessions inside one shared wall-clock window of ``duration`` seconds.

    With ``preconnect`` > 0, all sensors are first connected in parallel and
    held for that many seconds (so they do not sleep), and only then does the
    measurement window start. Every session stops at the same deadline,
    regardless of when it connected; anything still stuck past the deadline
    (plus a short grace period) is cancelled, so a missing sensor contributes
    zero samples instead of blocking the measurement.
    """
    backend = backend or BleBackend()
    stop_event = asyncio.Event()

    if preconnect > 0:
        await _connect_all(sessions, console, backend, stop_event)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=preconnect)
        except asyncio.TimeoutError:
            pass  # hold time elapsed, start the measurement window

    deadline = time.monotonic() + duration
    dashboard_task = asyncio.create_task(
        _dashboard(sessions, duration, time.monotonic(), console, stop_event=stop_event)
    )
    tasks = [
        asyncio.create_task(run_session(s, units, deadline, stop_event, backend))
        for s in sessions
    ]
    gather_future = asyncio.gather(*tasks, return_exceptions=True)
    try:
        await asyncio.wait_for(asyncio.shield(gather_future), timeout=duration + STOP_GRACE)
    except asyncio.TimeoutError:
        pass  # window over; cancel whatever is still running in the finally block
    finally:
        stop_event.set()
        if not gather_future.done():
            for t in tasks:
                t.cancel()
            await gather_future
        try:
            await asyncio.wait_for(asyncio.shield(dashboard_task), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            dashboard_task.cancel()


# ---------------------------------------------------------------------------
# mode 2: hold (connect and keep awake until interrupted)
# ---------------------------------------------------------------------------

async def orchestrate_hold(
    sessions: list[SensorSession],
    console: Console,
    backend: BleBackend | None = None,
    wait: float = 0.0,
) -> None:
    """Connect all sensors (retrying while they are being turned on) and keep
    them connected until cancelled (Ctrl+C). ``wait`` bounds the retry phase
    in seconds (0 = until Ctrl+C)."""
    backend = backend or BleBackend()
    stop_event = asyncio.Event()
    start = time.monotonic()
    dash = None

    try:
        await _wait_connect_all(sessions, console, backend, stop_event, wait)
        dash = asyncio.create_task(
            _dashboard(
                sessions,
                None,
                start,
                console,
                stop_event=stop_event,
                header=lambda: "[bold cyan]Holding connection — sensors stay awake. Press Ctrl+C to release.[/bold cyan]",
            )
        )
        await stop_event.wait()  # forever, until the task is cancelled
    finally:
        stop_event.set()
        await asyncio.gather(
            *(_shutdown(s, backend) for s in sessions if s.client is not None),
            return_exceptions=True,
        )
        for s in sessions:
            if s.status not in FINAL_STATES:
                s.status = "done"
        if dash is not None:
            try:
                await asyncio.wait_for(asyncio.shield(dash), timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                dash.cancel()


# ---------------------------------------------------------------------------
# mode 3: interactive key-toggled recording
# ---------------------------------------------------------------------------

async def _key_listener(keys: asyncio.Queue) -> None:
    """Push pressed keys into ``keys``; works on Windows (msvcrt) and POSIX."""
    if os.name == "nt":
        import msvcrt

        while True:
            if msvcrt.kbhit():
                keys.put_nowait(msvcrt.getwch())
            await asyncio.sleep(0.05)
    else:
        import termios
        import tty

        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        loop = asyncio.get_running_loop()

        def _on_readable():
            ch = os.read(fd, 1).decode(errors="ignore")
            if ch:
                keys.put_nowait(ch)

        try:
            tty.setcbreak(fd)
            loop.add_reader(fd, _on_readable)
            while True:
                await asyncio.sleep(3600)
        finally:
            loop.remove_reader(fd)
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


async def orchestrate_interactive(
    sessions: list[SensorSession],
    units: list[dict],
    console: Console,
    backend: BleBackend | None = None,
    duration: float | None = None,
    key_queue: asyncio.Queue | None = None,
    labels: dict[str, str] | None = None,
) -> list[tuple[int, str]]:
    """Connect all sensors, then toggle recording with key presses.

    SPACE toggles recording on/off for every sensor at once (notifications are
    stopped/started while the BLE link stays up, so sensors do not sleep and
    the sensor clock — hence the CSV timestamps — keeps running). Q quits and
    saves. If ``labels`` is given, pressing a number key that has a label
    switches the current label (key "0" is the always-present default) and
    logs a ``label:<key>:<name>`` marker. Returns the (timestamp_ms, event)
    markers.

    If ``key_queue`` is given, keys are read from it instead of stdin (used by
    study mode, which owns the listener).
    """
    backend = backend or BleBackend()
    stop_event = asyncio.Event()
    events: list[tuple[int, str]] = []
    state = {"recording": False, "label": labels.get("0") if labels else None}
    start = time.monotonic()

    await _connect_all(sessions, console, backend, stop_event)
    for s in sessions:
        if s.client is not None:
            s.conn = MovesenseConnection(s.name)
            s.conn.prepare(s.units or units)

    def header():
        rec = state["recording"]
        elapsed = time.monotonic() - start
        mark = "[red bold]RECORDING[/red bold]" if rec else "[yellow bold]PAUSED[/yellow bold]"
        label_txt = f" · label [bold magenta]{state['label']}[/bold magenta]" if state.get("label") else ""
        if labels:
            key_map = " · ".join(f"{k}={v}" for k, v in sorted(labels.items(), key=lambda kv: int(kv[0])))
            hint = f"SPACE = start/stop · {key_map} · Q = save & quit"
        else:
            hint = "SPACE = start/stop recording · Q = save & quit"
        return f"{mark}  {elapsed:.0f}s elapsed{label_txt}\n[dim]{hint}[/dim]"

    dash = asyncio.create_task(_dashboard(sessions, duration, start, console, stop_event=stop_event, header=header))
    own_listener = key_queue is None
    if key_queue is None:
        key_queue = asyncio.Queue()
    listener = asyncio.create_task(_key_listener(key_queue)) if own_listener else None

    async def set_recording(on: bool) -> None:
        state["recording"] = on
        events.append((_now_ms(), "recording_on" if on else "recording_off"))
        for s in sessions:
            if s.client is None or s.conn is None:
                continue
            try:
                if on:
                    await s.conn.resubscribe(s.client)
                    s.status = "streaming"
                else:
                    await s.conn.unsubscribe(s.client)
                    s.status = "connected"
            except Exception as e:  # noqa: BLE001
                s.status = "error"
                s.error = repr(e)

    try:
        await set_recording(True)
        while not stop_event.is_set():
            if duration is not None and time.monotonic() - start >= duration:
                events.append((_now_ms(), "duration_elapsed"))
                break
            try:
                ch = await asyncio.wait_for(key_queue.get(), timeout=0.25)
            except asyncio.TimeoutError:
                continue
            if ch in ("q", "Q", "\x03"):
                events.append((_now_ms(), "quit"))
                break
            if labels and ch in labels:
                state["label"] = labels[ch]
                events.append((_now_ms(), f"label:{ch}:{labels[ch]}"))
                continue
            if ch in (" ", "\r", "\n"):
                await set_recording(not state["recording"])
    finally:
        stop_event.set()
        if listener is not None:
            listener.cancel()
        await asyncio.gather(
            *(_shutdown(s, backend) for s in sessions if s.client is not None and s.conn is not None),
            return_exceptions=True,
        )
        for s in sessions:
            if s.status not in FINAL_STATES:
                s.status = "done"
        try:
            await asyncio.wait_for(asyncio.shield(dash), timeout=5)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            dash.cancel()

    return events


async def orchestrate_study(
    sessions: list[SensorSession],
    units: list[dict],
    console: Console,
    backend: BleBackend | None = None,
    wait: float = 0.0,
    duration: float | None = None,
    interactive: bool = False,
    labels: dict[str, str] | None = None,
) -> list[tuple[int, str]]:
    """Hold-then-measure in one process: wait for sensors to connect (ENTER
    starts early with whoever is on), then run the measurement without
    reconnecting, so the sensors never sleep in between."""
    backend = backend or BleBackend()
    key_queue: asyncio.Queue = asyncio.Queue()
    listener = asyncio.create_task(_key_listener(key_queue)) if sys.stdin.isatty() else None
    try:
        await _wait_connect_all(sessions, console, backend, asyncio.Event(), wait, key_queue)
        for s in sessions:
            if s.client is None and s.status not in FINAL_STATES:
                s.status = "error"
                s.error = "not connected when the measurement started"
                s.skip_connect = True
        if interactive:
            return await orchestrate_interactive(
                sessions, units, console, backend, duration, key_queue=key_queue, labels=labels
            )
        await orchestrate(sessions, units, duration, console, backend)
        return []
    finally:
        if listener is not None:
            listener.cancel()


# ---------------------------------------------------------------------------
# saving + synchronous entry points
# ---------------------------------------------------------------------------

def save_session_csv(session: SensorSession, outdir: Path) -> Path | None:
    """Write one CSV per sensor with a section per subscribed unit.

    Returns None (and writes nothing) if the session collected no samples,
    e.g. a sensor that never connected inside the measurement window.
    """
    if session.conn is None or session.sample_count() == 0:
        return None
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / f"{sanitize_filename(session.name)}.csv"
    with open(path, mode="w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        for unit in session.conn.units:
            unit_name = unit["name"]
            values = session.conn.data_storage.get(unit_name, [])
            if unit_name == "imu" and unit.get("channels"):
                headers, indices = imu_column_indices(unit["channels"])
                writer.writerow([unit_name] + headers)
                for value in values:
                    writer.writerow([unit_name] + [value[i] for i in indices])
            else:
                writer.writerow([unit_name] + session.conn.get_df_header(unit_name))
                for value in values:
                    writer.writerow([unit_name] + list(value))
            writer.writerow([])
    return path


def save_events(events: list[tuple[int, str]], outdir: Path) -> Path:
    """Write interactive-mode markers (recording on/off, quit) as CSV."""
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / "events.csv"
    with open(path, mode="w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["timestamp_ms", "event"])
        for ts, event in events:
            writer.writerow([ts, event])
    return path


def label_segments(events: list[tuple[int, str]], labels: dict[str, str]) -> list[tuple[str, int, int]]:
    """Turn recording/label events into ``(label, start_ms, end_ms)`` segments.

    Every recording starts in the label bound to key "0" (always present), so
    the data always carries a label. Timestamps are the same absolute ms axis
    as the sample CSVs, so segments align with the data streams.
    """
    default_label = labels.get("0", "baseline")
    segs: list[tuple[str, int, int]] = []
    cur: tuple[str, int] | None = None
    recording = False
    for t, e in sorted(events):
        if e == "recording_on":
            recording = True
            if cur is None:
                cur = (default_label, t)
        elif e in ("recording_off", "quit", "duration_elapsed", "interrupted"):
            if recording and cur is not None:
                segs.append((cur[0], cur[1], t))
                cur = None
            recording = False
        elif e.startswith("label:") and recording and cur is not None:
            name = e.split(":", 2)[2] if e.count(":") >= 2 else e.split(":", 1)[1]
            if name != cur[0]:
                segs.append((cur[0], cur[1], t))
                cur = (name, t)
    return segs


def save_labels(segments: list[tuple[str, int, int]], outdir: Path) -> Path:
    """Write label segments as CSV on the same ms timeline as the sample CSVs."""
    outdir.mkdir(parents=True, exist_ok=True)
    path = outdir / "labels.csv"
    with open(path, mode="w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["label", "start_ms", "end_ms"])
        for label, start_ms, end_ms in segments:
            writer.writerow([label, start_ms, end_ms])
    return path


def run_measurement(
    sensor_dicts: list[dict],
    units: list[dict],
    duration: float,
    outdir: Path,
    console: Console,
    backend: BleBackend | None = None,
    preconnect: float = 0.0,
) -> tuple[list[SensorSession], list[Path]]:
    """Synchronous entry point: run one shared-window measurement and save CSVs.

    Ctrl+C is handled gracefully: sessions are shut down and partial data is
    still saved.
    """
    sessions = [
        SensorSession(name=s["name"], mac=s["mac"], units=s.get("units")) for s in sensor_dicts
    ]
    try:
        asyncio.run(orchestrate(sessions, units, duration, console, backend, preconnect))
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted by user — saving partial data...[/yellow]")

    saved = [p for s in sessions if (p := save_session_csv(s, outdir)) is not None]
    return sessions, saved


def run_interactive_measurement(
    sensor_dicts: list[dict],
    units: list[dict],
    outdir: Path,
    console: Console,
    duration: float | None = None,
    backend: BleBackend | None = None,
    labels: dict[str, str] | None = None,
) -> tuple[list[SensorSession], list[Path], Path | None]:
    """Synchronous entry point for key-toggled recording; saves CSVs + events."""
    sessions = [
        SensorSession(name=s["name"], mac=s["mac"], units=s.get("units")) for s in sensor_dicts
    ]
    events: list[tuple[int, str]] = []
    try:
        events = asyncio.run(orchestrate_interactive(sessions, units, console, backend, duration, labels=labels))
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted — saving...[/yellow]")
        events.append((_now_ms(), "interrupted"))

    saved = [p for s in sessions if (p := save_session_csv(s, outdir)) is not None]
    events_path = save_events(events, outdir) if events else None
    if labels and events:
        save_labels(label_segments(events, labels), outdir)
    return sessions, saved, events_path


def run_hold(
    sensor_dicts: list[dict],
    console: Console,
    backend: BleBackend | None = None,
    wait: float = 0.0,
) -> list[SensorSession]:
    """Synchronous entry point for hold mode: connect (retrying while sensors
    are turned on) and keep awake until Ctrl+C."""
    sessions = [
        SensorSession(name=s["name"], mac=s["mac"], units=s.get("units")) for s in sensor_dicts
    ]
    try:
        asyncio.run(orchestrate_hold(sessions, console, backend, wait))
    except KeyboardInterrupt:
        console.print("\n[yellow]Released — disconnecting sensors...[/yellow]")
    return sessions


def run_study(
    sensor_dicts: list[dict],
    units: list[dict],
    outdir: Path,
    console: Console,
    wait: float = 0.0,
    duration: float | None = None,
    interactive: bool = False,
    backend: BleBackend | None = None,
    labels: dict[str, str] | None = None,
) -> tuple[list[SensorSession], list[Path], Path | None]:
    """Synchronous entry point for study mode: wait for sensors, then measure
    in the same process. Saves CSVs (+ events.csv when interactive)."""
    sessions = [
        SensorSession(name=s["name"], mac=s["mac"], units=s.get("units")) for s in sensor_dicts
    ]
    events: list[tuple[int, str]] = []
    try:
        events = asyncio.run(
            orchestrate_study(sessions, units, console, backend, wait, duration, interactive, labels)
        )
    except KeyboardInterrupt:
        console.print("\n[yellow]Interrupted — saving...[/yellow]")
        events.append((_now_ms(), "interrupted"))

    saved = [p for s in sessions if (p := save_session_csv(s, outdir)) is not None]
    events_path = save_events(events, outdir) if events else None
    if labels and events:
        save_labels(label_segments(events, labels), outdir)
    return sessions, saved, events_path


def new_outdir(base: Path) -> Path:
    """Create a unique timestamped output directory under ``base``."""
    stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
    outdir = base / stamp
    n = 1
    while outdir.exists():  # two runs within the same second must not share a folder
        n += 1
        outdir = base / f"{stamp}_{n}"
    outdir.mkdir(parents=True)
    return outdir
