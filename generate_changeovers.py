"""Generate reproducible labeled sensor readings for water-to-beer changeovers."""

import argparse
import json
import math
import random
from pathlib import Path

OUTPUT = Path(__file__).resolve().parent / "data" / "changeovers.jsonl"
WATER_RGB = (232, 231, 225)
PRODUCT_RGB = {
    "pale": (168, 137, 65),
    "amber": (88, 76, 20),
    "dark": (56, 31, 10),
}
RUNS_PER_STYLE = (42, 9, 9)
THRESHOLD_PCT = 99.5


def sigmoid(seconds: float) -> float:
    return 1 / (1 + math.exp(-seconds))


def generate_run(rng: random.Random, run_id: str, style: str, split: str):
    arrival = rng.uniform(14, 35)
    front_width = rng.uniform(1.4, 4.5)
    tail_delay = rng.uniform(7, 20)
    tail_width = rng.uniform(2.2, 6)
    tail_fraction = rng.uniform(0.025, 0.15)
    duration = math.ceil(arrival + tail_delay + 7 * tail_width) + rng.randint(12, 28)

    # Optical density varies by product batch. Gain varies by sensor setup.
    color_strength = rng.uniform(0.85, 1.15)
    attenuation = [
        math.log(water / product) * color_strength * rng.uniform(0.94, 1.06)
        for water, product in zip(WATER_RGB, PRODUCT_RGB[style], strict=True)
    ]
    channel_gains = [rng.uniform(0.95, 1.05) for _ in WATER_RGB]
    transmission = rng.uniform(0.88, 1.04)
    drift_per_minute = rng.uniform(-0.018, 0.018)
    noise = rng.uniform(0.6, 1.8)

    # Some runs include a brief pocket of diluted product late in the transition.
    pocket_time = arrival + tail_delay + rng.uniform(7, 20)
    pocket_depth = rng.uniform(0.004, 0.035) if rng.random() < 0.30 else 0
    pocket_width = rng.uniform(0.8, 2.8)
    bubble_frames = {}
    for _ in range(rng.randrange(4)):
        start = rng.randrange(duration - 3)
        strength = rng.uniform(0.02, 0.13)
        for offset in range(rng.randint(1, 3)):
            bubble_frames[start + offset] = strength / (offset + 1)

    for elapsed_s in range(duration):
        front = sigmoid((elapsed_s - arrival) / front_width)
        tail = sigmoid((elapsed_s - arrival - tail_delay) / tail_width)
        pocket = pocket_depth * math.exp(-0.5 * ((elapsed_s - pocket_time) / pocket_width) ** 2)
        fraction = max(0.0, (1 - tail_fraction) * front + tail_fraction * tail - pocket)
        if fraction < 0.001:
            fraction = 0.0
        elif fraction > 0.9998:
            fraction = 1.0

        bubble = bubble_frames.get(elapsed_s, 0.0)
        brightness = transmission * (1 + drift_per_minute * elapsed_s / 60)
        brightness *= (1 - bubble) * (1 + rng.gauss(0, 0.005))
        rgb = []
        for water, absorbance, gain in zip(WATER_RGB, attenuation, channel_gains, strict=True):
            intensity = water * math.exp(-absorbance * fraction) * gain * brightness
            rgb.append(max(0, min(255, round(intensity + rng.gauss(0, noise)))))

        beer_fraction_pct = round(100 * fraction, 4)
        yield {
            "run_id": run_id,
            "split": split,
            "elapsed_s": elapsed_s,
            "beer_style": style,
            "red": rgb[0],
            "green": rgb[1],
            "blue": rgb[2],
            "beer_fraction_pct": beer_fraction_pct,
            "above_threshold": beer_fraction_pct >= THRESHOLD_PCT,
        }


def add_process_readings(samples, rng: random.Random):
    water_temp = rng.uniform(4, 22)
    beer_temp = rng.uniform(1, 8)
    water_ph = rng.uniform(6.5, 8.2)
    beer_ph = rng.uniform(3.8, 4.6)
    water_conductivity = rng.uniform(100, 240)
    beer_conductivity = rng.uniform(1350, 2450)

    water_buffer_ratio = rng.uniform(0.20, 0.65)
    conductivity_curve = rng.uniform(-0.12, 0.12)
    temperature_coefficient = rng.uniform(0.017, 0.023)
    conductivity_gain = rng.uniform(0.98, 1.02)
    temperature_offset = rng.gauss(0, 0.15)
    ph_offset = rng.gauss(0, 0.04)

    # First-order sensor response at the dataset's one-second sample interval.
    temp_response = 1 - math.exp(-1 / rng.uniform(2, 6))
    ph_response = 1 - math.exp(-1 / rng.uniform(2.5, 7.5))
    conductivity_response = 1 - math.exp(-1 / rng.uniform(1, 3.5))
    sensor_temp = water_temp
    sensor_ph = water_ph
    sensor_conductivity = water_conductivity * (1 + temperature_coefficient * (water_temp - 25))

    for sample in samples:
        beer = sample["beer_fraction_pct"] / 100
        water = 1 - beer
        fluid_temp = water * water_temp + beer * beer_temp

        # Empirical transition shape to represent differing buffer capacities.
        beer_buffer_weight = beer / (beer + water * water_buffer_ratio)
        fluid_ph = water_ph + beer_buffer_weight * (beer_ph - water_ph)
        conductivity_fraction = beer + conductivity_curve * beer * water
        conductivity_at_25c = water_conductivity + conductivity_fraction * (
            beer_conductivity - water_conductivity
        )
        fluid_conductivity = conductivity_at_25c * (1 + temperature_coefficient * (fluid_temp - 25))

        sensor_temp += temp_response * (fluid_temp - sensor_temp)
        sensor_ph += ph_response * (fluid_ph - sensor_ph)
        sensor_conductivity += conductivity_response * (fluid_conductivity - sensor_conductivity)

        measured_temp = round(sensor_temp + temperature_offset + rng.gauss(0, 0.07), 1)
        raw_conductivity = sensor_conductivity * conductivity_gain + rng.gauss(0, 4)
        # The transmitter uses a nominal coefficient and the lagged temperature reading.
        compensated_conductivity = raw_conductivity / (1 + 0.02 * (measured_temp - 25))
        yield {
            **sample,
            "temperature_c": measured_temp,
            "ph": round(sensor_ph + ph_offset + rng.gauss(0, 0.015), 2),
            "conductivity_25c_us_cm": round(compensated_conductivity),
        }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=OUTPUT)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args()
    rng = random.Random(args.seed)

    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("w", encoding="utf-8", newline="\n") as output:
        for style in PRODUCT_RGB:
            splits = [
                split
                for split, count in zip(("train", "validation", "test"), RUNS_PER_STYLE, strict=True)
                for _ in range(count)
            ]
            rng.shuffle(splits)
            for run_number, split in enumerate(splits, start=1):
                run_id = f"{style}-{run_number:03d}"
                samples = generate_run(rng, run_id, style, split)
                sensor_rng = random.Random(f"{args.seed}:{run_id}:process")
                for sample in add_process_readings(samples, sensor_rng):
                    output.write(json.dumps(sample, separators=(",", ":")) + "\n")


if __name__ == "__main__":
    main()
