"""HelixSR Manager: Decky backend.

Installs HelixSR (https://github.com/lonewolf0622/HelixSR) into Steam games the way its README describes:

  * direct: the game's FSR 3.1 DLL is renamed to *.original.dll and HelixSR's DLL takes its name (same files and
    marker as the official helixsr-install, so either tool can undo the other's install);
  * OptiScaler: HelixSR goes into a HelixSR folder next to OptiScaler.ini (as amd_fidelityfx_dx12.dll and
    amd_fidelityfx_upscaler_dx12.dll), and OptiScaler.ini is pointed at it. The previous values are remembered and
    put back on revert. Optionally the FSR 4 DLL OptiScaler used so far stays selectable next to HelixSR.

It also downloads the HelixSR release and runs its one-time setup (which builds NVIDIA's DLSS network into the DLL on
this device), and reads helixsr.log / OptiScaler.log to show whether HelixSR actually runs.

Runs as the Deck user (no root flag): every file it touches lives in the user's home or Steam libraries.
"""
import asyncio
import errno
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import struct
import subprocess
import time
import zipfile
from pathlib import Path

import decky

HOME = Path(decky.DECKY_USER_HOME)
SETTINGS_FILE = Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "settings.json"
RUNTIME_DIR = Path(decky.DECKY_PLUGIN_RUNTIME_DIR)
SETUP_LOG = Path(decky.DECKY_PLUGIN_LOG_DIR) / "helixsr-setup.log"
SETUP_DIR = RUNTIME_DIR / "setup"
SETUP_STATUS = SETUP_DIR / "status.json"   # tag, pid, start time: survives plugin restarts
SETUP_RC = SETUP_DIR / "exit-code"         # written by the wrapper shell when the setup ends
SETUP_WINE = SETUP_DIR / "wine"            # a `wine` for the setup when its Proton is on another Steam library
SETUP_TMP = SETUP_DIR / "tmp"              # TMPDIR for the setup, so its work folder can be watched
DOWNLOAD = {}                               # the download in progress (tag, zip path, expected size, phase)

RELEASES_API = "https://api.github.com/repos/lonewolf0622/HelixSR/releases?per_page=100"
# this plugin's own releases, for its update check (latest = newest non-prerelease, non-draft)
PLUGIN_RELEASES_API = "https://api.github.com/repos/PeroTuncay/DeckyHelixSRManager/releases/latest"
PLUGIN_UPDATE_TTL = 6 * 3600   # seconds between automatic checks (GitHub allows 60 unauthenticated calls per hour)
PLUGIN_UPDATE = {"checked": 0.0, "result": None}
RELEASES_CACHE = Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "releases.json"
LEGACY_TAG = "local"   # a release extracted straight into the base folder (plugin 0.1 layout)
SEPARATE_FILES = ("helixsr_weights.bin", "helixsr_kernels.pak")   # the network before 1.4.0

NAMES = ("amd_fidelityfx_upscaler_dx12.dll", "amd_fidelityfx_dx12.dll")
INSTALL_MARKER = "helixsr-install.json"        # the official installer's marker, kept compatible
OPTI_MARKER = "helixsr-decky-optiscaler.json"  # ours, inside the HelixSR folder made for OptiScaler (FSR-based)
# HelixSR 1.5+ is an NGX core (nvngx.dll) that OptiScaler's DLSS backend loads; it is installed exactly like the
# official helixsr-install.sh does it (same folder, marker and backup), so either tool can undo the other's install
DLL_FFX = "amd_fidelityfx_dx12.dll"   # HelixSR up to 1.4: an FSR 3.1 replacement
DLL_NGX = "nvngx.dll"                 # HelixSR 1.5+: a DLSS (NGX) replacement, OptiScaler only
NGX_MARKER = "helixsr-install.json"   # in the HelixSR folder next to OptiScaler.ini: {"helixsr", "previous"}
# DXVK_NVAPI_ALLOW_OTHER_DRIVERS: without it dxvk-nvapi doesn't initialize on an AMD GPU, and OptiScaler 0.10 (which
# asks the system's nvapi64.dll whether the GPU can do DLSS) never uses its DLSS backend: it falls back to FSR 2.1.2
NGX_LAUNCH_VARS = "PROTON_FORCE_NVAPI=1 DXVK_NVAPI_GPU_ARCH=AD100 DXVK_NVAPI_ALLOW_OTHER_DRIVERS=1"
# file or folder names that mean a game ships kernel/online anti-cheat: swapping its DLLs can get an account banned
ANTICHEAT = ("easyanticheat", "battleye", "beclient", "equ8", "faceit", "vanguard", "start_protected_game",
             "anticheatexpert", "xigncode", "nprotect", "gameguard")
GAMES_MARKER = "# --- games ---"       # helixsr-setup.sh 1.7+: everything after it is HelixSR's own game installer
BUILD_SCRIPT = ".helixsr-manager-build.sh"
DOWNLOAD_META = ".helixsr-manager-download.json"
OPTI_SUBDIR = "HelixSR"
FSR4_COPY_NAME = "amd_fidelityfx_upscaler_dx12.amd.dll"
EMBED_MAGIC = b"HXSRNET1"
SCAN_DEPTH = 10

# Steam tools that show up as "games" in the library
TOOL_NAME = re.compile(r"^(Proton|Steam Linux Runtime|Steamworks Common|SteamVR|Steam Audio)", re.I)

NETWORK_RESOLUTIONS = ["auto", "full",
                       "QSSM Min", "QSSM Eco", "QSSM Light", "QSSM Balanced", "QSSM High", "QSSM Ultra",
                       "PRSM Light", "PRSM Quality", "PRSM Balanced", "PRSM Performance", "PRSM Ultra",
                       "PRSM Extreme"]
SHARPENING_MODES = ["off", "game", "override"]       # up to 1.4: [Sharpening] Mode
SHARPENERS = ["off", "nvidia", "rcas"]                 # 1.8+: [Sharpening] Sharpener (NVIDIA's NIS or AMD's RCAS)
# a helixsr.ini holding nothing but these values is the same as none (the plugin removes such a file)
INI_DEFAULTS = {("modele", "enabled"): "true", ("sharpening", "sharpener"): "off", ("sharpening", "sharpness"): "0.5",
                ("upscaling", "int8"): "auto"}

# helixsr.log lines worth showing (taken from the strings HelixSR 1.4.1 logs)
LOG_HIGHLIGHTS = ("network running", "HelixSR ERROR", "NOT RUNNING", "summary:", "wave size:", "upscaler list:",
                  "create: max render", "forwarding", "output: network", "network files:")


# --- small helpers ---------------------------------------------------------------------------------------------------

def load_settings():
    try:
        return json.loads(SETTINGS_FILE.read_text())
    except (OSError, ValueError):
        return {}


def save_settings(s):
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.write_text(json.dumps(s, indent=1))


def base_dir():
    """Parent folder: every downloaded release gets its own subfolder named after its tag (v1.4.1, ...)."""
    return Path(load_settings().get("helix_dir") or HOME / "HelixSR")


def valid_tag(tag):
    return isinstance(tag, str) and (tag == LEGACY_TAG or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,40}", tag))


def version_dir(tag):
    if not valid_tag(tag):
        raise RuntimeError(f"Invalid release tag: {tag!r}")
    return base_dir() if tag == LEGACY_TAG else base_dir() / tag


RELEASE_DLL_DIR = "HelixSR-fsrfg"   # 2.0: the DLL (and its helixsr.ini) sit in this folder of the release
# 3.0+: the FSR drop-in is HLX FSR 4 (AMD's FSR 4 network on HelixSR's pipeline), HLX-FSR4/amd_fidelityfx_upscaler_dx12.dll.
# HelixSR/helixsr.dll next to it is HLX DLSS (HelixSR's DLSS network as an NGX DLL), HelixSR Scaler's DLSS upscaler; the
# plugin puts it into the game's own OptiScaler the way it did 1.5's nvngx.dll (NvngxPath, experimental).
HLX_DIR = "HLX-FSR4"
HLX_MARK = b"HLX FSR 4 ("        # in HLX FSR 4's DLL: "HLX FSR 4 (4.1.2)"
HLX_DATA_MAGIC = b"HLXFSR4D"     # the setup appends HLX FSR 4's shaders (built from AMD's file) behind this tag
HLX_LOG = "HLX_FSR.log"          # HLX FSR 4's log, next to its DLL
HLX_NAME = "HLX FSR 4"
HLX_DLSS_NAME = "HLX DLSS"
RELEASE_NGX_DLL = "HelixSR/helixsr.dll"
# 3.2.1+: HLX FSR 4 Full (AMD's full FSR 4 network), which HelixSR ships for HelixSR Scaler's list only. The plugin puts
# it into a game's own OptiScaler like HLX FSR 4. Up to 3.3.0 it runs on AMD's FSR SDK DLL, which it names
# (HLX_FULL_AMD) and the plugin copies from the release next to it (FSR4_COPY_NAME); from 3.4.0 it is one file.
HLX_FULL_MARK = b"HLX FSR 4: "   # its start-up log line, in its code ("full=" up to 3.3.0, "reuse=" from 3.4.0)
HLX_FULL_AMD = b"amd_fidelityfx_upscaler_dx12.amd.dll"
HLX_FULL_MAGIC = b"HLXFULL2"          # its data, at the same place as HLX_DATA_MAGIC
HLX_FULL_NAME = "HLX FSR 4 Full"
HLX_FULL_LOG = "hlx_fsr4.log"
HLX_FULL_INI = "hlx_fsr4.ini"
RELEASE_FULL_DIR = "helixsr-scaler/OptiScaler/custom/HLX FSR 4 Full/ffx"
RELEASE_SDK_DLL = "helixsr-scaler/OptiScaler/" + "amd_fidelityfx_upscaler_dx12.amd.dll"


def release_dll(d):
    """The DLL a release puts into games: nvngx.dll (1.5-1.6), amd_fidelityfx_dx12.dll (up to 1.4, 1.7-1.9),
    HelixSR-fsrfg/amd_fidelityfx_dx12.dll (2.0) or HLX-FSR4/amd_fidelityfx_upscaler_dx12.dll (3.0+), or None."""
    for p in (Path(d) / HLX_DIR / NAMES[0], Path(d) / DLL_NGX, Path(d) / DLL_FFX, Path(d) / RELEASE_DLL_DIR / DLL_FFX):
        if p.exists() and is_helixsr(p):
            return p
    return None


def release_version(d):
    """HelixSR's version of a release folder. HLX FSR 4 names only its own version (4.1.2); HelixSR's is in
    HelixSR/helixsr.dll next to it."""
    dll = release_dll(d)
    if dll and is_hlx(dll):
        return helix_version(Path(d) / RELEASE_NGX_DLL)
    return helix_version(dll) if dll else None


def release_ngx_dll(d):
    """3.0+: HLX DLSS (HelixSR/helixsr.dll) in a release that has HLX FSR 4, or None."""
    p = Path(d) / RELEASE_NGX_DLL
    return p if (Path(d) / HLX_DIR).is_dir() and p.exists() and is_helixsr(p) else None


def release_full_dll(d):
    """3.2.1+: HLX FSR 4 Full's DLL in a release, with its data (and up to 3.3.0 AMD's FSR SDK DLL it runs on), or
    None."""
    p = Path(d) / RELEASE_FULL_DIR / NAMES[0]
    ok = is_hlx_full(p) and hlx_built(p) and (not full_needs_amd(p) or (Path(d) / RELEASE_SDK_DLL).is_file())
    return p if ok else None


BRIDGE = "setup/helixsr_bridge.py"   # HelixSR Desktop's backend: installs HelixSR Scaler into a game (JSON CLI)
SCALER_PKG = "helixsr-scaler"         # HelixSR Scaler (OptiScaler with HelixSR) in a 3.x release
SCALER_FILES = "HelixSR-Scaler.files"  # what HelixSR Scaler put into a game (its record, next to OptiScaler.ini)
SCALER_OWN = ("optiscaler", "helixsr", "helixsr-fsrfg", "helixsr-scaler-backup")   # its folders next to that record


def release_scaler(d):
    """3.0+: the release can put HelixSR Scaler into a game through HelixSR's own bridge (it needs HLX DLSS built)."""
    d = Path(d)
    return (d / BRIDGE).is_file() and (d / SCALER_PKG / "OptiScaler.dll").is_file() and release_ngx_dll(d) is not None


def release_ini(d):
    """The helixsr.ini a release ships: next to its DLL (HelixSR-fsrfg from 2.0; HelixSR/, for HLX DLSS, from 3.0),
    else in its top folder. HLX FSR 4 has none."""
    dll = release_ngx_dll(d) or release_dll(d)
    if dll and (dll.parent / "helixsr.ini").exists():
        return dll.parent / "helixsr.ini"
    return Path(d) / "helixsr.ini"


def dlss_download(release):
    """Where HelixSR's setup gets NVIDIA's DLSS DLL from, and its SHA256, read from the release's helixsr_setup.py
    (the same file from NVIDIA's GitHub, checked the same way). None if the release doesn't name it."""
    try:
        text = (Path(release) / "setup" / "helixsr_setup.py").read_text(errors="replace")
    except OSError:
        return None
    url = re.search(r"^DLSS_URL\s*=\s*'(https://[^']+)'", text, re.M)
    sha = re.search(r"^DLSS_SHA256\s*=\s*'([0-9a-f]{64})'", text, re.M)
    if not (url and sha) or not url.group(1).startswith("https://raw.githubusercontent.com/NVIDIA/"):
        return None
    return url.group(1), sha.group(1)


def hlx_amd_download(release):
    """3.0+: whether building HLX FSR 4 downloads AMD's driver package (~420 MB). From 3.2.0 the release ships HLX FSR 4
    built and AMD's FSR SDK upscaler DLL, which the setup rebuilds from instead (its SHA256 is SDK_SHA256 in the
    release's amd.py, checked the same way here)."""
    d = Path(release)
    try:
        text = (d / "setup" / "hlxfsr4" / "hlx" / "amd.py").read_text(errors="replace")
    except OSError:
        return False
    sha = re.search(r"^SDK_SHA256\s*=\s*'([0-9a-f]{64})'", text, re.M)
    for p in (d / "helixsr-scaler" / "OptiScaler" / FSR4_COPY_NAME, d / HLX_DIR / FSR4_COPY_NAME):
        if sha and p.is_file() and cached_sha256(p) == sha.group(1):
            return False
    return True


_SHA_CACHE = {}


def cached_sha256(p):
    """sha256_file, kept per path while size and mtime stay (the panel lists releases often; AMD's DLL is ~58 MB)."""
    s = p.stat()
    key = (str(p), s.st_size, s.st_mtime_ns)
    if key not in _SHA_CACHE:
        _SHA_CACHE[key] = sha256_file(p)
    return _SHA_CACHE[key]


def dll_kind(dll):
    return "ngx" if Path(dll).name.lower() == DLL_NGX else "ffx"


def local_versions():
    """Downloaded releases: [{tag, dir, version, kind, built, setup_script}], newest first."""
    out = []
    candidates = [(LEGACY_TAG, base_dir())]
    try:
        candidates += [(d.name, d) for d in base_dir().iterdir() if d.is_dir() and valid_tag(d.name)]
    except OSError:
        pass
    upstream = {r["tag"]: r for r in cached_releases()}
    for tag, d in candidates:
        dll = release_dll(d)
        if dll:
            meta = read_json(d / DOWNLOAD_META) or {}
            now = upstream.get(tag, {}).get("sha256")
            version = release_version(d) or (tag.lstrip("v") if tag != LEGACY_TAG else None)   # 1.2.0 has none inside
            out.append({"tag": tag, "dir": str(d), "version": version, "kind": dll_kind(dll),
                        "upscaler": upscaler_name(dll),
                        "built": has_network(dll), "setup_script": (d / "helixsr-setup.sh").exists(),
                        # 3.0+: HLX DLSS built (the setup builds it before HLX FSR 4, so it can be ready alone)
                        "dlss_built": bool(release_ngx_dll(d)) and has_network(release_ngx_dll(d)),
                        # 3.2.1+: HLX FSR 4 Full comes with it (for OptiScaler)
                        "full": bool(upscaler_name(dll)) and release_full_dll(d) is not None,
                        # 3.0+: HelixSR Scaler can go into games without OptiScaler (through HelixSR's bridge)
                        "scaler": release_scaler(d),
                        # 3.0-3.1: building HLX FSR 4 downloads AMD's driver package (3.2.0+ ships it built)
                        "amd_download": bool(upscaler_name(dll)) and hlx_amd_download(d),
                        "verified": bool(meta.get("verified")),
                        # the zip on GitHub is no longer the one downloaded (re-uploaded under the same version)
                        "replaced_upstream": bool(now and meta.get("sha256") and now != meta["sha256"])})
    out.sort(key=lambda v: version_key(v["version"] or v["tag"]), reverse=True)
    return out


def version_key(v):
    return tuple(int(x) for x in re.findall(r"\d+", v or "")[:4])


def active_tag():
    """The release games get. Chosen in the UI; defaults to the newest built (else newest downloaded) release."""
    tag = load_settings().get("active")
    if tag and valid_tag(tag):
        return tag
    local = local_versions()
    built = [v for v in local if v["built"]]
    return (built or local or [{"tag": None}])[0]["tag"]


def active_dir():
    tag = active_tag()
    if not tag:
        raise RuntimeError("No HelixSR release selected. Pick one and download it first.")
    return version_dir(tag)


def clean_env():
    """Environment for child processes: Decky's bundled Python sets LD_LIBRARY_PATH to its own libraries, which breaks
    system tools such as curl and Proton's wine."""
    env = dict(os.environ)
    orig = env.pop("LD_LIBRARY_PATH_ORIG", None)
    # PyInstaller's own variables (PYTHONHOME, PYTHONPATH, anything pointing into its _MEI folder) would make the
    # setup's Python load Decky's bundled standard library instead of its own
    for k in list(env):
        if k in ("PYTHONHOME", "PYTHONPATH", "LD_LIBRARY_PATH") or k.startswith(("_MEI", "_PYI")) or "_MEI" in env[k]:
            env.pop(k)
    if orig:
        env["LD_LIBRARY_PATH"] = orig
    env["HOME"] = str(HOME)
    env["USER"] = decky.DECKY_USER
    env["XDG_DATA_HOME"] = str(HOME / ".local/share")
    env["PATH"] = env.get("PATH", "") + ":/usr/local/bin:/usr/bin:/bin"
    return env


def is_helixsr(path):
    """HelixSR's DLL, or HLX FSR 4's (HelixSR's FSR drop-in from 3.0 on) or HLX FSR 4 Full's."""
    # "HelixSR 1.4.1" from 1.3 on; 1.2.0 only names itself "HelixSR (3.1.5)" (its FSR interface version)
    try:
        with open(path, "rb") as f:
            head = f.read(4 << 20)
        return re.search(rb"HelixSR (\d+\.\d+\.\d+|\(3\.1\.\d+\))", head) is not None or HLX_MARK in head or \
            HLX_FULL_MARK in head
    except OSError:
        return False


def is_hlx(path):
    """HLX FSR 4 or HLX FSR 4 Full: an FSR upscaler DLL without helixsr.ini that names no HelixSR version."""
    try:
        with open(path, "rb") as f:
            head = f.read(4 << 20)
        return HLX_MARK in head or HLX_FULL_MARK in head
    except OSError:
        return False


def is_hlx_full(path):
    try:
        with open(path, "rb") as f:
            head = f.read(4 << 20)
        return HLX_FULL_MARK in head and HLX_MARK not in head
    except OSError:
        return False


def full_needs_amd(path):
    """HLX FSR 4 Full up to 3.3.0 runs on AMD's FSR SDK DLL next to it; from 3.4.0 it is one file and names none."""
    try:
        with open(path, "rb") as f:
            return HLX_FULL_AMD in f.read(4 << 20)
    except OSError:
        return False


def hlx_built(path):
    """HLX FSR 4's DLL carries its shaders: the setup builds them from AMD's FSR 4 driver file and appends them."""
    try:
        with open(path, "rb") as f:
            f.seek(-24, os.SEEK_END)
            return f.read(8) in (HLX_DATA_MAGIC, HLX_FULL_MAGIC)
    except OSError:
        return False


