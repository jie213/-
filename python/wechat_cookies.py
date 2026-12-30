"""Read Youzan login cookies from the WeChat 4 Windows embedded browser.

The module is local-only: it reads WeChat's Chromium cookie SQLite database,
decrypts the cookie values with the DPAPI-protected key in ``Local State`` and
returns cookies for ``youzan.com`` hosts. Nothing is sent over the network.

WeChat keeps its cookie database open without file sharing while it is
running, so a normal read can fail with ``PermissionError``. On Windows the
module then duplicates the already-open file handle from the WeChat
process(es) with ``DuplicateHandle`` and reads the same file object. This
avoids stopping WeChat and never changes WeChat's data.

Tested with WeChat for Windows 4.1.9.55 (cookie encryption prefix ``v10``,
AES-256-GCM, cookie DB schema version 24). Other versions may use a different
cookie encryption scheme; pass a cookie JSON file instead if this fails.
"""

from __future__ import annotations

import base64
import csv
import ctypes
import ctypes.wintypes as wt
import hashlib
import json
import os
import sqlite3
import subprocess
import tempfile
from pathlib import Path

try:  # imported lazily so the rest of the module can still be inspected on non-Windows
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
except Exception:  # pragma: no cover - dependency is declared in requirements.txt
    AESGCM = None


class WeChatCookieError(RuntimeError):
    """Raised when WeChat cookies cannot be read or decrypted."""


# ---------------------------------------------------------------------------
# Windows helpers
# ---------------------------------------------------------------------------

