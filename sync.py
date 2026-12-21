import argparse
import io
import json
import os
import signal
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

STOP = False

DEBUG_HEADERS = (
    "content-type",
    "www-authenticate",
    "x-request-id",
    "x-correlation-id",
    "x-amzn-requestid",
    "retry-after",
)


class SyncError(RuntimeError):
    def __init__(self, stage: str, message: str, context: dict | None = None):
        super().__init__(message)
        self.stage = stage
        self.context = context or {}


def _handle_signal(_signum, _frame):
    global STOP
    STOP = True


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


def log_err(msg: str) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"{ts} ERROR {msg}", file=sys.stderr, flush=True)


def log_info(msg: str) -> None:
    ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    print(f"{ts} INFO {msg}", flush=True)


def log_debug(enabled: bool, msg: str) -> None:
    if enabled:
        ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        print(f"{ts} DEBUG {msg}", file=sys.stderr, flush=True)


def format_http_error(exc: urllib.error.HTTPError, stage: str, method: str, url: str, accept: str, max_body: int) -> str:
    headers_subset = {}
    if exc.headers:
        for key in DEBUG_HEADERS:
            val = exc.headers.get(key)
            if val:
                headers_subset[key] = val

    body_preview = ""
    try:
        raw_body = exc.read()
        exc.close()
        if raw_body:
            text = raw_body.decode("utf-8", errors="replace").strip()
            text = " ".join(text.split())
            if len(text) > max_body:
                text = f"{text[:max_body]}... (truncated, {len(raw_body)} bytes total)"
            body_preview = text
    except Exception as read_exc:
        body_preview = f"<failed to read body: {read_exc}>"

    parts = [
        f"stage={stage}",
        f"method={method}",
        f"url={url}",
        f"status={exc.code}",
        f"reason={exc.reason!r}",
        f"accept={accept!r}",
    ]
    if headers_subset:
        parts.append(f"headers={json.dumps(headers_subset, sort_keys=True)}")
    if body_preview:
        parts.append(f"body={body_preview!r}")
    return "HTTP error " + " ".join(parts)


def fetch_token(base_url: str, api_key: str, timeout: int, max_body: int, debug: bool) -> str:
    stage = "token"
    url = f"{base_url}/personalapitoken-service/personal-api/personal-api-key/token"
    accept = "text/plain, application/json"
    log_debug(debug, f"stage={stage} method=POST url={url} accept={accept!r}")

    req = urllib.request.Request(
        url,
        data=b"",
        method="POST",
        headers={
            "Authorization": f"ApiKey {api_key}",
            "Accept": accept,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "")
            body = resp.read().decode("utf-8", errors="replace").strip()
            log_debug(debug, f"stage={stage} status={resp.status} content_type={content_type!r} len={len(body)}")
    except urllib.error.HTTPError as exc:
        raise SyncError(stage, format_http_error(exc, stage, "POST", url, accept, max_body)) from exc
    except urllib.error.URLError as exc:
        raise SyncError(stage, f"stage={stage} method=POST url={url} network_error={exc.reason!r}") from exc

    if body.startswith("{"):
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise SyncError(stage, f"stage={stage} url={url} invalid_json={exc} body={body[:max_body]!r}") from exc
        token = payload.get("access_token") or payload.get("token") or ""
    else:
        token = body

    if not token:
        raise SyncError(stage, f"stage={stage} url={url} empty_token content_type={content_type!r}")
    return token


def api_get(
    base_url: str,
    path: str,
    token: str,
    timeout: int,
    stage: str,
    accept: str,
    max_body: int,
    debug: bool,
    params: dict | None = None,
) -> bytes:
    url = f"{base_url}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    log_debug(debug, f"stage={stage} method=GET url={url} accept={accept!r}")

    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": accept,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "")
            data = resp.read()
            log_debug(debug, f"stage={stage} status={resp.status} content_type={content_type!r} bytes={len(data)}")
            return data
    except urllib.error.HTTPError as exc:
        raise SyncError(stage, format_http_error(exc, stage, "GET", url, accept, max_body)) from exc
    except urllib.error.URLError as exc:
        raise SyncError(stage, f"stage={stage} method=GET url={url} network_error={exc.reason!r}") from exc


def load_state(state_path: Path) -> set[str]:
    if not state_path.exists():
        return set()
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SyncError("state_load", f"stage=state_load path={state_path} error={exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("imported_ids", []), list):
        raise SyncError("state_load", f"stage=state_load path={state_path} unexpected_schema")
    return set(str(x) for x in data["imported_ids"])


def save_state(state_path: Path, imported_ids: set[str]) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"imported_ids": sorted(imported_ids)}, indent=2),
            encoding="utf-8",
        )
        tmp.replace(state_path)
    except Exception as exc:
        raise SyncError("state_save", f"stage=state_save path={state_path} error={exc}") from exc