def helix_version(path):
    """HelixSR's version in its DLL. HLX FSR 4's DLL doesn't name it: for an install, the marker next to it does."""
    try:
        with open(path, "rb") as f:
            head = f.read(4 << 20)
    except OSError:
        return None
    m = re.search(rb"\x00HelixSR (\d+\.\d+\.\d+)\x00", head)
    if m:
        return m.group(1).decode()
    if HLX_MARK in head or HLX_FULL_MARK in head:
        for name in (INSTALL_MARKER, OPTI_MARKER):
            v = (read_json(Path(path).parent / name) or {}).get("helixsr")
            if isinstance(v, str) and re.fullmatch(r"\d+\.\d+\.\d+", v):
                return v
    return None


def upscaler_name(path):
    """What a HelixSR DLL is, for the panel: "HLX FSR 4", "HLX DLSS" (3.0+'s NGX DLL, as nvngx.dll in an install) or
    None (HelixSR's own network up to 2.0)."""
    if not path:
        return None
    if is_hlx(path):
        return HLX_FULL_NAME if is_hlx_full(path) else HLX_NAME
    if Path(path).name.lower() in (DLL_NGX, "helixsr.dll") and version_key(helix_version(path)) >= (3,):
        return HLX_DLSS_NAME
    return None


def has_network(path):
    """True when the setup appended the network to the DLL (or left it as separate files next to it); for HLX FSR 4,
    when the setup appended its shaders."""
    if is_hlx(path):
        return hlx_built(path)
    if has_embedded_network(path):
        return True
    return all((Path(path).parent / n).exists() for n in SEPARATE_FILES)


def original_of(target):
    return target.with_name(target.stem + ".original.dll")


def win_path(p):
    """Linux path -> the Windows path a Proton game sees (Z: is the Linux root)."""
    return "Z:" + os.path.realpath(p).replace("/", "\\")


def linux_path(value, base):
    """OptiScaler.ini path value -> Linux path (Z:\\... absolute, otherwise relative to the game folder)."""
    v = value.strip().strip('"')
    if not v or v.lower() == "auto":
        return None
    if re.match(r"^[zZ]:[\\/]", v):
        return Path("/" + v[3:].replace("\\", "/"))
    if re.match(r"^[a-zA-Z]:", v):
        return None   # another Wine drive: can't map it reliably
    return Path(base) / v.replace("\\", "/")


def file_info(p):
    try:
        st = p.stat()
        return {"path": str(p), "size": st.st_size, "mtime": st.st_mtime}
    except OSError:
        return None


# --- ini editing that keeps the file's own formatting -----------------------------------------------------------------

def ini_get(text, section, key):
    cur = None
    for line in text.splitlines():
        m = re.match(r"^\s*\[(.+?)\]\s*$", line)
        if m:
            cur = m.group(1).strip().lower()
            continue
        if cur == section.lower():
            m = re.match(r"^\s*([^;#=\s][^=]*?)\s*=\s*(.*?)\s*$", line)
            if m and m.group(1).lower() == key.lower():
                return m.group(2)
    return None


def ini_set(text, section, key, value):
    """Sets section/key to value (value None removes the key). Returns the new text."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.splitlines()
    cur, sec_start, sec_end, found = None, None, None, False
    out = []
    for i, line in enumerate(lines):
        m = re.match(r"^\s*\[(.+?)\]\s*$", line)
        if m:
            if cur == section.lower():
                sec_end = len(out)
            cur = m.group(1).strip().lower()
            if cur == section.lower():
                sec_start = len(out) + 1
            out.append(line)
            continue
        if cur == section.lower():
            m = re.match(r"^(\s*)([^;#=\s][^=]*?)(\s*=\s*)(.*?)(\s*)$", line)
            if m and m.group(2).lower() == key.lower():
                found = True
                if value is not None:
                    out.append(f"{m.group(1)}{m.group(2)}{m.group(3)}{value}")
                continue
        out.append(line)
    if cur == section.lower():
        sec_end = len(out)
    if not found and value is not None:
        if sec_start is None:
            out += ["", f"[{section}]", f"{key}={value}"]
        else:
            # after the section's last non-empty line
            pos = sec_end
            while pos > sec_start and not out[pos - 1].strip():
                pos -= 1
            out.insert(pos, f"{key}={value}")
    return nl.join(out) + nl


def read_text(p):
    with open(p, "r", encoding="utf-8", errors="replace", newline="") as f:
        return f.read()


def write_text(p, text):
    tmp = Path(str(p) + ".tmp")
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        f.write(text)
    os.replace(tmp, p)


# --- Steam libraries and games ----------------------------------------------------------------------------------------

def steam_roots():
    return [HOME / ".local/share/Steam", HOME / ".steam/steam", HOME / ".steam/root",
            HOME / ".var/app/com.valvesoftware.Steam/.local/share/Steam"]


def steamapps_dirs():
    out, seen = [], set()
    for root in steam_roots():
        paths = [root]
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.exists():
            text = vdf.read_text(errors="replace")
            paths += [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', text)]
        for p in paths:
            sa = p / "steamapps"
            try:
                key = sa.resolve()
            except OSError:
                continue
            if sa.is_dir() and key not in seen:
                seen.add(key)
                out.append(sa)
    return out


def acf_field(text, name):
    m = re.search(rf'"{name}"\s+"([^"]*)"', text)
    return m.group(1) if m else None


def installed_games():
    games = {}
    for sa in steamapps_dirs():
        for acf in sa.glob("appmanifest_*.acf"):
            try:
                text = acf.read_text(errors="replace")
            except OSError:
                continue
            appid, name, installdir = acf_field(text, "appid"), acf_field(text, "name"), acf_field(text, "installdir")
            if not (appid and name and installdir) or TOOL_NAME.match(name):
                continue
            folder = sa / "common" / installdir
            if folder.is_dir():
                state = acf_field(text, "StateFlags")
                games[appid] = {"appid": appid, "name": name, "path": str(folder), "steamapps": str(sa),
                                "state": int(state) if state and state.isdigit() else None}
    return games


# --- games from other stores (non-Steam) ------------------------------------------------------------------------------
# Only folders a store or the user named as a game's install folder are read, never whole drives, so the list stays as
# fast as Steam's. Each such folder also becomes an allowed root for file changes (game_roots), one game at a time.

UNIFIDECK_MAP = HOME / ".local/share/unifideck/games.map"   # Unifideck: "store:id=<exe>\t<work dir>\t<shortcut appid>",
UNIFIDECK_REGISTRY = UNIFIDECK_MAP.with_name("shortcuts_registry.json")  # older: "store:id|<exe>|<work dir>" + this
HEROIC_DIRS = [HOME / ".config/heroic", HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic"]   # native, Flatpak
HEROIC_FILES = [("gog_store/installed.json", "GOG"), ("nile_config/nile/installed.json", "Amazon"),
                ("nile_config/installed.json", "Amazon"), ("legendaryConfig/legendary/installed.json", "Epic")]
LEGENDARY_FILES = [HOME / ".config/legendary/installed.json",
                   HOME / ".var/app/com.heroicgameslauncher.hgl/config/legendary/installed.json"]
LUTRIS = [  # (game configs, database), native and Flatpak
    (HOME / ".config/lutris/games", HOME / ".local/share/lutris/pga.db"),
    (HOME / ".local/share/lutris/games", HOME / ".local/share/lutris/pga.db"),
    (HOME / ".var/app/net.lutris.Lutris/config/lutris/games", HOME / ".var/app/net.lutris.Lutris/data/lutris/pga.db"),
    (HOME / ".var/app/net.lutris.Lutris/data/lutris/games", HOME / ".var/app/net.lutris.Lutris/data/lutris/pga.db"),
]
# size caps for what's read from other programs, so a broken or huge file can't stall the game list
MAX_VDF, MAX_JSON, MAX_YML, MAX_MAP, MAX_DB = 8 << 20, 16 << 20, 128 << 10, 4 << 20, 256 << 20


def read_capped(path, limit):
    """A file's bytes, or None if it's missing, unreadable or larger than limit."""
    try:
        p = Path(path)
        if not p.is_file() or p.stat().st_size > limit:
            return None
        return p.read_bytes()
    except OSError:
        return None


def read_json_capped(path):
    data = read_capped(path, MAX_JSON)
    try:
        return json.loads(data) if data else None
    except ValueError:
        return None


def read_binary_vdf(data):
    """Steam's binary KeyValues (shortcuts.vdf): 0x00 nested map, 0x01 string, 0x02 int32, 0x08 end of map."""
    pos = 0

    def cstr():
        nonlocal pos
        end = data.index(b"\0", pos)
        s = data[pos:end].decode("utf-8", "replace")
        pos = end + 1
        return s

    def node():
        nonlocal pos
        out = {}
        while pos < len(data):
            t = data[pos]
            pos += 1
            if t == 0x08:
                return out
            key = cstr()
            if t == 0x00:
                out[key] = node()
            elif t == 0x01:
                out[key] = cstr()
            elif t == 0x02:
                out[key] = struct.unpack_from("<i", data, pos)[0]
                pos += 4
            elif t == 0x07:
                out[key] = struct.unpack_from("<Q", data, pos)[0]
                pos += 8
            else:
                raise ValueError(f"unknown KeyValues type {t}")
        return out

    return node()


def steam_shortcuts():
    """Non-Steam shortcuts of every Steam user on the device: appid (unsigned), name, exe, start dir, last played."""
    out, seen = [], set()
    for sroot in steam_roots():
        for f in sroot.glob("userdata/*/config/shortcuts.vdf"):
            try:
                key = f.resolve()
                if key in seen:
                    continue
                seen.add(key)
                raw = read_capped(f, MAX_VDF)
                if raw is None:
                    continue
                data = read_binary_vdf(raw)
            except (OSError, ValueError, struct.error, IndexError):
                continue
            for s in (data.get("shortcuts") or {}).values():
                if not isinstance(s, dict):
                    continue
                low = {k.lower(): v for k, v in s.items()}
                out.append({"appid": int(low.get("appid") or 0) & 0xFFFFFFFF, "name": str(low.get("appname") or ""),
                            "exe": str(low.get("exe") or "").strip().strip('"'),
                            "startdir": str(low.get("startdir") or "").strip().strip('"'),
                            "launch": str(low.get("launchoptions") or ""),
                            "last_played": int(low.get("lastplaytime") or 0) or None})
    return out


def unifideck_registry():
    """Older Unifideck versions keep the shortcut appid per game in shortcuts_registry.json, not in games.map."""
    raw = read_capped(UNIFIDECK_REGISTRY, MAX_JSON)
    try:
        data = json.loads(raw) if raw is not None else {}
    except ValueError:
        return {}
    out = {}
    for key, v in (data.items() if isinstance(data, dict) else []):
        if isinstance(v, dict) and isinstance(v.get("appid"), int):
            out[key] = v["appid"]
    return out


def unifideck_games(shortcuts):
    """Installed games from Unifideck's games.map (GOG, Epic, Amazon, Ubisoft, …), named after their Steam shortcut.
    Two formats exist: "store:id=<exe>\t<work dir>\t<signed appid>" and the older "store:id|<exe>|<work dir>" (appid in
    shortcuts_registry.json). Cloud-streaming entries ("…|xcloud|<url>") have no folder and are skipped."""
    raw = read_capped(UNIFIDECK_MAP, MAX_MAP)
    if raw is None:
        return []
    lines = raw.decode("utf-8", "replace").splitlines()
    by_appid = {s["appid"]: s for s in shortcuts}
    registry = None
    out = []
    for line in lines:
        eq, bar = line.find("="), line.find("|")
        if bar > 0 and (eq < 0 or bar < eq):
            sep = "|"
        elif eq > 0:
            sep = "="
        else:
            continue
        key, rest = line.split(sep, 1)
        parts = rest.split("\t" if sep == "=" else "|")
        exe = parts[0].strip()
        if not exe.startswith("/"):   # e.g. "xcloud": streamed, nothing on disk
            continue
        folder = os.path.normpath(parts[1].strip() if len(parts) > 1 and parts[1].strip() else os.path.dirname(exe))
        appid = None
        if sep == "=":
            try:
                appid = int(parts[2]) & 0xFFFFFFFF if len(parts) > 2 and parts[2].strip() else None
            except ValueError:
                pass
        else:
            registry = unifideck_registry() if registry is None else registry
            appid = registry[key.strip()] & 0xFFFFFFFF if key.strip() in registry else None
        if not folder or not os.path.isdir(folder):
            continue
        sc = by_appid.get(appid) if appid else None
        out.append({"appid": f"unifideck:{key.strip()}", "name": (sc or {}).get("name") or Path(folder).name,
                    "path": folder, "source": "unifideck", "shortcut_appid": appid,
                    "last_played": (sc or {}).get("last_played")})
    return out


def exe_names(folder):
    try:
        with os.scandir(folder) as it:
            return [e.name for e in it if e.is_file() and e.name.lower().endswith(".exe")]
    except OSError:
        return []


def has_exe(folder):
    return bool(exe_names(folder))


# Store clients: a shortcut that starts one of these runs the client (or a game through it), so the exe's folder is the
# client's, not a game's
LAUNCHER_EXES = {"battle.net.exe", "battle.net launcher.exe", "eadesktop.exe", "ealauncher.exe", "origin.exe",
                 "upc.exe", "ubisoftconnect.exe", "uplay.exe", "epicgameslauncher.exe", "galaxyclient.exe",
                 "amazon games.exe", "amazon games ui.exe", "itch.exe", "playnite.desktopapp.exe",
                 "playnite.fullscreenapp.exe", "rockstarservice.exe"}
# Launch options or exe of a shortcut that starts a Windows game through a launcher (worth the "Add game folder" note);
# other shortcuts (apps, emulators, streaming) aren't mentioned
# (NonSteamLaunchers games start a store client with arguments: covered by LAUNCHER_EXES)
GAME_LAUNCH_HINTS = ("heroic://", "lutris:rungame", "legendary launch", "nile launch", "gogdl", "bottles-cli run")


def shortcut_games(shortcuts, unresolved=None):
    """Non-Steam shortcuts that start a Windows game: their exe directly, or a start folder holding an .exe (e.g. "Add
    a non-Steam game"). Shortcuts that start a store client (Battle.net, EA, Ubisoft, …) or go through a launcher
    (Heroic, Lutris, …) can't name the game's folder; those that start a game go into unresolved, so the panel can
    suggest "Add game folder". Unifideck's shortcuts are left to its own source; apps and emulators are ignored."""
    out = []
    for s in shortcuts:
        exe, start, launch = s["exe"], s["startdir"], s.get("launch", "")
        client = os.path.basename(exe).lower() in LAUNCHER_EXES
        if exe.lower().endswith(".exe") and os.path.isfile(exe) and not client:
            folder = start if start and os.path.isdir(start) else os.path.dirname(exe)
        elif not client and start and (exes := exe_names(start)) and not any(e.lower() in LAUNCHER_EXES for e in exes):
            folder = start
        else:
            text = f"{exe} {launch}".lower()
            # a client started with arguments after %command% starts a game through it (e.g. Battle.net --exec=…)
            via_client = client and launch.split("%command%", 1)[-1].strip() != "" and "%command%" in launch
            if unresolved is not None and s["name"] and exe and "unifideck" not in text and \
                    (via_client or any(h in text for h in GAME_LAUNCH_HINTS) and not client):
                unresolved.append(s["name"])
            continue
        folder = os.path.normpath(folder)
        out.append({"appid": f"shortcut:{s['appid']}", "name": s["name"] or Path(folder).name, "path": folder,
                    "source": "shortcut", "shortcut_appid": s["appid"], "last_played": s["last_played"]})
    return out


def store_game(source, store, folder, title):
    folder = os.path.normpath(str(folder))
    return {"appid": f"{source}:" + hashlib.sha1(os.path.realpath(folder).encode()).hexdigest()[:12],
            "name": str(title or Path(folder).name), "path": folder, "source": source, "store": store}


def heroic_games():
    """Games installed through Heroic (GOG, Amazon, Epic), native or Flatpak: its installed.json files."""
    out = []
    for base in HEROIC_DIRS:
        for rel, store in HEROIC_FILES:
            data = read_json_capped(base / rel)
            items = data.get("installed", data) if isinstance(data, dict) else data
            if isinstance(items, dict):
                items = list(items.values())
            for g in items if isinstance(items, list) else []:
                if not isinstance(g, dict):
                    continue
                folder = g.get("install_path") or g.get("installPath")
                if isinstance(folder, str) and folder and os.path.isdir(folder):
                    out.append(store_game("heroic", store, folder, g.get("title") or g.get("appName")))
    return out


def legendary_games():
    """Epic games installed with the standalone Legendary (native or Flatpak)."""
    out = []
    for f in LEGENDARY_FILES:
        data = read_json_capped(f)
        for g in data.values() if isinstance(data, dict) else []:
            folder = g.get("install_path") if isinstance(g, dict) else None
            if isinstance(folder, str) and folder and os.path.isdir(folder):
                out.append(store_game("legendary", "Epic", folder, g.get("title")))
    return out


def lutris_installed(db):
    """{config name: (name, directory)} of installed Wine games in a Lutris database, read-only; None if unreadable
    (or no sqlite3 in this Python)."""
    if read_capped_size(db) is None:
        return None
    try:
        import sqlite3
        con = sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.2)
        try:
            con.execute("PRAGMA query_only = ON")
            cols = {r[1] for r in con.execute("PRAGMA table_info(games)")}
            if not {"name", "directory", "configpath", "installed", "runner"} <= cols:
                return None
            rows = con.execute("SELECT name, directory, configpath FROM games WHERE installed = 1 AND runner = 'wine' "
                               "AND configpath IS NOT NULL LIMIT 10000").fetchall()
        finally:
            con.close()
    except Exception:
        return None
    return {str(c): (n, d) for n, d, c in rows if isinstance(c, str) and c and "/" not in c}


def read_capped_size(path):
    try:
        p = Path(path)
        return p.stat().st_size if p.is_file() and p.stat().st_size <= MAX_DB else None
    except OSError:
        return None


def lutris_games():
    """Wine games installed through Lutris (native or Flatpak): the game configs' exe, filtered by its database."""
    out, dbs = [], {}
    for configs, db in LUTRIS:
        if db not in dbs:
            dbs[db] = lutris_installed(db)
        installed = dbs[db]
        try:
            ymls = list(configs.glob("*.yml"))
        except OSError:
            continue
        for y in ymls:
            if installed is not None and y.stem not in installed:
                continue
            text = (read_capped(y, MAX_YML) or b"").decode("utf-8", "replace")
            field = lambda k: (re.search(r"(?m)^\s*%s:\s*['\"]?(.+?)['\"]?\s*$" % k, text) or [None, ""])[1]
            name, directory = (installed or {}).get(y.stem, (None, ""))
            exe = field("exe")
            if not exe.lower().endswith(".exe"):
                continue
            bases = [""] if os.path.isabs(exe) else [directory, field("working_dir"), field("prefix")]
            for b in bases:
                p = Path(os.path.expanduser(os.path.join(b, exe))) if b or os.path.isabs(exe) else None
                if p and p.is_absolute() and p.is_file():
                    out.append(store_game("lutris", "Lutris", p.parent, name or field("name") or y.stem))
                    break
    return out


def custom_game_id(folder):
    return "folder:" + hashlib.sha1(os.path.realpath(folder).encode()).hexdigest()[:12]


def custom_games():
    """Game folders the user added in the panel ("Add game folder")."""
    return [{"appid": custom_game_id(p), "name": Path(p).name, "path": p, "source": "folder"}
            for p in load_settings().get("custom_games", []) if os.path.isdir(p)]


# Other stores are opt-in (panel section "Other Stores"): nothing of a store is read, listed or allowed for changes until
# its switch is on. Added folders ("Add game folder") need no switch: adding one is the opt-in.
STORES = [  # (id, label, what it covers)
    ("unifideck", "Unifideck", "GOG, Epic, Amazon, Ubisoft and more, installed through the Unifideck plugin"),
    ("heroic", "Heroic Games Launcher", "GOG, Epic and Amazon games installed through Heroic"),
    ("legendary", "Legendary", "Epic games installed with the Legendary command-line client"),
    ("lutris", "Lutris", "Windows games installed through Lutris"),
    ("shortcuts", "Non-Steam games in Steam", "Games added with Steam's \"Add a non-Steam game\""),
]


def enabled_stores():
    on = load_settings().get("stores", {})
    return {sid for sid, _, _ in STORES if on.get(sid)}


