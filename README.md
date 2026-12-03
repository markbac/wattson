# Wattson

Wattson breaks your whole-house electricity use into categories and publishes them to Home Assistant: always-on load, background, cooking, kettle, car charging, lighting, a late-night load and whatever is still unidentified, each with power, energy and cost today.

It reads 10-second smart-meter data from an Octopus Home Mini, subtracts any loads you already measure (smart plugs, the EV charger) and the lights Home Assistant says are on, then recognises the rest by how much power it adds, for how long, and when.

With outdoor temperature from Tempest weather stations and the sun's position, it also shows how much the weather and the dark evenings cost you, and whether a day was unusual for its weather.

## How it works

For every 10-second reading:

1. **Known loads** take exactly what their Home Assistant sensors report.
2. **Lights** (and any other switches you list) take their wattage while Home Assistant shows them on. Wattson learns each light's wattage from the meter. Every switching, of one light or a dozen at sunset, steps the reading by the sum of the wattages that changed; switches within 30 seconds of each other count as one switching. A least-squares fit over the last 500 switchings gives each light's share. Lights that only ever switch together split their step evenly; each time one switches alone or in a different set, the fit can tell them apart. Switchings that disagree badly with the rest (the kettle went on at the same moment) are dropped. A light is counted once it has been part of four switchings. A light going unavailable in Home Assistant, or coming back, doesn't count as a switching.
3. **Always-on** takes the steady floor the house never drops below. It is learned from the data unless you set it.
4. **Switch-on events** are matched by size, duration, time of day and rhythm: a kettle boils once at about 2.4–3 kW, an oven element cycles every few minutes, a car charges at 7 kW for hours.
5. **Background** is the slow-moving level of what remains: fridge compressors, heating pumps, lights Home Assistant doesn't know about.
6. **Unidentified** is the rest.

Costs use your tariff's half-hourly unit rates from the Octopus API, falling back to the time-of-day rates in `config.yaml`. Two things correct them:

- **Smart-charging slots.** On Intelligent Octopus Go the whole house gets the cheap rate while Octopus charges the car, whatever the time. Wattson reads these slots from the [Octopus Energy integration](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy) in Home Assistant.
- **What Octopus billed.** The settled cost of each half hour arrives a day or two later, and today's and yesterday's costs are adjusted to match.

### Weather and daylight

Every 10-second reading is tagged with the outdoor temperature (averaged across your Tempest stations, minute by minute) and whether the sun is up at your location. Each day Wattson keeps the temperature range, heating degree days (how far below `heating_base_c` it was, on average), sunrise, sunset, energy used in darkness, an hourly profile, and each light's on-time, energy and switch-ons. Finished days are kept in `data/history.json` for about two years.

Wattson gets Tempest readings one of two ways:

- **Local network** (`tempest_local: true` in `config.yaml`): it listens for the observations your hub broadcasts every minute on UDP port 50222. No token or internet needed. The container uses host networking for this (`compose.yaml`), because broadcasts don't reach a container on Docker's default network. The port is shared, so Home Assistant's WeatherFlow integration can run on the same machine. Readings from while Wattson was stopped are missed.
- **Tempest API** (`TEMPEST_TOKEN` in `.env`): it fetches readings, so it can fill gaps after a restart, and takes the station's location for the daylight figures.

From that history it fits daily energy (car charging left out) against heating degree days. The slope is the extra energy each degree colder costs you; the intercept is a no-heating day. Yesterday is then compared with what the model, fitted to the days before it, expected for yesterday's weather. It needs ten full days with temperatures, and some cold ones: in a warm spell there is nothing to fit and the sensor shows unknown.

## Requirements

- An Octopus Energy account with a Home Mini (for 10-second telemetry) and an API key
- Home Assistant with an MQTT broker and the MQTT integration
- Docker
- Optional: one or more Tempest weather stations, for temperature

## Setup

