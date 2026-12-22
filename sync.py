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
from datetime import datetime, timezone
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

DREVE_LOCAL_KEYS = (
    "startDateLocal",
    "start_date_local",
    "startTimeLocal",
    "start_time_local",
)

DREVE_UTC_OR_AWARE_KEYS = (
    "startTimeGMT",
    "start_time_gmt",
    "startUtc",
    "start_utc",
    "startedAt",
    "started_at",
    "startTime",
    "start_time",
    "startDate",
    "start_date",
    "beginTimestamp",
    "begin_timestamp",
    "date",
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


def format_http_error(
    exc: urllib.error.HTTPError,
    stage: str,
    method: str,
    url: str,
    accept: str,
    max_body: int,
) -> str:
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


def api_request(
    method: str,
    url: str,
    headers: dict[str, str],
    timeout: int,
    stage: str,
    max_body: int,
    debug: bool,
    body: bytes | None = None,
) -> bytes:
    accept = headers.get("Accept", "")
    log_debug(debug, f"stage={stage} method={method} url={url} accept={accept!r}")
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "")
            data = resp.read()
            log_debug(debug, f"stage={stage} status={resp.status} content_type={content_type!r} bytes={len(data)}")
            return data
    except urllib.error.HTTPError as exc:
        raise SyncError(stage, format_http_error(exc, stage, method, url, accept, max_body)) from exc
    except urllib.error.URLError as exc:
        raise SyncError(stage, f"stage={stage} method={method} url={url} network_error={exc.reason!r}") from exc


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
    return api_request(
        "GET",
        url,
        {"Authorization": f"Bearer {token}", "Accept": accept},
        timeout,
        stage,
        max_body,
        debug,
    )


def load_state(state_path: Path) -> dict:
    if not state_path.exists():
        return {"imported_ids": [], "pending_metadata": []}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SyncError("state_load", f"stage=state_load path={state_path} error={exc}") from exc
    if not isinstance(data, dict) or not isinstance(data.get("imported_ids", []), list):
        raise SyncError("state_load", f"stage=state_load path={state_path} unexpected_schema")
    pending = data.get("pending_metadata", [])
    if not isinstance(pending, list):
        pending = []
    return {
        "imported_ids": [str(x) for x in data["imported_ids"]],
        "pending_metadata": pending,
    }


def save_state(state_path: Path, state: dict) -> None:
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = state_path.with_suffix(".tmp")
        payload = {
            "imported_ids": sorted(set(str(x) for x in state.get("imported_ids", []))),
            "pending_metadata": state.get("pending_metadata", []),
        }
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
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
            raise SyncError(stage, f"stage={stage} activity_id={activity_id} no_fit_in_zip members={members!r}")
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


def parse_naive_local_dt(value) -> datetime | None:
    """Parse a local timestamp into a timezone-naive datetime (stripping any offset)."""
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.replace(tzinfo=None)
    except ValueError:
        return None


def normalize_naive_local_str(value) -> str | None:
    dt = parse_naive_local_dt(value)
    return dt.isoformat(timespec="seconds") if dt is not None else None


