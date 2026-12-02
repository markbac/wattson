# Wattson

Wattson breaks your whole-house electricity use into categories and publishes them to Home Assistant: always-on load, background, cooking, kettle, car charging, a late-night load and whatever is still unidentified, each with power, energy and cost today.

It reads 10-second smart-meter data from an Octopus Home Mini, subtracts any loads you already measure (smart plugs, the EV charger), then recognises the rest by how much power it adds, for how long, and when.

## How it works

For every 10-second reading:

1. **Known loads** take exactly what their Home Assistant sensors report.
2. **Always-on** takes the steady floor the house never drops below. It is learned from the data unless you set it.
3. **Switch-on events** are matched by size, duration, time of day and rhythm: a kettle boils once at about 2.4–3 kW, an oven element cycles every few minutes, a car charges at 7 kW for hours.
4. **Background** is the slow-moving level of what remains: fridge compressors, heating pumps, lights.
5. **Unidentified** is the rest.

Costs use your tariff's half-hourly unit rates from the Octopus API, falling back to the time-of-day rates in `config.yaml`.

## Requirements

- An Octopus Energy account with a Home Mini (for 10-second telemetry) and an API key
- Home Assistant with an MQTT broker and the MQTT integration
- Docker

## Setup

```sh
cp .env.example .env              # Octopus key and account, HA token, MQTT login
cp config.example.yaml config.yaml
docker compose up -d --build
```

Home Assistant discovers a **Wattson** device with these sensors for each category:

| Sensor | Unit |
|---|---|
| `sensor.wattson_<category>_power` | W, last 5 minutes |
| `sensor.wattson_<category>_energy_today` | kWh |
| `sensor.wattson_<category>_cost_today` | GBP |

Plus `always_on_level`, `kettle_boils_today`, `ev_peak_energy_today`, `cost_today` (including the standing charge), `events_today` (with the day's events as attributes) and `data_lag`.

Add the `energy_today` sensors to Home Assistant's Energy dashboard as individual devices to see the breakdown there.

### Monitoring

Set `WATTSON_HEARTBEAT_URL` in `.env` to an Uptime Kuma push URL (or another heartbeat service). After every poll Wattson calls it with `status=up`, or `status=down` when the newest meter reading is older than `max_lag_minutes` (default 30), MQTT is not connected or the poll failed. If Wattson stops, the calls stop and the monitor alerts.

## Limits

- Octopus telemetry arrives a few minutes late, and Wattson waits another 10 minutes so each reading has context on both sides. Sensors trail real time by roughly 15 minutes.
- Loads that never switch off (servers, routers, standby) can only be split by measuring them with plugs.
- Appliances with the same power draw are told apart by duration, rhythm and time of day, so expect some mislabels.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## Licence

MIT