def store_found(sid):
    """Whether a store's files exist on this device (cheap: no game folders are opened)."""
    if sid == "unifideck":
        return UNIFIDECK_MAP.is_file()
    if sid == "heroic":
        return any((b / rel).is_file() for b in HEROIC_DIRS for rel, _ in HEROIC_FILES)
    if sid == "legendary":
        return any(f.is_file() for f in LEGENDARY_FILES)
    if sid == "lutris":
        return any(c.is_dir() or db.is_file() for c, db in LUTRIS)
    if sid == "shortcuts":
        return any(any(r.glob("userdata/*/config/shortcuts.vdf")) for r in steam_roots())
    return False


def store_games(sid, shortcuts, unresolved=None):
    if sid == "unifideck":
        return unifideck_games(shortcuts)
    if sid == "heroic":
        return heroic_games()
    if sid == "legendary":
        return legendary_games()
    if sid == "lutris":
        return lutris_games()
    if sid == "shortcuts":
        return shortcut_games(shortcuts, unresolved)
    return []


def all_games(notes=None):
    """Steam games plus games from the stores switched on, plus added folders, by id. A folder listed twice keeps its
    first source (Steam, Unifideck, Heroic, Legendary, Lutris, a shortcut, an added folder). With a list for notes, the
    names of Steam shortcuts whose game folder couldn't be found (and that no other source listed) are added to it."""
    games = {k: {**g, "source": "steam"} for k, g in installed_games().items()}
    seen = {os.path.realpath(g["path"]) for g in games.values()}
    on = enabled_stores()
    shortcuts = steam_shortcuts() if on & {"unifideck", "shortcuts"} else []   # Unifideck: names from its shortcuts
    unresolved = []
    found = [g for sid, _, _ in STORES if sid in on for g in store_games(sid, shortcuts, unresolved)]
    for g in [*found, *custom_games()]:
        rp = os.path.realpath(g["path"])
        if rp in seen or not safe_game_folder(rp):
            continue
        seen.add(rp)
        games[g["appid"]] = g
    if notes is not None:
        names = {g["name"].strip().lower() for g in games.values()}
        notes.extend(n for n in unresolved if n.strip().lower() not in names)
    return games


def safe_game_folder(folder):
    """A folder that can be a single game's folder: not /, not a home folder, not a whole Steam library or drive."""
    rp = os.path.realpath(folder)
    parts = Path(rp).parts
    if len(parts) < 3 or rp == os.path.realpath(HOME) or rp in game_roots_steam():
        return False
    if rp.startswith("/run/media/") and len(parts) <= 5:   # /run/media/<user>/<drive>: a whole SD card or drive
        return False
    return True


def game_roots_steam():
    return [str((sa / "common").resolve()) for sa in steamapps_dirs()]


def game_roots():
    """Folders whose files the plugin may change: Steam libraries' common folders plus each non-Steam game's folder."""
    return game_roots_steam() + [os.path.realpath(g["path"]) for g in all_games().values() if g["source"] != "steam"]


def steam_appid(game):
    """The Steam app id for Steam-only lookups (running process env, localconfig, downloads), None for other stores."""
    return game["appid"] if game.get("source", "steam") == "steam" else None


def game_last_played(game):
    return last_played(game["appid"]) if steam_appid(game) else game.get("last_played")


def inside_library(p):
    rp = os.path.realpath(p)
    return any(rp.startswith(r + os.sep) for r in game_roots())


def game_folder_ok(p):
    """A folder HelixSR Scaler may be installed into: one inside a Steam library's common folder or inside a listed
    game's folder, or a listed game's own folder (other stores' games have no library around them)."""
    rp = os.path.realpath(p)
    steam = game_roots_steam()
    return any(rp.startswith(r + os.sep) or (rp == r and r not in steam and safe_game_folder(rp))
               for r in game_roots())


# Upscalers a game ships that OptiScaler can take as input: such a game (without FSR 3.1) gets HelixSR once OptiScaler
# is in it (e.g. from Decky Framegen), so the list shows it with that hint instead of hiding it.
INPUT_DLLS = {"nvngx_dlss.dll": "DLSS", "libxess.dll": "XeSS", "ffx_fsr2_api_dx12_x64.dll": "FSR 2",
              "ffx_fsr2_api_x64.dll": "FSR 2"}


def scan_folder(folder, anticheat=None, dlss_installs=None, inputs=None):
    """FSR DLLs and OptiScaler.ini folders under a game folder. Our own HelixSR folders for OptiScaler are skipped.
    With a list for anticheat, the paths of anti-cheat files/folders found on the way are added to it; with a list for
    dlss_installs, folders where HelixSR's own setup installed its experimental DLSS route (1.8.1+); with a dict for
    inputs, the upscalers the game ships (INPUT_DLLS: "DLSS" -> the first folder it's in)."""
    dlls, opti = [], []

    def walk(d, depth):
        try:
            entries = list(os.scandir(d))
        except OSError:
            return
        names = {e.name.lower() for e in entries}
        if OPTI_MARKER.lower() in names:
            return
        if "optiscaler.ini" in names:
            opti.append(Path(d))
        # HelixSR Scaler's own folders (its FSR DLLs, HelixSR, the game's files it replaced) aren't the game's
        skip = SCALER_OWN if SCALER_FILES.lower() in names else ()
        if dlss_installs is not None and "nvngx.dll" in names and \
                (read_json(Path(d) / OPTI_SUBDIR / NGX_MARKER) or {}).get("route") == "dlss":
            dlss_installs.append(Path(d))
        for e in entries:
            low = e.name.lower()
            if anticheat is not None and len(anticheat) < 5 and any(a in low for a in ANTICHEAT):
                anticheat.append(os.path.relpath(e.path, folder))
            if e.is_dir(follow_symlinks=False):
                if depth > 0 and low not in skip:
                    walk(e.path, depth - 1)
            elif low in NAMES:
                dlls.append(Path(e.path))
            elif inputs is not None and low in INPUT_DLLS:
                inputs.setdefault(INPUT_DLLS[low], d)

    walk(folder, SCAN_DEPTH)
    return dlls, opti


def input_labels(inputs):
    order = ["DLSS", "XeSS", "FSR 2"]
    return [k for k in order if k in inputs]


def game_processes(folder, appid, proc="/proc"):
    """Processes of a running game: Steam starts a game's whole process chain with SteamAppId (SteamGameId) set; a
    Windows program working inside the game folder counts too. Only processes of this user (the game's)."""
    out = []
    root = os.path.realpath(folder)
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
        uid = os.getuid()
    except (OSError, AttributeError):
        return out
    for pid in pids:
        p = os.path.join(proc, pid)
        try:
            if os.stat(p).st_uid != uid:
                continue
            with open(os.path.join(p, "environ"), "rb") as f:
                env = f.read()
            sid = ""
            for item in env.split(b"\0"):
                if item.startswith((b"SteamAppId=", b"SteamGameId=")):
                    sid = item.split(b"=", 1)[1].decode(errors="replace")
                    break
            if sid.isdigit() and int(sid) > 0xffffffff:   # a 64-bit game id carries the app id in its upper half
                sid = str(int(sid) >> 32)
            with open(os.path.join(p, "cmdline"), "rb") as f:
                cmd = f.read().replace(b"\0", b" ").decode(errors="replace").strip()
            try:
                cwd = os.path.realpath(os.path.join(p, "cwd"))
            except OSError:
                cwd = ""
            inside = cwd == root or cwd.startswith(root + os.sep) or (root + os.sep) in cmd
            if (appid and sid == str(appid)) or (inside and ".exe" in cmd.lower()):
                name = os.path.basename(cmd.split(" ")[0]) if cmd else pid
                out.append({"name": f"{name} (pid {pid})", "started": process_started(p)})
        except (OSError, ValueError):
            continue
    return out


def process_started(p):
    """Unix time a /proc/<pid> process started, or None."""
    try:
        with open(os.path.join(p, "stat")) as f:
            fields = f.read().rsplit(")", 1)[1].split()
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
        return time.time() - uptime + int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError, AttributeError):
        return None


def last_played(appid):
    """localconfig.vdf's LastPlayed for this game, or None. Steam writes it again when the game quits, so after a
    session it's the end of that session, not its start (last_session_start has the start)."""
    best, seen = None, set()
    for root in steam_roots():
        try:
            key = root.resolve()
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        for cfg in root.glob("userdata/*/config/localconfig.vdf"):
            try:
                text = cfg.read_text(errors="replace")
            except OSError:
                continue
            for m in re.finditer(r'"%s"\s*\{([^{}]*)' % re.escape(str(appid)), text):
                n = re.search(r'"LastPlayed"\s*"(\d+)"', m.group(1))
                if n:
                    best = max(best or 0, int(n.group(1)))
    return best


GAMEPROCESS_TAIL = 2 << 20   # the end of Steam's gameprocess_log.txt that is read (it grows to megabytes)


def last_session_start(appid):
    """When Steam started this game's last (or current) session, or None: the first "AppID <id> adding PID" line after
    its last "Remove <id> from running list" in Steam's logs/gameprocess_log.txt (local time). Only its end is read."""
    best = None
    add = re.compile(r"^\[(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\] AppID %s adding PID " % re.escape(str(appid)))
    removed = "] Remove %s from running list" % appid
    logs = set()
    for root in steam_roots():
        try:
            logs.add((root / "logs/gameprocess_log.txt").resolve())
        except (OSError, RuntimeError):
            continue
    for log in logs:
        try:
            with open(log, "rb") as f:
                size = f.seek(0, os.SEEK_END)
                f.seek(max(0, size - GAMEPROCESS_TAIL))
                lines = f.read().decode("utf-8", "replace").splitlines()[1 if size > GAMEPROCESS_TAIL else 0:]
        except OSError:
            continue
        start = None
        for line in lines:
            if removed in line:
                start = None
                continue
            m = add.match(line)
            if m and start is None:
                try:
                    start = time.mktime(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                except (ValueError, OverflowError):
                    continue
                best = max(best or 0, start)
    return best


# Steam's StateFlags bits that mean it is writing the game's files: update running/started, uninstalling,
# reconfiguring, validating, adding files, preallocating, downloading, staging, committing, stopping an update
STEAM_WRITING = 256 | 1024 | 2048 | 65536 | 131072 | 262144 | 524288 | 1048576 | 2097152 | 4194304 | 8388608


def steam_busy(game):
    """Why Steam may still be writing this game's files, or None. StateFlags is a bit field: 4 = fully installed;
    an update that is only queued (2, e.g. 6) writes nothing and doesn't count; one Steam started still does."""
    state = game.get("state")
    if state is not None and (not state & 4 or state & STEAM_WRITING):
        return "Steam is still installing or updating this game. Wait until it's done."
    dl = Path(game.get("steamapps") or "") / "downloading" / str(game.get("appid"))
    try:
        if game.get("steamapps") and dl.is_dir() and any(dl.iterdir()):
            return "Steam has a download for this game in progress. Wait until it's done."
    except OSError:
        pass
    return None


def direct_targets(dlls):
    """The official installer's choice: the upscaler DLL, or amd_fidelityfx_dx12.dll in games without one."""
    up = [d for d in dlls if d.name.lower() == NAMES[0]]
    return up or [d for d in dlls if d.name.lower() == NAMES[1]]


def near_optiscaler(target, opti_dirs):
    return any(target.parent == o or target.parent.parent == o for o in opti_dirs)


# --- DirectX version: HelixSR only works in DirectX 12 games ----------------------------------------------------------

# not the game itself: installers, crash reporters, launchers, anti-cheat
NOT_GAME_EXE = re.compile(r"unins|crash|launcher|setup|redist|dxsetup|easyanticheat|eac_|battleye|report|helper|"
                          r"unitycrashhandler", re.I)
DX_CACHE = {}   # (exe path, mtime, size) -> "dx11" / "dx12" / None


def pe_imports(path):
    """Lowercase names of the DLLs an exe imports (its PE import table plus its delay-load imports, the way many games
    load d3d12.dll), or None if it can't be read."""
    try:
        with open(path, "rb") as f:
            mz = f.read(64)
            if len(mz) < 64 or mz[:2] != b"MZ":
                return None
            f.seek(struct.unpack_from("<I", mz, 0x3C)[0])
            hdr = f.read(24)
            if hdr[:4] != b"PE\0\0":
                return None
            nsec, optsize = struct.unpack_from("<H", hdr, 6)[0], struct.unpack_from("<H", hdr, 20)[0]
            opt = f.read(optsize)
            pe32plus = struct.unpack_from("<H", opt, 0)[0] == 0x20B
            dirs = 112 if pe32plus else 96
            image_base = struct.unpack_from("<Q", opt, 24)[0] if pe32plus else struct.unpack_from("<I", opt, 28)[0]
            imp_rva = struct.unpack_from("<I", opt, dirs + 8)[0]
            delay_rva = struct.unpack_from("<I", opt, dirs + 13 * 8)[0] if len(opt) >= dirs + 14 * 8 else 0
            secs = []
            for _ in range(nsec):
                s = f.read(40)
                vsize, va, rawsize, rawptr = struct.unpack_from("<IIII", s, 8)
                secs.append((va, max(vsize, rawsize), rawptr))

            def offset(rva):
                return next((raw + rva - va for va, size, raw in secs if va <= rva < va + size), None)

            names = set()

            def read_table(rva, size, name_at, delay):
                start = offset(rva) if rva else None
                for i in range(2000 if start is not None else 0):
                    f.seek(start + i * size)
                    d = f.read(size)
                    if len(d) < size or d == b"\0" * size:
                        break
                    name_rva = struct.unpack_from("<I", d, name_at)[0]
                    if delay and not struct.unpack_from("<I", d, 0)[0] & 1:
                        name_rva -= image_base   # old-style delay descriptor: addresses, not RVAs
                    at = offset(name_rva) if name_rva > 0 else None
                    if at is not None:
                        f.seek(at)
                        names.add(f.read(80).split(b"\0")[0].decode("ascii", "replace").lower())

            read_table(imp_rva, 20, 12, False)     # IMAGE_IMPORT_DESCRIPTOR: Name at 12
            read_table(delay_rva, 32, 4, True)     # IMAGE_DELAYLOAD_DESCRIPTOR: DllNameRVA at 4
            return names
    except (OSError, struct.error, IndexError):
        return None


def file_mentions(path, word):
    """Whether a file contains word anywhere (ASCII or UTF-16, any case): catches a DLL loaded by name at runtime."""
    needles = [word.lower().encode(), word.lower().encode("utf-16-le")]
    keep = max(len(n) for n in needles) - 1
    try:
        with open(path, "rb") as f:
            tail = b""
            while True:
                chunk = f.read(4 * 1024 * 1024)
                if not chunk:
                    return False
                data = (tail + chunk).lower()
                if any(n in data for n in needles):
                    return True
                tail = data[-keep:]
    except OSError:
        return False


def exe_dx(path):
    """'dx12' if the exe imports or names d3d12, 'dx11' if it imports d3d11 and never names d3d12, else None."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (str(path), st.st_mtime, st.st_size)
    if key not in DX_CACHE:
        imports = pe_imports(path) or set()
        if "d3d12.dll" in imports:
            DX_CACHE[key] = "dx12"
        elif "d3d11.dll" in imports:
            DX_CACHE[key] = "dx12" if file_mentions(path, "d3d12") else "dx11"
        else:
            DX_CACHE[key] = None
    return DX_CACHE[key]


def folder_dx(folder):
    """DirectX version of the game in a folder, judged by its own exe (the largest .exe there; helpers are skipped):
    ("dx11", "Nioh2.exe") only when that exe is DirectX 11 only and no exe there uses DirectX 12; ("dx12", name) when
    one does; (None, None) when unknown. Unknown never blocks anything: a small DirectX 11 helper next to a game exe
    the check can't read (Ghost of Tsushima) used to decide "dx11" on its own."""
    try:
        exes = [p for p in Path(folder).iterdir()
                if p.suffix.lower() == ".exe" and p.is_file() and not NOT_GAME_EXE.search(p.name)]
        exes.sort(key=lambda p: p.stat().st_size, reverse=True)
    except OSError:
        return None, None
    if not exes:
        return None, None
    found = [(exe_dx(p), p.name) for p in exes]
    dx12 = next((name for k, name in found if k == "dx12"), None)
    if dx12:
        return "dx12", dx12
    return ("dx11", found[0][1]) if found[0][0] == "dx11" else (None, None)


def dx11_info(folder):
    kind, exe = folder_dx(folder)
    return {"dx11": kind == "dx11", "dx11_exe": exe if kind == "dx11" else None}


def refuse_dx11(folder):
    kind, exe = folder_dx(folder)
    if kind == "dx11":
        raise RuntimeError(f"Not supported: {exe} looks like a DirectX 11 game, and HelixSR only works in DirectX 12 "
                           f"games. Nothing was changed. If you're sure the game runs on DirectX 12, use Install anyway.")


# --- the HelixSR download and setup -----------------------------------------------------------------------------------

def helix_state():
    tag = active_tag()
    local = local_versions()
    cur = next((v for v in local if v["tag"] == tag), None)
    return {"base": str(base_dir()), "active": tag, "versions": local,
            "dir": cur["dir"] if cur else (str(version_dir(tag)) if tag else None),
            "downloaded": cur is not None, "version": cur["version"] if cur else None,
            "built": bool(cur and cur["built"]), "setup_script": bool(cur and cur["setup_script"]),
            "kind": cur["kind"] if cur else None, "upscaler": cur["upscaler"] if cur else None,
            "dlss_built": bool(cur and cur["dlss_built"]), "full": bool(cur and cur["full"]),
            "scaler": bool(cur and cur["scaler"])}


def built_dll(tag=None):
    """The selected release's DLL for games, or (tag) that downloaded release's."""
    tag = tag or active_tag()
    d = version_dir(tag) if tag else active_dir()
    dll = release_dll(d)
    if not dll:
        raise RuntimeError(f"HelixSR {tag} isn't downloaded yet ({d}).")
    if not has_network(dll):
        raise RuntimeError(f"HelixSR {tag} has no network yet. Run its setup first "
                           f"(otherwise games show a red frame).")
    return dll


def own_network_dll(tag):
    """A release with HelixSR's own network (before 3.0: not HLX FSR 4, not the 1.5/1.6 DLSS replacement), built, for
    the OptiScaler section of a 3.x release: its HLX DLSS needs HelixSR Scaler, so HelixSR's DLSS network comes from
    the newest such release (2.0.0) instead."""
    if not valid_tag(tag) or not any(v["tag"] == tag for v in local_versions()):
        raise RuntimeError(f"HelixSR {tag} isn't downloaded.")
    dll = built_dll(tag)
    if is_hlx(dll) or dll_kind(dll) != "ffx":
        raise RuntimeError(f"HelixSR {tag} has no network of its own to install next to HLX FSR 4 Lite.")
    return dll


def copy_helix(dll, dest):
    """Copies HelixSR's DLL to dest. Releases before 1.4.0 keep the network in two files next to the DLL: those go
    along; for a release with the network inside the DLL, stale copies of them are removed."""
    shutil.copyfile(dll, dest)
    for name in SEPARATE_FILES:
        src, dst = dll.parent / name, dest.parent / name
        if src.exists() and not has_embedded_network(dll):
            shutil.copyfile(src, dst)
        elif dst.exists():
            dst.unlink()


def has_embedded_network(path):
    try:
        with open(path, "rb") as f:
            f.seek(-32, os.SEEK_END)
            return f.read(8) == EMBED_MAGIC
    except OSError:
        return False


def run_curl(args, timeout=300):
    p = subprocess.run(["curl", "-fsSL", "--retry", "3", *args], env=clean_env(), capture_output=True,
                       timeout=timeout)
    if p.returncode:
        raise RuntimeError(f"Download failed: {p.stderr.decode(errors='replace')[-300:]}")
    return p.stdout


def release_zip(assets):
    """HelixSR's own zip among a release's files: HelixSR-<version>.zip, not HelixSR-Scaler-*.zip or the desktop app
    (1.9.0 ships all of them); else the first other zip."""
    zips = [a for a in assets if a.get("name", "").lower().endswith(".zip")]
    own = [a for a in zips if re.fullmatch(r"helixsr-\d[\w.\-]*\.zip", a["name"].lower())]
    other = [a for a in zips if not re.search(r"scaler|desktop", a["name"].lower())]
    return (own or other or [None])[0]


def fetch_releases():
    """Every published HelixSR release with a zip, newest first, from GitHub's release API (cached for offline use)."""
    data = json.loads(run_curl(["-H", "Accept: application/vnd.github+json", RELEASES_API], timeout=30))
    out = []
    for r in data:
        asset = release_zip(r.get("assets", []))
        if r.get("draft") or not asset or not valid_tag(r.get("tag_name")):
            continue
        digest = asset.get("digest") or ""
        out.append({"tag": r["tag_name"], "name": asset["name"], "url": asset["browser_download_url"],
                    "size": asset.get("size"), "published_at": r.get("published_at"),
                    "prerelease": bool(r.get("prerelease")),
                    # GitHub's SHA256 of the file; it changes when the author replaces the zip under the same tag
                    "sha256": digest[7:].lower() if re.fullmatch(r"sha256:[0-9a-fA-F]{64}", digest) else None,
                    "asset_updated": asset.get("updated_at")})
    out.sort(key=lambda r: r["published_at"] or "", reverse=True)
    RELEASES_CACHE.parent.mkdir(parents=True, exist_ok=True)
    RELEASES_CACHE.write_text(json.dumps(out, indent=1))
    return out


def cached_releases():
    try:
        return json.loads(RELEASES_CACHE.read_text())
    except (OSError, ValueError):
        return []


def extract_release(zip_path, target):
    target.mkdir(parents=True, exist_ok=True)
    root = target.resolve()
    with zipfile.ZipFile(zip_path) as z:
        members = z.infolist()
        tops = {m.filename.split("/", 1)[0] for m in members}
        strip = len(tops) == 1 and all("/" in m.filename for m in members)
        for m in members:
            name = m.filename.split("/", 1)[1] if strip else m.filename
            if not name or name.endswith("/"):
                continue
            dest = (target / name).resolve()
            if root not in dest.parents:
                raise RuntimeError(f"Unsafe path in the zip: {m.filename}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with z.open(m) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            mode = (m.external_attr >> 16) & 0o777
            if mode:
                os.chmod(dest, mode)
            elif dest.suffix == ".sh" or dest.name == "launch_synth":
                os.chmod(dest, 0o755)


# --- helixsr.log / OptiScaler.log -------------------------------------------------------------------------------------

def tail_lines(p, n=400):
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 256 * 1024))
            return f.read().decode("utf-8", errors="replace").splitlines()[-n:]
    except OSError:
        return []


