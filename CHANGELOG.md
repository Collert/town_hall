# Changelog

Release Please adds each new release at the top of this file, from the `feat:` and `fix:` commits since the last one.

## [1.2.0](https://github.com/Collert/town_hall/compare/v1.1.1...v1.2.0) (2026-12-15)


### Features

* **events:** let volunteers sign up for extra spots as backup ([18973a6](https://github.com/Collert/town_hall/commit/18973a6779c91cfee5af3b9e9d2a502e8382f93f))
* **events:** let volunteers sign up for extra spots as backup ([dffc4a2](https://github.com/Collert/town_hall/commit/dffc4a25ef4ed4ecdc93d4dc513d81e01710abbc))


### Bug Fixes

* **training:** also warn when a module ends on a lesson without pressing Complete Module ([2fa74f3](https://github.com/Collert/town_hall/commit/2fa74f31cb2c8c07ed504530ee9d95765e8a8044))
* **training:** warn before leaving a finished module without pressing Complete Module ([2d82e78](https://github.com/Collert/town_hall/commit/2d82e78529ed6243d6976aea17c3580fe1df5b1a))

## 1.1.1 (2026-12-09)

The first tagged release. Everything before it is summarized below from the commit history.

### Bug Fixes

* QA feedback on counts, profiles, the event page and the module editor

## Earlier versions

These were never tagged; the numbers were assigned afterwards from the commit history.

### 1.1 (November 2026)

* Roles can require external certificates, like training modules
* API (`/api/v1/`) for other applications to start, heartbeat and end permanent-role shifts
* Form submissions bypass the service worker

### 1.0 (October 2026): first live release

* Events with role slots, sign-ups gated by training modules, kiosk check-in
* Shifts, impact points, levels and the Recognition page; endorsements; reliability tracking and shift cancelling
* Permanent roles, chain of command for big events, onboarding and first-run setup
* Shift reminders and thank-you emails through listmonk, web push, newsletter sign-up
* Bell Tower task lists, the Claude connector, Ukrainian translations, error reporting to Bugsink
