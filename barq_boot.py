import io, json, os, subprocess, sys
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload, MediaIoBaseDownload

AUDIO_EXTS = (".wav", ".mp3", ".m4a", ".aac", ".ogg", ".flac")

def get_drive():
    creds = Credentials(
        token=None,
        refresh_token=os.environ["GOOGLE_REFRESH_TOKEN"],
        token_uri="https://oauth2.googleapis.com/token",
        client_id=os.environ["GOOGLE_CLIENT_ID"],
        client_secret=os.environ["GOOGLE_CLIENT_SECRET"],
        scopes=["https://www.googleapis.com/auth/drive"],
    )
    return build("drive", "v3", credentials=creds, cache_discovery=False)

def find_or_create_folder(svc, name, parent_id=None, create=False):
    q = f"name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    if parent_id:
        q += f" and '{parent_id}' in parents"
    res = svc.files().list(q=q, fields="files(id,name)", pageSize=5).execute().get("files", [])
    if res:
        return res[0]["id"]
    if not create:
        raise FileNotFoundError(f"Drive folder not found: {name}")
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        meta["parents"] = [parent_id]
    return svc.files().create(body=meta, fields="id").execute()["id"]

def list_children(svc, folder_id):
    items, page_token = [], None
    while True:
        res = svc.files().list(
            q=f"'{folder_id}' in parents and trashed=false",
            fields="nextPageToken,files(id,name,mimeType)",
            pageSize=100,
            pageToken=page_token,
        ).execute()
        items.extend(res.get("files", []))
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return items

def download_file(svc, file_id, dst_path):
    os.makedirs(os.path.dirname(dst_path), exist_ok=True)
    req = svc.files().get_media(fileId=file_id)
    with io.FileIO(dst_path, "wb") as fh:
        dl = MediaIoBaseDownload(fh, req, chunksize=10 * 1024 * 1024)
        done = False
        while not done:
            _, done = dl.next_chunk()

def download_folder(svc, folder_id, local_dir):
    os.makedirs(local_dir, exist_ok=True)
    for item in list_children(svc, folder_id):
        if item["mimeType"] == "application/vnd.google-apps.folder":
            download_folder(svc, item["id"], os.path.join(local_dir, item["name"]))
        elif not item["mimeType"].startswith("application/vnd.google-apps."):
            download_file(svc, item["id"], os.path.join(local_dir, item["name"]))

def upload_file(svc, local_path, parent_id):
    name = os.path.basename(local_path)
    media = MediaFileUpload(local_path, resumable=True, chunksize=10 * 1024 * 1024)
    q = f"name='{name}' and '{parent_id}' in parents and trashed=false"
    existing = svc.files().list(q=q, fields="files(id)", pageSize=5).execute().get("files", [])
    if existing:
        svc.files().update(fileId=existing[0]["id"], media_body=media).execute()
    else:
        svc.files().create(body={"name": name, "parents": [parent_id]}, media_body=media, fields="id").execute()

def move_file(svc, file_id, src_parent_id, dst_parent_id):
    svc.files().update(fileId=file_id, addParents=dst_parent_id, removeParents=src_parent_id, fields="id,parents").execute()

def resolve_barq_folders(svc):
    barq = find_or_create_folder(svc, "Barq")
    sys_f = find_or_create_folder(svc, "System", barq)
    return {
        "barq": barq,
        "files": find_or_create_folder(svc, "Files", sys_f),
        "template": find_or_create_folder(svc, "Template", sys_f),
        "jobs": find_or_create_folder(svc, "Jobs", sys_f),
        "done": find_or_create_folder(svc, "Done", sys_f, create=True),
        "ready": find_or_create_folder(svc, "Ready", sys_f, create=True),
        "audios": find_or_create_folder(svc, "Audios", barq),
    }

def cmd_discover():
    svc = get_drive()
    f = resolve_barq_folders(svc)
    audios = [x for x in list_children(svc, f["audios"]) if x["name"].lower().endswith(AUDIO_EXTS)]
    jobs = [x["name"] for x in list_children(svc, f["jobs"]) if x["name"].endswith("job.json")]
    jobs.sort()
    has_jobs = bool(audios and jobs)
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as fh:
            fh.write(f"jobs={json.dumps(jobs if has_jobs else [])}\n")
            fh.write(f"has_jobs={'true' if has_jobs else 'false'}\n")
    print(f"[DISCOVER] audios={len(audios)} jobs={len(jobs)} has_jobs={has_jobs}")

def cmd_prep():
    job_name = os.environ["JOB_FILE"].strip()
    svc = get_drive()
    f = resolve_barq_folders(svc)

    base = "/tmp/drive_sync/Barq"
    for sub in ("System/Files", "System/Template", "System/Jobs", "System/Done", "System/Ready", "Audios", "Output"):
        os.makedirs(os.path.join(base, sub), exist_ok=True)

    print(f"[PREP] Pulling System/Files, Template, Audios, and {job_name}...", flush=True)
    download_folder(svc, f["files"], os.path.join(base, "System/Files"))
    download_folder(svc, f["template"], os.path.join(base, "System/Template"))

    audio_map = {}
    for item in list_children(svc, f["audios"]):
        if item["name"].lower().endswith(AUDIO_EXTS):
            audio_map[item["name"]] = item["id"]
            download_file(svc, item["id"], os.path.join(base, "Audios", item["name"]))

    job_items = [x for x in list_children(svc, f["jobs"]) if x["name"] == job_name]
    if not job_items:
        print(f"[PREP] Job {job_name} no longer in Jobs/ (already processed). Skipping.")
        return
    job_id = job_items[0]["id"]
    download_file(svc, job_id, os.path.join(base, "System/Jobs", job_name))

    env = os.environ.copy()
    env["LOCAL_DRIVE_ROOT"] = "/tmp/drive_sync"
    env["SKIP_PIP_INSTALL"] = "1"
    env["BARQ_PREP_ONLY"] = "1"
    subprocess.check_call([sys.executable, os.path.join(base, "System/Files/runner.py")], env=env)

    ready_dir = os.path.join(base, "System/Ready")
    ready_zips = [os.path.join(ready_dir, x) for x in os.listdir(ready_dir) if x.endswith("_Ready4K.zip")]
    if not ready_zips:
        print(f"[PREP] No *_Ready4K.zip produced for {job_name} (unmatched audio or error).")
        return

    for rz in ready_zips:
        print(f"[UPLOAD] {os.path.basename(rz)} -> Barq/System/Ready/", flush=True)
        upload_file(svc, rz, f["ready"])

    move_file(svc, job_id, f["jobs"], f["done"])
    done_local = os.path.join(base, "System/Done")
    for fn in os.listdir(done_local):
        if fn in audio_map:
            move_file(svc, audio_map[fn], f["audios"], f["done"])
            print(f"[ARCHIVED] {fn} -> Barq/System/Done/", flush=True)
    print(f"[DONE] {job_name} ready for 45s Colab T4 Qwen finish!", flush=True)

if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "discover"
    if mode == "discover":
        cmd_discover()
    elif mode == "prep":
        cmd_prep()
    else:
        raise ValueError(f"Unknown mode: {mode}")
