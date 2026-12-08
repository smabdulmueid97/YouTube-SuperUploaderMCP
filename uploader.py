"""Reusable YouTube upload engine for Nevo's 9 channels.

One engine, no per-channel scripts. Every upload goes through this
module, which picks the right OAuth token by channel slug.

Design notes (all verified 2026-11-27):
  - One OAuth token per channel (videos.insert has no channelId
    parameter; the token decides the destination). Tokens live in
    tokens/<slug>.json (mode 600) and are never copied elsewhere,
    never printed, never put in logs.
  - Access tokens auto-refresh from the stored refresh token; the
    refreshed credentials are written back to the same token file.
  - Uploads use the resumable-upload protocol over `requests`
    (proxy-aware). google-api-python-client / httplib2 is NOT used:
    it fails in this environment with SSL WRONG_VERSION_NUMBER.
  - Shorts and long-form use the same videos.insert call. YouTube
    treats a square or vertical video of 3 minutes or less as a
    Short (rule since 15 Oct 2024); this engine detects that with
    ffprobe and records it in the log. Note: a Short over 1 minute
    with an active Content ID claim can be blocked globally.
  - Scheduled publishing: privacyStatus=private + publishAt (UTC).
    The user gives the time in the configured timezone (UPLOADER_TIMEZONE,
    default Asia/Dhaka); it is converted here.
  - Duplicate prevention: SHA-256 of the video file is recorded in
    uploads/registry.json. A file already uploaded (or scheduled)
    for that channel is refused unless --force is passed.
  - Safe retry: chunk uploads retry on 5xx / connection errors with
    exponential backoff, and resume from the server-reported offset
    after an interruption. A retry never creates a second video.
  - Dry-run mode validates everything and prints the exact request
    that WOULD be sent, but never calls videos.insert or
    thumbnails.set.

API restrictions (verified 2026-11-27 against Google's official docs):
  - videos.insert costs 1 unit in its own Video Uploads quota
    bucket: 100 calls/day per project by default. (Dec 4, 2025 the
    cost fell from ~1,600 units to ~100; Jun 1, 2026 uploads moved
    into their own bucket. The old "6 uploads/day" figure is wrong.)
    Source: developers.google.com/youtube/v3/docs/videos/insert
    ("Quota impact: 100 calls per day... 1 unit in the Video Uploads
    quota bucket") and the Quota Calculator.
  - Privacy: the same page says an upload with no privacyStatus
    defaults to public, and videos from unverified API projects are
    NOT restricted to private anymore. This engine therefore ALWAYS
    sends an explicit privacyStatus (default private) - never rely
    on the API default.
  - While the app is in Testing, refresh tokens expire after 7 days.

SAFE TEST MODE: real uploads are blocked while a file named
SAFE_MODE exists next to this script. Dry-runs always work. Delete
that file ONLY after the user approves real uploads.

Usage (via upload.py):
    python3 upload.py --channel my-channel --video video.mp4 \\
        --title "Title" --description "Desc" --tags a,b,c \\
        --thumbnail thumb.jpg --publish-at "2026-12-01 18:00" --dry-run
"""
import hashlib
import json
import os
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
TOKENS_DIR = HERE / "tokens"
PROJECTS_FILE = HERE / "projects.json"
DEFAULT_PROJECT_ID = "nevo-youtube-uploader"

_PROJECTS_CACHE = None


def load_projects():
    """The multi-project registry (projects.json), or a single-project fallback.

    projects.json lists every Google Cloud project (each with its own
    100 uploads/day Video Uploads bucket) and which project each
    channel is linked under. No secrets live in it - only project
    ids, names and relative client-secret paths.
    """
    global _PROJECTS_CACHE
    if _PROJECTS_CACHE is not None:
        return _PROJECTS_CACHE
    if PROJECTS_FILE.exists():
        with open(PROJECTS_FILE, encoding="utf-8") as f:
            _PROJECTS_CACHE = json.load(f)
    else:
        _PROJECTS_CACHE = {"projects": [{"id": DEFAULT_PROJECT_ID}],
                           "channel_projects": {}, "spare_projects": []}
    return _PROJECTS_CACHE


def assigned_project(slug):
    """Which Google Cloud project a channel is linked under."""
    return load_projects().get("channel_projects", {}).get(slug, DEFAULT_PROJECT_ID)