def parse_utc_epoch(value) -> float | None:
    """Parse an explicit UTC epoch (sec/ms) or timezone-aware ISO string into UTC epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num / 1000.0 if num > 1e11 else num
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                return None
            return dt.astimezone(timezone.utc).timestamp()
        except ValueError:
            return None
    return None


def extract_garmin_typed_times(act: dict) -> tuple[str | None, float | None]:
    start_local_naive = None
    for key in ("startTimeLocal", "start_time_local"):
        start_local_naive = normalize_naive_local_str(act.get(key))
        if start_local_naive is not None:
            break

    start_utc_epoch = None
    for key in ("startTimeGMT", "start_time_gmt", "beginTimestamp", "begin_timestamp"):
        start_utc_epoch = parse_utc_epoch(act.get(key))
        if start_utc_epoch is not None:
            break

    return start_local_naive, start_utc_epoch


def find_matching_dreeve_activity(
    dreeve_url: str,
    dreeve_key: str,
    start_local_naive: str | None,
    start_utc_epoch: float | None,
    timeout: int,
    max_body: int,
    debug: bool,
) -> str | None:
    url = f"{dreeve_url}/api/v1/activities?pagination[size]=50"
    raw = api_request(
        "GET",
        url,
        {"Authorization": f"Bearer {dreeve_key}", "Accept": "application/json"},
        timeout,
        "dreeve_list_activities",
        max_body,
        debug,
    )
    payload = json.loads(raw.decode("utf-8"))
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = (
            payload.get("activities")
            or payload.get("data")
            or payload.get("items")
            or payload.get("results")
            or []
        )
    else:
        items = []

    if not isinstance(items, list) or not items:
        return None

    target_local_dt = parse_naive_local_dt(start_local_naive)
    tolerance_seconds = 180.0

    # 1. Strict local-to-local match (never compared against UTC).
    if target_local_dt is not None:
        best_id = None
        best_diff = tolerance_seconds
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            for key in DREVE_LOCAL_KEYS:
                if key in item:
                    cand_dt = parse_naive_local_dt(item.get(key))
                    if cand_dt is not None:
                        diff = abs((cand_dt - target_local_dt).total_seconds())
                        if diff <= best_diff:
                            best_diff = diff
                            best_id = str(item["id"])
                        break
        if best_id is not None:
            return best_id

    # 2. Strict UTC/aware-to-UTC match (never compared against naive local).
    if start_utc_epoch is not None:
        best_id = None
        best_diff = tolerance_seconds
        for item in items:
            if not isinstance(item, dict) or item.get("id") is None:
                continue
            for key in DREVE_UTC_OR_AWARE_KEYS:
                if key in item:
                    cand_epoch = parse_utc_epoch(item.get(key))
                    if cand_epoch is not None:
                        diff = abs(cand_epoch - start_utc_epoch)
                        if diff <= best_diff:
                            best_diff = diff
                            best_id = str(item["id"])
                        break
        if best_id is not None:
            return best_id

    # 3. Only if neither typed timestamp is available, fall back to the most recent item.
    if target_local_dt is None and start_utc_epoch is None:
        first = items[0]
        if isinstance(first, dict) and first.get("id") is not None:
            return str(first["id"])

    return None


def process_pending_metadata(
    base_url: str,
    token: str,
    state: dict,
    state_path: Path,
    dreeve_url: str,
    dreeve_key: str,
    timeout: int,
    max_body: int,
    debug: bool,
    max_attempts: int,
) -> None:
    if not dreeve_url or not dreeve_key:
        return

    now = time.time()
    remaining = []
    changed = False

    for job in state.get("pending_metadata", []):
        activity_id = str(job.get("activity_id", ""))
        due_at = float(job.get("due_at", 0))
        attempts = int(job.get("attempts", 0))
        start_local_naive = job.get("start_local_naive")
        start_utc_epoch = job.get("start_utc_epoch")

        if not activity_id or due_at > now:
            remaining.append(job)
            continue

        try:
            raw_summary = api_get(
                base_url,
                f"/activity-service/activity/{urllib.parse.quote(activity_id)}",
                token,
                timeout,
                stage="garmin_activity_summary",
                accept="application/json",
                max_body=max_body,
                debug=debug,
            )
            summary = json.loads(raw_summary.decode("utf-8"))
            name = summary.get("activityName")
            description = summary.get("description")

            dreeve_id = find_matching_dreeve_activity(
                dreeve_url=dreeve_url,
                dreeve_key=dreeve_key,
                start_local_naive=start_local_naive,
                start_utc_epoch=start_utc_epoch,
                timeout=timeout,
                max_body=max_body,
                debug=debug,
            )
            if not dreeve_id:
                raise SyncError(
                    "dreeve_match",
                    f"No Dreeve activity matched garmin_id={activity_id} "
                    f"start_local_naive={start_local_naive!r} start_utc_epoch={start_utc_epoch!r}",
                )

            patch_body = {}
            if isinstance(name, str) and name.strip():
                patch_body["name"] = name.strip()
            if isinstance(description, str):
                patch_body["description"] = description

            if patch_body:
                api_request(
                    "PATCH",
                    f"{dreeve_url}/api/v1/activities/{urllib.parse.quote(dreeve_id)}",
                    {
                        "Authorization": f"Bearer {dreeve_key}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    timeout,
                    "dreeve_patch_activity",
                    max_body,
                    debug,
                    body=json.dumps(patch_body).encode("utf-8"),
                )
            log_info(f"Updated Dreeve activity {dreeve_id} from Garmin activity {activity_id}")
            changed = True
        except Exception as exc:
            attempts += 1
            if attempts >= max_attempts:
                log_err(f"Dropping metadata sync for activity {activity_id} after {attempts} attempts: {exc}")
                changed = True
            else:
                backoff = min(3600, 300 * attempts)
                job["attempts"] = attempts
                job["due_at"] = now + backoff
                remaining.append(job)
                changed = True
                log_err(f"Metadata sync retry {attempts}/{max_attempts} for {activity_id} in {backoff}s: {exc}")

    if changed:
        state["pending_metadata"] = remaining
        save_state(state_path, state)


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
    metadata_delay_seconds: int,
    metadata_max_attempts: int,
    dreeve_url: str,
    dreeve_key: str,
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
        raise SyncError("parse_activities", f"stage=parse_activities error={exc} body={preview!r}") from exc

    activities = payload if isinstance(payload, list) else payload.get("activities", [])
    if not isinstance(activities, list):
        raise SyncError("parse_activities", f"stage=parse_activities unexpected_type={type(activities).__name__}")

    state = load_state(state_path)
    imported = set(state["imported_ids"])
    pending_by_id = {str(j.get("activity_id")): j for j in state["pending_metadata"] if isinstance(j, dict)}
    new_count = 0
    now = time.time()

    for act in activities:
        if not isinstance(act, dict):
            log_err(f"stage=parse_activities skipping non-dict item={act!r}")
            continue
        activity_id = str(act.get("activityId") or act.get("id") or "")
        if not activity_id or activity_id in imported:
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

        start_local_naive, start_utc_epoch = extract_garmin_typed_times(act)
        pending_by_id[activity_id] = {
            "activity_id": activity_id,
            "due_at": now + metadata_delay_seconds,
            "attempts": 0,
            "start_local_naive": start_local_naive,
            "start_utc_epoch": start_utc_epoch,
        }
        log_info(
            f"Imported activity {activity_id} ({files_written} .fit file(s)); "
            f"metadata scheduled in {metadata_delay_seconds}s"
        )

    state["imported_ids"] = sorted(imported)
    state["pending_metadata"] = list(pending_by_id.values())
    save_state(state_path, state)
    log_info(f"Sync complete: checked {len(activities)} activities, imported {new_count} new .fit file(s)")

    process_pending_metadata(
        base_url=base_url,
        token=token,
        state=state,
        state_path=state_path,
        dreeve_url=dreeve_url,
        dreeve_key=dreeve_key,
        timeout=timeout,
        max_body=max_body,
        debug=debug,
        max_attempts=metadata_max_attempts,
    )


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
    limit = env_int("ACTIVITY_LIMIT", 5)
    interval = env_int("SYNC_INTERVAL_SECONDS", 3600)
    timeout = env_int("HTTP_TIMEOUT_SECONDS", 30)
    max_body = env_int("ERROR_BODY_MAX_BYTES", 1024)
    debug = env_bool("LOG_DEBUG", False)
    download_accept = os.environ.get("ACTIVITY_DOWNLOAD_ACCEPT", "application/x-zip-compressed").strip()
    metadata_delay_seconds = env_int("METADATA_DELAY_SECONDS", 600)
    metadata_max_attempts = env_int("METADATA_MAX_ATTEMPTS", 6)
    dreeve_url = os.environ.get("DREEVE_API_URL", "").strip().rstrip("/")
    dreeve_key = os.environ.get("DREEVE_API_KEY", "").strip()

    while not STOP:
        try:
            sync_once(
                base_url=base_url,
                api_key=api_key,
                watch_dir=watch_dir,
                state_path=state_path,
                limit=limit,
                timeout=timeout,
                max_body=max_body,
                debug=debug,
                download_accept=download_accept,
                metadata_delay_seconds=metadata_delay_seconds,
                metadata_max_attempts=metadata_max_attempts,
                dreeve_url=dreeve_url,
                dreeve_key=dreeve_key,
            )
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

