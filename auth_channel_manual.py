"""Run one YouTube OAuth flow for a single channel WITHOUT a localhost redirect.

Why this exists: auth_channel.py uses InstalledAppFlow.run_local_server(),
which redirects Google back to http://localhost:<port> on this machine.
The cloud browser that opens the sign-in link cannot reach that address,
so consent completes but the token is never saved. This script uses a
Web-application OAuth client instead, with a public redirect page:

    https://nevo-youtube-uploader.pages.dev/oauth-callback.html

That page only displays the one-time ?code= Google returns, so it can be
pasted back here. It sends the code nowhere and stores nothing.

Usage (one flow per channel, under its assigned project):
    python3 auth_channel_manual.py --channel my-channel
    python3 auth_channel_manual.py --channel my-channel --project nevo-youtube-uploader-2

Setup per project (once, in Google Cloud Console):
  1. APIs & Services > Credentials > Create Credentials > OAuth client ID
     > Web application, e.g. "Muse YouTube Uploader Web N".
  2. Authorised redirect URI (exactly):
     https://nevo-youtube-uploader.pages.dev/oauth-callback.html
  3. Download its JSON and save it (mode 600) as
     projects/<project-id>/client_secret_web.json
     (the Desktop client_secret.json is NOT used by this script).
  4. The OAuth consent screen for the project lists the scopes below.
     Projects 2-10 were created listing only 5 scopes; the full 9 are
     requested anyway per the user's 2026-12-08 instruction (approve
     all permissions, leave nothing behind) and the flow is tested on
     link 9 of the matrix run — if Google refuses the extra scopes,
     they must first be added to each project's consent screen.

Scopes: the FULL 9-scope set (see SCOPES below). The old note that
requesting unlisted scopes makes Google refuse the flow is
unverified — link 9 tests it live. Project 1 tokens already hold
all 9 scopes and keep working.

What it does:
  1. Prints the Google sign-in URL. Open it, sign in as the manager
     account, pick exactly the expected channel, allow consent.
  2. Google redirects to the callback page, which shows a one-time code.
  3. Paste that code back here. The script exchanges it for a token,
     saves it per project at tokens/<project-id>/<slug>.json (mode 600),
     and verifies it with verify_channels.py --channel <slug>.
No video is uploaded or published by this script.
"""
import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECTS_FILE = HERE / "projects.json"
DEFAULT_PROJECT_ID = "nevo-youtube-uploader"
TOKENS_DIR = HERE / "tokens"
REDIRECT_URI = "https://nevo-youtube-uploader.pages.dev/oauth-callback.html"

# The FULL 9-scope set (2026-12-08, user instruction: approve all
# permissions, leave nothing behind). Every token must grant all 9.
# NOTE: projects 2-10 consent screens were created listing only 5
# scopes; requesting the extra 4 is being tested on link 9 of the
# matrix run — if Google refuses, the 4 scopes must first be added
# to each project's consent screen in Cloud Console.
SCOPES = [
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


def expected_channel(slug):
    with open(HERE / "channels.json", encoding="utf-8") as f:
        channels = json.load(f)["channels"]
    for ch in channels:
        if ch["slug"] == slug:
            return ch
    return None


def load_projects():
    if PROJECTS_FILE.exists():
        with open(PROJECTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    return {"projects": [], "channel_projects": {}}


def web_client_secret_for(project_id):
    """Web client secret for a project, or None if not created yet."""
    path = HERE / "projects" / project_id / "client_secret_web.json"
    return path if path.exists() else None


def main():
    parser = argparse.ArgumentParser(description="Manual-code OAuth for one YouTube channel")
    parser.add_argument("--channel", required=True, help="channel slug from channels.json")
    parser.add_argument("--project", default=None,
                        help="Google Cloud project id from projects.json "
                             "(default: the channel's assigned project)")
    args = parser.parse_args()
    expected = expected_channel(args.channel)
    if expected is None:
        print(f"unknown channel slug: {args.channel}")
        return 2
    project_id = args.project or load_projects().get("channel_projects", {}).get(args.channel, DEFAULT_PROJECT_ID)
    client_secrets = web_client_secret_for(project_id)
    if client_secrets is None:
        print(f"no Web OAuth client yet for project {project_id}.")
        print("In Google Cloud Console, create a Web-application OAuth client for")
        print(f"that project with authorised redirect URI {REDIRECT_URI}")
        print("and save its JSON (mode 600) as:")
        print(f"  projects/{project_id}/client_secret_web.json")
        print("Then re-run this script. The Desktop client_secret.json cannot be used here.")
        return 2
    try:
        from google_auth_oauthlib.flow import Flow
    except ImportError as exc:
        print(f"missing dependency: {exc} (pip install google-auth-oauthlib google-api-python-client)")
        return 2
    print(f"Starting manual OAuth for: {expected['name']} ({expected['handle']}) under project {project_id}")
    print("Open the URL below, sign in as the manager account,")
    print("and pick exactly that channel in Google's channel chooser.")
    flow = Flow.from_client_secrets_file(
        str(client_secrets), SCOPES, redirect_uri=REDIRECT_URI)
    auth_url, _ = flow.authorization_url(
        access_type="offline", prompt="consent", include_granted_scopes="true")
    print()
    print(auth_url)
    print()
    print("After consent, Google shows a one-time code on the callback page.")
    code = input("Paste that code here: ").strip()
    if not code:
        print("no code pasted - nothing saved.")
        return 2
    try:
        flow.fetch_token(code=code)
    except Exception as exc:  # noqa: BLE001 - report, do not leak the code
        print(f"code exchange failed: {type(exc).__name__}: {exc}")
        print("The code works once and expires in minutes - get a fresh one and retry.")
        return 1
    creds = flow.credentials
    token_dir = TOKENS_DIR / project_id
    token_dir.mkdir(parents=True, exist_ok=True)
    token_path = token_dir / f"{args.channel}.json"
    token_path.write_text(creds.to_json(), encoding="utf-8")
    os.chmod(token_path, 0o600)
    print(f"Token saved for {expected['name']} under project {project_id} (contents not shown). Verifying...")
    result = subprocess.run(
        [sys.executable, str(HERE / "verify_channels.py"), "--channel", args.channel],
        check=False,
    )
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