def token_path_for(slug, project_id):
    """Token file for a channel under one project.

    Per-project tokens live at tokens/<project-id>/<slug>.json.
    The old single-project file tokens/<slug>.json is the fallback
    (it belongs to project 1).
    """
    per_project = TOKENS_DIR / project_id / f"{slug}.json"
    if per_project.exists():
        return per_project
    return TOKENS_DIR / f"{slug}.json"


def candidate_projects(slug):
    """Projects to try, in order, when uploading to a channel.

    The channel's assigned project first, then any other project
    that already has a token for this channel, then project 1
    (legacy token) if it has one.
    """
    ordered = [assigned_project(slug)]
    for proj in load_projects().get("projects", []):
        pid = proj["id"]
        if pid not in ordered and (TOKENS_DIR / pid / f"{slug}.json").exists():
            ordered.append(pid)
    if (TOKENS_DIR / f"{slug}.json").exists() and DEFAULT_PROJECT_ID not in ordered:
        ordered.append(DEFAULT_PROJECT_ID)
    return ordered


def is_quota_error(exc):
    """True when a failure is a YouTube quota/rate-limit refusal.

    Only these are safe to rotate to another project on: the
    videos.insert call was refused before any upload session was
    created, so nothing was published twice.
    """
    text = str(exc).lower()
    return any(k in text for k in ("quotaexceeded", "ratelimitexceeded",
                                   "dailylimitexceeded", "exceeded your quota",
                                   "quota exceeded"))
CHANNELS_FILE = HERE / "channels.json"
REGISTRY_FILE = HERE / "uploads" / "registry.json"
LOGS_DIR = HERE / "logs"
SCOPES = [
    # FULL YouTube permission set (2026-11-27, user instruction: 100%, leave
    # nothing behind). All 7 YouTube Data API v3 scopes from
    # developers.google.com/youtube/v3/guides/authentication + both YouTube
    # Analytics API scopes = 9 total. The two youtubepartner scopes are for
    # CMS content partners; this account is not one, so those permissions
    # simply do nothing usable, but they are included per the user's
    # instruction so no future feature needs another re-authorization round.
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/youtube.channel-memberships.creator",
    "https://www.googleapis.com/auth/yt-analytics-monetary.readonly",
    "https://www.googleapis.com/auth/youtubepartner",
    "https://www.googleapis.com/auth/youtubepartner-channel-audit",
]
TIMEZONE = ZoneInfo(os.environ.get("UPLOADER_TIMEZONE", "Asia/Dhaka"))
CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB resumable chunks
MAX_RETRIES = 5
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos"
THUMBNAIL_UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
API_URL = "https://www.googleapis.com/youtube/v3"
SAFE_MODE_FILE = HERE / "SAFE_MODE"
# videos.insert: 1 unit per call in its own Video Uploads bucket,
# 100 calls/day per project by default (official docs, Nov 2026).
DAILY_INSERT_LIMIT = 100
DAILY_INSERT_WARN_AT = 90


class UploadError(Exception):
    """A failure that should be reported, not retried blindly."""


def load_channels():
    with open(CHANNELS_FILE, encoding="utf-8") as f:
        return {c["slug"]: c for c in json.load(f)["channels"]}


def get_channel(slug):
    channels = load_channels()
    ch = channels.get(slug)
    if ch is None:
        raise UploadError(f"unknown channel slug: {slug} (see channels.json)")
    if not ch.get("channel_id"):
        raise UploadError(f"channel {slug} has no verified channel_id in channels.json")
    return ch


