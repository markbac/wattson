# Wattson

Wattson breaks your whole-house electricity use into categories and publishes them to Home Assistant: always-on load, background, cooking, kettle, car charging, lighting, a late-night load and whatever is still unidentified, each with power, energy and cost today.

It reads 10-second smart-meter data from an Octopus Home Mini, subtracts any loads you already measure (smart plugs, the EV charger) and the lights Home Assistant says are on, then recognises the rest by how much power it adds, for how long, and when.

With outdoor temperature from Tempest weather stations and the sun's position, it also shows how much the weather and the dark evenings cost you, and whether a day was unusual for its weather.

## How it works

For every 10-second reading:

1. **Known loads** take exactly what their Home Assistant sensors report.
2. **Lights** (and any other switches you list) take their wattage while Home Assistant shows them on. Wattson learns each light's wattage from the meter. Every switching, of one light or a dozen at sunset, steps the reading by the sum of the wattages that changed; switches within 30 seconds of each other count as one switching. A least-squares fit over the last 500 switchings gives each light's share. Lights that only ever switch together split their step evenly; each time one switches alone or in a different set, the fit can tell them apart. Switchings that disagree badly with the rest (the kettle went on at the same moment) are dropped. A light is counted once it has been part of four switchings. A light going unavailable in Home Assistant, or coming back, doesn't count as a switching.
3. **Always-on** takes the steady floor the house never drops below. It is learned from the data unless you set it.
4. **Switch-on events** are matched by size, duration, time of day and rhythm: a kettle boils once at about 2.4–3 kW, a microwave runs for a minute or two, a car charges at 7 kW for hours. Ovens and hobs switch their elements on and off as they cook, so bursts less than four minutes apart are put together as one cooking session, labelled oven, hob or both from its rhythm. A heater of about 1.1 kW that clicks on and off to hold a temperature, such as an oil radiator, is too small for an oven and too regular for a microwave, so it counts as Heaters, at any hour.
5. **Background** is the slow-moving level of what remains: fridge compressors, heating pumps, lights Home Assistant doesn't know about.
6. **Unidentified** is the rest.

Costs use your tariff's half-hourly unit rates. Wattson reads them from the Octopus Energy integration in Home Assistant, which has tomorrow's prices too, or from the Octopus API. Without either it learns them from what Octopus bills, so the rates in `config.yaml` are only where it starts. Savings and forecasts use today's prices. For gas, that is the current price if the tariff has "fix" in its name, and otherwise the average Octopus billed over the last 14 days. Two things correct past costs:

