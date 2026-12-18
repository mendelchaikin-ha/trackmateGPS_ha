# Changelog

All notable changes to the Trackmate GPS Home Assistant integration will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [2.7.3] - 2026-12-18

### Added
- **"Usually here" while a bus is parked.** With no learned route that fits, a bus that is not moving now shows the time it usually reaches the house on this kind of day, marked `method: usual`. It covers a bus parked somewhere new or sending only its half-hourly heartbeat. It shows from 2 hours before the usual arrival until 30 minutes after it (a late bus reads 0), and not once that run has already passed the house.
- As soon as the bus moves, the usual time stops: a fitting route gives `method: route`, and otherwise the ETA is unknown, as before.

### Changed
- The ETA sensor recomputes every 30 seconds even with no estimate, so a usual arrival appears and counts down without waiting for a new position.
- `distance_m` is left out when there is no position to measure from.

## [2.7.2] - 2026-12-18

### Changed
- `map_label` keeps the bus number next to the minutes: `2 - 73min` while there is an ETA, `2🚌` otherwise, so map markers still say which bus is which.

### Fixed
- Right after the Home Assistant machine itself reboots, a stopped live connection could look healthy for a few minutes, so the restart of a stuck connection waited. It is now checked from the start.

## [2.7.1] - 2026-12-18

### Fixed
- **Buses that have not moved yet show up again.** TrackMate's new page writes its vehicle list with differently escaped quotes, so the list read as empty. An account whose buses had not reported since the update (such as one with every bus parked) then had no buses at all. TrackMate now reads the list in both the old and the new format.

## [2.7.0] - 2026-12-18

### Fixed
- **Live bus positions work again.** On Dec 17, 2026 TrackMate moved its live updates to a newer kind of connection (ASP.NET Core SignalR), and the old address stopped answering, so every bus went unavailable. TrackMate now connects the new way, over one WebSocket, and still gets each position as soon as the site sends it.
- When it connects, it reads every bus's latest position once, since the new connection only sends changes. It reads them again every 5 minutes in case a change was missed.

### Changed
- **A stuck connection restarts by itself.** If the background listener stops, or makes no progress for 10 minutes, the regular refresh starts a new one.
- While reconnecting keeps failing, a warning is logged again when the error changes and every 30 minutes, and once more when the connection is back, so an outage shows in the log.

## [2.6.0] - 2026-12-15

### Changed
- **Each kind of day learns its own routes.** Schools run other schedules on Sunday and Friday, so the ETA now uses only routes learned on the same kind of day: Sunday, Friday, Saturday, or Monday to Thursday. A Sunday ETA comes only from earlier Sundays.
- Up to 24 routes are kept for each kind of day, so a busy week does not push out the Sunday and Friday routes.
- History is read once more after this update, from the last 21 days (as far as the recorder keeps), so Fridays and Sundays already driven are learned. Routes already known are not added twice.

## [2.5.0] - 2026-12-15

### Changed
- **ETA home follows the bus's route.** Each bus now learns the routes it actually drives to the house, in order, and places the bus on them, checking that its last few minutes of driving fit the same route. A bus that passes a few blocks away early in its run no longer reads as a few minutes from home.
- The distance-based guess is gone: with no learned route that fits, the ETA is unknown.
- A bus parked where its route starts counts the wait until it usually leaves.
- Passes in and out of the 300 m circle within 15 minutes count as one visit; the sensor is unknown right after the bus has passed the house.

### Added
- A bus with no learned routes learns them from the last 10 days of recorder history on startup, in the background.

## [2.4.0] - 2026-12-14

### Added
- **Status sensor** for every vehicle: moving, stopped, or offline (no report for 3 hours).
- **Speed sensor** for every vehicle, from its last report, in mph.
- **Tracker quiet** problem sensor: on when a tracker stops reporting for 30 minutes after the bus was moving, or for 3 hours at any time.
- Trackers now carry `minutes_home` and `map_label` attributes. `map_label` shows the minutes home (like `7m`) while there is an ETA and a short bus name (like `5🚌`) otherwise, for map cards with `label_mode: attribute`.

## [2.3.0] - 2026-12-14

### Added
- **ETA home sensor** for every vehicle: minutes until the bus reaches home, learned from the bus's own past trips by location and time of day, with a distance-based estimate until the first trip is learned.

## [1.1.0] - 2026-02-01

### Added
- **Cookie Persistence**: Session cookies now persist across Home Assistant restarts using secure storage
- **Reauth Flow**: Automatic reauth prompts when credentials expire or fail, with user-friendly UI
- **Configurable Polling**: New slider in options to adjust scan interval from 10-300 seconds
- **Rate Limiting**: Built-in rate limiter (60 requests/hour) to prevent API bans
- **Diagnostics Panel**: Comprehensive diagnostics accessible via HA UI showing:
  - Cookie/session status and expiry
  - Rate limiter statistics
  - Vehicle information
  - Update success status
- **Debug Logging**: Enhanced logging with configurable debug mode
- **GitHub Actions CI**: Full CI/CD pipeline with:
  - Code formatting checks (black, isort)
  - Linting (flake8)
  - Type checking (mypy)
  - Unit tests (pytest)
  - Home Assistant validation (hassfest)
  - HACS validation
- **Comprehensive Test Suite**:
  - pytest with async support
  - Home Assistant test harness
  - 95%+ code coverage
  - Mock fixtures for all components
- **Pre-commit Hooks**: Automated code quality checks
- **Documentation**: Complete README with troubleshooting guide

### Changed
- **API Client**: Complete rewrite with enterprise features:
  - Async/await pattern throughout
  - Proper session lifecycle management
  - Automatic retry on session expiry
  - Configurable timeouts
  - Better error handling
- **Coordinator**: Enhanced with:
  - Configurable update intervals
  - Better error recovery
  - Auth failure detection
- **Config Flow**: Improved with:
  - Credential validation during setup
  - Better error messages
  - Unique ID enforcement
  - Reauth step handling
- **Options Flow**: Enhanced with:
  - Scan interval slider with validation
  - Dynamic vehicle list updates
  - Better error handling

### Fixed
- Session expiry no longer requires manual re-setup
- Cookie handling now properly serializes/deserializes
- Rate limiting prevents API bans
- Auth failures trigger proper reauth flow
- Network errors are properly caught and reported
- Empty vehicle lists handled gracefully

### Security
- Passwords never logged or exposed in diagnostics
- Email addresses redacted in diagnostics
- Secure cookie storage using HA's storage API
- No sensitive data in error messages

### Performance
- Reduced unnecessary API calls with cookie caching
- Rate limiting prevents excessive requests
- Configurable polling reduces server load
- Async operations throughout for better responsiveness

## [1.0.0] - Initial Release

### Added
- Basic Trackmate GPS integration
- Device tracker entities for vehicles
- GPS position tracking
- Speed and heading attributes
- Config flow for easy setup
- Options flow for vehicle selection
- Basic coordinator for data updates
- Translation support

[1.1.0]: https://github.com/example/trackmate_ha/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/example/trackmate_ha/releases/tag/v1.0.0