def log_event(slug, event, **fields):
    """Append one JSON line to the channel's own log file.

    Also mirrors the event into Supabase (yt_upload_logs) when the
    mirror is available. The mirror is best-effort: it never raises,
    and the local file is always written first.
    """
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    record = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **fields}
    with open(LOGS_DIR / f"{slug}.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    try:
        import supabase_backend
        supabase_backend.mirror_log(slug, event, record)
    except Exception:  # noqa: BLE001 - the Supabase mirror must never break logging
        pass
    return record


def load_credentials(slug, project_id=None):
    """Load a channel's token under one project, refreshing if needed.

    The refreshed credentials are saved back to the SAME token file
    (mode 600). Nothing is copied anywhere else.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    project_id = project_id or assigned_project(slug)
    token_path = token_path_for(slug, project_id)
    if not token_path.exists():
        raise UploadError(f"no token for {slug} under project {project_id} - run auth_channel.py --channel {slug} --project {project_id} first")
    creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if not creds.valid:
        if creds.expired and creds.refresh_token:
            creds.refresh(Request())
            token_path.write_text(creds.to_json(), encoding="utf-8")
            os.chmod(token_path, 0o600)
            log_event(slug, "token_refreshed", project_id=project_id)
        else:
            raise UploadError(f"token for {slug} under project {project_id} is invalid and cannot refresh - re-run OAuth for this channel")
    return creds


def verify_destination(slug, creds):
    """Read-only safety check: the token must belong to the expected channel.

    Returns the verified channel id. Raises if it does not match
    channels.json, so an upload can never go to the wrong channel.
    """
    import requests

    expected = get_channel(slug)
    resp = requests.get(
        f"{API_URL}/channels",
        params={"part": "id", "mine": "true"},
        headers={"Authorization": f"Bearer {creds.token}"},
        timeout=30,
    )
    resp.raise_for_status()
    items = resp.json().get("items", [])
    if len(items) != 1:
        raise UploadError(f"channels.list returned {len(items)} channels for {slug}, expected 1")
    actual_id = items[0]["id"]
    if actual_id != expected["channel_id"]:
        raise UploadError(
            f"token for {slug} belongs to channel {actual_id}, "
            f"expected {expected['channel_id']} ({expected['name']}) - refusing to upload"
        )
    return actual_id


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def probe_video(path):
    """Duration / size via ffprobe. Returns dict; empty values if ffprobe fails."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json",
             "-show_format", "-show_streams", str(path)],
            capture_output=True, text=True, timeout=60, check=True,
        )
        data = json.loads(out.stdout)
        video = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), {})
        return {
            "duration_s": float(data.get("format", {}).get("duration", 0) or 0),
            "width": int(video.get("width", 0) or 0),
            "height": int(video.get("height", 0) or 0),
        }
    except Exception:  # noqa: BLE001 - probe is best-effort; upload still works
        return {"duration_s": 0, "width": 0, "height": 0}


def is_short(probe, force_shorts=None):
    """A Short is a square or vertical video of 3 minutes or less.

    YouTube's rule since 15 Oct 2024 (Help: "Understand three-minute
    YouTube Shorts"): square or vertical aspect ratio, up to 3 min.
    """
    if force_shorts is not None:
        return force_shorts
    d, w, h = probe["duration_s"], probe["width"], probe["height"]
    if d and w and h:
        return d <= 180 and h >= w
    return False


def parse_publish_at(text):
    """'YYYY-MM-DD HH:MM' in the configured timezone -> UTC RFC 3339 string."""
    if not text:
        return None
    try:
        local = datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TIMEZONE)
    except ValueError as exc:
        raise UploadError(f"publish-at must be 'YYYY-MM-DD HH:MM' ({TIMEZONE}), got {text!r}: {exc}")
    if local <= datetime.now(TIMEZONE):
        raise UploadError(f"publish-at {text} is in the past ({TIMEZONE} time)")
    return local.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_metadata(title, description, tags):
    if not title or len(title) > 100:
        raise UploadError("title is required and must be 100 characters or less")
    if description and len(description) > 5000:
        raise UploadError("description must be 5000 characters or less")
    if len(tags) > 30:
        raise UploadError("at most 30 tags allowed")
    if sum(len(t) for t in tags) > 500:
        raise UploadError("tags must total 500 characters or less")
    return True


def load_registry():
    if REGISTRY_FILE.exists():
        with open(REGISTRY_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"uploads": []}


def save_registry(registry):
    REGISTRY_FILE.parent.mkdir(parents=True, exist_ok=True)
    REGISTRY_FILE.write_text(json.dumps(registry, indent=2, ensure_ascii=False), encoding="utf-8")


def find_duplicate(slug, file_hash):
    for rec in load_registry()["uploads"]:
        if rec["slug"] == slug and rec["file_hash"] == file_hash and rec["status"] in ("uploaded", "scheduled"):
            return rec
    return None


def inserts_today(project_id=None):
    """How many videos.insert calls succeeded today (UTC) - quota guard.

    With a project id, counts only that project's uploads (each
    project has its own 100/day Video Uploads bucket). Without one,
    counts all projects. Registry records without a project_id are
    project 1 uploads from before multi-project rotation.
    """
    today = datetime.now(timezone.utc).date().isoformat()
    count = 0
    for rec in load_registry()["uploads"]:
        if rec.get("uploaded_at", "")[:10] != today:
            continue
        if rec.get("status") not in ("uploaded", "scheduled"):
            continue
        if project_id is not None and rec.get("project_id", DEFAULT_PROJECT_ID) != project_id:
            continue
        count += 1
    return count