```sh
cp .env.example .env              # Octopus key and account, HA token, MQTT login, Tempest token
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

Analytics sensors, with more detail in their attributes:

| `sensor.wattson_…` | State | Attributes |
|---|---|---|
| `outdoor_temperature` | °C now | today's min, max, mean; outdoor lux |
| `heating_degree_days_today` | °C·d so far | |
| `daylight_hours_today` | hours | sunrise, sunset |
| `dark_energy_today` | kWh | dark hours, share of the day |
| `lights_on` | lights on now | per light: on, learned watts, switchings seen, on-minutes, kWh and switch-ons today |
| `evening_lights_on` | first light on after noon | minutes after sunset, outdoor lux then, and the 30-day typical of both |
| `weather_sensitivity` | extra kWh a day per °C colder | no-heating kWh per day, fit (R²), days used |
| `yesterday_vs_weather` | % above or below expected | actual, expected, mean temperature, degree days |
| `energy_today_vs_typical` | % above or below the 30-day average by this time | today's kWh, typical kWh by now |
| `average_daily_cost` | GBP incl. standing charge | 7- and 30-day kWh, share by category, hourly profile, lighting kWh per dark hour, per-light 30-day totals |
| `always_on_annual_cost` | GBP | always-on watts, average unit rate |

### Household insights

Once an hour Wattson combines Octopus's settled half-hourly gas and electricity (fetched back as far as about 13 months on first start, and kept in `data/meter.json`) with Home Assistant's long-term statistics. Set the entities under `house` in `config.yaml`; each insight appears once its data is there.

| `sensor.wattson_…` | State | Needs | Attributes |
|---|---|---|---|
| `projected_bill` | GBP this bill | forecast for weather-adjusted gas | gas and electricity so far, still to come and standing charges; previous bill |
| `gas_per_degree` | kWh of gas a day per °C colder | outdoor temperature | hot water and cooking a day, cost per degree, heat loss, the temperature below which the house needs heating |
| `gas_vs_weather` | % above or below expected, latest settled day | outdoor temperature | actual, expected, whether it is unusual |
| `thermostat_saving` | GBP a year from turning down 1 °C | outdoor temperature | heating days a year |
| `indoor_temperature` | °C, average of the rooms | rooms | per room: now, 30-day average and lowest, cooling and warming times |
| `cooling_time` | hours to lose 1 °C with the heating off and 12 °C warmer inside than out | rooms, outdoor temperature | per room |
| `warm_up_time` | hours to gain 1 °C with the boiler working hard | rooms | per room |
| `full_price_cost` | GBP in 30 days, car left out | | kWh, share, busiest hours, saving from moving 10%, kWh by category |
| `last_car_charge` | GBP | a tariff that bills the car separately | kWh, pence per kWh, 7- and 30-day cost |
| `last_use_<appliance>` | GBP | appliances | as for the car, and the saving from running it overnight |
| `base_load_change` | W, last 7 days against the 4 weeks before | | level, usual level, cost per year |
| `carbon_footprint` | kg CO₂ a day, 30-day average | carbon intensity | electricity, car and gas |
| `cleanest_hour` | hour of the day | carbon intensity | cleanest and dirtiest hours, g/kWh for each hour |

`binary_sensor.wattson_base_load_rising` turns on when the base load has been clearly higher on at least five of the last seven days: something has been left on, or is failing.

Add the `energy_today` sensors to Home Assistant's Energy dashboard as individual devices to see the breakdown there.

### Dashboard

Home Assistant is good for live figures and alerts. For looking into the detail, Wattson can serve its own page:

```yaml
dashboard:
  port: 8094
```

Open `http://<your server>:8094`. With `network_mode: host` (the default in `compose.yaml`) there is nothing else to set; otherwise publish the port.

| Tab | What it shows |
|---|---|
| Overview | The projected bill, what is on now, and the findings worth acting on, put into words |
| Day by day | Any day in five-minute steps by category, with the price paid and the large loads noticed |
| Electricity | Use and price by day, a heatmap of when, cost by category, weekday against weekend, always-on load |
| Gas and heating | Gas against the weather, when the boiler runs, and how each room holds its heat |
| Car | What charging costs and when, and the cost per mile against petrol |
| Bill | How this bill is adding up, and each month for a year or more |
| Savings | Try out moving use overnight, a lower thermostat, a home battery or a flat tariff on your own half hours |
| Carbon | CO₂ by fuel, and the cleanest hours |
| Guide | Where the data comes from, what the words mean, and what to be careful with |

Every chart says how to read it and has its numbers as a table. The page is read-only and loads nothing from the internet, but it has **no login**: anyone who can reach the port can see your energy use, which shows when you are home. Don't expose it to the internet.

To show it inside Home Assistant, add a **Webpage** dashboard with that address. If you open Home Assistant over HTTPS, the page needs HTTPS too, so put it behind your reverse proxy.

#### Filling in past days

The day view and category averages start when you turn the dashboard on. If you have saved 10-second readings (JSON files, each a list of `[time, watts]`), Wattson can work out those days too. Put them in a folder under `data`, then:

```sh
docker compose stop
docker compose run --rm --entrypoint python wattson -m wattson.replay /data/<folder>
docker compose up -d
```

### Monitoring

Set `WATTSON_HEARTBEAT_URL` in `.env` to an Uptime Kuma push URL (or another heartbeat service). After every poll Wattson calls it with `status=up`, or `status=down` when the newest meter reading is older than `max_lag_minutes` (default 30), MQTT is not connected or the poll failed. If Wattson stops, the calls stop and the monitor alerts.

## Limits

- Octopus telemetry arrives a few minutes late, and Wattson waits another 10 minutes so each reading has context on both sides. Sensors trail real time by roughly 15 minutes.
- Loads that never switch off (servers, routers, standby) can only be split by measuring them with plugs.
- Appliances with the same power draw are told apart by duration, rhythm and time of day, so expect some mislabels.
- A light's wattage is learned at one brightness, so dimmed lights are counted at their usual level. Lights that always switch together get an equal share of their combined wattage until something tells them apart; the total is right, the split may not be. Give a light `watts` in `config.yaml` if you know it, and it is taken out of the shared steps. LED bulbs under about 5 W are hard to tell from the meter's noise unless switched in a group.
- Learning relies on Home Assistant's clock and the meter's agreeing within about 10 seconds.

- Settled electricity is about a day old and gas up to two, so the household insights describe the days before. Gas readings are half-hourly, which is too coarse to see single appliances.
- The gas model treats each day alone. A mild day straight after a cold spell looks high, because the house is still warming up.
- An appliance's cost is only as good as its energy sensor. One that reports late or in large jumps puts the use in the wrong hour.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## Licence

MIT