HLX_RUNNING = re.compile(r"own runtime active")
HLX_ERRORS = re.compile(r"shaders are not built yet|cannot run the own runtime|could not be built|own runtime build "
                        r"failed|create failed|frame skipped|failed$")
HLX_FALLBACK = re.compile(r"AMD's original instead|using AMD provider|FSR \S+ requested: AMD's original")
# HLX FSR 4 Full (hlx_fsr4.log): its own runtime starts at "create:"; up to 3.3.0 AMD's FSR (the .amd.dll next to it)
# gets what that runtime doesn't cover
HLX_FULL_RUNNING = re.compile(r"own runtime: family|create: max render")
HLX_FULL_ERRORS = re.compile(r"data on this DLL is damaged|cannot load AMD's FSR|runtime: (root signature failed|no set|"
                             r"missing shader|resources failed|pipeline \S+ failed)|no runtime table|no kernel table|"
                             r"kernel dispatch failed")
HLX_FULL_FALLBACK = re.compile(r"not covered by the own runtime|the own runtime does not cover")


def hlx_log_lines(log, limit=400):
    """HLX FSR 4's lines in OptiScaler.log: inside OptiScaler it logs there ("[I] HLX-FSR-4 ..."), not to HLX_FSR.log.
    Read through the whole file: its start-up lines sit early in the session, before OptiScaler's per-frame lines."""
    out = []
    try:
        with open(log, "rb") as f:
            for raw in f:
                if b"HLX-FSR-4" in raw or b"HLX FSR 4" in raw:
                    out.append(raw.decode("utf-8", errors="replace").rstrip())
                    del out[:-limit]
    except OSError:
        pass
    return out


def hlx_log_check(log, info, lines=None, full=False):
    """HLX_FSR.log (or HLX FSR 4's lines from OptiScaler.log): "own runtime active" when HLX FSR 4 upscales; AMD's FSR
    takes over when its shaders aren't built, the GPU can't run them or a request isn't covered (the log says so).
    full: HLX FSR 4 Full's hlx_fsr4.log, with its own lines and the render size of its frames."""
    lines = tail_lines(log) if lines is None else lines
    text = "\n".join(lines)
    errors, running, fallback = (HLX_FULL_ERRORS, HLX_FULL_RUNNING, HLX_FULL_FALLBACK) if full else \
        (HLX_ERRORS, HLX_RUNNING, HLX_FALLBACK)
    if errors.search(text):
        status = "error"
    elif running.search(text):
        status = "fallback" if fallback.search(text) else "running"
    elif fallback.search(text):
        status = "fallback"
    else:
        status = "loaded"
    hl = [l.strip() for l in lines if re.search(r"own runtime|GPU|create|AMD's original|not built|HLX FSR 4 \(|"
                                                r"HLX FSR 4: full|INT8|AMD's FSR|AMD's kernels|damaged|runtime", l)]
    return {"exists": True, "mtime": info["mtime"], "status": status, "highlights": hl[-12:], "tail": lines[-15:],
            "last_upscale": last_upscale(lines) if full else None, "log": Path(log).name}


def opti_hlx_check(opti_dir):
    """The check for HLX FSR 4 in a game's OptiScaler: HLX_FSR.log (HLX FSR 4 Full: hlx_fsr4.log) next to it if it
    wrote one, else its lines in OptiScaler.log (OptiScaler writes that file only with LogToFile = true)."""
    sub = Path(opti_dir) / OPTI_SUBDIR
    check = helix_log_check(sub)
    if check["exists"]:
        return check
    log = opti_log_path(opti_dir)
    info = file_info(log)
    lines = hlx_log_lines(log) if info else []
    return hlx_log_check(log, info, lines) if lines else check


def scaler_check(opti_dir):
    """The check for HelixSR Scaler: the newest log of the upscaler its menu has selected: HLX DLSS (HelixSR/helixsr.log),
    HLX FSR 4 Full (its custom folder's hlx_fsr4.log) or HLX FSR 4 Lite (OptiScaler/HLX_FSR.log)."""
    o = Path(opti_dir)
    checks = []
    for d, name in ((o / OPTI_SUBDIR, HLX_DLSS_NAME), (o / "OptiScaler/custom/HLX FSR 4 Full/ffx", HLX_FULL_NAME),
                    (o / "OptiScaler", HLX_NAME)):
        checks.append({**helix_log_check(d), "upscaler": name})
    found = [c for c in checks if c["exists"]]
    # Scaler loads HLX FSR 4 Lite at every start to list it ("loaded" in its log): a log of an upscaler that actually
    # ran (or failed) comes first, then the newest
    return max(found, key=lambda c: (c["status"] != "loaded", c.get("mtime") or 0)) if found else checks[0]


def helix_log_check(folder):
    full_log = Path(folder) / HLX_FULL_LOG
    full_info = file_info(full_log)
    if full_info and any(is_hlx_full(Path(folder) / n) for n in NAMES):
        return hlx_log_check(full_log, full_info, full=True)
    hlx_log = Path(folder) / HLX_LOG
    hlx_info = file_info(hlx_log)
    if hlx_info and any(is_hlx(Path(folder) / n) for n in NAMES):
        return hlx_log_check(hlx_log, hlx_info)
    log = Path(folder) / "helixsr.log"
    info = file_info(log)
    if not info:
        return {"exists": False, "status": "none", "highlights": [], "tail": []}
    lines = tail_lines(log)
    text = "\n".join(lines)
    if "network running" in text and "HelixSR ERROR" not in text:
        status = "running"
    elif "HelixSR ERROR" in text or "NOT RUNNING" in text:
        status = "error"
    else:
        status = "loaded"
    hl = [l.strip() for l in lines if any(k in l for k in LOG_HIGHLIGHTS)]
    seen, uniq = set(), []
    for l in reversed(hl):
        k = re.sub(r"^\S*\s*\S*\s*", "", l) if l[:1].isdigit() else l
        if k not in seen:
            seen.add(k)
            uniq.append(l)
    return {"exists": True, "mtime": info["mtime"], "status": status, "highlights": list(reversed(uniq[:12])),
            "tail": lines[-15:], "last_upscale": last_upscale(lines), "log": "helixsr.log"}


QUALITY_MODES = [(1.0, "native / DLAA"), (1.5, "Quality"), (1.7, "Balanced"), (2.0, "Performance"),
                 (3.0, "Ultra Performance")]


def upscale_sizes(rw, rh, ow, oh):
    ratio = ow / rw if rw else 0
    mode = min(QUALITY_MODES, key=lambda q: abs(q[0] - ratio))[1] if ratio else "?"
    return {"render": f"{rw}x{rh}", "output": f"{ow}x{oh}", "ratio": round(ratio, 2), "mode": mode}


def last_upscale(lines):
    """What HelixSR was last asked to do: render -> output size, the quality mode that ratio matches, and the network
    state from its 'summary:' / 'model-e:' lines. None before any upscaler was created.
    The 'create:' line only has the MAXIMUM render size (OptiScaler and many games create the upscaler with the
    screen size there, which would read as native); the per-frame size comes from its 'dispatch N: render' lines
    (NGX route: 'ngx: feature … eval'), the last one logged after that create."""
    out = None
    for line in lines:
        m = re.search(r"create: max render (\d+)x(\d+) -> upscale (\d+)x(\d+)", line) or \
            re.search(r"ngx: feature \d+ created: render (\d+)x(\d+) -> output (\d+)x(\d+)", line)
        if m and "dry run" not in line:
            out = {**upscale_sizes(*map(int, m.groups())), "network": None, "per_frame": False}
            continue
        m = re.search(r"dispatch \d+: render (\d+)x(\d+) -> (\d+)x(\d+)", line) or \
            re.search(r"ngx: feature \d+ eval \d+: render (\d+)x(\d+) -> (\d+)x(\d+)", line) or \
            re.search(r"frame \d+ psos \d+ render (\d+)x(\d+) out (\d+)x(\d+)", line)   # HLX FSR 4 Full
        if m and "dry run" not in line:
            # also without a create line (it can be older than the part of the log that is read)
            out = {**(out or {"network": None}), **upscale_sizes(*map(int, m.groups())), "per_frame": True}
            continue
        if out is None:
            continue
        m = re.search(r"model-e: network running \(([^,)]+)", line)
        if m:
            out["network"] = f"running ({m.group(1)} network)"
        m = re.search(r"summary: .*?\| network: ([^|]+)", line)
        if m:
            out["network"] = m.group(1).strip()
        if "placeholder" in line or "NOT RUNNING" in line:
            out["network"] = "NOT RUNNING (placeholder upscale)"
    return out


def opti_log_path(opti_dir):
    name = "OptiScaler.log"
    try:
        v = ini_get(read_text(opti_dir / "OptiScaler.ini"), "Log", "LogFileName")
        if v and v.lower() != "auto":
            name = v.strip('"')
    except OSError:
        pass
    return linux_path(name, opti_dir) or (opti_dir / name)


def opti_dxgi_quirk(opti_dir):
    """OptiScaler turns GPU spoofing off for some games (e.g. The Witcher 3) when Dxgi = auto and says so once, near
    the start of its log ('Quirk: Dxgi spoofing disabled by default'), which the tail read elsewhere doesn't reach."""
    try:
        with open(opti_log_path(opti_dir), "rb") as f:
            return b"Dxgi spoofing disabled" in f.read(64 * 1024)
    except OSError:
        return False


def opti_log_check(opti_dir):
    log = opti_log_path(opti_dir)
    info = file_info(log)
    if not info:
        return {"exists": False, "path": str(log), "lines": [], "not_nvidia": False}
    all_lines = tail_lines(log, 4000)
    lines = [l.strip() for l in all_lines
             if re.search(r"helixsr|hlx|amd_fidelityfx|ffx.*upscaler|upscaler.*ffx|nvngx|dlss|not running on nvidia", l, re.I)]
    # HelixSR 1.5+ needs the GPU to look like an NVIDIA one; OptiScaler says this when the launch option is missing
    not_nvidia = any("not running on nvidia" in l.lower() for l in all_lines)
    return {"exists": True, "path": str(log), "mtime": info["mtime"], "lines": lines[-15:], "not_nvidia": not_nvidia}


def folder_helix_version(folder):
    """Version of the HelixSR DLL in an install folder (any of the names it goes by), or None."""
    for n in (*NAMES, DLL_NGX, "helixsr.dll"):
        p = Path(folder) / n
        if p.exists() and is_helixsr(p):
            return helix_version(p)
    return None


SETTING_KEYS = ("Int8", "Sharpener", "Sharpness", "WaveSize", "UpscaleFilter", "UseGameSlider")
SETTINGS_CACHE = {}   # (dll path, mtime, size) -> setting names the DLL reads from helixsr.ini


def dll_setting_keys(dll):
    """The helixsr.ini settings a HelixSR DLL reads (it looks them up by name, as UTF-16 text in the DLL). The
    network appended after setup sits at the end, so the start of the file is enough."""
    try:
        st = Path(dll).stat()
        key = (str(dll), st.st_mtime, st.st_size)
        if key not in SETTINGS_CACHE:
            with open(dll, "rb") as f:
                data = f.read(16 << 20)
            SETTINGS_CACHE[key] = {k for k in SETTING_KEYS if k.encode("utf-16-le") in data}
        return SETTINGS_CACHE[key]
    except OSError:
        return set()


def folder_helix_dll(folder):
    for n in (*NAMES, DLL_NGX, "helixsr.dll"):
        p = Path(folder) / n
        if p.exists() and is_helixsr(p):
            return p
    return None


def ini_defaults(folder):
    """HelixSR's defaults for the install in folder. Up to 1.8 sharpening is off (Sharpness 0.5 when turned on). 1.9.0
    came twice under the same version: the pre-release sharpened by default (NVIDIA at 0.1) and still read Int8; the
    release doesn't sharpen by default (Sharpness 0.1 when turned on) and has no Int8 setting. The DLL tells them apart.
    1.9.3 reads Int8 again (Scaler calls it Speed Boost) and doesn't sharpen by default either."""
    d = dict(INI_DEFAULTS)
    dll = folder_helix_dll(folder)
    v = tuple(int(n) for n in re.findall(r"\d+", (helix_version(dll) if dll else None) or "")[:3])
    if v >= (2, 0):
        d[("sharpening", "sharpness")] = "0.5"   # 2.0's helixsr.ini: Sharpener = off, Sharpness = 0.5
    elif v >= (1, 9):
        d[("sharpening", "sharpness")] = "0.1"
        if v == (1, 9, 0) and "Int8" in dll_setting_keys(dll):   # only 1.9.0's pre-release
            d[("sharpening", "sharpener")] = "nvidia"
    return d


def plugin_version():
    """This plugin's installed version (Decky passes it; package.json next to main.py as a fallback)."""
    v = getattr(decky, "DECKY_PLUGIN_VERSION", None)
    if not v:
        try:
            v = json.loads((Path(__file__).parent / "package.json").read_text()).get("version")
        except (OSError, ValueError):
            v = None
    return v or "0"


def version_key(v):
    """'0.9.1', 'v0.9.1' or a tag like 'v.0.8.3' -> (0, 9, 1, 0) for comparing. A pre-release ('0.10.0-beta.1') sorts
    below its release: (0, 10, 0, -1, 1) < (0, 10, 0, 0)."""
    m = re.match(r"\D*(\d+(?:\.\d+)*)(.*)", (v or "").strip())
    if not m:
        return (0,)
    nums = [int(n) for n in m.group(1).split(".")[:3]]
    nums += [0] * (3 - len(nums))
    rest = re.findall(r"\d+", m.group(2))
    return (*nums, -1, *(int(n) for n in rest[:1])) if m.group(2).strip(" .-+") else (*nums, 0)


def ini_holds_only_defaults(text, defaults=None):
    """True when a helixsr.ini sets nothing but HelixSR's defaults (INI_DEFAULTS, or those of the install: see
    ini_defaults), e.g. one the plugin created for a setting that was switched back. A release's own helixsr.ini
    (1.2-1.4) has more keys and never qualifies."""
    defaults = defaults or INI_DEFAULTS
    cur = None
    for line in text.splitlines():
        l = line.strip()
        if not l or l.startswith((";", "#")):
            continue
        m = re.match(r"^\[(.+?)\]$", l)
        if m:
            cur = m.group(1).strip().lower()
            continue
        m = re.match(r"^([^=]+?)\s*=\s*(.*)$", l)
        if not m or defaults.get((cur, m.group(1).strip().lower())) != m.group(2).strip().lower():
            return False
    return True


def network_resolution_options(text):
    """The NetworkResolution values the installed release documents in its own helixsr.ini ([Upscaling]): the option
    list in its comments (";   auto  ...", ";   fast  ...") plus commented-out presets (";NetworkResolution = QSSM Min").
    1.3/1.4.3: auto, fast, full; 1.4.0-1.4.2: auto, full, QSSM/PRSM; 1.2: none (no such setting)."""
    out, cur = [], None
    for line in text.splitlines():
        m = re.match(r"^\s*\[(.+?)\]\s*$", line)
        if m:
            cur = m.group(1).strip().lower()
            continue
        if cur != "upscaling":
            continue
        for pat in (r"^;\s{2,}([a-z]+)\s{2,}\S", r"^;?\s*NetworkResolution\s*=\s*(.+?)\s*$"):
            m = re.match(pat, line)
            if m and m.group(1) not in out:
                out.append(m.group(1))
    return out


def helix_ini_values(folder):
    ini = Path(folder) / "helixsr.ini"
    d = ini_defaults(folder)
    sharpener, sharpness = d[("sharpening", "sharpener")], d[("sharpening", "sharpness")]
    dll = folder_helix_dll(folder)
    defaults = {"sharpener_default": sharpener, "sharpness_default": sharpness,
                "int8_supported": bool(dll) and "Int8" in dll_setting_keys(dll)}
    if not ini.exists():
        return {"exists": False, "network_resolution": "auto", "sharpening": "off", "upscaler_dll": "",
                "model_e_enabled": True, "network_resolutions": [], "sharpener": sharpener, "sharpness": sharpness,
                "int8": "auto", **defaults}
    t = read_text(ini)
    return {"exists": True, **defaults,
            "network_resolution": ini_get(t, "Upscaling", "NetworkResolution") or "auto",
            "sharpening": ini_get(t, "Sharpening", "Mode") or "off",
            "upscaler_dll": ini_get(t, "Forwarding", "UpscalerDll") or "",
            # HelixSR's default is on; anything but an explicit false counts as on
            "model_e_enabled": (ini_get(t, "ModelE", "Enabled") or "true").strip().lower() != "false",
            "network_resolutions": network_resolution_options(t),
            "sharpener": (ini_get(t, "Sharpening", "Sharpener") or sharpener).strip().lower(),
            "sharpness": (ini_get(t, "Sharpening", "Sharpness") or sharpness).strip(),
            "int8": (ini_get(t, "Upscaling", "Int8") or "auto").strip().lower()}   # 1.9+


# --- OptiScaler -------------------------------------------------------------------------------------------------------

def opti_upscaler_value(text):
    """OptiScaler 0.9+ calls FSR 3.1/4 'ffx' for Dx12Upscaler, older versions 'fsr31'. Read it from the ini's comment."""
    m = re.search(r"\[Upscalers\](.*?)Dx12Upscaler\s*=", text, re.S | re.I)
    block = m.group(1) if m else ""
    return "fsr31" if ("fsr31" in block and not re.search(r"\bffx\b", block)) else "ffx"


def resolve_ffx(opti_dir, text, key, filename):
    """Which DLL OptiScaler uses for key now (FfxDx12Path / FfxDx12SRPath), if it can be found."""
    v = ini_get(text, "Libraries", key)
    p = linux_path(v, opti_dir) if v else None
    if p and p.exists():
        return p
    base = linux_path(ini_get(text, "Libraries", "OptiDllPath") or "", opti_dir)
    for c in [b / filename for b in (base, opti_dir / "OptiScaler", opti_dir) if b]:
        if c.exists():
            return c
    return None


def ngx_marker_data(opti_dir):
    """The marker of an NGX install (by this plugin or by the official helixsr-install 1.5+), or None."""
    data = read_json(Path(opti_dir) / OPTI_SUBDIR / NGX_MARKER)
    return data if isinstance(data, dict) and isinstance(data.get("previous"), dict) else None


def official_marker_data(opti_dir):
    """An install by HelixSR 1.7+'s own setup (its OptiScaler, fakenvapi, helixsr.dll / helixsr_upscaler.dll), or None.
    The plugin shows it but leaves managing it to that setup, which also put its own OptiScaler into the game."""
    data = read_json(Path(opti_dir) / OPTI_SUBDIR / NGX_MARKER)
    return data if isinstance(data, dict) and data.get("route") in ("optiscaler", "dlss") and "previous" not in data \
        else None


