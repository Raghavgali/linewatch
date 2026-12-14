# Linewatch synthetic changeover dataset

`changeovers.jsonl` contains 180 simulated water-to-beer changeovers with one fresh set of sensor readings per second. Each run starts on the water side, moves through a mixed front and a slower dilution tail, and approaches full-strength beer. Run parameters vary across pale, amber, and dark beer profiles. The model includes variation in batch color, optical transmission, channel gain, drift, quantization, electrical noise, short bubble disturbances, and occasional pockets of residual water. The added temperature, pH, and conductivity measurements preserve the original RGB, labels, timestamps, and splits for seed `42`.

## Training and evaluation

| Field | Meaning |
| --- | --- |
| `red`, `green`, `blue` | Simulated transmitted light intensity in 8-bit counts. These are the inputs to the original optical model. |
| `temperature_c` | Simulated inline temperature reading in °C. |
| `ph` | Simulated pH probe reading. This is an acidity measurement. |
| `conductivity_25c_us_cm` | Simulated conductivity in µS/cm, temperature-compensated to a 25 °C reference. |
| `beer_fraction_pct` | Ground-truth beer fraction of the simulated beer-water mixture, from 0 to 100. Use as the regression target. |
| `above_threshold` | Whether the simulated beer fraction reaches the illustrative 99.50% threshold. Use to evaluate threshold decisions. |
| `run_id`, `split` | Changeover identifier and predefined partition. Every run belongs to one partition. |
| `elapsed_s`, `beer_style` | Within-run sample time and beer profile. Use to inspect errors and report results by style. |

The train, validation, and test partitions contain 126, 27, and 27 separate runs respectively, with all three styles represented in each. Fit on train and tune on validation, then use test for the final comparison. Near 99.50%, small optical differences can disappear into noise and 8-bit quantization. Report errors near the threshold and the rate of false switching recommendations, alongside overall regression error.

To measure what the extra sensors contribute, compare the same regressor trained with RGB alone and with RGB plus the three process readings. Keep the blue-channel cutoff as the simple optical baseline. An enriched model would require access to all six inputs at inference time. The Modbus simulator exposes all six readings, along with the sample and changeover IDs.

Each row is a new observation. The dataset excludes repeats caused by polling faster than the sensor updates, communication failures, and stale samples. The Day 1 poller handles freshness separately. The simulated process starts after the final water rinse and covers only water and beer.

## Reproduce

From the project root, run `python generate_changeovers.py`. The default seed is `42`. The script uses the Python standard library and writes one JSON object per line.

## Basis and limits

Industrial beer-water phase detection can use optical absorption. The optek AS56-F, for example, uses 430 nm light for low-turbidity liquids. Anderson-Negele also describes air bubbles as a source of optical interference. These sources informed which effects to simulate. [optek AS56-F](https://www.optek.com/pdf/productinformation/optek-Brochure-1005-1002-02-PI-X56-US.pdf#page=10), [Anderson-Negele](https://uk.anderson-negele.com/turbidity-sensors?index=Product+Series)

The generator uses a two-stage transition and an exponential light-attenuation approximation with 8-bit RGB output. The RGB profiles, transition timing, noise ranges, and threshold are simulation assumptions. Results measure performance against that simulation. Field performance and near-threshold concentration accuracy require calibration and independently labeled measurements from the actual line.

The added sensors follow the same simulated fluid transition, each with its own response lag and measurement noise. Endpoint temperature, pH, and conductivity vary across runs. The pH curve is an empirical approximation for buffered liquids. Conductivity includes an approximate temperature effect, then applies transmitter compensation using the measured temperature and a nominal coefficient. Brewery filling guidance and published beer measurements inform the endpoint ranges. The response times, offsets, noise, and mixing curves are simulation assumptions. [Brewery filling conductivity case](https://www.mt.com/dam/MTPRO/PDF/GUIDE/BP_Guide_Brewery_en.pdf#page=32), [measured beer pH and conductivity](https://journals.usamvcluj.ro/index.php/fst/article/view/14116), [conductivity temperature compensation](https://www.mt.com/nz/en/home/products/solutions/conductivity-sensors.html)