def _request_with_retry(method, url, **kwargs):
    """One HTTP call with exponential backoff on 5xx / connection errors."""
    import requests

    delay = 1
    last_exc = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = requests.request(method, url, timeout=120, **kwargs)
            if resp.status_code < 500:
                return resp
            last_exc = UploadError(f"HTTP {resp.status_code}: {resp.text[:500]}")
        except requests.RequestException as exc:
            last_exc = exc
        if attempt < MAX_RETRIES:
            time.sleep(delay)
            delay *= 2
    raise UploadError(f"request failed after {MAX_RETRIES} attempts: {last_exc}")


def _query_upload_offset(session_url, total_bytes):
    """Ask the server how many bytes it already has (resume support)."""
    import requests

    resp = requests.put(
        session_url,
        headers={"Content-Length": "0", "Content-Range": f"bytes */{total_bytes}"},
        timeout=60,
    )
    if resp.status_code == 308:
        rng = resp.headers.get("Range", "")
        if rng.startswith("bytes=0-"):
            return int(rng.split("-")[1]) + 1
        return 0
    if resp.status_code in (200, 201):
        return total_bytes  # already complete
    raise UploadError(f"resume query failed: HTTP {resp.status_code}: {resp.text[:300]}")


def _resumable_upload(creds, metadata, video_path, slug):
    """videos.insert via the resumable upload protocol. Returns video id."""
    import requests

    total = video_path.stat().st_size
    headers = {
        "Authorization": f"Bearer {creds.token}",
        "Content-Type": "application/json; charset=UTF-8",
        "X-Upload-Content-Type": "video/*",
        "X-Upload-Content-Length": str(total),
    }
    resp = _request_with_retry(
        "POST", UPLOAD_URL,
        params={"uploadType": "resumable", "part": "snippet,status"},
        headers=headers, json=metadata,
    )
    if resp.status_code != 200:
        raise UploadError(f"videos.insert start failed: HTTP {resp.status_code}: {resp.text[:500]}")
    session_url = resp.headers.get("Location")
    if not session_url:
        raise UploadError("videos.insert start returned no upload session URL")
    log_event(slug, "upload_session_started", bytes_total=total)

    offset = 0
    with open(video_path, "rb") as f:
        while offset < total:
            f.seek(offset)
            chunk = f.read(CHUNK_SIZE)
            end = offset + len(chunk) - 1
            put_headers = {
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{total}",
            }
            try:
                r = requests.put(session_url, headers=put_headers, data=chunk, timeout=300)
            except requests.RequestException:
                # Connection broke mid-chunk: ask the server what it has.
                offset = _query_upload_offset(session_url, total)
                continue
            if r.status_code == 308:
                rng = r.headers.get("Range", "")
                offset = int(rng.split("-")[1]) + 1 if rng.startswith("bytes=0-") else end + 1
                continue
            if r.status_code in (200, 201):
                video_id = r.json().get("id")
                if not video_id:
                    raise UploadError(f"upload finished but no video id returned: {r.text[:300]}")
                return video_id
            if r.status_code >= 500:
                offset = _query_upload_offset(session_url, total)
                continue
            raise UploadError(f"upload chunk failed: HTTP {r.status_code}: {r.text[:500]}")
    raise UploadError("upload loop ended without a video id")


def set_thumbnail(creds, video_id, thumb_path, slug):
    """thumbnails.set - custom thumbnail for an uploaded video.

    The image must go as the RAW request body (Content-Type image/jpeg)
    to the /upload/ endpoint - the plain youtube/v3 endpoint rejects
    any body with HTTP 400 mediaBodyRequired, and multipart is rejected
    too (both seen in testing).
    """
    thumb = Path(thumb_path)
    if not thumb.exists():
        raise UploadError(f"thumbnail not found: {thumb}")
    if thumb.stat().st_size > 2 * 1024 * 1024:
        raise UploadError("thumbnail must be under 2 MB")
    content_type = "image/png" if thumb.suffix.lower() == ".png" else "image/jpeg"
    resp = _request_with_retry(
        "POST", THUMBNAIL_UPLOAD_URL,
        params={"videoId": video_id},
        headers={"Authorization": f"Bearer {creds.token}", "Content-Type": content_type},
        data=thumb.read_bytes(),
    )
    if resp.status_code != 200:
        raise UploadError(f"thumbnails.set failed: HTTP {resp.status_code}: {resp.text[:500]}")
    log_event(slug, "thumbnail_set", video_id=video_id)
    return True


