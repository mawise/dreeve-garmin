# dreeve-garmin

Sidecar container that pulls recent activities from the Garmin Connect Personal API, drops `.fit` files into a Dreeve `watch/` directory, and queues a delayed metadata pass to copy the activity name and description into Dreeve.

## API Token

Log into the Garmin Connect website and request your personal token here: https://connect.garmin.com/app/settings/personalApiToken

Tokens are valid for up to one year, so you will need to replace the token whenever it expires.

## Sidecar setup

Add it to your Dreeve `docker-compose.yml`:

```yaml
services:
  garmin-personal-sync:
    image: ghcr.io/mawise/dreeve-garmin:latest
    container_name: dreeve-garmin-sync
    restart: unless-stopped
    environment:
      GARMIN_API_KEY: ${GARMIN_API_KEY}
      DREEVE_API_URL: ${APP_URL}
      DREEVE_TZ: ${TZ}
      DREEVE_API_KEY: ${DREEVE_API_KEY}
      ACTIVITY_LIMIT: "5"
      SYNC_INTERVAL_SECONDS: "3600"
      METADATA_DELAY_SECONDS: "600"
      DREEVE_WATCH_DIR: /var/www/watch
      STATE_FILE: /data/imported_activities.json
    volumes:
      - ./watch:/var/www/watch
      - ./storage/garmin-sync:/data
```

## Environment variables

- `GARMIN_API_KEY` (required): Personal API key exchanged for a short-lived bearer token.
- `GARMIN_API_BASE_URL`: Defaults to `[https://personal.connectapi.garmin.com](https://personal.connectapi.garmin.com)` (use `[https://personal.connectapi.garmin.cn](https://personal.connectapi.garmin.cn)` for China).
- `ACTIVITY_DOWNLOAD_ACCEPT`: `Accept` header for `/download-service/files/activity/{activityId}` (default `application/x-zip-compressed`).
- `ACTIVITY_LIMIT`: Number of recent activities to check per run (default `5`).
- `SYNC_INTERVAL_SECONDS`: Poll interval in seconds (default `3600`).
- `DREEVE_WATCH_DIR`: Mounted Dreeve watch folder (default `/var/www/watch`).
- `STATE_FILE`: JSON file tracking imported IDs and pending metadata jobs (default `/data/imported_activities.json`).
- `DREEVE_API_URL`: Base URL for Dreeve's API (enables metadata sync when set with `DREEVE_API_KEY`).
- `DREEVE_API_KEY`: Bearer token for Dreeve's API.
- `METADATA_DELAY_SECONDS`: Delay before fetching Garmin activity metadata after import (default `600`).
- `METADATA_MAX_ATTEMPTS`: Retry limit for metadata updates with backoff (default `6`).
- `HTTP_TIMEOUT_SECONDS`: Request timeout in seconds (default `30`).
- `ERROR_BODY_MAX_BYTES`: Max response body bytes logged on HTTP errors (default `1024`).
- `LOG_DEBUG`: Set to `true` for request/response debug logs and tracebacks (default `false`).

## Behavior

- Runs as `root` in the container to match Dreeve's default file ownership on `./watch` and `./storage/garmin-sync`.
- Exchanges `GARMIN_API_KEY` for a bearer token on each run, downloads activity archives, extracts `.fit` files (or writes raw FIT bytes), and writes them atomically to `DREEVE_WATCH_DIR`.
- Schedules a metadata job for each imported activity in `STATE_FILE`. Once due, it fetches `activityName` and `description` from `/activity-service/activity/{activityId}`, matches the activity in Dreeve by start time, and updates it via `/api/v1/activities/{id}`.
- Logs errors with stage, status, headers, and truncated bodies to `stderr` (no log files on disk). To re-import an activity, remove its ID from `imported_ids` in `STATE_FILE`.

## Builds

Pushes to `main` (and manual dispatches) build multi-arch images (`linux/amd64`, `linux/arm64`) and publish `ghcr.io/mawise/dreeve-garmin:latest` plus a git SHA tag. If the package is private, log into `ghcr.io` on the Docker host before pulling.
