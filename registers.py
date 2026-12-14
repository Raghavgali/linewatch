"""Shared Modbus TCP settings and the sensor's input-register layout.

Input registers, starting at SENSOR_ADDRESS (one unsigned 16-bit word each):

    0  sample_id               increments with every fresh reading, wraps at 65535
    1  changeover_id           increments when a new water-to-beer changeover starts
    2  red                     8-bit count, 0-255
    3  green                   8-bit count, 0-255
    4  blue                    8-bit count, 0-255
    5  temperature_c           °C x 100, signed (two's complement)
    6  ph                      pH x 100
    7  conductivity_25c_us_cm  µS/cm, temperature-compensated to 25 °C
"""

import os

# Where clients connect. Docker Compose sets this to the simulator's service name.
HOST = os.environ.get("LINEWATCH_MODBUS_HOST", "127.0.0.1")
# Where the simulator listens. Inside a container it must be 0.0.0.0 to accept other containers.
BIND_HOST = os.environ.get("LINEWATCH_MODBUS_BIND", "127.0.0.1")
PORT = 15020
DEVICE_ID = 1
SENSOR_ADDRESS = 0

READING_FIELDS = ("red", "green", "blue", "temperature_c", "ph", "conductivity_25c_us_cm")
SENSOR_FIELDS = ("sample_id", "changeover_id", *READING_FIELDS)

# register = round(value * scale); fields not listed are stored as whole numbers.
SCALES = {"temperature_c": 100, "ph": 100}
SIGNED_FIELDS = {"temperature_c"}


def encode_sample(sample: dict) -> list[int]:
    """Convert one sample to register words, in SENSOR_FIELDS order."""
    words = []
    for field in SENSOR_FIELDS:
        value = round(sample[field] * SCALES.get(field, 1))
        low, high = (-32768, 32767) if field in SIGNED_FIELDS else (0, 65535)
        if not low <= value <= high:
            raise ValueError(f"{field}={sample[field]} does not fit in its register")
        words.append(value & 0xFFFF)  # negative values become two's complement
    return words


def decode_sample(words: list[int]) -> dict:
    """Convert register words back to engineering units."""
    sample = {}
    for field, word in zip(SENSOR_FIELDS, words, strict=True):
        if field in SIGNED_FIELDS and word >= 32768:
            word -= 65536
        scale = SCALES.get(field, 1)
        sample[field] = word / scale if scale != 1 else word
    return sample