def is_scaler(opti_dir):
    """HelixSR Scaler (OptiScaler with HelixSR built in, installed by HelixSR Desktop 1.9+): its OptiScaler.ini has a
    [HelixSR] section and its HelixSR folder carries none of this plugin's or HelixSR's setup markers."""
    if installed_kind(opti_dir) is not None:
        return False
    if (Path(opti_dir) / "HelixSR-Scaler.files").is_file():   # the file list HelixSR 1.9.3's setup leaves
        return True
    return re.search(r"(?mi)^\s*\[HelixSR\]\s*$", read_text(Path(opti_dir) / "OptiScaler.ini")) is not None


def installed_kind(opti_dir):
    sub = Path(opti_dir) / OPTI_SUBDIR
    if (sub / OPTI_MARKER).exists():
        return "ffx"
    if ngx_marker_data(opti_dir) is not None:
        return "ngx"
    if official_marker_data(opti_dir) is not None:
        return "official"
    return None


VK_NAMES = {0x2D: "Insert", 0x24: "Home", 0x23: "End", 0x2E: "Delete", 0x21: "Page Up", 0x22: "Page Down",
            0x13: "Pause", 0x91: "Scroll Lock", 0x08: "Backspace", **{0x70 + i: f"F{i + 1}" for i in range(12)}}


def opti_hints(text, dxgi_quirk=False):
    """OptiScaler settings (the game's OptiScaler.ini) that commonly get in HelixSR's or the Deck's way."""
    get = lambda sec, key: (ini_get(text, sec, key) or "auto").strip().lower()
    hints = []
    if get("Inputs", "EnableDlssInputs") == "false":
        hints.append({"level": "warn", "text": "EnableDlssInputs = false: selecting DLSS in the game doesn't reach "
                                               "HelixSR. Set it to auto (OptiScaler.ini, [Inputs])."})
    if get("Spoofing", "Dxgi") == "false":
        hints.append({"level": "warn", "text": "GPU spoofing is off (Dxgi = false): many games hide DLSS on an AMD GPU. "
                                               "Set it to auto ([Spoofing]); FSR / XeSS in the game also work, but can shimmer more."})
    elif get("Spoofing", "Dxgi") == "auto" and dxgi_quirk:
        # Dxgi = true isn't suggested: in Witcher 3 (the known case) the spoofing hook then fails, and the real block
        # was the game's own Wine check
        hints.append({"level": "warn", "text": "OptiScaler turns GPU spoofing off for this game (its own quirk, see "
                                               "OptiScaler.log), so the game may not offer DLSS. Some games also refuse "
                                               "DLSS under Proton for other reasons. FSR / XeSS in the game work too, "
                                               "but can shimmer more."})
    overlays = get("Hotfix", "DisableOverlays")
    optifg = get("FrameGen", "Enabled") == "true" and get("FrameGen", "FGInput") == "upscaler"
    if overlays == "true" or (overlays == "auto" and optifg):
        hints.append({"level": "warn", "text": "DisableOverlays is on" + (" (auto, because of OptiScaler's frame "
                                                "generation)" if overlays == "auto" else "") +
                      ": it also blocks Steam Input, so the Deck's controls may stop working in the game. If that "
                      "happens, set DisableOverlays = false ([Hotfix])."})
    if get("Menu", "OverlayMenu") == "false":
        hints.append({"level": "info", "text": "OverlayMenu = false: OptiScaler's new menu is off, which also turns off "
                                               "its frame generation features."})
    key = get("Menu", "ShortcutKey")
    if key == "-1":
        hints.append({"level": "info", "text": "OptiScaler's menu has no shortcut key (ShortcutKey = -1)."})
    else:
        try:
            code = 0x2D if key == "auto" else int(key, 0)
            name = VK_NAMES.get(code, f"key 0x{code:02X}")
        except ValueError:
            name = key
        hints.append({"level": "info", "text": f"OptiScaler's menu opens with {name}. The Deck has no such key: map it "
                                               f"to a back button in the game's controller layout (Steam Input)."})
    return hints


def opti_state(opti_dir, game_folder):
    ini = opti_dir / "OptiScaler.ini"
    text = read_text(ini)
    sub = opti_dir / OPTI_SUBDIR
    marker = sub / OPTI_MARKER
    ffx = ini_get(text, "Libraries", "FfxDx12Path") or "auto"
    sr = ini_get(text, "Libraries", "FfxDx12SRPath") or "auto"
    sr_path = linux_path(sr, opti_dir)
    configured = marker.exists() and sr_path is not None and \
        os.path.realpath(sr_path) == os.path.realpath(sub / NAMES[0])
    current_sr = None if configured else resolve_ffx(opti_dir, text, "FfxDx12SRPath", NAMES[0])
    if current_sr and is_helixsr(current_sr):
        current_sr = None
    helix_files = sub / NAMES[1] if (sub / NAMES[1]).exists() else sub / NAMES[0]
    kind = installed_kind(opti_dir)
    nvngx = ini_get(text, "Libraries", "NvngxPath") or "auto"
    if kind == "official":
        configured = True
        helix_files = sub / "helixsr.dll" if (sub / "helixsr.dll").exists() else opti_dir / DLL_NGX
    scaler = None
    if kind is None and is_scaler(opti_dir):
        kind, configured = "scaler", True   # HelixSR Scaler: managed through HelixSR's bridge
        helix_files = folder_helix_dll(sub) or sub / NAMES[1]
        scaler = scaler_record(opti_dir)
    if kind == "ngx":
        nv_path = linux_path(nvngx, opti_dir)
        configured = nv_path is not None and os.path.realpath(nv_path) == os.path.realpath(sub / DLL_NGX) and \
            (ini_get(text, "Upscalers", "Dx12Upscaler") or "").strip().lower() == "dlss"
        helix_files = sub / DLL_NGX
        current_sr = resolve_ffx(opti_dir, text, "FfxDx12SRPath", NAMES[0])
        if current_sr and is_helixsr(current_sr):
            current_sr = None
    return {
        "dir": str(opti_dir),
        "rel": os.path.relpath(opti_dir, game_folder),
        "configured": configured,
        "installed_kind": kind,
        "helix_folder_present": kind is not None,
        "helix_version": helix_version(helix_files) if helix_files.exists() else None,
        "upscaler": upscaler_name(helix_files) if helix_files.exists() else None,
        "nvngx_path": nvngx,
        "dx12_upscaler": ini_get(text, "Upscalers", "Dx12Upscaler") or "auto",
        "upscaler_index": ini_get(text, "FSR", "UpscalerIndex") or "auto",
        "ffx_path": ffx,
        "ffx_sr_path": sr,
        "current_sr_dll": file_info(current_sr) if current_sr else None,
        "kept_fsr4": (sub / FSR4_COPY_NAME).exists(),
        "log_to_file": (ini_get(text, "Log", "LogToFile") or "auto").lower() == "true",
        "disabled": installed_kind(opti_dir) in ("ffx", "ngx") and bool((install_marker(opti_dir) or {}).get("disabled")),
        "official_route": (official_marker_data(opti_dir) or {}).get("route"),
        # HelixSR Scaler: its version and the Steam launch option it needs (None: dxgi.dll needs none)
        "scaler_version": scaler[1] if scaler else None,
        "scaler_launch": scaler_launch_options(scaler[0]) if scaler else None,
        "hints": opti_hints(text, opti_dxgi_quirk(opti_dir)),
        **dx11_info(opti_dir),   # a DirectX 11 game: HelixSR can't run there
    }


# --- install / uninstall ----------------------------------------------------------------------------------------------

def install_direct(target, dll, ini_src):
    orig = original_of(target)
    dis = disabled_path(target)
    if dis.exists() and is_helixsr(dis) and not is_helixsr(target):
        dis.unlink()   # a disabled install: replaced by the new one
    if is_helixsr(target):
        if not orig.exists():
            raise RuntimeError(f"{target.name} is HelixSR but the game's file is missing ({orig.name}); left as it is.")
        copy_helix(dll, target)   # update or switch to another release
        msg = f"Updated HelixSR in {target.parent.name}"
    else:
        if orig.exists():
            raise RuntimeError(f"{orig.name} already exists and {target.name} is not HelixSR (game updated?). "
                               f"Left as it is.")
        os.replace(target, orig)
        try:
            copy_helix(dll, target)
        except OSError:
            os.replace(orig, target)
            raise
        msg = f"Installed HelixSR (game's file kept as {orig.name})"
    if is_hlx(dll):
        # HLX FSR 4 lists the game's own FSR (the *.original.dll backup) after itself and hands it what it doesn't
        # cover. It has no helixsr.ini: one left by an earlier HelixSR here goes when it holds only defaults.
        ini = target.parent / "helixsr.ini"
        if ini.exists() and ini_holds_only_defaults(read_text(ini)):
            ini.unlink()
        record = {"helixsr": release_version(dll.parent.parent) or "?", "upscaler": HLX_NAME, "files": [target.name],
                  "route": "direct"}
        msg = msg.replace("HelixSR", f"HelixSR's {HLX_NAME}", 1)
    else:
        if ini_src.exists() and not (target.parent / "helixsr.ini").exists():
            shutil.copyfile(ini_src, target.parent / "helixsr.ini")
        record = {"helixsr": helix_version(dll) or "?", "files": [target.name]}
    (target.parent / INSTALL_MARKER).write_text(json.dumps(record, indent=1) + "\n")
    return msg


def disabled_path(target):
    """Where a disabled direct install keeps HelixSR's DLL while the game's own FSR DLL is back in place."""
    return target.with_name(target.stem + ".helixsr-disabled.dll")


def disable_direct(target):
    orig, dis = original_of(target), disabled_path(target)
    if not (is_helixsr(target) and orig.exists()):
        raise RuntimeError("HelixSR isn't active in place of this DLL.")
    os.replace(target, dis)
    os.replace(orig, target)
    return "Disabled: the game's own FSR is back. Enable puts HelixSR back (no download, no setup)."


def enable_direct(target):
    orig, dis = original_of(target), disabled_path(target)
    if not (dis.exists() and is_helixsr(dis)):
        raise RuntimeError("No disabled HelixSR here.")
    if orig.exists() or is_helixsr(target):
        raise RuntimeError(f"{orig.name} already exists or {target.name} is HelixSR; left as it is.")
    os.replace(target, orig)
    os.replace(dis, target)
    return "Enabled: HelixSR replaces the game's FSR again."


def uninstall_direct(target, ini_src):
    orig = original_of(target)
    dis = disabled_path(target)
    if not orig.exists() and dis.exists() and is_helixsr(dis) and not is_helixsr(target):
        dis.unlink()   # disabled: the game's file is already in place
        for extra in (INSTALL_MARKER, "helixsr.log", HLX_LOG, *SEPARATE_FILES):
            (target.parent / extra).unlink(missing_ok=True)
        return f"Removed the disabled HelixSR next to {target.name}"
    if not orig.exists():
        raise RuntimeError(f"No backup ({orig.name}) next to {target.name}: nothing to restore.")
    if target.exists() and not is_helixsr(target):
        raise RuntimeError(f"{target.name} is not HelixSR (the game may have been updated); {orig.name} left in place.")
    if target.exists():
        target.unlink()
    os.replace(orig, target)
    for extra in (INSTALL_MARKER, "helixsr.log", HLX_LOG, *SEPARATE_FILES):
        p = target.parent / extra
        if p.exists():
            p.unlink()
    user_ini = target.parent / "helixsr.ini"
    if user_ini.exists() and ini_src.exists() and user_ini.read_bytes() == ini_src.read_bytes():
        user_ini.unlink()   # an unchanged copy of ours; an edited one is kept
    return f"Restored the game's {target.name}"


def install_optiscaler(opti_dir, dll, ini_src, keep_fsr4):
    if dll_kind(dll) == "ngx":
        return install_optiscaler_ngx(opti_dir, dll)
    refuse_official(opti_dir)
    if installed_kind(opti_dir) == "ngx":
        uninstall_optiscaler_ngx(opti_dir)   # switching back from 1.5+ to an FSR-based release
    ini = opti_dir / "OptiScaler.ini"
    text = read_text(ini)
    sub = opti_dir / OPTI_SUBDIR
    marker = sub / OPTI_MARKER
    prev = json.loads(marker.read_text()).get("previous", {}) if marker.exists() else None

    # what OptiScaler used before we change anything (for FSR 4 next to HelixSR and frame generation)
    cur_sr = resolve_ffx(opti_dir, text, "FfxDx12SRPath", NAMES[0])
    cur_ffx = resolve_ffx(opti_dir, text, "FfxDx12Path", NAMES[1])
    if sub.exists() and not marker.exists():
        raise RuntimeError(f"There's already a folder named {OPTI_SUBDIR} next to OptiScaler.ini that this plugin "
                           f"didn't create. Rename or remove it, then try again.")
    sub.mkdir(exist_ok=True)

    if is_hlx(dll):
        return install_optiscaler_hlx(opti_dir, dll, text, prev, cur_sr)
    copy_helix(dll, sub / NAMES[1])
    copy_helix(dll, sub / NAMES[0])
    # frame generation: HelixSR forwards non-upscaling effects to amd_fidelityfx_dx12.original.dll next to it
    if cur_ffx and not is_helixsr(cur_ffx) and not (sub / "amd_fidelityfx_dx12.original.dll").exists():
        shutil.copyfile(cur_ffx, sub / "amd_fidelityfx_dx12.original.dll")
    # frame generation: HelixSR has none of its own and also looks for AMD's FG DLL next to itself (1.8 logs a hint
    # when it finds neither). The game's current one, else AMD's that comes with the release (1.8+). OptiScaler's own
    # FfxDx12FGPath stays as it is.
    fg = "amd_fidelityfx_framegeneration_dx12.dll"
    if not (sub / fg).exists():
        fg_src = resolve_ffx(opti_dir, text, "FfxDx12FGPath", fg) or \
            next((p for p in (dll.parent / "amd-fsr" / fg,) if p.exists()), None)
        if fg_src and not is_helixsr(fg_src):
            shutil.copyfile(fg_src, sub / fg)
    if not (sub / "helixsr.ini").exists() and ini_src.exists():
        shutil.copyfile(ini_src, sub / "helixsr.ini")
    hini = sub / "helixsr.ini"
    htext = read_text(hini) if hini.exists() else ""
    if keep_fsr4 and cur_sr and not is_helixsr(cur_sr):
        shutil.copyfile(cur_sr, sub / FSR4_COPY_NAME)
        htext = ini_set(htext, "Forwarding", "UpscalerDll", FSR4_COPY_NAME)
    elif keep_fsr4 and (sub / FSR4_COPY_NAME).exists():
        # AMD's FSR an earlier install here kept (HLX FSR 4 lists it after itself): OptiScaler now points at HelixSR
        htext = ini_set(htext, "Forwarding", "UpscalerDll", FSR4_COPY_NAME)
    elif not keep_fsr4:
        if (sub / FSR4_COPY_NAME).exists():
            (sub / FSR4_COPY_NAME).unlink()
        if hini.exists():   # don't create a settings file just to clear a setting
            htext = ini_set(htext, "Forwarding", "UpscalerDll", "")
    if hini.exists() or htext.strip():
        write_text(hini, htext)

    wanted = {
        ("Upscalers", "Dx12Upscaler"): opti_upscaler_value(text),
        ("Libraries", "FfxDx12Path"): win_path(sub / NAMES[1]),
        ("Libraries", "FfxDx12SRPath"): win_path(sub / NAMES[0]),
    }
    if ini_get(text, "FSR", "UpscalerIndex") is not None:
        wanted[("FSR", "UpscalerIndex")] = "0"   # HelixSR is the first upscaler its DLL lists
    if prev is None:
        prev = {f"{s}/{k}": ini_get(text, s, k) for (s, k) in wanted}
        backup = opti_dir / "OptiScaler.ini.helixsr-backup"
        if not backup.exists():
            shutil.copyfile(ini, backup)
    for (s, k) in wanted:   # a setting the earlier install here didn't change (HLX FSR 4 leaves FfxDx12Path alone)
        prev.setdefault(f"{s}/{k}", ini_get(text, s, k))
    for (s, k), v in wanted.items():
        text = ini_set(text, s, k, v)
    write_text(ini, text)
    marker.write_text(json.dumps({"previous": prev, "set": {f"{s}/{k}": v for (s, k), v in wanted.items()},
                                  "helixsr": helix_version(dll)}, indent=1) + "\n")
    return "OptiScaler now uses HelixSR" + (" (FSR 4 stays selectable)" if (sub / FSR4_COPY_NAME).exists() else "")


def hlx_release_dir(dll):
    """The release folder an HLX FSR 4 (Full) DLL comes from."""
    return Path(dll).parents[len(Path(RELEASE_FULL_DIR).parts) if is_hlx_full(dll) else 1]


def install_optiscaler_hlx(opti_dir, dll, text, prev, cur_sr):
    """HLX FSR 4 (3.0+) or HLX FSR 4 Full (3.2.1+) as OptiScaler's FSR upscaler (FfxDx12SRPath), as HelixSR Scaler
    carries them. They are upscalers only: OptiScaler's FidelityFX DLL (FfxDx12Path, frame generation) stays the
    game's. AMD's own FSR goes next to them as amd_fidelityfx_upscaler_dx12.amd.dll: HLX FSR 4 lists it after itself and
    hands it what it doesn't cover; HLX FSR 4 Full up to 3.3.0 runs on it, so it gets the FSR SDK DLL its release
    ships (from 3.4.0 it needs none, and a copy already there stays for HLX FSR 4)."""
    sub = opti_dir / OPTI_SUBDIR
    full = is_hlx_full(dll)
    name = HLX_FULL_NAME if full else HLX_NAME
    rel = hlx_release_dir(dll)
    copy_helix(dll, sub / NAMES[0])
    # what an earlier HelixSR (up to 2.0) put here for OptiScaler's FidelityFX DLL and HelixSR's settings, and the
    # other HLX FSR 4's log
    for n in (NAMES[1], "amd_fidelityfx_dx12.original.dll", "amd_fidelityfx_framegeneration_dx12.dll", "helixsr.ini",
              "helixsr.log", HLX_LOG if full else HLX_FULL_LOG):
        (sub / n).unlink(missing_ok=True)
    if full:
        if full_needs_amd(dll):
            shutil.copyfile(rel / RELEASE_SDK_DLL, sub / FSR4_COPY_NAME)
        if not (sub / HLX_FULL_INI).exists():   # its settings (DeepReuse): an edited copy stays
            shutil.copyfile(Path(dll).parent / HLX_FULL_INI, sub / HLX_FULL_INI)
    elif cur_sr and not is_helixsr(cur_sr):
        shutil.copyfile(cur_sr, sub / FSR4_COPY_NAME)
    wanted = {
        ("Upscalers", "Dx12Upscaler"): opti_upscaler_value(text),
        ("Libraries", "FfxDx12SRPath"): win_path(sub / NAMES[0]),
    }
    if ini_get(text, "FSR", "UpscalerIndex") is not None:
        wanted[("FSR", "UpscalerIndex")] = "0"   # HLX FSR 4 is the first upscaler its DLL lists
    marker = sub / OPTI_MARKER
    old = read_json(marker) or {}
    if prev is None:
        prev = {}
        backup = opti_dir / "OptiScaler.ini.helixsr-backup"
        if not backup.exists():
            shutil.copyfile(opti_dir / "OptiScaler.ini", backup)
    # a setting an earlier install changed that HLX FSR 4 doesn't need (FfxDx12Path) goes back to what it was
    for sk in [k for k in prev if tuple(k.split("/", 1)) not in wanted]:
        s, k = sk.split("/", 1)
        if (ini_get(text, s, k) or "") == (old.get("set", {}).get(sk) or ""):
            text = ini_set(text, s, k, prev[sk])
        prev.pop(sk)
    for (s, k), v in wanted.items():
        prev.setdefault(f"{s}/{k}", ini_get(text, s, k))
        text = ini_set(text, s, k, v)
    write_text(opti_dir / "OptiScaler.ini", text)
    marker.write_text(json.dumps({"previous": prev, "set": {f"{s}/{k}": v for (s, k), v in wanted.items()},
                                  "helixsr": release_version(rel), "upscaler": name},
                                 indent=1) + "\n")
    return f"OptiScaler now uses {name if full else HLX_NAME + ' Lite'}" + \
        (" (AMD's FSR stays selectable after it)" if not full and (sub / FSR4_COPY_NAME).exists() else "")


