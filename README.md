# kier-cli

CLI client for collecting Movesense sensor data over BLE. Multiple sensors
concurrently, per-sensor modalities and sampling rates, key-triggered labels,
per-recording metadata. The primary workflow is `kier-cli study` (connect all
sensors, then record without disconnecting).

## Supported sensor firmware

https://github.com/JonasPrimbs/movesense-ble-ecg-firmware

## Installation

```sh
python -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install [file-name]         # or: pip install -e . from the repo
kier-cli --help                 # verify
```

Releases: https://github.com/user17359/kier-cli/releases

## Quick start

```sh
kier-cli scan                                  # register sensors
kier-cli position chest torso                  # body position per sensor
kier-cli modalities chest imu --rate 52        # units + rate per sensor
kier-cli scheme new gait-study                 # labels (keys 1-9) + questions
kier-cli scheme label 1 walking
kier-cli scheme ask "Which setting was used?"
kier-cli study --duration 300                  # wait for sensors, ENTER, record
```

## Sensor registry

Sensors are stored per-user in `~/.kier-cli/sensors.json` (override the
directory with `KIER_CLI_CONFIG_DIR`).

```sh
kier-cli scan                          # discover and register a sensor interactively
kier-cli add [name] [mac-address]      # register manually
kier-cli forget [name]                 # remove
kier-cli list                          # list registered sensors
kier-cli position [name] [label]       # show/set the body-position label (default: name)
kier-cli modalities [name] [units...] [--rate HZ]
                                       # show/set units (ecg, imu, hr) and rate per sensor
```

### Sharing a setup between machines

Sensor roles (name, position, units, rate) are portable; MAC addresses are
hardware-specific and are excluded by default.

```sh
# machine A
kier-cli sensors save gait-setup.json        # roles only, no MACs
kier-cli sensors save gait-setup.json --with-mac   # include MACs (same machine only)
kier-cli scheme save gait-scheme.json        # study scheme (labels/questions, versioned)

# machine B
kier-cli sensors load gait-setup.json        # import roles; MACs left empty
kier-cli sensors remap chest BB:BB:BB:BB:BB:01  # assign local MAC per role
kier-cli scheme load gait-scheme.json
kier-cli study --session session-01
```

Loading a file merges by name and never overwrites a locally assigned MAC.
`list` marks roles without a MAC; `study`/`measure-all`/`measure` refuse to
run until every selected sensor has a MAC assigned via `remap`, `scan` or `add`.

## Recording a study — `study` (primary workflow)

Movesense sensors sleep when disconnected. `study` connects to all selected
sensors (retrying while they are being switched on), then starts recording on
key press in the same process, so no sensor sleeps in between. All sensors
share one wall-clock window; CSV timestamps are absolute milliseconds (sensor
clock anchored to the host clock at connect), so files align across sensors.

```sh
kier-cli study                            # wait for sensors; ENTER starts key-toggled recording
kier-cli study --duration 300             # ENTER starts a fixed 300 s window
kier-cli study --wait 120 chest arm-l leg # subset; max wait for connections
kier-cli study --participant P-3KQ9XW2M   # participant ID (default: random per run)
kier-cli study --scheme-file gait-v3.json # per-run scheme file
```

Each run gets a random participant ID (`P-` + 8 unambiguous characters), shown
at start and stored as `participant_id` in `metadata.json`; override with
`--participant` when the ID is assigned externally.

Keys during the run: **ENTER** start recording (in the wait phase; starts with
whoever is connected, the rest record nothing), **SPACE** pause/resume all
sensors (BLE stays up; the absolute timeline is preserved), **1-9** switch the
active label (see scheme below), **Q** save and quit. Recording on/off and
label markers are written to `events.csv`; label segments to `labels.csv`
(`label,start_ms,end_ms`, same ms axis as the sample CSVs). Output is one CSV
per sensor in `<outdir>/<timestamp>/<sensor>.csv`.

## Study scheme: key labels, questions, versioning

Stored in `~/.kier-cli/scheme.json`. Every modification increments `version`;
each recording references the scheme name and version in its metadata.

```sh
kier-cli scheme new gait-study                  # new scheme v1, label 0=baseline
kier-cli scheme label 1 walking                 # bind key 1 (v2)
kier-cli scheme label 0 rest                    # key 0 is always present; rebindable
kier-cli scheme unlabel 2                       # remove binding
kier-cli scheme ask "Which setting was used?"   # pre-run question
kier-cli scheme unask 1                         # remove question by number
kier-cli scheme show                            # scheme, version, labels, questions
kier-cli scheme save scheme_v3.json             # export
kier-cli scheme load scheme_v3.json             # import (switch schemes between runs)
```

