import argparse
import io
import json
import os
import re
import signal
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

STOP = False

DEBUG_HEADERS = (
    "content-type",
    "www-authenticate",
    "x-request-id",
    "x-correlation-id",
    "x-amzn-requestid",
    "retry-after",
)

DEFAULT_MATCH_TOLERANCE_SECONDS = 120.0
TRIMMED_MATCH_TOLERANCE_SECONDS = 600.0
DREEVE_SEARCH_WINDOW_DAYS = 2

_FRAC_SECONDS_RE = re.compile(r"(\.\d+)(?=$|[+-]\d{2}:?\d{2}|Z$)")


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


def truncate_text(text: str, max_bytes: int) -> str:
    compact = " ".join(text.split())
    raw = compact.encode("utf-8")
    if len(raw) <= max_bytes:
        return compact
    clipped = raw[:max_bytes].decode("utf-8", errors="replace")
    return f"{clipped}... (truncated, {len(raw)} bytes total)"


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
            body_preview = truncate_text(raw_body.decode("utf-8", errors="replace").strip(), max_body)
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


def api_request_with_response(
    method: str,
    url: str,
    headers: dict[str, str],
    timeout: int,
    stage: str,
    max_body: int,
    debug: bool,
    body: bytes | None = None,
) -> tuple[int, bytes]:
    accept = headers.get("Accept", "")
    log_debug(debug, f"stage={stage} method={method} url={url} accept={accept!r}")
    req = urllib.request.Request(url, data=body, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            content_type = resp.headers.get("Content-Type", "")
            data = resp.read()
            log_debug(debug, f"stage={stage} status={resp.status} content_type={content_type!r} bytes={len(data)}")
            return resp.status, data
    except urllib.error.HTTPError as exc:
        raise SyncError(stage, format_http_error(exc, stage, method, url, accept, max_body)) from exc
    except urllib.error.URLError as exc:
        raise SyncError(stage, f"stage={stage} method={method} url={url} network_error={exc.reason!r}") from exc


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
    _, data = api_request_with_response(
        method=method,
        url=url,
        headers=headers,
        timeout=timeout,
        stage=stage,
        max_body=max_body,
        debug=debug,
        body=body,
    )
    return data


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


def _get_nested(data: dict, *keys: str):
    cur = data
    for key in keys:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(key)
    return cur


def _normalize_iso_fraction(match: re.Match[str]) -> str:
    frac = match.group(1)[1:]
    return "." + frac[:6].ljust(6, "0")


def _parse_iso_datetime(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    s = value.strip()
    if not s:
        return None
    normalized = _FRAC_SECONDS_RE.sub(_normalize_iso_fraction, s)
    if normalized.endswith("Z"):
        normalized = normalized[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(normalized)
    except ValueError:
        return None


def _resolve_zone(tz_name: str | None) -> ZoneInfo | None:
    if not isinstance(tz_name, str):
        return None
    name = tz_name.strip()
    if not name:
        return None
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return None


def load_dreeve_zone() -> ZoneInfo:
    tz_name = (os.environ.get("DREEVE_TZ") or os.environ.get("TZ") or "").strip()
    if not tz_name:
        raise SyncError(
            "config",
            "DREEVE_TZ or TZ must be set so Dreeve startDateLocal can be converted to UTC",
        )
    zone = _resolve_zone(tz_name)
    if zone is None:
        raise SyncError(
            "config",
            f"Unknown timezone {tz_name!r} (install system tzdata or `pip install tzdata`)",
        )
    return zone


def parse_timestamp_to_utc_epoch(value, default_tz: ZoneInfo | timezone | None = None) -> float | None:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if num <= 0:
            return None
        return num / 1000.0 if num > 1e11 else num
    dt = _parse_iso_datetime(value)
    if dt is None:
        return None
    if dt.tzinfo is None:
        if default_tz is None:
            return None
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(timezone.utc).timestamp()


def extract_garmin_start_utc_epoch(summary: dict) -> float | None:
    start_gmt = _get_nested(summary, "summaryDTO", "startTimeGMT")
    epoch = parse_timestamp_to_utc_epoch(start_gmt, default_tz=timezone.utc)
    if epoch is not None:
        return epoch

    start_gmt_double = _get_nested(summary, "summaryDTO", "startTimeGMTDoubleValue")
    epoch = parse_timestamp_to_utc_epoch(start_gmt_double, default_tz=timezone.utc)
    if epoch is not None:
        return epoch

    tz_unit = summary.get("timeZoneUnitDTO") if isinstance(summary.get("timeZoneUnitDTO"), dict) else {}
    tz_name = tz_unit.get("timeZone") or tz_unit.get("unitKey")
    garmin_zone = _resolve_zone(tz_name)
    if garmin_zone is None:
        return None

    start_local = _get_nested(summary, "summaryDTO", "startTimeLocal")
    return parse_timestamp_to_utc_epoch(start_local, default_tz=garmin_zone)


def find_matching_dreeve_activity(
    dreeve_url: str,
    dreeve_key: str,
    target_utc_epoch: float | None,
    dreeve_zone: ZoneInfo,
    is_trimmed: bool,
    timeout: int,
    max_body: int,
    debug: bool,
) -> str | None:
    if target_utc_epoch is None:
        log_err("Cannot match Dreeve activity: Garmin start timestamp could not be parsed")
        return None

    target_local = datetime.fromtimestamp(target_utc_epoch, tz=dreeve_zone)
    date_from = (target_local - timedelta(days=DREEVE_SEARCH_WINDOW_DAYS)).date().isoformat()
    date_to = (target_local + timedelta(days=DREEVE_SEARCH_WINDOW_DAYS)).date().isoformat()

    query = urllib.parse.urlencode(
        {
            "pagination[size]": 50,
            "filters[from]": date_from,
            "filters[to]": date_to,
        },
        safe="[]",
    )
    url = f"{dreeve_url}/api/v1/activities?{query}"
    raw = api_request(
        "GET",
        url,
        {"Authorization": f"Bearer {dreeve_key}", "Accept": "application/json"},
        timeout,
        "dreeve_list_activities",
        max_body,
        debug,
    )
    try:
        payload = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        preview = truncate_text(raw.decode("utf-8", errors="replace"), max_body)
        raise SyncError("dreeve_list_activities", f"stage=dreeve_list_activities invalid_json={exc} body={preview!r}") from exc

    if not isinstance(payload, dict) or not isinstance(payload.get("activities"), list):
        got = list(payload.keys()) if isinstance(payload, dict) else type(payload).__name__
        raise SyncError(
            "dreeve_list_activities",
            f"stage=dreeve_list_activities unexpected_schema expected_key='activities' got={got!r}",
        )

    items = payload["activities"]
    tolerance_seconds = TRIMMED_MATCH_TOLERANCE_SECONDS if is_trimmed else DEFAULT_MATCH_TOLERANCE_SECONDS

    best_id: str | None = None
    best_diff = tolerance_seconds
    closest: tuple[float, str, object] | None = None

    for item in items:
        if not isinstance(item, dict):
            continue
        item_id = item.get("id")
        if item_id is None:
            continue
        start_local = item.get("startDateLocal")
        ts = parse_timestamp_to_utc_epoch(start_local, default_tz=dreeve_zone)
        if ts is None:
            continue
        diff = abs(ts - target_utc_epoch)
        if closest is None or diff < closest[0]:
            closest = (round(diff, 2), str(item_id), start_local)
        if diff <= tolerance_seconds and (best_id is None or diff < best_diff):
            best_diff = diff
            best_id = str(item_id)

    if best_id is None:
        target_utc_iso = datetime.fromtimestamp(target_utc_epoch, tz=timezone.utc).isoformat()
        log_err(
            f"Dreeve match failed: target_utc={target_utc_iso} dreeve_tz={dreeve_zone.key} "
            f"range={date_from}..{date_to} trimmed={is_trimmed} tolerance_s={tolerance_seconds:g} "
            f"candidates={len(items)} closest={closest}"
        )
    return best_id


def process_pending_metadata(
    base_url: str,
    token: str,
    state: dict,
    state_path: Path,
    dreeve_url: str,
    dreeve_key: str,
    dreeve_zone: ZoneInfo | None,
    timeout: int,
    max_body: int,
    debug: bool,
    max_attempts: int,
) -> None:
    if not dreeve_url or not dreeve_key or dreeve_zone is None:
        return

    now = time.time()
    remaining = []
    changed = False

    for job in state.get("pending_metadata", []):
        activity_id = str(job.get("activity_id", ""))
        due_at = float(job.get("due_at", 0))
        attempts = int(job.get("attempts", 0))
        fallback_epoch = job.get("start_epoch")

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
            is_trimmed = bool(_get_nested(summary, "metadataDTO", "trimmed"))

            target_utc_epoch = extract_garmin_start_utc_epoch(summary)
            if target_utc_epoch is None and isinstance(fallback_epoch, (int, float)) and fallback_epoch > 0:
                target_utc_epoch = float(fallback_epoch)

            dreeve_id = find_matching_dreeve_activity(
                dreeve_url=dreeve_url,
                dreeve_key=dreeve_key,
                target_utc_epoch=target_utc_epoch,
                dreeve_zone=dreeve_zone,
                is_trimmed=is_trimmed,
                timeout=timeout,
                max_body=max_body,
                debug=debug,
            )
            if not dreeve_id:
                raise SyncError("dreeve_match", f"No Dreeve activity matched garmin_id={activity_id}")

            patch_body = {}
            if isinstance(name, str) and name.strip():
                patch_body["name"] = name.strip()
            if isinstance(description, str):
                patch_body["description"] = description

            if patch_body:
                patch_url = f"{dreeve_url}/api/v1/activities/{urllib.parse.quote(dreeve_id)}"
                patch_payload = json.dumps(patch_body)
                log_info(f"PATCH request url={patch_url} payload={patch_payload}")
                status, raw_response = api_request_with_response(
                    "PATCH",
                    patch_url,
                    {
                        "Authorization": f"Bearer {dreeve_key}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                    },
                    timeout,
                    "dreeve_patch_activity",
                    max_body,
                    debug,
                    body=patch_payload.encode("utf-8"),
                )
                response_text = raw_response.decode("utf-8", errors="replace").strip()
                response_preview = truncate_text(response_text, max_body) if response_text else "<empty>"
                log_info(f"PATCH response status={status} body={response_preview}")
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
    dreeve_zone: ZoneInfo | None,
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

        start_epoch = parse_timestamp_to_utc_epoch(
            act.get("startTimeGMT") or _get_nested(act, "summaryDTO", "startTimeGMT"),
            default_tz=timezone.utc,
        )

        pending_by_id[activity_id] = {
            "activity_id": activity_id,
            "due_at": now + metadata_delay_seconds,
            "attempts": 0,
            "start_epoch": start_epoch,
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
        dreeve_zone=dreeve_zone,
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

    dreeve_zone: ZoneInfo | None = None
    if dreeve_url and dreeve_key:
        try:
            dreeve_zone = load_dreeve_zone()
        except SyncError as exc:
            log_err(str(exc))
            return 1
        log_info(f"Using Dreeve timezone: {dreeve_zone.key}")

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
                dreeve_zone=dreeve_zone,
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