- **Smart-charging slots.** On Intelligent Octopus Go the whole house gets the cheap rate while Octopus charges the car, whatever the time. Wattson reads these slots from the [Octopus Energy integration](https://github.com/BottlecapDave/HomeAssistant-OctopusEnergy) in Home Assistant. That list can be hours late, so with an Ohme charger Wattson also counts any half hour the car charges in smart mode, as it happens. Charging in max mode stays at the full rate.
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
| `last_use_<appliance>` | GBP | appliances | the last run and the last 30 days; with a `state` sensor, each run's litres and the most it can have used by the meter |
| `base_load_change` | W, last 7 days against the 4 weeks before | | level, usual level, cost per year |
| `carbon_footprint` | kg CO₂ a day, 30-day average | carbon intensity | electricity, car and gas |
| `cleanest_hour` | hour of the day | carbon intensity | cleanest and dirtiest hours, g/kWh for each hour |

`binary_sensor.wattson_base_load_rising` turns on when the base load has been clearly higher on at least five of the last seven days: something has been left on, or is failing.

Add the `energy_today` sensors to Home Assistant's Energy dashboard as individual devices to see the breakdown there.

### Forecasts

| `sensor.wattson_…` | State | Attributes |
|---|---|---|
| `forecast_tomorrow` | GBP | temperature, house, gas and car kWh, likely range |
| `forecast_7_days` | GBP | gas and electricity kWh, coldest day, each day |
| `forecast_year` | GBP for the next 12 whole months at today's prices | a mild year and a cold one |
| `price_now` | p/kWh | until or from when it is cheap, planned car charging |

`binary_sensor.wattson_cheap_now` is on whenever the house pays the cheap rate, smart-charging slots included. Use it to start a dishwasher or washing machine.

Gas follows the weather as your own past use does: the temperature and, with the weather service, each day's wind speed, the sunshine and how cold the day before was. Each of those is used only if it clearly matters to your house. House electricity follows the cold, the length of the evenings and weekends. The car is its recent average. Wattson tests itself by predicting each past month from only what came before, and the dashboard shows how far out it was.

Without a weather service, forecasts reach as far as Home Assistant's, about a week. With `house.weather_service: open-meteo` they cover two weeks, and a year ahead in the weather of the last 15 years. The Forecast tab then shows what heating should cost each day and how much of that is the wind, the cost at any wind speed and temperature, and whether wind from one direction takes more. It also finds what wind and sunshine do to your heating, allows for the weather when comparing with last winter, and works out what solar panels would save. [Open-Meteo](https://open-meteo.com) is free for personal use and needs no key, but it has to be told roughly where you live: the position is rounded to a tenth of a degree, about 10 km. It is off unless you turn it on.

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
| Electricity | Use and price by day, a heatmap of when, cost by category, each category over time, weekday against weekend, always-on load |
| Appliances and lights | What each smart light costs, and each run of appliances that report to Home Assistant |
| Devices | Every plug, socket and appliance that measures its own power: name it, choose its category, see what it costs and how its use changes over time |
| Gas and heating | Gas against the weather, when the boiler runs, and how each room holds its heat |
| Car | What charging costs and when, for each car if you have more than one, and the cost per mile against petrol |
| Bill | How this bill is adding up, and each month for a year or more |
| Forecast | The next two weeks and twelve months, what heating costs at each wind speed, and how good past forecasts would have been |
| Savings | Try out moving use overnight, a lower thermostat, a home battery, solar panels or a flat tariff on your own use |
| Carbon | CO₂ by fuel, and the cleanest hours |
| Guide | Where the data comes from, what the words mean, and what to be careful with |

The page uses the Neutralino UI kit, the look shared by the Neutralino apps: the ◐ button sets light or dark, colour and spacing, remembered in that browser, and the mark in the corner shows the version. The pages are listed down the left (behind ☰ on a phone). Every chart says how to read it and has its numbers as a table. Drag across one to zoom in, and click a name above it to hide that line. The page loads nothing from the internet, but it has **no login**: anyone who can reach the port can see your energy use, which shows when you are home. The one thing it can change is device categories; set `editable: false` to turn that off. Don't expose it to the internet.

To show it inside Home Assistant, add a **Webpage** dashboard with that address. If you open Home Assistant over HTTPS, the page needs HTTPS too, so put it behind your reverse proxy.

#### On a phone

The page can be installed as an app, with its own icon and no address bar. That needs an HTTPS address, so put Wattson behind your reverse proxy and add the name under `dashboard.names`. Then open it on the phone:

- **Android (Chrome):** ⋮, then **Add to Home screen**, then **Install**
- **iPhone (Safari):** Share, then **Add to Home Screen**

It shows live data, so it only works where the phone can reach your server: at home, or over a VPN.

#### A small feed for wall displays

`/api/meter.json` is a few numbers for an ESP32 or other small screen, so it needs no Home Assistant token. It passes on what the Octopus Energy integration has, refreshed about once a minute:

```json
{"elec": {"w": 1176, "w_at": 1798284241, "kwh": 11.36, "gbp": 4.52, "at": 1798284241, "est": true},
 "gas": {"kwh": 0.12, "gbp": 0.3, "at": 1798283792}}
```

`w` is the electricity in use now, and the rest is today so far, with costs including the standing charge. Times are Unix seconds, so a display can show when a figure is old. Anything not known is `null`. `est` is true if readings arrived late: their use is then counted in a later half hour, so the cost may be at the wrong price.

#### More than one car

The meter and the charger can't tell cars apart. If [ohme-car-selector](https://github.com/markbac/ohme-car-selector) runs on your network, it records which car was plugged in, and Wattson can split the Car tab by car: energy, cost, price per kWh, number of charges and each charge. Give its address in `config.yaml`:

```yaml
house:
  car_sessions: http://192.168.1.10:8095
```

The app must let Wattson in without a password: list the network Wattson calls from in its `WEB_TRUSTED_NETWORKS`. Times are matched to the half hours Octopus bills as car charging, so the cars add up to the bill. They are kept in `data/cars.json`. Charging from before the app started recording shows as "Car not known".

#### Loads on a timer

Something with no sensor that switches at the same times every day, such as electric underfloor heating, can be named in `scheduled_loads` with its wattage and times (see `config.example.yaml`). A run is counted when the meter steps by about that much within a few minutes of a set time; if something else switching at the same moment hides one end, the timer's time is used. Runs go to the `heating` category unless you give another, and are listed by name in the day's events. If you change the timer, change the times too.

#### Device categories

The Devices tab lists every device with a power sensor (W or kW) in Home Assistant. Each socket of a power strip is listed on its own if it has its own sensor. Choose a category, or make a new one, and from the next reading Wattson counts that device exactly and takes it out of the guesswork. New categories get their own sensors in Home Assistant. Choices are kept in `data/devices.json` and win over `known_loads`.

A device whose sensor is offline counts as using nothing. If it is really still running, such as a fridge that keeps losing its connection, tick "It stays on when its sensor is offline": Wattson then uses the average of what it has reported, from its first full day of readings, and says so on the page.

For a strip, use the sockets or the whole strip, not both, or they would be counted twice. Days already recorded don't change.

The chart of each device over time comes from Home Assistant's long-term statistics, up to 400 days back, so it needs a sensor with a `state_class`. Home Assistant gets sensors per category only, not per device.

Saving works when the page is opened by IP address, `localhost` or a `.local` name. If you open it by another name, list that name under `dashboard.names`. This stops other websites from changing things through your browser.

#### When the live readings stop

If nothing has come from the Home Mini for `max_lag_minutes`, every tab says since when, and the overview hides the live figures. Meanwhile Wattson asks Octopus only for the newest readings, so it doesn't use up the hourly limit.

Once Octopus's settled half hours arrive, a day or two later, they fill in each day that was missed. The totals and costs are what you are billed. A half hour is too coarse to recognise a kettle or an oven in, so only some of it can be split:

- the car, from Octopus's own figures or else the charger's sensor
- anything with a category on the Devices tab, from Home Assistant's hourly averages
- loads on a timer, taken to have run if that much electricity was used

The rest is shown as **Not broken down**. If a day has live readings for part of it, those are kept and only the missing part is filled in. Filled-in days are left out of the averages per category. Nothing is stored, so if 10-second readings turn up later they take over.

#### Filling in past days

The day view and category averages start when you turn the dashboard on. If you have saved 10-second readings (JSON files, each a list of `[time, watts]`), Wattson can work out those days too. Put them in a folder under `data`, then:

```sh
docker compose stop
docker compose run --rm --entrypoint python wattson -m wattson.replay /data/<folder>
docker compose up -d
```

### Alerts

Set `alerts.notify` in `config.yaml` to a Home Assistant notify service, such as your phone's, and Wattson sends a few messages:

| Kind | When |
|---|---|
| `cheap` | Electricity turns cheap outside the usual hours, with at least half an hour left. At most one every three hours |
| `base_load` | The always-on load has been clearly higher for most of a week |
| `cold` | Two or more days within a week look much colder and dearer than lately, with the extra cost |
| `weekly` | Last week's cost, once both fuels are settled, usually on Tuesday or Wednesday |
| `price` | Your prices change, the day before if Home Assistant knows |
| `backup` | Backups fail, or stop reaching the other machine |
| `power` | A UPS has been on battery for a minute, with how long it can last, and when the power is back. Cuts in the night are reported in the morning |

Nothing goes out in the quiet hours; what still matters is sent after them. List the kinds you don't want under `off`.

### UPS

A UPS added to Home Assistant with the Network UPS Tools integration appears on the **Devices** tab, so what is plugged into it can have a category. Most small UPSes report only how loaded they are, as a percentage, so Wattson multiplies that by the UPS's rating. Turn on the integration's *Nominal real power* sensor, which is off by default, or the UPS won't appear. Turn on *Battery runtime* too, and power-cut messages say how long the battery can last.

### Backups

Every night after 03:00 Wattson packs its data into `data/backups/wattson-<date>.tar.gz` and reads it back to check it. It keeps the last 14, and the first of each month for a year. The saved 10-second readings used by `wattson.replay` aren't included.

These are on the same disk as the data, so copy the folder to another machine as well. If your copying script writes `data/backups/copied.json`, such as `{"at": "2026-12-03T04:30:00+00:00", "to": "the NAS"}`, Wattson warns you when copies stop for three days.

To restore, stop Wattson, unpack a backup over `data`, and start it again:

```sh
docker compose stop
tar xzf data/backups/wattson-<date>.tar.gz -C data
docker compose up -d
```

### Monitoring

Set `WATTSON_HEARTBEAT_URL` in `.env` to an Uptime Kuma push URL (or another heartbeat service). After every poll Wattson calls it with `status=up`, or `status=down` when the newest meter reading is older than `max_lag_minutes` (default 30), MQTT is not connected or the poll failed. If Wattson stops, the calls stop and the monitor alerts.

## Limits

- Octopus telemetry arrives a few minutes late, and Wattson waits another 10 minutes so each reading has context on both sides. Sensors trail real time by roughly 15 minutes.
- Octopus skips about one reading in 30. The next reading counts for the time missed, up to a minute. Longer gaps are left out of the live totals. The dashboard fills them in from settled half hours when they add up to more than a tenth of the day.
- Loads that never switch off (servers, routers, standby) can only be split by measuring them with plugs.
- Appliances with the same power draw are told apart by duration, rhythm and time of day, so expect some mislabels.
- A light's wattage is learned at one brightness, so dimmed lights are counted at their usual level. Lights that always switch together get an equal share of their combined wattage until something tells them apart; the total is right, the split may not be. Give a light `watts` in `config.yaml` if you know it, and it is taken out of the shared steps. LED bulbs under about 5 W are hard to tell from the meter's noise unless switched in a group.
- Learning relies on Home Assistant's clock and the meter's agreeing within about 10 seconds.

- Settled electricity is about a day old and gas up to two, so the household insights describe the days before. Gas readings are half-hourly, which is too coarse to see single appliances.
- The gas model treats each day alone. A mild day straight after a cold spell looks high, because the house is still warming up.
- An appliance's cost is only as good as its energy sensor. One that reports late or in large jumps puts the use in the wrong hour.

## Versions

The foot of the dashboard shows the version, the commit it was built from and when, such as "Wattson 0.2.0 · 0bbe3ad · built 4 Dec 2026, 15:40". The same version and commit are on the Wattson device in Home Assistant and in the first line of the log. Docker records the commit and time when it builds from a git checkout; nothing needs setting. The version is `__version__` in `src/wattson/__init__.py`, and each one has a [release](https://github.com/markbac/wattson/releases) saying what changed.

## Development

```sh
python -m venv .venv && .venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

## Licence

MIT