During a study run the recording always starts in the label bound to key **0**.
Scheme questions are asked before recording starts; free-text notes after Q.
Answers and notes are stored in `metadata.json` (`study_scheme.answers`,
`notes`) and `notes.txt`.

## Direct measurement (lower-level)

```sh
kier-cli measure [name] [duration]
kier-cli measure-all [duration] [name1 name2 ...]
kier-cli measure-all 60 --preconnect 15          # connect, hold 15 s, measure 60 s, no input
kier-cli measure-all --interactive [duration]     # connect, then SPACE/Q control
kier-cli hold [--wait N] [names...]               # connect and keep awake until Ctrl+C
```

A sensor that connects late contributes fewer samples in the same shared
window (none if it never connects).

## Configuration

Stored in `~/.kier-cli/config.json`; `kier-cli config show` displays the
effective values and their source.

```sh
kier-cli config set max-sensors 6    # concurrent sensor limit (default 4, hard cap 8)
kier-cli config set outdir D:/data/study1   # output base directory (default: measurements)
```

Precedence for both: CLI flag (`--max-sensors`, `--outdir`) >
environment (`KIER_CLI_MAX_SENSORS`, `KIER_CLI_OUTDIR`) > config file > default.

## Modalities and rates

Units: `ecg`, `imu` (accelerometer + gyroscope + magnetometer, one BLE
characteristic), `hr`. Allowed rates are per unit (firmware characteristics
0x2BE3/0x2BE4, see the firmware README):

| Unit | Allowed rates (Hz) |
|---|---|
| `ecg` | 100, 125, 250, 500 |
| `imu` | 26, 52, 104, 208 |
| `hr` | n/a (no probing characteristic) |

A rate invalid for a single-unit sensor is rejected with an error. For mixed
units (`ecg,imu`) the rate is resolved per unit to the nearest allowed value
with a warning, and the requested value is kept in `metadata.json` as
`requested_probing`. Defaults for new sensors: `ecg` at 250 Hz.
Per-sensor configuration via `kier-cli modalities`; per-run overrides on the
measurement commands:

```sh
kier-cli measure-all 60 --units ecg,imu,hr --rate 500 --imu-channels acc,gyro
```

`--imu-channels` selects which IMU columns are written to the CSV (the sensor
always streams all three). `--units`/`--rate` apply to all selected sensors;
otherwise each sensor uses its configured values.

## Recording metadata

Each recording folder contains `metadata.json` (written at run start,
finalized at run end; present even for interrupted runs):

```json
{
  "metadata_version": 1,
  "tool": "kier-cli",
  "tool_version": "0.1.0",
  "session": "studyA",
  "participant_id": "P-3KQ9XW2M",
  "mode": "study",
  "command": ["kier-cli", "study", "--duration", "300"],
  "started_at": "2026-12-09T16:31:33+00:00",
  "finished_at": "2026-12-09T16:36:33+00:00",
  "outdir": "measurements/2026-12-09_17-31-33",
  "protocol": {"name": "movesense-ble-ecg-firmware", "api_version": 1,
               "characteristics": {"imu": "00002be2-0000-1000-8000-00805f9b34fb", "...": "..."}},
  "settings": {"duration_s": 300, "wait_s": 0, "interactive": false, "max_sensors": 4},
  "study_scheme": {"name": "gait-study", "version": 3,
                   "labels": {"0": "baseline", "1": "walking", "2": "sitting"},
                   "questions": ["Which setting was used?"],
                   "answers": {"Which setting was used?": "treadmill 5 km/h"}},
  "labels_file": "labels.csv",
  "events_file": "events.csv",
  "notes": "participant stumbled at ~10 min",
  "sensors": [
    {"name": "chest", "mac": "AA:BB:...", "position": "torso",
     "units": [{"name": "imu", "probing": "52"}],
     "status": "done", "samples": 15600, "firmware": "1.4.0", "file": "chest.csv"}
  ]
}
```

Fields: `session` — per-run label via `--session` (default: folder name);
`participant_id` — from `--participant` or randomly generated per study run;
`position` — from `kier-cli position`; `firmware` — best-effort read of the
Device Information Service at connect (`null` if not exposed); `protocol` —
the BLE characteristic layout the CSVs were produced with; `study_scheme` —
scheme name/version, labels, questions, answers (study runs only);
`labels_file`/`events_file`/`notes` — present when applicable. Per-sensor
entries carry the final `status`, `samples`, `firmware`, `file` and `error`
if any.

## Options reference

`measure`, `measure-all`, `study`, `hold` accept `--max-sensors`.
Measurement commands accept `--units`, `--imu-channels`, `--rate`, `--outdir`,
`--session`; `measure`/`measure-all` additionally `--preconnect`,
`--interactive`; `study` additionally `--wait`, `--duration`, `--participant`,
`--scheme-file`.
