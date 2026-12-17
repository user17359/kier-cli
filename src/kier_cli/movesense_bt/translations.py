probing_to_diff = {
    "26": bytearray((40, 0)),
    "52": bytearray((20, 0)),
    "100": bytearray((10, 0)),
    "104": bytearray((10, 0)),
    "125": bytearray((8, 0)),
    "208": bytearray((5, 0)),
    "250": bytearray((4, 0)),
    "500": bytearray((2, 0))
}

# Allowed sample rates per unit, from the firmware README
# (JonasPrimbs/movesense-ble-ecg-firmware):
#   ECG Measurement Interval 0x2BE3: 2 (500 Hz), 4 (250 Hz), 8 (125 Hz), 10 (100 Hz)
#   Movement Measurement Interval 0x2BE4: 5 (208 Hz), 10 (104 Hz), 20 (52 Hz), 40 (26 Hz)
# HR has no probing characteristic. Writing a value the device does not list is
# silently clamped, so the CLI validates per unit up front.
ECG_RATES = ("100", "125", "250", "500")
IMU_RATES = ("26", "52", "104", "208")
UNIT_RATES = {"ecg": ECG_RATES, "imu": IMU_RATES}  # "hr" has no probing characteristic


def resolve_unit_rate(unit: str, rate: str) -> tuple[str, bool]:
    """Map a requested rate to the probing value for one unit.

    Returns (probing, clamped). If ``rate`` is not in the unit's allowed set,
    the nearest allowed rate is used (the firmware would clamp silently
    anyway) and ``clamped`` is True so the caller can warn and record it.
    """
    allowed = UNIT_RATES.get(unit)
    if allowed is None or rate in allowed:
        return rate, False
    best = min(allowed, key=lambda r: (abs(int(r) - int(rate)), int(r)))
    return best, True