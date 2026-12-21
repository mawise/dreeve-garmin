import argparse
import io
import json
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

STOP = False


def _handle_signal(_signum, _frame):
    global STOP
    STOP = True


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def fetch_token(base_url: str, api_key: str, timeout: int) -> str:
    url = f"{base_url}/personalapitoken-service/personal-api/personal-api-key/token"
    req = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={
            "Authorization": f"ApiKey {api_key}",
            "Accept": "text/plain, application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        body = resp.read().decode("utf-8").strip()

    if body.startswith("{"):
        payload = json.loads(body)
        token = payload.get("access_token") or payload.get("token") or ""
    else:
        token = body

    if not token:
        raise RuntimeError("Token endpoint returned an empty token")
    return token


def api_get(base_url: str, path: str, token: str, timeout: int, params: dict | None = None) -> bytes:
    url = f"{base_url}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/json, application/octet-stream, application/zip",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def load_state(state_path: Path) -> set[str]:
    if not state_path.exists():
        return set()
    data = json.loads(state_path.read_text(encoding="utf-8"))
    return set(str(x) for x in data.get("imported_ids", []))


def save_state(state_path: Path, imported_ids: set[str]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_suffix(".tmp")
    tmp.write_text(
        json.dumps({"imported_ids": sorted(imported_ids)}, indent=2),
        encoding="utf-8",
    )
    tmp.replace(state_path)


def write_atomic(dest: Path, content: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp"
    tmp.write_bytes(content)
    tmp.replace(dest)


def extract_and_write_fit(activity_id: str, archive_bytes: bytes, watch_dir: Path) -> int:
    if zipfile.is_zipfile(io.BytesIO(archive_bytes)):
        written = 0
        with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                name = Path(member.filename).name
                if name.lower().endswith(".fit"):
                    out_name = f"{activity_id}_{name}" if not name.startswith(f"{activity_id}_") else name
                    write_atomic(watch_dir / out_name, zf.read(member))
                    written += 1
        if written == 0:
            raise RuntimeError(f"ZIP for activity {activity_id} contained no .fit files")
        return written

    # Fallback if Garmin returns raw FIT bytes directly
    write_atomic(watch_dir / f"{activity_id}.fit", archive_bytes)
    return 1


def sync_once(
    base_url: str,
    api_key: str,
    watch_dir: Path,
    state_path: Path,
    limit: int,
    timeout: int,
) -> None:
    token = fetch_token(base_url, api_key, timeout)
    raw_activities = api_get(
        base_url,
        "/activitylist-service/activities/search/activities",
        token,
        timeout,
        params={"start": 0, "limit": limit},
    )
    payload = json.loads(raw_activities.decode("utf-8"))
    activities = payload if isinstance(payload, list) else payload.get("activities", [])

    imported = load_state(state_path)
    new_count = 0

    for act in activities:
        activity_id = str(act.get("activityId") or act.get("id") or "")
        if not activity_id or activity_id in imported:
            continue

        archive_bytes = api_get(
            base_url,
            f"/download-service/files/activity/{urllib.parse.quote(activity_id)}",
            token,
            timeout,
        )
        files_written = extract_and_write_fit(activity_id, archive_bytes, watch_dir)
        imported.add(activity_id)
        new_count += files_written
        print(f"Imported activity {activity_id} ({files_written} .fit file(s))")

    save_state(state_path, imported)
    print(f"Sync complete: checked {len(activities)} activities, imported {new_count} new .fit file(s)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Garmin Personal API activities to Dreeve watch/")
    parser.add_argument("--once", action="store_true", help="Run a single sync and exit")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    api_key = os.environ.get("GARMIN_API_KEY", "").strip()
    if not api_key:
        print("ERROR: GARMIN_API_KEY is required", file=sys.stderr)
        return 1

    base_url = os.environ.get("GARMIN_API_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
    watch_dir = Path(os.environ.get("DREEVE_WATCH_DIR", "/var/www/watch"))
    state_path = Path(os.environ.get("STATE_FILE", "/data/imported_activities.json"))
    limit = env_int("ACTIVITY_LIMIT", 5)
    interval = env_int("SYNC_INTERVAL_SECONDS", 3600)
    timeout = env_int("HTTP_TIMEOUT_SECONDS", 30)

    while not STOP:
        try:
            sync_once(base_url, api_key, watch_dir, state_path, limit, timeout)
        except urllib.error.HTTPError as exc:
            print(f"HTTP error {exc.code}: {exc.reason}", file=sys.stderr)
        except Exception as exc:
            print(f"Sync failed: {exc}", file=sys.stderr)

        if args.once:
            break

        slept = 0
        while not STOP and slept < interval:
            time.sleep(min(5, interval - slept))
            slept += 5

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

