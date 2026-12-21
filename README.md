# dreeve-garmin

Sidecar container that pulls recent activities from the Garmin Connect Personal API and drops `.fit` files into a Dreeve `watch/` directory for import.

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
      ACTIVITY_LIMIT: "5"
      SYNC_INTERVAL_SECONDS: "3600"
      DREEVE_WATCH_DIR: /var/www/watch
      STATE_FILE: /data/imported_activities.json
    volumes:
      - ./watch:/var/www/watch
      - ./storage/garmin-sync:/data
```

## Environment variables

- `GARMIN_API_KEY` (required): Personal API key exchanged for a short-lived bearer token.
- `GARMIN_API_BASE_URL`: Defaults to `[https://personal.connectapi.garmin.com](https://personal.connectapi.garmin.com)` (use `[https://personal.connectapi.garmin.cn](https://personal.connectapi.garmin.cn)` for China).
- `ACTIVITY_LIMIT`: Number of recent activities to check per run (default `5`).
- `SYNC_INTERVAL_SECONDS`: Poll interval in seconds (default `3600`).
- `DREEVE_WATCH_DIR`: Mounted Dreeve watch folder (default `/var/www/watch`).
- `STATE_FILE`: JSON file tracking already-imported activity IDs (default `/data/imported_activities.json`).
- `HTTP_TIMEOUT_SECONDS`: Request timeout in seconds (default `30`).

## Behavior

- Exchanges `GARMIN_API_KEY` for a bearer token on each sync run.
- Fetches the latest activities, downloads each activity archive, extracts any `.fit` files (or writes raw FIT bytes), and atomically places them in `DREEVE_WATCH_DIR`.
- Skips IDs already recorded in `STATE_FILE`. To re-import an activity, delete its ID from that file.

## Builds

Pushes to `main` (and manual dispatches) build multi-arch images (`linux/amd64`, `linux/arm64`) and publish `ghcr.io/mawise/dreeve-garmin:latest` plus a git SHA tag. If the package is private, log into `ghcr.io` on the Docker host before pulling.