if os.name == "nt":
    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _nt = ctypes.WinDLL("ntdll")

    class _HandleEntry(ctypes.Structure):
        # SYSTEM_HANDLE_TABLE_ENTRY_INFO_EX
        _fields_ = [
            ("Object", ctypes.c_void_p),
            ("UniqueProcessId", ctypes.c_size_t),
            ("HandleValue", ctypes.c_size_t),
            ("GrantedAccess", ctypes.c_ulong),
            ("CreatorBackTraceIndex", ctypes.c_ushort),
            ("ObjectTypeIndex", ctypes.c_ushort),
            ("HandleAttributes", ctypes.c_ulong),
            ("Reserved", ctypes.c_ulong),
        ]

    class _DataBlob(ctypes.Structure):
        _fields_ = [("cbData", wt.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    _k32.OpenProcess.restype = wt.HANDLE
    _k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    _k32.DuplicateHandle.argtypes = [
        wt.HANDLE, wt.HANDLE, wt.HANDLE, ctypes.POINTER(wt.HANDLE),
        wt.DWORD, wt.BOOL, wt.DWORD,
    ]
    _k32.DuplicateHandle.restype = wt.BOOL
    _k32.GetFinalPathNameByHandleW.restype = wt.DWORD
    _k32.GetFinalPathNameByHandleW.argtypes = [wt.HANDLE, wt.LPWSTR, wt.DWORD, wt.DWORD]
    _k32.GetCurrentProcess.restype = wt.HANDLE
    _k32.CloseHandle.argtypes = [wt.HANDLE]
    _k32.GetFileSizeEx.argtypes = [wt.HANDLE, ctypes.POINTER(ctypes.c_longlong)]
    _k32.GetFileSizeEx.restype = wt.BOOL
    _k32.SetFilePointerEx.argtypes = [wt.HANDLE, ctypes.c_longlong, ctypes.c_void_p, wt.DWORD]
    _k32.SetFilePointerEx.restype = wt.BOOL
    _k32.ReadFile.argtypes = [
        wt.HANDLE, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.c_void_p,
    ]
    _k32.ReadFile.restype = wt.BOOL
    _nt.NtQuerySystemInformation.restype = wt.LONG
    _nt.NtQuerySystemInformation.argtypes = [wt.ULONG, ctypes.c_void_p, wt.ULONG, ctypes.POINTER(wt.ULONG)]


def _system_handles():
    """Return (entry_array, backing_buffer) from NtQuerySystemInformation."""
    if os.name != "nt":
        raise WeChatCookieError("WeChat cookie extraction is only available on Windows")
    size = 1 << 21
    while size <= (1 << 29):
        buf = ctypes.create_string_buffer(size)
        needed = wt.ULONG(0)
        status = _nt.NtQuerySystemInformation(64, buf, size, ctypes.byref(needed))
        if status == 0:
            num = ctypes.c_size_t.from_buffer(buf, 0).value
            offset = ctypes.sizeof(ctypes.c_size_t) * 2
            return (_HandleEntry * num).from_buffer(buf, offset), buf
        if (status & 0xFFFFFFFF) == 0xC0000004:  # STATUS_INFO_LENGTH_MISMATCH
            size = max(size * 2, int(needed.value) + (1 << 20))
            continue
        raise WeChatCookieError(
            "NtQuerySystemInformation failed (0x%08X). "
            "Try closing WeChat completely and listing cookies again." % (status & 0xFFFFFFFF)
        )
    raise WeChatCookieError("The Windows handle table is unexpectedly large")


def _wechat_pids():
    """Return PIDs of the running WeChat processes (Weixin.exe / WeChatAppEx.exe)."""
    try:
        out = subprocess.run(
            ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, timeout=20,
        ).stdout
    except Exception as exc:  # noqa: BLE001
        raise WeChatCookieError("tasklist failed: %s" % exc) from exc
    text = out.decode("mbcs", "ignore")
    pids = set()
    for row in csv.reader(text.splitlines()):
        if len(row) >= 2 and row[0].strip().lower() in ("weixin.exe", "wechatappex.exe", "wechat.exe"):
            try:
                pids.add(int(row[1]))
            except ValueError:
                pass
    return pids


def _file_type_index():
    """Learn the ObjectTypeIndex for File handles from one handle we own."""
    import msvcrt

    fd, tmp = tempfile.mkstemp(prefix="yzd-handle-", suffix=".tmp")
    try:
        os.write(fd, b"x")
        h = msvcrt.get_osfhandle(fd)
        entries, _keep = _system_handles()
        me = os.getpid()
        for e in entries:
            if e.UniqueProcessId == me and e.HandleValue == h:
                return int(e.ObjectTypeIndex)
        raise WeChatCookieError("Could not find our own test handle in the system handle table")
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
        try:
            os.unlink(tmp)
        except OSError:
            pass


def _read_file_handle(handle):
    size = ctypes.c_longlong(0)
    if not _k32.GetFileSizeEx(handle, ctypes.byref(size)):
        raise OSError(ctypes.get_last_error(), "GetFileSizeEx")
    _k32.SetFilePointerEx(handle, 0, None, 0)
    buf = ctypes.create_string_buffer(size.value)
    read = wt.DWORD(0)
    if not _k32.ReadFile(handle, buf, size.value, ctypes.byref(read), None):
        raise OSError(ctypes.get_last_error(), "ReadFile")
    return buf.raw[:read.value]


def _read_locked_cookies(targets):
    """Read locked Cookies files by duplicating WeChat's open file handles.

    ``targets`` is an iterable of Path objects. Returns {normcase(abspath): bytes}.
    """
    targets = {os.path.normcase(os.path.abspath(str(p))): str(p) for p in targets}
    found = {}
    if not targets or os.name != "nt":
        return found
    pids = _wechat_pids()
    if not pids:
        return found
    ftype = _file_type_index()
    entries, _keep = _system_handles()
    me = _k32.GetCurrentProcess()
    process_handles = {}

    def get_process(pid):
        if pid not in process_handles:
            process_handles[pid] = _k32.OpenProcess(0x40, False, pid)  # PROCESS_DUP_HANDLE
        return process_handles[pid]

    try:
        for e in entries:
            pid = int(e.UniqueProcessId)
            if pid not in pids or e.ObjectTypeIndex != ftype:
                continue
            hp = get_process(pid)
            if not hp:
                continue
            out = wt.HANDLE()
            if not _k32.DuplicateHandle(hp, wt.HANDLE(e.HandleValue), me, ctypes.byref(out), 0, False, 2):
                continue
            try:
                pathbuf = ctypes.create_unicode_buffer(1024)
                n = _k32.GetFinalPathNameByHandleW(out, pathbuf, 1024, 0)
                if n:
                    p = pathbuf.value
                    if p.startswith("\\\\?\\"):
                        p = p[4:]
                    key = os.path.normcase(os.path.abspath(p))
                    if key in targets and key not in found:
                        try:
                            found[key] = _read_file_handle(out)
                        except OSError:
                            pass
            finally:
                _k32.CloseHandle(out)
    finally:
        for h in process_handles.values():
            if h:
                _k32.CloseHandle(h)
    return found


# ---------------------------------------------------------------------------
# DPAPI / cookie decryption
# ---------------------------------------------------------------------------

def _dpapi_unprotect(blob: bytes) -> bytes:
    if os.name != "nt":
        raise WeChatCookieError("DPAPI is only available on Windows")
    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob), ctypes.c_void_p, ctypes.c_void_p,
        ctypes.c_void_p, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wt.BOOL
    buf = ctypes.create_string_buffer(blob, len(blob))
    blob_in = _DataBlob(len(blob), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    )
    if not ok:
        raise WeChatCookieError("Windows could not unprotect the WeChat cookie key (DPAPI error %d)" % ctypes.get_last_error())
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        _k32.LocalFree(blob_out.pbData)


def _master_key(web_root: Path) -> bytes:
    state = web_root / "Local State"
    try:
        j = json.loads(state.read_text(encoding="utf-8"))
        protected = base64.b64decode(j["os_crypt"]["encrypted_key"])
    except Exception as exc:  # noqa: BLE001
        raise WeChatCookieError("Could not read the WeChat cookie key from %s: %s" % (state, exc)) from exc
    if not protected.startswith(b"DPAPI"):
        raise WeChatCookieError("Unsupported os_crypt.encrypted_key format in WeChat Local State")
    return _dpapi_unprotect(protected[5:])


def _decrypt_cookie(host: str, enc: bytes, key: bytes) -> str:
    """Decrypt one Chromium cookie value (v10, WeChat 4 uses AES-256-GCM)."""
    if AESGCM is None:
        raise WeChatCookieError("The 'cryptography' package is required to decrypt WeChat cookies")
    if not enc.startswith(b"v10"):
        raise WeChatCookieError("Unsupported WeChat cookie encryption prefix %r" % enc[:3])
    ct = enc[3:]
    # WeChat 4.x: 12-byte nonce + ciphertext + 16-byte tag; plaintext starts
    # with SHA-256(host_key) for cookie DB schema >= 24.
    plain = AESGCM(key).decrypt(ct[:12], ct[12:], None)
    expected = hashlib.sha256(host.encode("utf-8")).digest()
    if plain[:32] == expected:
        plain = plain[32:]
    return plain.decode("utf-8", "replace")


def _cookie_rows_from_db(data: bytes, key: bytes):
    """Return decrypted youzan cookie rows from the SQLite database bytes."""
    fd, tmp = tempfile.mkstemp(prefix="yzd-cookies-", suffix=".sqlite")
    try:
        os.write(fd, data)
        os.close(fd)
        fd = None
        con = sqlite3.connect(tmp)
        try:
            rows = con.execute(
                "SELECT host_key, name, value, encrypted_value, path, last_access_utc "
                "FROM cookies WHERE host_key LIKE '%youzan%'"
            ).fetchall()
        finally:
            con.close()
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass

    out = []
    for host, name, value, enc, path, last_access in rows:
        if enc:
            try:
                value = _decrypt_cookie(host, bytes(enc), key)
            except Exception as exc:  # noqa: BLE001
                raise WeChatCookieError(
                    "Failed to decrypt cookie %s for %s: %s" % (name, host, exc)
                ) from exc
        else:
            value = value or ""
        out.append({
            "domain": host, "name": name, "value": value, "path": path or "/",
            "last_access_utc": int(last_access or 0),
        })
    return out


def _wechat_web_root() -> Path:
    appdata = os.environ.get("APPDATA")
    if not appdata:
        raise WeChatCookieError("APPDATA is not set; cannot locate WeChat's data directory")
    return Path(appdata) / "Tencent" / "xwechat" / "radium" / "web"


def extract_wechat_youzan_cookies(web_root: str | os.PathLike | None = None):
    """Return (cookies, metadata) read from the local WeChat 4 cookie store.

    Each cookie is a dict with domain/name/value/path. Runs only on Windows.
    """
    if os.name != "nt":
        raise WeChatCookieError("Automatic cookie import is only supported on Windows")
    web_root = Path(web_root) if web_root else _wechat_web_root()
    if not web_root.is_dir():
        raise WeChatCookieError(
            "WeChat's Chromium data directory was not found: %s. "
            "Open the course in WeChat for Windows once, or pass cookieFile." % web_root
        )
    key = _master_key(web_root)
    cookie_files = sorted((web_root / "profiles").glob("*/Network/Cookies"))
    cookie_files = [p for p in cookie_files if p.is_file()]
    if not cookie_files:
        raise WeChatCookieError("No WeChat browser cookie databases were found under %s" % web_root)

    # Try normal reads first; most files are not locked.
    blobs = {}
    locked = []
    for p in cookie_files:
        try:
            blobs[p] = p.read_bytes()
        except PermissionError:
            locked.append(p)
        except OSError:
            continue
    if locked:
        dup = _read_locked_cookies(locked)
        for p in locked:
            b = dup.get(os.path.normcase(os.path.abspath(str(p))))
            if b is not None:
                blobs[p] = b
    if not blobs:
        raise WeChatCookieError(
            "WeChat's cookie database is locked and could not be read. "
            "Make sure WeChat for Windows is running, or pass cookieFile."
        )

    best = None
    best_score = -1
    best_source = None
    for p, data in blobs.items():
        try:
            rows = _cookie_rows_from_db(data, key)
        except Exception:
            continue
        if not rows:
            continue
        has_session = any(r["name"] == "KDTSESSIONID" for r in rows)
        score = max((r.get("last_access_utc") or 0) for r in rows)
        if has_session and score > best_score:
            best, best_score, best_source = rows, score, p

    if best is None:
        raise WeChatCookieError(
            "No Youzan login cookies were found in WeChat. "
            "Open the purchased course inside WeChat with the purchasing account first."
        )
    meta = {"source": str(best_source), "profile": best_source.parent.parent.name if best_source else None}
    return best, meta


# ---------------------------------------------------------------------------
# Cookie JSON file format (fallback for advanced users / other browsers)
# ---------------------------------------------------------------------------

def load_cookie_file(path: str | os.PathLike):
    """Load a JSON cookie export accepted by --cookie-file.

    Accepted shapes: a list of {domain|host_key, name, value[, path]} objects,
    or {"cookies": [...]} (Cookie-Editor style keys are accepted).
    """
    j = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    rows = j.get("cookies", []) if isinstance(j, dict) else j
    if not isinstance(rows, list):
        raise WeChatCookieError("Cookie JSON must be an array or {\"cookies\": [...]}")
    out = []
    for r in rows:
        host = r.get("domain") or r.get("host_key") or r.get("host")
        name = r.get("name")
        value = r.get("value", "")
        if not host or not name:
            raise WeChatCookieError("Each cookie needs at least a domain and a name")
        if "youzan" not in str(host).lower():
            continue
        out.append({"domain": host, "name": name, "value": value, "path": r.get("path", "/")})
    if not out:
        raise WeChatCookieError("No youzan.com cookies were found in %s" % path)
    return out


if __name__ == "__main__":  # tiny diagnostic: print cookie names only, never values
    try:
        cookies, info = extract_wechat_youzan_cookies()
        print(json.dumps({"ok": True, "count": len(cookies),
                          "names": sorted({c["name"] for c in cookies}),
                          "profile": info.get("profile")}, ensure_ascii=False))
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        raise SystemExit(1)
