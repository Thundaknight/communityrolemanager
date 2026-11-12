"""Build step: download the swgoh-comlink Linux release, verify it, and unpack the program.

Used by the Dockerfile so the bot image carries Comlink and no second container is needed.
The checksum is the one GitHub lists for the release file; a mismatch fails the build.
"""
import hashlib
import io
import os
import sys
import tarfile
import urllib.request

version = os.environ["COMLINK_VERSION"]
expected = os.environ["COMLINK_SHA256"].lower()
url = (
    "https://github.com/swgoh-utils/swgoh-comlink/releases/download/"
    f"v{version}/swgoh-comlink-linux-{version}.tgz"
)
print(f"Downloading {url}")
data = urllib.request.urlopen(url, timeout=120).read()
actual = hashlib.sha256(data).hexdigest()
if actual != expected:
    sys.exit(f"Checksum mismatch for Comlink {version}: expected {expected}, got {actual}")

with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
    files = [m for m in archive.getmembers() if m.isfile()]
    if len(files) != 1:
        sys.exit(f"Expected one program in the archive, found: {[m.name for m in files]}")
    program = archive.extractfile(files[0]).read()

os.makedirs("/out", exist_ok=True)
with open("/out/swgoh-comlink", "wb") as fh:
    fh.write(program)
os.chmod("/out/swgoh-comlink", 0o755)
print(f"Comlink {version} unpacked ({len(program) // 1_000_000} MB)")
