# TrackmateGPS for Home Assistant

Track your [TrackmateGPS](https://trackmategps.com) vehicles in Home Assistant. Supports **multiple accounts**.

## How it works

```
┌─────────────────┐     ┌────────────────────────────┐
│  FlareSolverr   │◄────│  Trackmate GPS Integration │
│  (alexbelgium)  │     │  (this repo)               │
│  Handles CF +   │     │  Login → scrape → entities  │
│  browser engine │     │                            │
└─────────────────┘     └────────────────────────────┘
```

TrackmateGPS is protected by Cloudflare. This integration uses [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) (available as an addon from [alexbelgium's repo](https://github.com/alexbelgium/hassio-addons)) to bypass Cloudflare, log in, and then scrapes vehicle positions with standard HTTP using the authenticated session cookies.

## Prerequisites

**FlareSolverr** must be installed and running before setting up this integration.

1. Go to **Settings → Add-ons → Add-on Store → ⋮ → Repositories**
2. Add: `https://github.com/alexbelgium/hassio-addons`
3. Find and install **FlareSolverr**
4. Start FlareSolverr (default: port 8191)

## Installation

1. Add this repo to [HACS](https://hacs.xyz) as a custom repository (type: **Integration**)
2. Install **Trackmate GPS** from HACS
3. Restart Home Assistant
4. Go to **Settings → Devices & Services → Add Integration → Trackmate GPS**
5. Enter:
   - **FlareSolverr URL**: `http://localhost:8191/v1` (default)
   - **Username**: Your TrackmateGPS email/username
   - **Password**: Your TrackmateGPS password
6. Your vehicles appear as `device_tracker` entities on the map

### Multiple accounts

Just add the integration again for each account. Each gets its own config entry and set of `device_tracker` entities.

## ETA home sensor

Each vehicle also gets a `sensor.<vehicle>_eta_home` sensor: minutes until the bus reaches your home (the Home Assistant home location).

- It follows the bus's own routes. Every time a bus passes within 300 m of home, the path it drove there (up to 50 minutes, starting when it set off after a long wait) is saved in order, with how many seconds were left at each point. A bus that loops out of the 300 m circle and back within 15 minutes counts as one visit, at its closest point.
- To estimate, the bus's position is placed on each learned route, and its last few minutes of driving must fit that route in the same order. So a bus that passes a few blocks away early in its run, or drives the other way down the same street, is not mistaken for one that is about to arrive. Only routes from the same kind of day are used (Sunday, Friday, Saturday, or Monday to Thursday), because schools run other schedules on those days, and routes that usually arrive at a very different time of day are left out. Estimates show `method: route`.
- A bus parked where a route usually starts counts the wait until the time it usually leaves.
- With no route that fits, there is no estimate (the sensor is unknown), rather than a guess from distance. Inside the 300 m circle with no route that fits, it shows 0 with `method: here`. Right after the bus passes the house and drives away, the sensor is unknown until it is on its way back.
- On first start of this version, each bus learns its routes from the last 21 days of its tracker's recorder history (as far as the recorder keeps), in the background, a few hours of history at a time.
- Attributes: `arrives_at`, `method`, `distance_m`, `learned_trips`.
- Learned routes are stored in `.storage/trackmate.eta.<entry_id>` and survive restarts. Nothing extra is polled; it uses the same live updates as the trackers.

Use it in automations, for example a numeric state trigger when the ETA drops below 8 minutes. Adding `for: 45 seconds` to the trigger ignores a single odd reading.

## Bus status sensors

Each vehicle also gets:

- **Status**: `moving`, `stopped`, or `offline` (no report for 3 hours). Its `last_report` attribute is when TrackMate last heard from the bus.
- **Speed**: from the bus's last report, in mph.
- **Tracker quiet** (diagnostic, problem class): on when the tracker stops reporting for 30 minutes after the bus was moving, or for 3 hours at any time. A parked bus reporting less often does not count.

## Minutes on the map

Trackers have a `map_label` attribute: the minutes until the bus reaches home (like `7m`) while there is an ETA, and a short name (like `5🚌`) otherwise. To show it on a map card's marker:

```yaml
type: map
entities:
  - entity: device_tracker.uly_bus_5
    label_mode: attribute
    attribute: map_label
```

## Options

After setup, click **Configure** on the integration to adjust:

| Option | Default | Description |
|--------|---------|-------------|
| Update interval | 30s | How often to poll vehicle positions |
| Session refresh | 30min | How often to re-login to keep session alive |
| Vehicle filter | All | Optionally track only specific vehicles |

## Troubleshooting

| Problem | Fix |
|---------|-----|
| "Cannot reach FlareSolverr" | Make sure FlareSolverr addon is running. Check the URL. |
| "Invalid credentials" | Verify you can log in at trackmategps.com manually. |
| No vehicles after setup | This is the trickiest part — the integration tries multiple scraping strategies (API probing, HTML parsing, JS rendering). Enable debug logging (`custom_components.trackmate`) and check what's happening. |
| Vehicles disappear | Session may have expired. The integration auto-re-logins, but check logs. |

### Debug logging

Add to `configuration.yaml`:

```yaml
logger:
  logs:
    custom_components.trackmate: debug
```

## Technical details

1. Creates a FlareSolverr session per account
2. `request.get` loads the login page (FlareSolverr solves Cloudflare challenge)
3. Parses ASP.NET anti-forgery token from the HTML
4. `request.post` submits the login form with credentials
5. Extracts session cookies from FlareSolverr response
6. Uses plain `aiohttp` with those cookies to:
   - Probe TrackmateGPS API endpoints (e.g., `/en/Map/GetVehicles`)
   - Parse the map page HTML for embedded vehicle data
   - Fall back to FlareSolverr rendering for JS-only data
7. Creates `device_tracker` entities with GPS coordinates