def scaler_record(opti_dir):
    """(Scaler's DLL name in the game, Scaler's version) from HelixSR-Scaler.files, or None. The format is the bridge's
    (scaler_record): "# version=..." and "name=..." lines; without a name line the DLL is dxgi.dll."""
    p = Path(opti_dir) / SCALER_FILES
    if not p.is_file():
        return None
    name, version = "dxgi.dll", None
    for line in read_text(p).splitlines():
        line = line.strip()
        if line.startswith("# version="):
            version = line.split("=", 1)[1].strip() or None
        elif line.startswith("name="):
            name = line.split("=", 1)[1].strip() or name
    return name, version


def scaler_launch_options(name):
    """What Steam needs so Proton loads HelixSR Scaler from the game folder (the bridge's launch_options): nothing for
    dxgi.dll, a DLL override for the other names Scaler picks when the game has its own dxgi.dll."""
    if not name or name.lower() == "dxgi.dll":
        return None
    return f'WINEDLLOVERRIDES="{Path(name).stem}=n,b"'


def bridge_python():
    """A real Python for HelixSR's bridge (it also starts the release's setup with its own interpreter, so Decky's
    bundled one won't do): the system's, else the portable one HelixSR's setup downloaded."""
    for exe in (which("python3"), HOME / ".local/share/HelixSR/python/bin/python3"):
        if exe and Path(exe).is_file() and os.access(exe, os.X_OK):
            return str(exe)
    raise RuntimeError("No Python found to run HelixSR's installer. Build HelixSR once (it downloads a Python), then "
                       "try again.")


