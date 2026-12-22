import json
import os
import subprocess
import sys

from google.oauth2.credentials import Credentials
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload

cfg = json.loads(os.environ["PIPELINE_CONFIG_JSON"])
for v in cfg.values():
    if isinstance(v, str) and v:
        print(f"::add-mask::{v}", flush=True)

creds = Credentials(
    token=None,
    refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"].strip(),
    token_uri="https://oauth2.googleapis.com/token",
    client_id=os.environ["GOOGLE_CLIENT_ID"].strip(),
    client_secret=os.environ["GOOGLE_CLIENT_SECRET"].strip(),
)
creds.refresh(Request())
svc = build("drive", "v3", credentials=creds, cache_discovery=False)

q = f"'{cfg['system_files']}' in parents and name = 'worker.py' and trashed = false"
found = svc.files().list(q=q, fields="files(id)").execute(num_retries=4).get("files", [])
if not found:
    raise RuntimeError("worker.py not found in Drive.")

dest = "/tmp/_worker_live.py"
req = svc.files().get_media(fileId=found[0]["id"])
with open(dest, "wb") as f:
    dl = MediaIoBaseDownload(f, req)
    done = False
    while not done:
        _, done = dl.next_chunk(num_retries=4)

sys.exit(subprocess.run([sys.executable, dest, *sys.argv[1:]]).returncode)
