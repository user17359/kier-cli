# kier-cli ❤️

The package provides simple CLI client for collecting Movesense sensor data.

## Supported sensor firmware
The firmware required to connect with this client can be collected from:

https://github.com/JonasPrimbs/movesense-ble-ecg-firmware

## Installation

To install kier-cli, follow these steps:
1. **Download latest release**
You can download the latest release from the [releases page](https://github.com/user17359/kier-cli/releases)
2. **Create a venv and activate it**
```sh
    python -m venv venv
    source venv/bin/activate  # On Windows use `venv\Scripts\activate`
```
3. **Install the package**
```sh
pip install [file-name]
```
4. **Check if the installation was proper**
```sh
kier-cli --help
```

## Usage

The app keeps a registry of sensors (stored per-user in `~/.kier-cli/sensors.json`).

Discover and register a sensor interactively (pick it from the scan results):

```sh
kier-cli scan
```

Or add one manually by name and MAC address:

```sh
kier-cli add [name] [mac-address]
```

To remove a previously added sensor:

```sh
kier-cli forget [name]
```

To display the registered sensors:

```sh
kier-cli list
```

Optionally label where each sensor is worn (stored per sensor, written into
every recording's metadata):

```sh
kier-cli position chest torso     # set the position label
kier-cli position chest           # show it (defaults to the sensor name)
```

Measure a single sensor:

```sh
kier-cli measure [name] [duration]
```

Stream from multiple sensors concurrently (all registered sensors, or an
explicit subset by name) with a live dashboard:

```sh
kier-cli measure-all [duration] [name1 name2 name3 name4 ...]
```

All sensors share one wall-clock window: a sensor that connects late simply
contributes fewer samples inside the same window. Each run writes one CSV per
sensor into `measurements/<timestamp>/`. For multi-sensor studies prefer
`kier-cli study` (below), which waits for all sensors to connect before you
start recording.

### Recording several sensors at once — `study` (recommended)

Movesense sensors sleep shortly after losing the BLE connection, so for a
multi-sensor recording use study mode: it connects to all sensors (retrying
while you turn them on one by one), then you start the measurement manually —
no disconnect in between, so the sensors never sleep.

```sh
kier-cli study                              # wait for all sensors, ENTER starts key-toggled recording
kier-cli study --duration 300               # ENTER starts a fixed 300 s window
kier-cli study --wait 120 chest arm-l leg   # subset, wait up to 120 s for them to connect
```

Flow: start `study`, turn the sensors on while it retries, and watch the live
table (each row shows the sensor's units and rate) until all are `connected`.
Press **ENTER** to start — with everyone connected, or early with whoever is on
(the rest simply record nothing). With `--duration N` the window is fixed at N
seconds; without it, **SPACE** pauses/resumes recording on all sensors and **Q**
saves & quits. Toggle events are written to `events.csv` with the same
millisecond timestamps as the sample CSVs, so trials can be segmented
afterwards. While paused the sensors stay connected, so the absolute timeline
is preserved. All sensors share one wall-clock window and CSV timestamps are
absolute, so files align across sensors. Accepts the same
`--units/--rate/--imu-channels/--outdir/--max-sensors` as `measure-all`.

### Keeping sensors awake without recording (optional)

```sh
kier-cli hold                      # all registered sensors, until Ctrl+C
kier-cli hold --wait 120           # keep retrying for up to 120 s as you turn them on
kier-cli hold chest arm-l          # a subset
kier-cli measure-all 60 --preconnect 15   # scripted, no keypress needed: connect + hold 15 s, then measure 60 s
```

`measure-all --interactive` is the non-study variant of key-toggled recording
(all sensors connect first, then SPACE/Q control):

```sh
kier-cli measure-all --interactive            # all sensors, until you quit
kier-cli measure-all --interactive 300        # ...but auto-stop after 300 s
kier-cli measure-all --interactive chest arm-l arm-r leg
```

### Which data each sensor records (modalities)

Each sensor can record a different set of units: **ecg**, **imu**
(accelerometer + gyroscope + magnetometer, one BLE characteristic) and **hr**.
Set them per sensor, or override all of them for one run:

```sh
kier-cli modalities                    # list sensors, their units and rates
kier-cli modalities chest ecg,imu      # chest records ECG + IMU from now on
kier-cli modalities arm ecg --rate 500 # arm records ECG at 500 Hz
kier-cli measure-all 60 --units ecg,hr # this run: all selected sensors record ECG + HR
kier-cli measure-all 60 --rate 208     # this run: all selected sensors sample at 208 Hz
kier-cli measure-all 60 --imu-channels acc,gyro   # save only acc+gyro columns for imu
```

Units default to `ecg` and the rate to 250 Hz for newly added sensors.
Supported rates: 26, 52, 100, 104, 125, 208, 250, 500 Hz. Per-sensor rates are
written to each sensor's own probing characteristic, so sensors in one run can
sample at different rates.

### Concurrent sensor limit

By default at most **4** sensors stream at once (a sensible default for one
Bluetooth adapter at high sample rates; the hard cap is 8). Change it with:

```sh
kier-cli config set max-sensors 6   # persistent, stored in ~/.kier-cli/config.json
kier-cli config show                # show current value and where it comes from
kier-cli measure-all 60 --max-sensors 6   # per-run override
KIER_CLI_MAX_SENSORS=6 kier-cli measure-all 60   # environment override
```

Precedence: `--max-sensors` > `KIER_CLI_MAX_SENSORS` > config file > default (4).

### Output location

Measurements are written to `measurements/<timestamp>/<sensor>.csv` under the
current directory by default. Change the base directory persistently, per run,
or via environment:

```sh
kier-cli config set outdir D:/data/study1   # persistent
kier-cli measure-all 60 --outdir ./run3     # per-run override
KIER_CLI_OUTDIR=D:/data/study1 kier-cli measure-all 60   # environment override
```

Precedence: `--outdir` > `KIER_CLI_OUTDIR` > config file > default (`measurements`).

### Recording metadata

Every recording folder also gets a `metadata.json` (written when the run
starts and finalized when it ends, so even interrupted runs keep it):

```json
{
  "metadata_version": 1,
  "tool": "kier-cli",
  "tool_version": "0.1.0",
  "session": "studyA",
  "mode": "study",
  "command": ["kier-cli", "study", "--duration", "300"],
  "started_at": "2026-12-09T16:31:33+00:00",
  "outdir": "measurements/2026-12-09_17-31-33",
  "protocol": {"name": "movesense-ble-ecg-firmware", "api_version": 1,
               "characteristics": {"imu": "00002be2-...", "...": "..."}},
  "settings": {"duration_s": 300, "wait_s": 0, "interactive": false, "max_sensors": 4},
  "sensors": [
    {"name": "chest", "mac": "AA:BB:...", "position": "torso",
     "units": [{"name": "imu", "probing": "52"}],
     "status": "done", "samples": 15600, "firmware": "1.4.0", "file": "chest.csv"}
  ]
}
```

`session` is a label you give per run (`--session studyA` on `measure`,
`measure-all` and `study`; defaults to the recording folder name). `position`
comes from `kier-cli position <name> ...`. `firmware` is read best-effort from
the sensor's Device Information Service when it connects (`null` if the
firmware does not expose it). `protocol` records the BLE characteristic layout
the CSVs were produced with.

### Options

`measure`, `measure-all` and `hold` accept `--max-sensors`; the measurement
commands also accept `--preconnect`, `--interactive`, `--units`,
`--imu-channels`, `--rate` (26-500 Hz, default 250), `--outdir` and
`--session`.