def run_bridge(release, args, timeout=600):
    """Runs the release's helixsr_bridge.py (HelixSR Desktop's backend, unmodified) with stdin closed and returns its
    JSON answer; its error as a RuntimeError."""
    release = Path(release)
    try:
        p = subprocess.run([bridge_python(), "-I", str(release / BRIDGE), str(release), *args], env=clean_env(),
                           stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError("HelixSR's installer didn't finish in time. Nothing may have changed; press Check again.")
    line = next((l for l in reversed(p.stdout.splitlines()) if l.startswith("{")), None)
    try:
        out = json.loads(line) if line else None
    except ValueError:
        out = None
    if not isinstance(out, dict):
        decky.logger.error("bridge %s: rc %s, stdout %r, stderr %r", args[:1], p.returncode, p.stdout[-2000:],
                           p.stderr[-2000:])
        raise RuntimeError("HelixSR's installer gave no answer. The debug report (More options) has the details.")
    if not out.get("ok"):
        decky.logger.error("bridge %s: %s %s", args[:1], out.get("error"), out.get("trace", ""))
        err = str(out.get("error") or "unknown error")
        if "network is not built" in err:
            err = "HelixSR's DLSS network isn't built for this release yet: build it in HelixSR Installation above."
        raise RuntimeError(err)
    return out


def scaler_release(prefer=None):
    """The release folder to run the bridge from: the given or selected one when it can, else the newest that can."""
    local = [v for v in local_versions() if v.get("scaler")]
    for tag in (prefer, active_tag()):
        v = next((x for x in local if x["tag"] == tag), None)
        if v:
            return Path(v["dir"])
    if local:
        return Path(local[0]["dir"])
    raise RuntimeError("This needs a HelixSR 3.x release: download one in HelixSR Installation above.")


def install_scaler(folder, tag=None):
    """HelixSR Scaler (HelixSR's OptiScaler package) into a game, by HelixSR's own bridge, as HelixSR Desktop does it:
    its files next to the game's .exe (as dxgi.dll, or another name when the game has its own), the game's replaced
    files kept in HelixSR-Scaler-backup, everything listed in HelixSR-Scaler.files. Only into a game without another
    OptiScaler and without a HelixSR install of the plugin's: those have their own sections."""
    folder = Path(folder)
    dlls, opti = scan_folder(folder)
    for o in opti:
        if not is_scaler(o):
            raise RuntimeError("This game already has an OptiScaler: install HelixSR through it (OptiScaler section "
                               "below). HelixSR Scaler would replace it.")
    if any(is_helixsr(t) or is_helixsr(disabled_path(t)) for t in direct_targets(dlls)):
        raise RuntimeError("HelixSR is installed in place of the game's FSR. Remove it there first.")
    v = next((x for x in local_versions() if x["tag"] == (tag or active_tag())), None)
    if not v or not v.get("scaler"):
        raise RuntimeError("The selected HelixSR release has no HelixSR Scaler (it comes with HelixSR 3.x).")
    if not v.get("dlss_built"):
        raise RuntimeError(f"HelixSR Scaler runs HelixSR {v['version']}'s DLSS network, which isn't built yet: build it "
                           f"in HelixSR Installation above.")
    rel = Path(v["dir"])
    out = run_bridge(rel, ["install", "--game", str(folder), "--way", "scaler", "--scaler", str(rel / SCALER_PKG)])
    g = out.get("game") or {}
    msg = f"HelixSR Scaler with HelixSR {v['version']} installed. In the game, select DLSS."
    if g.get("launch_options"):
        msg += " It also needs a Steam launch option: add it below."
    return msg


def uninstall_scaler(folder):
    """HelixSR Scaler out of the game by HelixSR's bridge: its files go, the game's own come back from the backup."""
    run_bridge(scaler_release(), ["remove", "--game", str(folder)])
    return "HelixSR Scaler removed; the game's own files are back."


def refuse_official(opti_dir):
    if is_scaler(opti_dir):
        raise RuntimeError("HelixSR Scaler is installed here. Update or remove it with its buttons in the OptiScaler "
                           "section.")
    data = official_marker_data(opti_dir)
    if data is not None:
        how = "as the game's DLSS (its experimental route)" if data.get("route") == "dlss" else \
            "together with its own OptiScaler"
        raise RuntimeError(f"HelixSR {data.get('helixsr', '')} was installed here by HelixSR's own setup, {how}. Remove "
                           f"it with that setup first (run helixsr-setup.sh in Desktop Mode and answer r for this game).")


def install_optiscaler_ngx(opti_dir, dll):
    """HelixSR 1.5+, as helixsr-install.sh does it: nvngx.dll in a HelixSR folder next to OptiScaler.ini,
    Dx12Upscaler = dlss and NvngxPath = that DLL. Previous values in the marker, the original file as a backup."""
    refuse_official(opti_dir)
    ini = opti_dir / "OptiScaler.ini"
    sub = opti_dir / OPTI_SUBDIR
    if installed_kind(opti_dir) == "ffx":
        uninstall_optiscaler(opti_dir)   # an FSR-based HelixSR (1.4 and older) set up here before
    if sub.exists() and installed_kind(opti_dir) is None and any(sub.iterdir()):
        raise RuntimeError(f"There's already a folder named {OPTI_SUBDIR} next to OptiScaler.ini that neither this "
                           f"plugin nor HelixSR's installer created. Rename or remove it, then try again.")
    text = read_text(ini)
    data = ngx_marker_data(opti_dir)
    prev = data["previous"] if data else {
        "Dx12Upscaler": ini_get(text, "Upscalers", "Dx12Upscaler") or "auto",
        "NvngxPath": ini_get(text, "Libraries", "NvngxPath") or "auto"}
    backup = opti_dir / "OptiScaler.ini.helixsr-backup"
    if not backup.exists():
        shutil.copyfile(ini, backup)
    sub.mkdir(exist_ok=True)
    copy_helix(dll, sub / DLL_NGX)
    text = ini_set(text, "Upscalers", "Dx12Upscaler", "dlss")
    text = ini_set(text, "Libraries", "NvngxPath", win_path(sub / DLL_NGX))
    write_text(ini, text)
    (sub / NGX_MARKER).write_text(json.dumps({"helixsr": helix_version(dll) or "?", "previous": prev}, indent=1) + "\n")
    return f"OptiScaler now uses HelixSR {helix_version(dll)} as DLSS. Add the launch option, then pick DLSS in the game."


def uninstall_optiscaler_ngx(opti_dir):
    ini = opti_dir / "OptiScaler.ini"
    sub = opti_dir / OPTI_SUBDIR
    data = ngx_marker_data(opti_dir)
    if data is None:
        raise RuntimeError("No HelixSR 1.5+ install here.")
    if ini.exists():
        text = read_text(ini)
        for (section, key) in (("Upscalers", "Dx12Upscaler"), ("Libraries", "NvngxPath")):
            text = ini_set(text, section, key, data["previous"].get(key) or "auto")
        write_text(ini, text)
        backup = opti_dir / "OptiScaler.ini.helixsr-backup"
        if backup.exists() and backup.read_bytes() == ini.read_bytes():
            backup.unlink()   # nothing else changed: the backup is no longer needed
    for n in (DLL_NGX, NGX_MARKER, "helixsr.log", "helixsr.ini", *SEPARATE_FILES):
        (sub / n).unlink(missing_ok=True)
    try:
        sub.rmdir()
    except OSError:
        pass
    return "OptiScaler is back to its previous upscaler. Remove the launch option if you added it."


def install_marker(opti_dir):
    sub = Path(opti_dir) / OPTI_SUBDIR
    return read_json(sub / OPTI_MARKER) if (sub / OPTI_MARKER).exists() else ngx_marker_data(opti_dir)


def set_opti_disabled(opti_dir, disabled):
    """Disable: OptiScaler.ini gets its previous upscaler settings back; HelixSR's files stay in the HelixSR folder.
    Enable: HelixSR's settings again. An install made by HelixSR's own setup isn't touched."""
    refuse_official(opti_dir)
    kind = installed_kind(opti_dir)
    if kind not in ("ffx", "ngx"):
        raise RuntimeError("HelixSR isn't set up for OptiScaler here.")
    sub = opti_dir / OPTI_SUBDIR
    ini = opti_dir / "OptiScaler.ini"
    marker_file = sub / (OPTI_MARKER if kind == "ffx" else NGX_MARKER)
    data = json.loads(marker_file.read_text())
    if kind == "ffx":
        wanted = dict(data.get("set", {}))
    else:
        wanted = {"Upscalers/Dx12Upscaler": "dlss", "Libraries/NvngxPath": win_path(sub / DLL_NGX)}
    previous = data["previous"] if kind == "ffx" else \
        {"Upscalers/Dx12Upscaler": data["previous"].get("Dx12Upscaler"),
         "Libraries/NvngxPath": data["previous"].get("NvngxPath")}
    text = read_text(ini)
    for sk, value in wanted.items():
        section, key = sk.split("/", 1)
        if disabled:
            # only what still has HelixSR's value goes back (the user may have changed something since)
            if (ini_get(text, section, key) or "") == (value or ""):
                text = ini_set(text, section, key, previous.get(sk) or ("auto" if kind == "ngx" else None))
        else:
            text = ini_set(text, section, key, value)
    write_text(ini, text)
    data["disabled"] = bool(disabled)
    marker_file.write_text(json.dumps(data, indent=1) + "\n")
    return ("Disabled: OptiScaler uses its previous upscaler again; HelixSR's files stay. Enable switches back."
            if disabled else "Enabled: OptiScaler uses HelixSR again.")


def uninstall_optiscaler(opti_dir):
    ini = opti_dir / "OptiScaler.ini"
    sub = opti_dir / OPTI_SUBDIR
    marker = sub / OPTI_MARKER
    if installed_kind(opti_dir) == "ngx":
        return uninstall_optiscaler_ngx(opti_dir)
    refuse_official(opti_dir)
    if not marker.exists():
        raise RuntimeError("HelixSR wasn't set up for OptiScaler here by this plugin.")
    data = json.loads(marker.read_text())
    text = read_text(ini)
    for sk, old in data.get("previous", {}).items():
        s, k = sk.split("/", 1)
        # only put back what still has our value (the user or a reinstall may have changed it since)
        if (ini_get(text, s, k) or "") == (data.get("set", {}).get(sk) or ""):
            text = ini_set(text, s, k, old)
    write_text(ini, text)
    shutil.rmtree(sub)
    return "OptiScaler is back to its previous upscaler"


# --- setup tracking ---------------------------------------------------------------------------------------------------
# HelixSR's setup prints one header line per step and keeps each step's tools quiet, so the log alone can't tell
# "working" from "stuck". Progress comes from the step headers, the shaders compiled so far in its work folder and the
# CPU time of its process tree (read from /proc).

PHASES = [  # (log pattern, progress %, label)
    (r"\[helixsr-setup\] system:", 1, "Checking the system"),
    (r"portable Python|python\.tar\.gz", 2, "Downloading Python + numpy (one time)"),
    (r"\[helixsr-setup\] python:", 5, "Preparing the shader compiler"),
    (r"dxc-win\.zip", 5, "Downloading the shader compiler (one time)"),
    (r"shader compiler:", 7, "Starting the build"),
    (r"downloading nvngx_dlss", 8, "Downloading NVIDIA's DLSS DLL"),
    (r"1/5 weights", 10, "Step 1/5: extracting weights"),
    (r"2/5 PTX", 14, "Step 2/5: extracting the network kernels"),
    (r"3/5 fragment tables", 18, "Step 3/5: fragment tables"),
    (r"4/5 kernel sources", 40, "Step 4/5: generating shader sources"),
    (r"5/5 shaders", 50, "Step 5/5: compiling shaders"),
    (r"building the network", 10, "Building the network"),   # 1.7+: one step, with its own progress lines
    (r"HelixSR is ready|now carries the network|done: the network is built", 100, "Finished"),
    # 1.7+: after the build the setup moves on to its game installer, which the plugin leaves unanswered on purpose
    (r"looking for games with DLSS", 100, "Finished (install into games per game, below)"),
]
# 1.7+: "[helixsr-setup] [########------------]  42%  1:23  shaders 12/72"
BUILD_PROGRESS = re.compile(r"\[[#-]{5,}\]\s+(\d+)%\s+\d+:\d\d\s+(.*?)\s*$")
PROMPT_LINE = re.compile(r"\[Y/n")   # the setup's own game installer asking; never answered by the plugin
ERROR_PATTERN = re.compile(r"error|failed|traceback|no such file|not found|denied|mismatch|cannot|killed", re.I)
HLX_STEP_LINE = "[decky] building HLX FSR 4"   # the plugin's second step (3.0+), see hlx_step_script
# 3.0+: the setup itself stops at AMD's download (it asks only on a terminal); the plugin's second step builds HLX FSR 4,
# so these lines are expected once that step has run
HLX_STEP_EXPECTED = re.compile(r"AMD's file is needed for HLX FSR 4|the setup stopped \(exit 1\)")


def proc_table():
    """{pid: (ppid, comm, cmdline, cpu_seconds incl. reaped children)} from /proc; empty where /proc doesn't exist."""
    table = {}
    try:
        tick = os.sysconf("SC_CLK_TCK")
        pids = [int(d) for d in os.listdir("/proc") if d.isdigit()]
    except (OSError, ValueError, AttributeError):
        return table
    for pid in pids:
        try:
            stat = Path(f"/proc/{pid}/stat").read_text()
            comm = stat[stat.index("(") + 1:stat.rindex(")")]
            f = stat[stat.rindex(")") + 2:].split()
            cmd = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            table[pid] = (int(f[1]), comm, cmd, sum(int(x) for x in f[11:15]) / tick)
        except (OSError, ValueError, IndexError):
            continue
    return table


def setup_processes(table, root=None):
    """The setup's process tree: below root if given, else any process running HelixSR's setup (also one started by
    an older plugin version or by hand)."""
    if root is None:
        roots = [p for p, (_, _, cmd, _) in table.items()
                 if ("helixsr-setup.sh" in cmd or "helixsr_setup.py" in cmd) and
                 "helixsr" not in table.get(table[p][0], (0, "", "", 0))[2]]
    else:
        roots = [root] if root in table else []
    tree, todo = [], list(roots)
    while todo:
        p = todo.pop()
        tree.append(p)
        todo += [c for c, v in table.items() if v[0] == p]
    return tree


def short_cmd(cmd, comm):
    """'python3 trace_tables.py' instead of the full command line."""
    parts = cmd.split()
    if not parts:
        return comm
    names = [os.path.basename(x) for x in parts[:6] if not x.startswith("-")]
    script = next((n for n in names[1:] if re.search(r"\.(py|sh|exe)$", n)), "")
    return f"{names[0] if names else comm} {script}".strip()


def phase_of(lines):
    pct, label = 0, "Starting"
    hlx = False
    for line in lines:
        if HLX_STEP_LINE in line:
            hlx, pct, label = True, 60, f"Building {HLX_NAME}"
            continue
        if hlx:
            m = BUILD_PROGRESS.search(line)
            if m:
                bar = int(m.group(1))
                pct, label = 60 + int(bar * 0.39), f"{HLX_NAME}: {m.group(2)} ({bar}%)"
            elif f"done: {HLX_NAME} built" in line:
                pct, label = 100, "Finished"
            continue
        for pat, p, l in PHASES:
            if re.search(pat, line) and p >= pct:
                pct, label = p, l
        m = BUILD_PROGRESS.search(line)
        if m and pct < 100:
            bar = int(m.group(1))
            pct, label = 10 + int(bar * 0.89), f"Building the network: {m.group(2)} ({bar}%)"
    return pct, label


def shader_progress():
    """(compiled, expected) shaders in the newest setup work folder, or None before step 5."""
    try:
        works = sorted(SETUP_TMP.glob("helixsr-setup-*"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return None
    if not works:
        return None
    w = works[-1]
    sources = [p for p in (w / "kernels").rglob("*.hlsl") if not p.name.startswith("w64_")]
    done = len(list(w.glob("*.cso")))
    return (done, len(sources) * 2) if sources else None


def sha256_file(p):
    import hashlib
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read_json(p):
    try:
        return json.loads(Path(p).read_text())
    except (OSError, ValueError):
        return None


def build_only_script(script):
    """From 1.7, helixsr-setup.sh builds the network and then runs HelixSR's own game installer (which also puts its own
    OptiScaler into games). The plugin runs a copy that ends before that part ("# --- games ---"), so the installer is
    never started, whatever it would do. A script whose layout doesn't match is refused rather than run."""
    script = Path(script)
    text = script.read_text(errors="replace")
    if "helixsr_install.py" not in text:
        return script   # up to 1.6: the setup only builds
    if text.count(GAMES_MARKER) != 1 or "helixsr_install.py" in text.split(GAMES_MARKER)[0]:
        raise RuntimeError("This release's setup changed in a way this plugin version hasn't been checked against, so "
                           "it isn't run from here. Run it from Desktop Mode (Konsole: " + str(script) + ") or update "
                           "the plugin.")
    out = script.parent / BUILD_SCRIPT   # same folder: the script finds its setup/ files next to itself
    out.write_text(text.split(GAMES_MARKER)[0] + "\nexit 0\n")
    os.chmod(out, 0o755)
    return out


def setup_command(script, d, built, dlss=None):
    """Arguments for a release's setup. Up to 1.6 the script takes the HelixSR folder. From 1.7 extra arguments mean
    *game* folders, and a built network is only rebuilt with --rebuild.
    From 1.9 the setup scripts are under the HelixSR Freeware License (read and run, no modified copies), so the script
    runs unmodified: after the build, HelixSR's game installer asks its first question, gets no answer (stdin is
    /dev/null) and ends without changing any game (helixsr_install.py: EOFError -> return). Up to 1.8.1 (Apache 2.0)
    the build-only copy stays, which never starts the installer at all."""
    text = Path(script).read_text(errors="replace")
    rebuild = ["--rebuild"] if built else []
    if "--rebuild" not in text:
        return ["bash", str(script), str(d), "--yes"]
    if "HelixSR Freeware License" in text:
        # Never --yes: from 2.0 the setup hands it on to its game installer, which then installs HelixSR (Scaler or
        # the FSR drop-in) into every game it finds. Its only question in the build is the download of NVIDIA's DLSS
        # DLL: the plugin downloads that file itself (dlss) and passes it with --dlss, so nothing is asked, and the game
        # installer gets no answer (stdin is /dev/null) and changes nothing. Frame generation (about 400 MB of NVIDIA
        # downloads) is for HelixSR Scaler, which the plugin doesn't install: skipped where the setup offers --no-fg.
        no_fg = ["--no-fg"] if "--no-fg" in text else []
        return ["bash", str(script)] + rebuild + no_fg + (["--dlss", str(dlss)] if dlss else [])
    return ["bash", str(build_only_script(script)), "--yes"] + rebuild


HLX_STEP = r'''rc=$1; REL=$2; LOG=$3
DATA="${XDG_DATA_HOME:-$HOME/.local/share}/HelixSR"
SETUP="$REL/setup/helixsr_setup.py"
PY=$(sed -n 's/^\[helixsr-setup\] python: //p' "$LOG" | tail -n 1)
[ -n "$PY" ] && [ -x "$PY" ] || exit "$rc"
ST=$("$PY" "$SETUP" "$REL" --status) || exit "$rc"
case "$ST" in *network=1*) ;; *) exit "$rc" ;; esac
case "$ST" in *hlx=1*) exit "$rc" ;; esac
WRAP="$DATA/dxc-wine.sh"
WINE=$(sed -n 's/.*exec "\([^"]*\)" "[^"]*dxc\.exe".*/\1/p' "$WRAP" 2>/dev/null | head -n 1)
[ -n "$WINE" ] || { echo "[decky] HLX FSR 4 was not built: the setup's shader compiler wasn't found"; exit 4; }
ARGS=(--fg-only --no-fg --yes --dxc "$WRAP" --dxc-dir "$DATA/dxc-win/bin/x64" --wine "$WINE" --wineprefix "$DATA/wineprefix")
[ -f "$DATA/dxc-win-2609/bin/x64/dxc.exe" ] && ARGS+=(--dxc2609-dir "$DATA/dxc-win-2609/bin/x64")
echo "@LINE@ (from AMD's FSR 4 file)"
"$PY" "$SETUP" "$REL" "${ARGS[@]}"; r=$?
rm -rf "$DATA/wineprefix"
exit $r
'''.replace("@LINE@", HLX_STEP_LINE)


def hlx_step_script(d):
    """3.0+: HelixSR's setup builds HLX FSR 4 from AMD's FSR 4 driver file, which it downloads only after a yes typed
    on a terminal, or with --yes, which helixsr-setup.sh also hands to its game installer (so never passed to it). The
    setup therefore builds the network and stops at that question. This second step then runs the release's
    helixsr_setup.py with --fg-only --yes (the user agreed to AMD's download in the panel): it builds HLX FSR 4 and
    nothing else, and never starts the game installer. It uses the Python, shader compiler and Wine the setup found
    (its log line and its dxc-wine.sh). Exit code: the setup's when nothing is left to build, else this step's (4: HLX
    FSR 4 not built). None for a release without HLX FSR 4."""
    d = Path(d)
    if not (d / "setup" / "hlxfsr4").is_dir() or not (d / "setup" / "helixsr_setup.py").is_file():
        return None
    return HLX_STEP


def setup_status():
    st = read_json(SETUP_STATUS) or {}
    table = proc_table()
    tree = setup_processes(table, st.get("pid")) if st.get("pid") else []
    if not table and st.get("pid") and not SETUP_RC.exists():   # no /proc: just check the wrapper is alive
        try:
            os.kill(st["pid"], 0)
            tree = [st["pid"]]
        except OSError:
            pass
    adopted = False
    if not tree:
        stray = setup_processes(table)
        if stray and not SETUP_RC.exists():
            tree, adopted = stray, True   # e.g. started by plugin 0.2 or from Konsole
    try:
        rc = int(SETUP_RC.read_text().strip()) if SETUP_RC.exists() else None
    except ValueError:
        rc = None
    lines = tail_lines(SETUP_LOG, 2000) if SETUP_LOG.exists() else []
    hlx_step = any(HLX_STEP_LINE in l for l in lines)
    pct, label = phase_of(lines)
    shaders = shader_progress() if tree else None
    if shaders and label.startswith("Step 5") and shaders[1]:
        pct = 50 + int(49 * min(1.0, shaders[0] / shaders[1]))
        label = f"Step 5/5: compiling shaders ({shaders[0]}/{shaders[1]})"
    tag = st.get("tag")
    # the DLL the setup builds into: the release's top folder up to 1.9, HelixSR-fsrfg in 2.0, HLX FSR 4's from 3.0
    dll = release_dll(version_dir(tag)) if tag and valid_tag(tag) else None
    built = bool(dll) and has_network(dll)
    if tree:
        state = "running"
    elif rc is not None:
        state = "succeeded" if rc == 0 and built else "failed"
    elif st.get("cancelled"):
        state = "cancelled"
    elif st:
        state = "stopped"
    else:
        state = "idle"
    log_info = file_info(SETUP_LOG)
    now = time.time()
    finished = SETUP_RC.stat().st_mtime if SETUP_RC.exists() else None
    return {
        "state": state, "tag": tag, "adopted": adopted, "rc": rc, "built": built,
        "started": st.get("started"), "finished": finished, "now": now,
        "progress": 100 if state == "succeeded" else pct, "phase": label,
        "log_age": (now - log_info["mtime"]) if log_info else None,
        "cpu_seconds": round(sum(table[p][3] for p in tree if p in table), 1),
        "processes": [short_cmd(table[p][2], table[p][1]) for p in tree if p in table
                      and not re.match(r"(bash|sh|wineserver|tee)\b", table[p][1])][:4],
        "errors": [l.strip() for l in lines if ERROR_PATTERN.search(l) and not (hlx_step and HLX_STEP_EXPECTED.search(l))][-6:],
        "tail": [l for l in lines if l.strip() and not PROMPT_LINE.search(l)][-8:],
        "log_path": str(SETUP_LOG),
    }


def which(name):
    return shutil.which(name, path=clean_env()["PATH"])


# where helixsr-setup.sh (every release so far) looks for Wine itself, before a `wine` on PATH
SETUP_WINE_GLOBS = (".local/share/Steam/steamapps/common/Proton*/files/bin/wine",
                    ".steam/steam/steamapps/common/Proton*/files/bin/wine",
                    ".local/share/Steam/compatibilitytools.d/*/files/bin/wine",
                    ".steam/root/compatibilitytools.d/*/files/bin/wine")


def runnable(p):
    return p.is_file() and os.access(p, os.X_OK)


def setup_finds_wine():
    """Whether HelixSR's setup finds a Wine by itself: a Proton in the internal Steam library, or `wine` on PATH."""
    return any(runnable(w) for pat in SETUP_WINE_GLOBS for w in HOME.glob(pat)) or bool(which("wine"))


def proton_wines():
    """Every installed Proton's wine: Valve's Proton in each Steam library (the SD card's too), then custom builds."""
    found = [w for sa in steamapps_dirs() for w in sorted((sa / "common").glob("Proton*/files/bin/wine"))]
    found += [w for root in steam_roots() for w in sorted((root / "compatibilitytools.d").glob("*/files/bin/wine"))]
    out, seen = [], set()
    for w in found:
        key = os.path.realpath(w)
        if key not in seen and runnable(w):
            seen.add(key)
            out.append(w)
    return out


def setup_wine_path():
    """A folder to put first on the setup's PATH, holding a `wine` that runs a Proton the setup doesn't look for (one
    on another Steam library, e.g. the SD card, when Steam's default library is there). None when the setup finds one
    by itself or no Proton is installed. HelixSR's setup takes a `wine` from PATH, so its files stay unchanged."""
    if setup_finds_wine():
        return None
    wines = proton_wines()
    if not wines:
        return None
    real = wines[0]
    shutil.rmtree(SETUP_WINE, ignore_errors=True)
    d = SETUP_WINE / real.parents[2].name / "files" / "bin"   # the setup names the Proton by this folder
    d.mkdir(parents=True)
    w = d / "wine"
    w.write_text(f'#!/bin/sh\nexec {shlex.quote(str(real))} "$@"\n')
    w.chmod(0o755)
    return d, real


def setup_diagnostics():
    """What the setup depends on, checked the way helixsr-setup.sh looks for it."""
    data = HOME / ".local/share/HelixSR"
    out = []

    def add(name, ok, detail):
        out.append({"name": name, "ok": ok, "detail": detail})

    try:
        osr = dict(re.findall(r'^(\w+)="?([^"\n]*)"?', Path("/etc/os-release").read_text(), re.M))
        add("System", True, f"{osr.get('PRETTY_NAME', '?')} {osr.get('VERSION_ID', '')}".strip())
    except OSError:
        add("System", True, "unknown (no /etc/os-release)")
    for label, p in (("Free space (HelixSR folder)", base_dir()), ("Free space (home)", HOME)):
        try:
            q = p if p.exists() else p.parent
            free = shutil.disk_usage(q).free / 1e9
            add(label, free > 2, f"{free:.1f} GB free in {q}")
        except OSError as e:
            add(label, False, str(e))
    add("curl", bool(which("curl")), which("curl") or "missing: needed for downloads")
    try:
        p = subprocess.run(["curl", "-fsSI", "--max-time", "10", "https://github.com"], env=clean_env(),
                           capture_output=True, timeout=15)
        add("GitHub reachable", p.returncode == 0, "yes" if p.returncode == 0 else
            p.stderr.decode(errors="replace").strip()[-200:] or f"curl exit {p.returncode}")
    except (OSError, subprocess.TimeoutExpired) as e:
        add("GitHub reachable", False, str(e))
    own = next((w for pat in SETUP_WINE_GLOBS for w in HOME.glob(pat) if runnable(w)), None) or which("wine")
    wines = proton_wines()
    if own or not wines:
        add("Proton (runs the shader compiler)", bool(own), str(own) if own else
            "no Proton found: install any Proton version in Steam (e.g. run a Windows game once)")
    else:
        add("Proton (runs the shader compiler)", True, f"{wines[0]} (on another Steam library, where HelixSR's setup "
                                                       f"doesn't look: the plugin hands it to the setup)")
    py = data / "python/bin/python3"
    for label, exe in (("Portable Python", py), ("System Python", which("python3"))):
        if not exe or not Path(exe).exists():
            add(label, label == "System Python", "not installed" + (" (downloaded by the setup)" if
                                                                     label == "Portable Python" else ""))
            continue
        try:
            p = subprocess.run([str(exe), "-c", "import sys, numpy; print(sys.version.split()[0], numpy.__version__)"],
                               env=clean_env(), capture_output=True, timeout=30)
            ok = p.returncode == 0
            add(label, ok or label == "System Python",
                f"{exe}: Python/numpy {p.stdout.decode().strip()}" if ok else f"{exe}: no numpy")
        except (OSError, subprocess.TimeoutExpired) as e:
            add(label, False, f"{exe}: {e}")
    dxc = data / "dxc-win/bin/x64/dxc.exe"
    add("Shader compiler", True, f"{dxc}" if dxc.exists() else "not downloaded yet (the setup downloads it)")
    leaked = [k for k in ("PYTHONHOME", "PYTHONPATH", "LD_LIBRARY_PATH") if k in os.environ]
    add("Decky environment", True, ("cleaned for the setup: " + ", ".join(leaked)) if leaked else "clean")
    st = setup_status()
    add("Setup", st["state"] in ("idle", "running", "succeeded"),
        f"{st['state']}" + (f", exit code {st['rc']}" if st["rc"] is not None else "") +
        (f", release {st['tag']}" if st["tag"] else ""))
    return out


def write_debug_report():
    st = setup_status()
    version = getattr(decky, "DECKY_PLUGIN_VERSION", "?")
    lines = [f"HelixSR Manager {version} debug report, {time.ctime()}", "",
             "== Setup status", json.dumps(st, indent=1, default=str), "", "== Diagnostics"]
    lines += [f"[{'ok' if d['ok'] else 'PROBLEM'}] {d['name']}: {d['detail']}" for d in setup_diagnostics()]
    lines += ["", "== Downloaded releases", json.dumps(local_versions(), indent=1), "", f"== {SETUP_LOG}"]
    lines += tail_lines(SETUP_LOG, 3000) if SETUP_LOG.exists() else ["(no setup log)"]
    out = base_dir() / "helixsr-manager-debug.txt"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(lines) + "\n")
    return out



# --- clean ------------------------------------------------------------------------------------------------------------

# what a HelixSR release zip (1.2.0 - 1.4.1) and its setup put into a release folder
RELEASE_FILES = {"amd_fidelityfx_dx12.dll", "nvngx.dll", "helixsr.ini", "helixsr_weights.bin", "helixsr_kernels.pak",
                 "helixsr_setup.json", "LICENSE", "LICENSE-APACHE-2.0", "README.md", "SOURCE.md",
                 "THIRD_PARTY_NOTICES.md", "helixsr-setup.sh", "helixsr-setup.bat", "helixsr-setup.ps1",
                 "helixsr-install.sh", "helixsr-install.bat", "helixsr.log"}


def tree_size(p):
    p = Path(p)
    if p.is_file() or p.is_symlink():
        return p.lstat().st_size
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def is_release_folder(d):
    return (d / "helixsr-setup.sh").exists() or (d / "setup" / "helixsr_setup.py").exists() or \
        release_dll(d) is not None


def clean_targets():
    """Everything the plugin and HelixSR's setup downloaded or built. Only things recognizably HelixSR's: the base
    folder may be one the user picked, so it is never removed as a whole while it holds anything else."""
    base = base_dir()
    out = []
    if base.is_dir():
        for d in base.iterdir():
            if d.is_dir() and valid_tag(d.name) and is_release_folder(d):
                out.append(d)
        if is_release_folder(base):   # the plugin 0.1 layout: a release extracted straight into the base folder
            out += [base / n for n in RELEASE_FILES if (base / n).exists()]
            if (base / "setup" / "helixsr_setup.py").exists():
                out.append(base / "setup")
        if (base / "helixsr-manager-debug.txt").exists():
            out.append(base / "helixsr-manager-debug.txt")
    data = HOME / ".local/share/HelixSR"   # the setup's portable Python, shader compiler and Wine prefix
    if data.is_dir():
        out.append(data)
    for p in (SETUP_TMP, *RUNTIME_DIR.glob("*.zip")):
        if Path(p).exists():
            out.append(Path(p))
    return out


def clean_all():
    targets = clean_targets()
    freed = sum(tree_size(p) for p in targets)
    for p in targets:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p, ignore_errors=True)
        else:
            p.unlink(missing_ok=True)
    base = base_dir()
    try:
        if base.is_dir() and not any(base.iterdir()):
            base.rmdir()
    except OSError:
        pass
    for f in (SETUP_STATUS, SETUP_RC):
        f.unlink(missing_ok=True)
    s = load_settings()
    s.pop("active", None)
    save_settings(s)
    return len(targets), freed



# --- plugin -----------------------------------------------------------------------------------------------------------

class Plugin:
    games_cache = {}

    async def _main(self):
        decky.logger.info("HelixSR Manager loaded")

    async def _unload(self):
        pass   # a running setup keeps going (it records its own result); the panel picks it up again

    # settings / HelixSR itself

    async def get_helix_state(self):
        s = helix_state()
        s["setup"] = await asyncio.to_thread(setup_status)
        return s

    async def set_helix_dir(self, path):
        p = Path(os.path.expanduser(path.strip())) if path.strip() else HOME / "HelixSR"
        s = load_settings()
        s["helix_dir"] = str(p)
        s.pop("active", None)
        save_settings(s)
        return await self.get_helix_state()

    async def check_plugin_update(self, force=False):
        """Whether a newer HelixSR Manager release exists on GitHub. The panel then hands its zip to Decky's own
        installer (utilities/install_plugin), which asks the user to confirm and checks the SHA256."""
        cached = PLUGIN_UPDATE["result"]
        if cached and not force and time.time() - PLUGIN_UPDATE["checked"] < PLUGIN_UPDATE_TTL:
            return cached
        current = plugin_version()
        try:
            rel = json.loads(await asyncio.to_thread(
                run_curl, ["-H", "Accept: application/vnd.github+json", PLUGIN_RELEASES_API], 20))
            asset = next((a for a in rel.get("assets", []) if a["name"].lower().endswith(".zip")), None)
            latest = re.sub(r"^v\.?", "", rel.get("tag_name", ""))
            if not asset or not latest:
                raise RuntimeError("The latest release has no plugin zip.")
            digest = asset.get("digest") or ""
            result = {"ok": True, "current": current, "latest": latest,
                      "newer": version_key(latest) > version_key(current),
                      "url": asset["browser_download_url"],
                      "sha256": digest.split(":", 1)[1] if digest.startswith("sha256:") else "",
                      "page": rel.get("html_url", ""), "notes": (rel.get("body") or "")[:1500],
                      "published_at": rel.get("published_at")}
        except Exception as e:
            decky.logger.warning(f"plugin update check: {e}")
            return {"ok": False, "current": current, "error": "Couldn't reach GitHub to check for a plugin update."}
        PLUGIN_UPDATE.update(checked=time.time(), result=result)
        return result

    async def list_releases(self):
        """Releases from GitHub; on failure the last list fetched, flagged offline."""
        try:
            return {"ok": True, "offline": False, "releases": await asyncio.to_thread(fetch_releases)}
        except Exception as e:
            return {"ok": True, "offline": True, "error": str(e), "releases": cached_releases()}

    async def set_active(self, tag):
        if not valid_tag(tag):
            return {"ok": False, "error": "Invalid release."}
        s = load_settings()
        s["active"] = tag
        save_settings(s)
        return {"ok": True}

    async def download_release(self, tag):
        try:
            def work():
                # fresh metadata: the checksum must be the one GitHub has now (zips get replaced under the same tag)
                rel = next((r for r in fetch_releases() if r["tag"] == tag), None)
                if not rel:
                    raise RuntimeError(f"Release {tag} not found on GitHub.")
                d = version_dir(tag)
                RUNTIME_DIR.mkdir(parents=True, exist_ok=True)
                zp = RUNTIME_DIR / rel["name"]
                zp.unlink(missing_ok=True)   # the progress reads its size
                DOWNLOAD.update(tag=tag, path=str(zp), total=rel.get("size"), phase="downloading")
                run_curl(["-o", str(zp), rel["url"]], timeout=600)
                DOWNLOAD["phase"] = "verifying"
                size = zp.stat().st_size
                digest = sha256_file(zp)
                if rel.get("size") and size != rel["size"]:
                    zp.unlink()
                    raise RuntimeError(f"Download incomplete ({size} of {rel['size']} bytes). Try again.")
                if rel.get("sha256") and digest != rel["sha256"]:
                    zp.unlink()
                    raise RuntimeError("The download doesn't match GitHub's checksum (SHA256), so it wasn't used. Try "
                                       "again; if it keeps failing, the release may be changing right now.")
                DOWNLOAD["phase"] = "extracting"
                if d.exists() and d != base_dir():
                    shutil.rmtree(d)   # a clean folder per release (a re-download means a fresh setup anyway)
                extract_release(zp, d)
                zp.unlink()
                (d / DOWNLOAD_META).write_text(json.dumps({
                    "tag": tag, "sha256": digest, "size": size, "verified": bool(rel.get("sha256")),
                    "asset_updated": rel.get("asset_updated"), "downloaded_at": time.time()}, indent=1))
                return d, bool(rel.get("sha256"))
            d, verified = await asyncio.to_thread(work)
            return {"ok": True, "message": f"HelixSR {tag} downloaded{' and verified' if verified else ''}. "
                                           f"Next step: build it (setup)."}
        except Exception as e:
            decky.logger.exception("download")
            return {"ok": False, "error": str(e)}
        finally:
            DOWNLOAD.clear()

    async def get_download_status(self):
        """Progress of the download in progress, for the panel's progress bar."""
        d = dict(DOWNLOAD)
        if not d:
            return {"active": False}
        try:
            done = os.path.getsize(d["path"])
        except OSError:
            done = 0
        return {"active": True, "tag": d.get("tag"), "bytes": done, "total": d.get("total"), "phase": d.get("phase")}

    async def delete_release(self, tag):
        try:
            d = version_dir(tag)
            st = setup_status()
            if st["state"] == "running" and st["tag"] in (tag, None):
                raise RuntimeError("Its setup is running.")
            if tag == LEGACY_TAG or not d.is_dir() or base_dir().resolve() not in d.resolve().parents:
                raise RuntimeError("Only release folders this plugin downloaded can be deleted here.")
            await asyncio.to_thread(shutil.rmtree, d)
            return {"ok": True, "message": f"Deleted HelixSR {tag}. Games that have it installed keep working."}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def start_setup(self, tag):
        if (await asyncio.to_thread(setup_status))["state"] == "running":
            return {"ok": False, "error": "A setup is already running."}
        try:
            d = version_dir(tag)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        script = d / "helixsr-setup.sh"
        if not script.exists():
            return {"ok": False, "error": f"helixsr-setup.sh not found. Download HelixSR {tag} first."}
        SETUP_LOG.parent.mkdir(parents=True, exist_ok=True)
        SETUP_DIR.mkdir(parents=True, exist_ok=True)
        shutil.rmtree(SETUP_TMP, ignore_errors=True)
        SETUP_TMP.mkdir()
        if SETUP_RC.exists():
            SETUP_RC.unlink()
        env = clean_env()
        env["TMPDIR"] = str(SETUP_TMP)
        wine = setup_wine_path()
        if wine:
            env["PATH"] = f"{wine[0]}:{env['PATH']}"
        dll = release_dll(d)
        freeware = "HelixSR Freeware License" in script.read_text(errors="replace")
        nvidia = dlss_download(d) if freeware else None
        if freeware and not nvidia:
            return {"ok": False, "error": "This release's setup doesn't say where NVIDIA's DLSS DLL comes from, so the "
                                          "plugin can't build it. Update the plugin, or run its setup in Desktop Mode."}
        dlss_file = SETUP_TMP / "nvngx_dlss.dll"
        # 3.0+: after the setup, the plugin's second step builds HLX FSR 4 (hlx_step_script)
        hlx_step = hlx_step_script(d)
        hlx_file = SETUP_DIR / "hlx-fsr4-step.sh"
        hlx_file.unlink(missing_ok=True)
        if hlx_step:
            hlx_file.write_text(hlx_step)
        after = f'bash "{hlx_file}" "$rc" "{d}" "{SETUP_LOG}"; rc=$?; ' if hlx_step else ""
        try:
            cmd = setup_command(script, d, bool(dll and has_network(dll)), dlss_file if nvidia else None)
        except RuntimeError as e:
            return {"ok": False, "error": str(e)}
        with open(SETUP_LOG, "wb") as log:
            log.write(f"[decky] {time.ctime()}: running {' '.join(cmd[1:])}\n".encode())
            if wine:
                log.write(f"[decky] Proton for the shader compiler: {wine[1]} (another Steam library, where the "
                          f"setup doesn't look)\n".encode())
            log.flush()
            # A wrapper shell records the exit code in a file, so the result is known even if Decky restarts the
            # plugin meanwhile. The user agreed to NVIDIA's DLSS download in the confirmation dialog: up to 1.8.1 by
            # --yes; from 1.9 the wrapper downloads the DLL first (checked against the SHA256 HelixSR's setup names)
            # and deletes it afterwards.
            if nvidia:
                wrapper = ('echo "[helixsr-setup] downloading nvngx_dlss.dll from NVIDIA ($2)"; '
                           'curl -fsSL --retry 3 -o "$1" "$2" && [ "$(sha256sum "$1" | cut -d " " -f 1)" = "$3" ] '
                           '|| { echo "[decky] the DLSS DLL from NVIDIA could not be downloaded or verified"; false; } '
                           '&& { shift 3; "$@"; }; rc=$?; rm -f "' + str(dlss_file) + '"; ' + after +
                           'echo $rc > "$0"')
                argv = ["bash", "-c", wrapper, str(SETUP_RC), str(dlss_file), nvidia[0], nvidia[1], *cmd]
            else:
                argv = ["bash", "-c", '"$@"; rc=$?; ' + after + 'echo $rc > "$0"', str(SETUP_RC), *cmd]
            proc = subprocess.Popen(
                argv, cwd=str(d), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                start_new_session=True)
        SETUP_STATUS.write_text(json.dumps({"tag": tag, "pid": proc.pid, "started": time.time()}))
        asyncio.get_event_loop().create_task(self._wait_setup(proc))
        return {"ok": True}

    async def _wait_setup(self, proc):
        await asyncio.to_thread(proc.wait)
        st = await asyncio.to_thread(setup_status)
        await decky.emit("setup_done", st["state"] == "succeeded")

    async def cancel_setup(self):
        st = read_json(SETUP_STATUS) or {}
        table = proc_table()
        tree = setup_processes(table, st.get("pid")) if st.get("pid") else []
        tree = tree or setup_processes(table)
        if st:
            st["cancelled"] = True
            SETUP_STATUS.write_text(json.dumps(st))
        for pid in reversed(tree):
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        if st.get("pid"):
            try:
                os.killpg(st["pid"], signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        return True

    async def clean_preview(self):
        def work():
            t = clean_targets()
            return {"items": [str(p) for p in t], "bytes": sum(tree_size(p) for p in t)}
        return await asyncio.to_thread(work)

    async def clean(self):
        if (await asyncio.to_thread(setup_status))["state"] == "running":
            return {"ok": False, "error": "A setup is running. Cancel it first."}
        try:
            n, freed = await asyncio.to_thread(clean_all)
            return {"ok": True, "message": f"Removed {n} item(s), freed {freed / 1048576:.0f} MB. "
                                           f"Games with HelixSR installed keep working."}
        except Exception as e:
            decky.logger.exception("clean")
            return {"ok": False, "error": str(e)}

    async def get_setup_log(self):
        return {"path": str(SETUP_LOG), "lines": tail_lines(SETUP_LOG, 400) if SETUP_LOG.exists() else []}

    async def run_diagnostics(self):
        return await asyncio.to_thread(setup_diagnostics)

    async def save_debug_report(self):
        try:
            return {"ok": True, "message": f"Saved to {await asyncio.to_thread(write_debug_report)}"}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # games

    async def list_games(self):
        def work():
            out = []
            notes = []
            for g in all_games(notes).values():
                dlss_dirs, inputs = [], {}
                dlls, opti = scan_folder(g["path"], None, dlss_dirs, inputs)
                targets = direct_targets(dlls)
                installed = any(is_helixsr(t) and original_of(t).exists() for t in targets) or \
                    any(installed_kind(o) is not None for o in opti) or bool(dlss_dirs)
                out.append({**g, "fsr": bool(targets), "optiscaler": bool(opti), "helixsr": installed,
                            "inputs": input_labels(inputs)})
            out.sort(key=lambda x: x["name"].lower())
            self.unresolved_shortcuts = sorted(set(notes), key=str.lower)
            return out
        games = await asyncio.to_thread(work)
        self.games_cache = {g["appid"]: g for g in games}
        return games

    async def add_custom_game(self, path):
        """Adds one game's folder from another store (or anything else) to the list."""
        def work():
            p = os.path.realpath(os.path.expanduser((path or "").strip()))
            if not os.path.isdir(p):
                raise RuntimeError("That folder doesn't exist.")
            if not safe_game_folder(p):
                raise RuntimeError("Pick one game's folder, not a whole drive, library or your home folder.")
            with os.scandir(p) as it:
                subdirs = [x.path for x in it if x.is_dir()]
            if not any(has_exe(d) for d in (p, *subdirs)):
                raise RuntimeError("No Windows game (.exe) found in that folder or the folders directly inside it.")
            s = load_settings()
            lst = s.setdefault("custom_games", [])
            if p not in lst:
                lst.append(p)
                save_settings(s)
            return {"ok": True, "appid": custom_game_id(p), "message": f"Added {Path(p).name}."}
        try:
            return await asyncio.to_thread(work)
        except Exception as e:
            return {"ok": False, "error": str(e)}

    async def remove_custom_game(self, appid):
        """Removes an added folder from the list again (its files aren't touched)."""
        s = load_settings()
        s["custom_games"] = [p for p in s.get("custom_games", []) if custom_game_id(p) != appid]
        save_settings(s)
        return {"ok": True, "message": "Removed from the list. The game's files are unchanged."}

    async def get_stores(self):
        """The other stores for the panel: label, what they cover, switched on, found on this device, games found."""
        def work():
            on = enabled_stores()
            shortcuts = steam_shortcuts() if store_found("shortcuts") or store_found("unifideck") else []
            out = []
            for sid, label, desc in STORES:
                found = store_found(sid)
                count = len([g for g in store_games(sid, shortcuts) if safe_game_folder(g["path"])]) if found else 0
                out.append({"id": sid, "label": label, "description": desc, "enabled": sid in on, "found": found,
                            "count": count})
            return out
        return await asyncio.to_thread(work)

    async def set_store(self, sid, enabled):
        if sid not in {s for s, _, _ in STORES}:
            return {"ok": False, "error": "Unknown store."}
        s = load_settings()
        s.setdefault("stores", {})[sid] = bool(enabled)
        save_settings(s)
        return {"ok": True}

    async def get_unresolved_shortcuts(self):
        """Steam shortcuts (from the last game scan) that start a launcher whose game folder isn't known."""
        return getattr(self, "unresolved_shortcuts", [])

    async def home_dir(self):
        return str(HOME)

    def _game(self, appid):
        g = self.games_cache.get(appid) or all_games().get(appid)
        if not g:
            raise RuntimeError("Game not found. Refresh the list.")
        return g

    async def get_game(self, appid):
        try:
            def work():
                g = self._game(appid)
                folder = Path(g["path"])
                anticheat, dlss_dirs, inputs = [], [], {}
                dlls, opti = scan_folder(folder, anticheat, dlss_dirs, inputs)
                # a DLSS / XeSS game without FSR 3.1 or OptiScaler: DirectX 11 if the exe next to its DLL says so
                inputs_dx11 = next((dx11_info(d)["dx11_exe"] for d in inputs.values() if dx11_info(d)["dx11"]), None)
                direct = []
                for t in direct_targets(dlls):
                    orig = original_of(t)
                    helix = is_helixsr(t)
                    state = ("helixsr" if orig.exists() else "helixsr_no_backup") if helix else \
                        ("conflict" if orig.exists() else
                         "disabled" if disabled_path(t).exists() and is_helixsr(disabled_path(t)) else "original")
                    dll = t if helix else disabled_path(t) if state == "disabled" else None
                    v = helix_version(dll) if dll else None
                    direct.append({
                        "path": str(t), "rel": os.path.relpath(t, folder), "state": state, "helix_version": v,
                        "upscaler": upscaler_name(dll),
                        "near_optiscaler": near_optiscaler(t, opti), "size": t.stat().st_size,
                        **dx11_info(t.parent),
                        "check": helix_log_check(t.parent), "ini": helix_ini_values(t.parent),
                    })
                optis = []
                for o in opti:
                    st = opti_state(o, folder)
                    sub = o / OPTI_SUBDIR
                    st["check"] = scaler_check(o) if st["installed_kind"] == "scaler" else \
                        opti_hlx_check(o) if st.get("upscaler") in (HLX_NAME, HLX_FULL_NAME) else helix_log_check(sub)
                    st["opti_log"] = opti_log_check(o)
                    st["ini"] = helix_ini_values(sub)
                    st["helix_folder"] = str(sub)
                    optis.append(st)
                acks = load_settings().get("anticheat_ack", {})
                procs = game_processes(folder, steam_appid(g))
                starts = [p["started"] for p in procs if p["started"]]
                official_dlss = [{"dir": str(d), "rel": os.path.relpath(d, folder),
                                  "helix_version": helix_version(d / DLL_NGX), "check": helix_log_check(d)}
                                 for d in dlss_dirs if d not in opti]   # with OptiScaler.ini there: shown in its section
                return {"ok": True, **g, "direct": direct, "optiscaler": optis, "official_dlss": official_dlss,
                        "inputs": input_labels(inputs), "inputs_dx11": inputs_dx11,
                        # the game's own .exe first (Steam's helpers like reaper/srt-bwrap carry its app id too)
                        "running": sorted((p["name"] for p in procs), key=lambda n: ".exe" not in n.lower()),
                        "steam_busy": steam_busy(g),
                        # when the current (running) or last game session started, to judge how fresh a log is
                        "session": {"running": bool(procs), "started": min(starts) if starts else None,
                                    "last_played": game_last_played(g),
                                    "last_started": last_session_start(g["appid"]) if steam_appid(g) else None},
                        "anticheat": anticheat, "anticheat_ack": bool(acks.get(str(g["appid"])))}
            return await asyncio.to_thread(work)
        except Exception as e:
            decky.logger.exception("get_game")
            return {"ok": False, "error": str(e)}

    def _guard(self, path, installing):
        """Refuses a change to a game's files while the game runs, while Steam still writes them, or (installing only)
        in a game with anti-cheat that hasn't been acknowledged in the panel."""
        rp = os.path.realpath(path)
        game = next((g for g in all_games().values()
                     if rp == os.path.realpath(g["path"]) or rp.startswith(os.path.realpath(g["path"]) + os.sep)), None)
        if game is None:
            return
        running = sorted((r["name"] for r in game_processes(game["path"], steam_appid(game))),
                         key=lambda n: ".exe" not in n.lower())
        if running:
            raise RuntimeError(f"{game['name']} is running ({', '.join(running[:2])}). Close it first.")
        busy = steam_busy(game)
        if busy:
            raise RuntimeError(busy)
        if installing and not load_settings().get("anticheat_ack", {}).get(str(game["appid"])):
            found = []
            scan_folder(game["path"], found)
            if found:
                raise RuntimeError(f"{game['name']} ships anti-cheat ({found[0]}). Confirm the risk in the panel first.")

    def _checked_target(self, path):
        t = Path(path)
        if t.name.lower() not in NAMES or not inside_library(t):
            raise RuntimeError("Not an FSR DLL inside a Steam library.")
        return t

    def _checked_opti(self, path):
        o = Path(path)
        if not (o / "OptiScaler.ini").exists() or not inside_library(o / "OptiScaler.ini"):
            raise RuntimeError("No OptiScaler.ini in that folder.")
        return o

    async def _do(self, fn):
        try:
            return {"ok": True, "message": await asyncio.to_thread(fn)}
        except OSError as e:
            # a file operation failed: say what in plain words instead of Python's error with full paths
            decky.logger.exception("action")
            why = {errno.ENOENT: "a file it needed wasn't there", errno.EACCES: "no permission to change a file",
                   errno.EPERM: "no permission to change a file", errno.ENOSPC: "the disk is full",
                   errno.EROFS: "the drive is read-only", errno.EBUSY: "a file is in use (is the game running?)"}
            name = os.path.basename(str(e.filename)) if getattr(e, "filename", None) else ""
            return {"ok": False, "error": f"Couldn't change the game's files: {why.get(e.errno, e.strerror or 'file error')}"
                                          f"{f' ({name})' if name else ''}. Press Check again to see the current state; "
                                          f"the debug report (More options) has the details."}
        except Exception as e:
            decky.logger.exception("action")
            return {"ok": False, "error": str(e)}

    async def install_direct(self, path, ignore_dx11=False):
        def work():
            dll = built_dll()
            if dll_kind(dll) == "ngx":
                raise RuntimeError(f"HelixSR {helix_version(dll)} only works through OptiScaler (as DLSS). Pick a 1.4 "
                                   f"release to replace a game's FSR 3.1 directly.")
            self._guard(path, True)
            if not ignore_dx11:
                refuse_dx11(self._checked_target(path).parent)
            return install_direct(self._checked_target(path), dll, release_ini(active_dir()))
        return await self._do(work)

    async def uninstall_direct(self, path):
        def work():
            self._guard(path, False)
            return uninstall_direct(self._checked_target(path), release_ini(active_dir()))
        return await self._do(work)

    async def install_optiscaler(self, path, keep_fsr4, ignore_dx11=False, dlss=False, tag=None, full=False):
        """dlss: 3.0+'s HLX DLSS as OptiScaler's DLSS (NvngxPath, like 1.5) instead of HLX FSR 4 as its FSR (no longer
        offered in the panel: stock OptiScaler 0.10 never counts the Deck's GPU as DLSS-capable). tag: a downloaded
        release with HelixSR's own network (2.0.0) instead of the selected one, next to a 3.x release. full: the
        selected release's HLX FSR 4 Full (3.2.1+) instead of HLX FSR 4."""
        def work():
            self._guard(path, True)
            if not ignore_dx11:   # "Install anyway": the user knows the game runs on DirectX 12
                refuse_dx11(self._checked_opti(path))
            if tag:
                dll = own_network_dll(tag)
                return install_optiscaler(self._checked_opti(path), dll, release_ini(version_dir(tag)),
                                          bool(keep_fsr4))
            if full:
                dll = release_full_dll(active_dir())
                if not dll:
                    raise RuntimeError(f"HelixSR {active_tag()} has no {HLX_FULL_NAME}.")
                return install_optiscaler(self._checked_opti(path), dll, release_ini(active_dir()), True)
            if dlss:
                ngx = release_ngx_dll(active_dir())
                if not ngx:
                    raise RuntimeError(f"HelixSR {active_tag()} has no {HLX_DLSS_NAME}.")
                if not has_network(ngx):
                    raise RuntimeError(f"{HLX_DLSS_NAME} isn't built yet. Run the setup first.")
                return install_optiscaler_ngx(self._checked_opti(path), ngx)
            return install_optiscaler(self._checked_opti(path), built_dll(), release_ini(active_dir()),
                                      bool(keep_fsr4))
        return await self._do(work)

    async def install_scaler(self, path):
        """path: the game's folder (HelixSR's bridge finds the .exe folder in it)."""
        def work():
            if not game_folder_ok(path):
                raise RuntimeError("Not a game folder the plugin lists.")
            self._guard(path, True)
            return install_scaler(Path(path))
        return await self._do(work)

    async def uninstall_scaler(self, path):
        def work():
            if not game_folder_ok(path):
                raise RuntimeError("Not a game folder the plugin lists.")
            self._guard(path, False)
            return uninstall_scaler(Path(path))
        return await self._do(work)

    async def uninstall_optiscaler(self, path):
        def work():
            self._guard(path, False)
            return uninstall_optiscaler(self._checked_opti(path))
        return await self._do(work)

    async def set_disabled(self, path, disabled):
        """Disable (keep files) or enable a direct install (path = the DLL) or an OptiScaler install (path = folder)."""
        def work():
            self._guard(path, not disabled)
            p = Path(path)
            if p.name.lower() in NAMES:
                t = self._checked_target(path)
                return disable_direct(t) if disabled else enable_direct(t)
            return set_opti_disabled(self._checked_opti(path), bool(disabled))
        return await self._do(work)

    async def set_anticheat_ack(self, appid, on):
        s = load_settings()
        acks = s.setdefault("anticheat_ack", {})
        if on:
            acks[str(appid)] = True
        else:
            acks.pop(str(appid), None)
        save_settings(s)
        return {"ok": True}

    async def set_opti_logging(self, path, on):
        def work():
            o = self._checked_opti(path)
            ini = o / "OptiScaler.ini"
            write_text(ini, ini_set(read_text(ini), "Log", "LogToFile", "true" if on else "auto"))
            return "OptiScaler log file " + ("on (OptiScaler.log next to the game)" if on else "back to default")
        return await self._do(work)

    async def set_helix_option(self, folder, option, value):
        def work():
            f = Path(folder)
            if not inside_library(f / "helixsr.ini") or \
                    not any(is_helixsr(f / n) for n in (*NAMES, DLL_NGX, "helixsr.dll")):
                raise RuntimeError("No HelixSR install in that folder.")
            if any(is_hlx(f / n) for n in NAMES):
                raise RuntimeError(f"{HLX_NAME} has no settings file.")
            ini = f / "helixsr.ini"
            if not ini.exists():
                src = release_ini(active_dir())
                if src.exists():
                    shutil.copyfile(src, ini)
                else:
                    ini.write_text("")
            text = read_text(ini)
            if option == "network_resolution" and value in (network_resolution_options(text) or NETWORK_RESOLUTIONS):
                text = ini_set(text, "Upscaling", "NetworkResolution", value)
            elif option == "sharpening" and value in SHARPENING_MODES:
                text = ini_set(text, "Sharpening", "Mode", value)
            elif option == "model_e" and value in ("true", "false"):
                text = ini_set(text, "ModelE", "Enabled", value)
            elif option == "sharpener" and value in SHARPENERS:
                text = ini_set(text, "Sharpening", "Sharpener", value)
            elif option == "sharpness" and re.fullmatch(r"(0(\.\d+)?|1(\.0+)?)", value or ""):
                text = ini_set(text, "Sharpening", "Sharpness", value)
            elif option == "int8" and value in ("auto", "on", "off"):
                text = ini_set(text, "Upscaling", "Int8", value)
            else:
                raise RuntimeError("Unknown option.")
            # a file the plugin created only for the network switch goes away again when it's back on, so no stray
            # helixsr.ini is left in a release without a settings file (or in an install made by HelixSR's setup)
            if ini_holds_only_defaults(text, ini_defaults(f)):
                ini.unlink(missing_ok=True)
                return "Saved (back to HelixSR's default). Restart the game to apply."
            write_text(ini, text)
            return "Saved. Restart the game to apply."
        return await self._do(work)