def set_video_privacy(slug, video_id, privacy):
    """Change a video's privacy (videos.update, part=status).

    Fetches the video's current status first and sends it back with only
    privacyStatus changed, so license/embeddable/madeForKids and any
    other status fields are preserved. Verifies the new value with a
    fresh read. Costs 50 quota units. Updates the registry record
    (privacy_status + status) and mirrors it to Supabase.
    """
    if privacy not in ("public", "unlisted", "private"):
        raise UploadError(f"unknown privacy value: {privacy}")
    creds = load_credentials(slug)
    verify_destination(slug, creds)
    headers = {"Authorization": f"Bearer {creds.token}"}
    current = _request_with_retry(
        "GET", f"{API_URL}/videos",
        params={"part": "status", "id": video_id}, headers=headers,
    )
    items = current.json().get("items", [])
    if not items:
        raise UploadError(f"video not found: {video_id}")
    status = items[0]["status"]
    if status.get("privacyStatus") == privacy:
        return {"video_id": video_id, "privacy_status": privacy, "changed": False}
    status["privacyStatus"] = privacy
    resp = _request_with_retry(
        "PUT", f"{API_URL}/videos",
        params={"part": "status"},
        headers={**headers, "Content-Type": "application/json"},
        json={"id": video_id, "status": status},
    )
    if resp.status_code != 200:
        raise UploadError(f"videos.update failed: HTTP {resp.status_code}: {resp.text[:500]}")
    check = _request_with_retry(
        "GET", f"{API_URL}/videos",
        params={"part": "status", "id": video_id}, headers=headers,
    )
    new_status = check.json()["items"][0]["status"].get("privacyStatus")
    if new_status != privacy:
        raise UploadError(f"privacy change did not stick for {video_id}: still {new_status}")
    log_event(slug, "privacy_changed", video_id=video_id, privacy_status=privacy)
    registry = load_registry()
    for rec in registry.get("uploads", []):
        if rec.get("video_id") == video_id and rec.get("slug") == slug:
            rec["privacy_status"] = privacy
            rec["status"] = "uploaded" if privacy != "private" else rec.get("status", "uploaded")
            save_registry(registry)
            try:
                import supabase_backend
                supabase_backend.mirror_upload(rec)
            except Exception:  # noqa: BLE001 - mirror must never break the change
                pass
            break
    return {"video_id": video_id, "privacy_status": privacy, "changed": True}


def upload_video(slug, video_path, title, description="", tags=None, thumbnail=None,
                 publish_at=None, privacy="private", force_shorts=None, force=False,
                 dry_run=False):
    """Upload one video to one channel. Returns a result dict.

    dry_run=True validates everything and prints the exact request
    that would be sent, but makes NO videos.insert / thumbnails.set
    call and writes no registry entry (only a dry-run log line).
    """
    tags = tags or []
    video_path = Path(video_path)
    channel = get_channel(slug)
    validate_metadata(title, description, tags)
    if not video_path.exists():
        raise UploadError(f"video file not found: {video_path}")
    publish_at_utc = parse_publish_at(publish_at)
    probe = probe_video(video_path)
    short = is_short(probe, force_shorts)
    file_hash = sha256_file(video_path)
    file_size = video_path.stat().st_size

    duplicate = find_duplicate(slug, file_hash)
    if duplicate and not force:
        raise UploadError(
            f"duplicate: this file was already uploaded to {channel['name']} "
            f"as video {duplicate['video_id']} ({duplicate['status']}) - use --force to re-upload"
        )

    # The token is loaded per attempt below (load_credentials inside
    # _upload_attempt), so a quota refusal on one project can rotate
    # to the next project that has a token for this channel.
    status = {"privacyStatus": privacy}
    if publish_at_utc:
        status["privacyStatus"] = "private"  # scheduled videos must start private
        status["publishAt"] = publish_at_utc
    metadata = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": "22",  # People & Blogs (safe default; change per video if needed)
        },
        "status": status,
    }
    plan = {
        "channel": channel["name"],
        "channel_id": channel["channel_id"],
        "handle": channel["handle"],
        "video_file": str(video_path),
        "file_size_bytes": file_size,
        "file_sha256": file_hash,
        "duration_s": probe["duration_s"],
        "resolution": f"{probe['width']}x{probe['height']}" if probe["width"] else "unknown",
        "is_short": short,
        "title": title,
        "description_chars": len(description),
        "tags": tags,
        "thumbnail": str(thumbnail) if thumbnail else None,
        "privacy_status": status["privacyStatus"],
        "publish_at_dhaka": publish_at,
        "publish_at_utc": publish_at_utc,
        "metadata_sent_to_youtube": metadata,
    }
    if dry_run:
        log_event(slug, "dry_run", **{k: v for k, v in plan.items() if k != "metadata_sent_to_youtube"},
                  metadata=metadata)
        return {"dry_run": True, "plan": plan}

    # Multi-project rotation: try the channel's assigned project
    # first; on a quota refusal, fall through to the next project
    # that has a token for this channel. A quota refusal happens
    # before any upload session is created, so the retry cannot
    # publish a second copy.
    last_quota_error = None
    for project_id in candidate_projects(slug):
        try:
            return _upload_attempt(slug, video_path, title, description, tags,
                                   thumbnail, publish_at, privacy, plan, metadata,
                                   status, publish_at_utc, short, file_hash,
                                   channel, project_id)
        except UploadError as exc:
            if is_quota_error(exc):
                log_event(slug, "quota_rotated", project_id=project_id,
                          error=str(exc)[:200])
                last_quota_error = exc
                continue
            raise
    raise UploadError(
        f"every project with a token for {slug} is out of quota: {last_quota_error}"
    )


