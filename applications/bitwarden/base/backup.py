"""Bitwarden Lite daily backup: SQLite online snapshot + identity.pfx + data-protection + attachments + version metadata -> S3.

Runs in the bitwarden-backup CronJob with the Bitwarden PVC mounted at /data. Needs the aws CLI and
S3 PutObject/DeleteObject/ListBucket on the prefix (plus ses:SendEmail if failure mail is configured).
"""

import json
import os
import sqlite3
import ssl
import subprocess
import tarfile
import tempfile
import traceback
import urllib.request
from datetime import datetime

DATA = "/data"
BUCKET = os.environ["BACKUP_BUCKET"]
PREFIX = os.environ["BACKUP_PREFIX"]  # must end with /
KEEP = int(os.environ.get("BACKUP_KEEP", "90"))
APP_URL = os.environ.get("BITWARDEN_URL", "http://bitwarden-service")
SA = "/var/run/secrets/kubernetes.io/serviceaccount"


def aws(*args):
    return subprocess.run(["aws", *args], check=True, capture_output=True, text=True).stdout


def app_config():
    with urllib.request.urlopen(f"{APP_URL}/api/config", timeout=10) as r:
        d = json.load(r)
    return d["version"], d["gitHash"]


def running_image():
    """Image and digest of the running Bitwarden pod, so a snapshot can be matched to its app version."""
    ns = open(f"{SA}/namespace").read()
    req = urllib.request.Request(
        f"https://kubernetes.default.svc/api/v1/namespaces/{ns}/pods?labelSelector=app%3Dbitwarden",
        headers={"Authorization": "Bearer " + open(f"{SA}/token").read()})
    ctx = ssl.create_default_context(cafile=f"{SA}/ca.crt")
    with urllib.request.urlopen(req, context=ctx, timeout=10) as r:
        pods = [p for p in json.load(r)["items"] if p["status"].get("phase") == "Running"]
    cs = pods[0]["status"]["containerStatuses"][0]
    return cs["image"], cs["imageID"]


def backup():
    ts = datetime.now().astimezone().strftime("%Y%m%d-%H%M")  # local time per TZ
    version, git_hash = app_config()
    image, image_id = running_image()
    name = f"vault-sqlite-{ts}-v{version}.tar.gz"
    with tempfile.TemporaryDirectory() as tmp:
        snap = os.path.join(tmp, "vault-backup.db")
        src = sqlite3.connect(f"file:{DATA}/vault.db?mode=ro", uri=True)
        dst = sqlite3.connect(snap)
        src.backup(dst)
        dst.close()
        src.close()
        chk = sqlite3.connect(snap)
        result = chk.execute("PRAGMA integrity_check").fetchone()[0]
        users = chk.execute('SELECT COUNT(*) FROM "User"').fetchone()[0]
        chk.close()
        if result != "ok":
            raise RuntimeError(f"snapshot integrity_check: {result}")
        meta = os.path.join(tmp, "backup-metadata.json")
        with open(meta, "w") as f:
            json.dump({"backupTimestamp": ts, "appVersion": version, "gitHash": git_hash,
                       "image": image, "imageID": image_id, "dbProvider": "sqlite"}, f, indent=2)
        archive = os.path.join(tmp, name)
        with tarfile.open(archive, "w:gz") as t:
            t.add(snap, "vault-backup.db")
            t.add(meta, "backup-metadata.json")
            t.add(f"{DATA}/identity.pfx", "identity.pfx")
            t.add(f"{DATA}/data-protection", "data-protection")
            # Item attachments and file Sends live on disk, not in vault.db
            if os.path.isdir(f"{DATA}/attachments"):
                t.add(f"{DATA}/attachments", "attachments")
        aws("s3", "cp", archive, f"s3://{BUCKET}/{PREFIX}{name}", "--only-show-errors")
        print(f"uploaded {name} ({os.path.getsize(archive)} bytes, {users} users, app {version})")
    keys = json.loads(aws("s3api", "list-objects-v2", "--bucket", BUCKET, "--prefix", f"{PREFIX}vault-sqlite-",
                          "--query", "Contents[].Key", "--output", "json")) or []
    for key in sorted(keys)[:-KEEP]:
        aws("s3", "rm", f"s3://{BUCKET}/{key}", "--only-show-errors")
        print(f"rotated out {key}")


def notify(err):
    to, sender = os.environ.get("NOTIFY_TO"), os.environ.get("NOTIFY_FROM")
    if not (to and sender):
        return
    region = os.environ.get("NOTIFY_SES_REGION") or os.environ["AWS_REGION"]
    aws("sesv2", "send-email", "--region", region, "--from-email-address", sender,
        "--destination", json.dumps({"ToAddresses": [to]}),
        "--content", json.dumps({"Simple": {"Subject": {"Data": "Bitwarden backup FAILED"},
                                            "Body": {"Text": {"Data": err[-4000:]}}}}))


if __name__ == "__main__":
    try:
        backup()
    except Exception as e:
        err = traceback.format_exc() + (getattr(e, "stderr", None) or "")
        print(err)
        try:
            notify(err)
        except Exception:
            traceback.print_exc()
        raise SystemExit(1)