def write_atomic(dest: Path, content: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp"
    tmp.write_bytes(content)
    tmp.replace(dest)


def extract_and_write_fit(activity_id: str, archive_bytes: bytes, watch_dir: Path) -> int:
    stage = "extract_fit"
    if zipfile.is_zipfile(io.BytesIO(archive_bytes)):
        written = 0
        try:
            with zipfile.ZipFile(io.BytesIO(archive_bytes)) as zf:
                members = [m.filename for m in zf.infolist() if not m.is_dir()]
                for member in zf.infolist():
                    if member.is_dir():
                        continue
                    name = Path(member.filename).name
                    if name.lower().endswith(".fit"):
                        out_name = f"{activity_id}_{name}" if not name.startswith(f"{activity_id}_") else name
                        write_atomic(watch_dir / out_name, zf.read(member))
                        written += 1
        except zipfile.BadZipFile as exc:
            raise SyncError(stage, f"stage={stage} activity_id={activity_id} bad_zip={exc}") from exc

        if written == 0:
            raise SyncError(
                stage,
                f"stage={stage} activity_id={activity_id} no_fit_in_zip members={members!r}",
            )
        return written

    if len(archive_bytes) < 12:
        preview = archive_bytes.decode("utf-8", errors="replace")
        raise SyncError(
            stage,
            f"stage={stage} activity_id={activity_id} unexpected_payload len={len(archive_bytes)} preview={preview!r}",
        )

    try:
        write_atomic(watch_dir / f"{activity_id}.fit", archive_bytes)
    except OSError as exc:
        raise SyncError(stage, f"stage={stage} activity_id={activity_id} watch_dir={watch_dir} write_error={exc}") from exc
    return 1


def sync_once(
    base_url: str,
    api_key: str,
    watch_dir: Path,
    state_path: Path,
    limit: int,
    timeout: int,
    max_body: int,
    debug: bool,
    download_accept: str,
) -> None:
    token = fetch_token(base_url, api_key, timeout, max_body, debug)

    raw_activities = api_get(
        base_url,
        "/activitylist-service/activities/search/activities",
        token,
        timeout,
        stage="search_activities",
        accept="application/json",
        max_body=max_body,
        debug=debug,
        params={"start": 0, "limit": limit},
    )
    try:
        payload = json.loads(raw_activities.decode("utf-8"))
    except Exception as exc:
        preview = raw_activities[:max_body].decode("utf-8", errors="replace")
        raise SyncError(
            "parse_activities",
            f"stage=parse_activities error={exc} body={preview!r}",
        ) from exc

    activities = payload if isinstance(payload, list) else payload.get("activities", [])
    if not isinstance(activities, list):
        raise SyncError(
            "parse_activities",
            f"stage=parse_activities unexpected_type={type(activities).__name__}",
        )

    imported = load_state(state_path)
    new_count = 0

    for act in activities:
        if not isinstance(act, dict):
            log_err(f"stage=parse_activities skipping non-dict item={act!r}")
            continue
        activity_id = str(act.get("activityId") or act.get("id") or "")
        if not activity_id:
            log_err(f"stage=parse_activities activity missing id keys={sorted(act.keys())!r}")
            continue
        if activity_id in imported:
            continue

        archive_bytes = api_get(
            base_url,
            f"/download-service/files/activity/{urllib.parse.quote(activity_id)}",
            token,
            timeout,
            stage="download_activity",
            accept=download_accept,
            max_body=max_body,
            debug=debug,
        )

        files_written = extract_and_write_fit(activity_id, archive_bytes, watch_dir)
        imported.add(activity_id)
        new_count += files_written
        log_info(f"Imported activity {activity_id} ({files_written} .fit file(s))")

    save_state(state_path, imported)
    log_info(f"Sync complete: checked {len(activities)} activities, imported {new_count} new .fit file(s)")


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Garmin Personal API activities to Dreeve watch/")
    parser.add_argument("--once", action="store_true", help="Run a single sync and exit")
    args = parser.parse_args()

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    api_key = os.environ.get("GARMIN_API_KEY", "").strip()
    if not api_key:
        log_err("GARMIN_API_KEY is required")
        return 1

    base_url = os.environ.get("GARMIN_API_BASE_URL", "https://personal.connectapi.garmin.com").rstrip("/")
    watch_dir = Path(os.environ.get("DREEVE_WATCH_DIR", "/var/www/watch"))
    state_path = Path(os.environ.get("STATE_FILE", "/data/imported_activities.json"))
    download_accept = os.environ.get("ACTIVITY_DOWNLOAD_ACCEPT", "application/x-zip-compressed").strip()
    limit = env_int("ACTIVITY_LIMIT", 5)
    interval = env_int("SYNC_INTERVAL_SECONDS", 3600)
    timeout = env_int("HTTP_TIMEOUT_SECONDS", 30)
    max_body = env_int("ERROR_BODY_MAX_BYTES", 1024)
    debug = env_bool("LOG_DEBUG", False)

    while not STOP:
        try:
            sync_once(base_url, api_key, watch_dir, state_path, limit, timeout, max_body, debug, download_accept)
        except SyncError as exc:
            log_err(str(exc))
            if debug:
                traceback.print_exc(file=sys.stderr)
        except Exception as exc:
            log_err(f"stage=unexpected error={type(exc).__name__}: {exc}")
            traceback.print_exc(file=sys.stderr)

        if args.once:
            break

        slept = 0
        while not STOP and slept < interval:
            time.sleep(min(5, interval - slept))
            slept += 5

    return 0


if __name__ == "__main__":
    raise SystemExit(main())