def _upload_attempt(slug, video_path, title, description, tags, thumbnail,
                    publish_at, privacy, plan, metadata, status, publish_at_utc,
                    short, file_hash, channel, project_id):
    """One upload attempt under one Google Cloud project."""
    # Load + refresh the token, then prove it belongs to this channel.
    creds = load_credentials(slug, project_id)
    verify_destination(slug, creds)

    if SAFE_MODE_FILE.exists():
        raise UploadError(
            "SAFE TEST MODE is on (SAFE_MODE file present) - real uploads are blocked. "
            "Dry-runs still work. Delete the SAFE_MODE file only after the user approves real uploads."
        )

    today = inserts_today(project_id)
    if today >= DAILY_INSERT_LIMIT:
        raise UploadError(
            f"{today} uploads already today under project {project_id} - "
            "the Video Uploads bucket allows 100/day per project (quotaExceeded)"
        )
    if today >= DAILY_INSERT_WARN_AT:
        log_event(slug, "quota_warning", project_id=project_id,
                  detail=f"{today} uploads already today under project {project_id}; Video Uploads bucket allows 100/day")
    log_event(slug, "upload_started", project_id=project_id, video_file=str(video_path), file_sha256=file_hash,
              title=title, is_short=short)
    try:
        video_id = _resumable_upload(creds, metadata, video_path, slug)
    except Exception as exc:  # noqa: BLE001 - log the failure, then re-raise
        log_event(slug, "upload_failed", project_id=project_id, video_file=str(video_path), error=str(exc))
        raise
    log_event(slug, "upload_succeeded", project_id=project_id, video_id=video_id, title=title, is_short=short)

    # Save the registry record BEFORE the thumbnail step. A thumbnail
    # failure used to leave no record, so a retry uploaded a 2nd copy
    # (seen in testing). The record is updated once the
    # thumbnail lands.
    registry = load_registry()
    new_record = {
        "slug": slug,
        "channel": channel["name"],
        "channel_id": channel["channel_id"],
        "project_id": project_id,
        "video_id": video_id,
        "video_url": f"https://www.youtube.com/watch?v={video_id}",
        "file_name": video_path.name,
        "file_hash": file_hash,
        "title": title,
        "is_short": short,
        "privacy_status": status["privacyStatus"],
        "publish_at_utc": publish_at_utc,
        "status": "scheduled" if publish_at_utc else "uploaded",
        "uploaded_at": datetime.now(timezone.utc).isoformat(),
        "thumbnail_set": False,  # updated to True below if the thumbnail lands
    }
    registry["uploads"].append(new_record)
    save_registry(registry)
    try:
        import supabase_backend
        supabase_backend.mirror_upload(new_record)
    except Exception:  # noqa: BLE001 - the Supabase mirror must never break an upload
        pass
    if thumbnail:
        set_thumbnail(creds, video_id, thumbnail, slug)
        new_record["thumbnail_set"] = True
        save_registry(registry)
        try:
            import supabase_backend
            supabase_backend.mirror_upload(new_record)
        except Exception:  # noqa: BLE001 - the Supabase mirror must never break an upload
            pass
    return {"dry_run": False, "video_id": video_id,
            "video_url": f"https://www.youtube.com/watch?v={video_id}", "plan": plan}
