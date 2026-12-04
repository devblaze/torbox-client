"""A subset of the qBittorrent Web API v2, enough for Sonarr/Radarr.

Sonarr/Radarr add this service as a "qBittorrent" download client. They log in,
poll ``/torrents/info``, push magnets/torrent files to ``/torrents/add``, read
``/torrents/files`` and, after import, call ``/torrents/delete``. We translate
all of that to TorBox operations and our local download state.
"""
from __future__ import annotations

import ipaddress
import logging
import os
import secrets
import shutil
import socket
import time
from collections import OrderedDict
from urllib.parse import urljoin, urlparse

import httpx
from fastapi import APIRouter, Cookie, Depends, Request, Response
from fastapi.responses import JSONResponse, PlainTextResponse

from . import bencode, runtime, worker
from .config import settings
from .store import (
    STATE_CLOUD,
    STATE_COMPLETED,
    STATE_DOWNLOADING,
    STATE_ERROR,
    STATE_QUEUED,
    Torrent,
    store,
)
from .torbox_client import TorBoxDuplicateError, client

log = logging.getLogger("qbit")

# Active login sessions (SID cookie values). Cleared on restart; the *arr apps
# simply log in again after a 403. Bounded so a client that never reuses its
# cookie can't grow this without limit; oldest sessions are evicted first.
_MAX_SESSIONS = 512
_SESSIONS: "OrderedDict[str, None]" = OrderedDict()

public = APIRouter()   # login, no auth required
api = APIRouter()      # everything else, auth required


def _credentials_ok(username: str, password: str) -> bool:
    # compare_digest on both fields to avoid leaking either via timing.
    user_ok = secrets.compare_digest(username, settings.qbit_user)
    pass_ok = secrets.compare_digest(password, settings.qbit_pass)
    return user_ok and pass_ok


# Per-IP login throttle: slows brute-forcing of the credentials.
_LOGIN_MAX_FAILS = 10
_LOGIN_WINDOW = 300  # seconds
_failed_logins: "OrderedDict[str, tuple[int, float]]" = OrderedDict()  # ip -> (count, window_start)


def _login_blocked(ip: str) -> bool:
    entry = _failed_logins.get(ip)
    if not entry:
        return False
    count, start = entry
    if time.time() - start > _LOGIN_WINDOW:
        _failed_logins.pop(ip, None)
        return False
    return count >= _LOGIN_MAX_FAILS


def _record_login_failure(ip: str) -> None:
    now = time.time()
    count, start = _failed_logins.get(ip, (0, now))
    if now - start > _LOGIN_WINDOW:
        count, start = 0, now
    _failed_logins[ip] = (count + 1, start)
    _failed_logins.move_to_end(ip)
    while len(_failed_logins) > 1024:
        _failed_logins.popitem(last=False)


# --------------------------------------------------------------------------- #
# auth
# --------------------------------------------------------------------------- #
async def require_auth(SID: str | None = Cookie(default=None)) -> None:
    if SID and SID in _SESSIONS:
        return
    # Match qBittorrent: unauthenticated calls get 403.
    from fastapi import HTTPException
    raise HTTPException(status_code=403, detail="Forbidden")


@public.post("/api/v2/auth/login")
async def login(request: Request) -> Response:
    ip = request.client.host if request.client else "unknown"
    if _login_blocked(ip):
        log.warning("Login throttled for %s (too many failures)", ip)
        return PlainTextResponse("Fails.", status_code=200)
    form = await request.form()
    username = form.get("username", "")
    password = form.get("password", "")
    if _credentials_ok(username, password):
        _failed_logins.pop(ip, None)
        sid = secrets.token_hex(16)
        _SESSIONS[sid] = None
        while len(_SESSIONS) > _MAX_SESSIONS:
            _SESSIONS.popitem(last=False)
        resp = PlainTextResponse("Ok.")
        resp.set_cookie("SID", sid, httponly=True, samesite="lax", path="/")
        return resp
    _record_login_failure(ip)
    return PlainTextResponse("Fails.", status_code=200)


@api.post("/api/v2/auth/logout")
async def logout(SID: str | None = Cookie(default=None)) -> Response:
    if SID:
        _SESSIONS.pop(SID, None)
    return PlainTextResponse("Ok.")


# --------------------------------------------------------------------------- #
# app info
# --------------------------------------------------------------------------- #
@api.get("/api/v2/app/version")
async def app_version() -> Response:
    return PlainTextResponse(settings.qbit_app_version)


@api.get("/api/v2/app/webapiVersion")
async def webapi_version() -> Response:
    return PlainTextResponse(settings.qbit_webapi_version)


@api.get("/api/v2/app/preferences")
async def preferences() -> Response:
    return JSONResponse({
        "save_path": settings.save_path_base,
        "temp_path_enabled": False,
        "temp_path": settings.save_path_base,
        "queueing_enabled": False,
        "dht": True,
        "max_ratio_enabled": False,
        "max_ratio": -1,
        "max_ratio_act": 0,
        "max_seeding_time_enabled": False,
        "max_seeding_time": -1,
        "create_subfolder_enabled": True,
        "start_paused_enabled": False,
        "auto_delete_mode": 0,
        "listen_port": settings.listen_port,
    })


@api.get("/api/v2/app/buildInfo")
async def build_info() -> Response:
    return JSONResponse({
        "bitness": 64, "boost": "1.83.0", "libtorrent": "1.2.19",
        "openssl": "3.0.0", "qt": "5.15.2", "zlib": "1.3",
    })


# --------------------------------------------------------------------------- #
# transfer info
# --------------------------------------------------------------------------- #
@api.get("/api/v2/transfer/info")
async def transfer_info() -> Response:
    dl = sum(t.dlspeed for t in store.all())
    return JSONResponse({
        "dl_info_speed": dl, "dl_info_data": 0,
        "up_info_speed": 0, "up_info_data": 0,
        "dl_rate_limit": int(runtime.get("max_download_speed") * (1 << 20)),
        "up_rate_limit": 0,
        "dht_nodes": 0, "connection_status": "connected",
    })


# --------------------------------------------------------------------------- #
# categories
# --------------------------------------------------------------------------- #
@api.get("/api/v2/torrents/categories")
async def categories() -> Response:
    cats = store.categories()
    return JSONResponse({
        name: {"name": name, "savePath": path or os.path.join(settings.save_path_base, name)}
        for name, path in cats.items()
    })


@api.post("/api/v2/torrents/createCategory")
async def create_category(request: Request) -> Response:
    form = await request.form()
    name = form.get("category", "")
    save_path = form.get("savePath", "") or os.path.join(settings.save_path_base, name)
    if name:
        store.set_category(name, save_path)
    return PlainTextResponse("Ok.")


@api.post("/api/v2/torrents/editCategory")
async def edit_category(request: Request) -> Response:
    return await create_category(request)


@api.post("/api/v2/torrents/removeCategories")
async def remove_categories(request: Request) -> Response:
    form = await request.form()
    for name in (form.get("categories", "") or "").split("\n"):
        if name.strip():
            store.remove_category(name.strip())
    return PlainTextResponse("Ok.")


@api.post("/api/v2/torrents/setCategory")
async def set_category(request: Request) -> Response:
    form = await request.form()
    category = form.get("category", "")
    hashes = (form.get("hashes", "") or "").split("|")
    for h in hashes:
        t = store.get(h.strip())
        if t:
            t.category = category
            store.upsert(t)
    return PlainTextResponse("Ok.")


# --------------------------------------------------------------------------- #
# torrent listing
# --------------------------------------------------------------------------- #
def _qbit_state(t: Torrent) -> str:
    if t.state == STATE_ERROR:
        return "error"
    if t.state == STATE_COMPLETED:
        # pausedUP, not the newer stoppedUP: both mean the same thing to a
        # current *arr, but stoppedUP only landed in Sonarr v4.0.5.1710 and
        # Radarr v5.5.3.8819. Older builds drop it into their `default:` arm,
        # which reports the item as still Downloading, and
        # CompletedDownloadService.Check() bails unless the status is Completed
        # — so they would stop importing entirely. pausedUP is understood by
        # every version. Don't "modernise" this.
        return "pausedUP"  # finished + safe to import/remove
    if t.state == STATE_DOWNLOADING:
        return "downloading"
    if t.state == STATE_QUEUED:
        return "metaDL"
    # Cloud phase. A torrent TorBox has already finished is waiting for a local
    # download slot, not stalled — Sonarr renders stalledDL as "The download is
    # stalled with no connections", which is both wrong and alarming here.
    if t.cloud_progress >= 0.999:
        return "queuedDL"
    return "downloading" if t.dlspeed > 0 else "stalledDL"


def _to_qbit(t: Torrent) -> dict:
    progress = t.progress
    amount_left = max(int(t.size * (1 - progress)), 0)
    completed = t.size - amount_left
    eta = int(amount_left / t.dlspeed) if t.dlspeed > 0 and amount_left > 0 else 8640000
    save_path = t.save_path or (
        os.path.join(settings.save_path_base, t.category) if t.category else settings.save_path_base
    )
    content_path = t.content_path or os.path.join(save_path, t.name)
    now = int(time.time())
    return {
        "hash": t.hash,
        "infohash_v1": t.hash,
        "infohash_v2": "",
        "name": t.name,
        "magnet_uri": f"magnet:?xt=urn:btih:{t.hash}",
        "size": t.size,
        "total_size": t.size,
        "progress": progress,
        "dlspeed": t.dlspeed,
        "upspeed": 0,
        "dl_limit": -1,
        "up_limit": -1,
        "priority": 0,
        "num_seeds": 0,
        "num_complete": 0,
        "num_leechs": 0,
        "num_incomplete": 0,
        "ratio": 0.0,
        # 0, not -1. Sonarr/Radarr gate removal on HasReachedSeedLimit(), which
        # only consults a limit when it is >= 0 (or -2, meaning "use the client's
        # global"). -1 means "unlimited", so both branches are skipped, the item
        # never counts as done seeding, and "Remove Completed Downloads" never
        # fires. With 0 against our ratio of 0.0 the limit reads as already met.
        # This also drives CanMoveFiles, so -1 silently turned every import into
        # a copy instead of a move.
        "ratio": 0.0,
        "ratio_limit": 0,
        "max_ratio": -1,
        "eta": eta,
        "state": _qbit_state(t),
        "category": t.category or "",
        "tags": "",
        "tracker": "http://127.0.0.1:6969/announce",
        "trackers_count": 1,
        "comment": "",
        "has_metadata": True,
        "private": False,
        "isPrivate": False,
        "super_seeding": False,
        "force_start": False,
        "seq_dl": False,
        "f_l_piece_prio": False,
        "save_path": save_path,
        "content_path": content_path,
        "download_path": save_path,
        "added_on": t.added_on or now,
        "completion_on": t.completion_on or 0,
        "seen_complete": 0,
        "completed": completed,
        "downloaded": completed,
        "downloaded_session": completed,
        "uploaded": 0,
        "uploaded_session": 0,
        "amount_left": amount_left,
        "time_active": max(now - (t.added_on or now), 0),
        "seeding_time": 0,
        "seeding_time_limit": 0,  # same reasoning as ratio_limit
        # Explicitly unlimited. Left absent it deserializes to -2 ("use global"),
        # and a global inactive-seeding limit would then be measured against
        # last_activity, making every torrent instantly removable.
        "max_seeding_time": -1,
        "inactive_seeding_time_limit": -1,
        "last_activity": t.last_update or now,
        "reannounce": 0,
        "auto_tmm": False,
        "availability": 1.0 if progress >= 1 else -1.0,
    }


@api.get("/api/v2/torrents/info")
async def torrents_info(category: str | None = None, hashes: str | None = None) -> Response:
    items = store.all()
    if category is not None:
        items = [t for t in items if t.category == category]
    if hashes:
        wanted = {h.lower() for h in hashes.split("|")}
        items = [t for t in items if t.hash in wanted]
    return JSONResponse([_to_qbit(t) for t in items])


@api.get("/api/v2/torrents/properties")
async def torrent_properties(hash: str) -> Response:
    t = store.get(hash)
    if not t:
        return JSONResponse({}, status_code=404)
    q = _to_qbit(t)
    return JSONResponse({
        "save_path": q["save_path"],
        "creation_date": q["added_on"],
        "piece_size": 0,
        "pieces_num": 0,
        "pieces_have": 0,
        "total_wasted": 0,
        "total_downloaded": q["completed"],
        "total_downloaded_session": q["completed"],
        "total_uploaded": 0,
        "total_uploaded_session": 0,
        "dl_speed": t.dlspeed,
        "dl_limit": -1,
        "up_speed": 0,
        "up_limit": -1,
        "total_size": t.size,
        "addition_date": q["added_on"],
        "completion_date": t.completion_on or -1,
        "seeding_time": 0,
        "time_elapsed": q["time_active"],
        "last_seen": q["last_activity"],
        "nb_connections": 0,
        "nb_connections_limit": 100,
        "peers": 0,
        "peers_total": 0,
        "seeds": 0,
        "seeds_total": 0,
        "share_ratio": 0.0,
        "reannounce": 0,
        "comment": "",
        "created_by": "",
        "has_metadata": True,
        "private": False,
        "is_private": False,
        "eta": q["eta"],
    })

@api.get("/api/v2/torrents/files")
async def torrent_files(hash: str) -> Response:
    t = store.get(hash)
    if not t:
        return JSONResponse([])
    done = t.state == STATE_COMPLETED
    out = []
    for idx, f in enumerate(t.files):
        out.append({
            "index": idx,
            "name": f.get("name", ""),
            "size": int(f.get("size") or 0),
            "progress": 1.0 if done else t.local_progress,
            "priority": 1,
            "is_seed": done,
            "piece_range": [0, 0],
            "availability": 1.0 if done else -1.0,
        })
    return JSONResponse(out)

@api.get("/api/v2/torrents/trackers")
async def torrent_trackers(hash: str) -> Response:
    t = store.get(hash)
    if not t:
        return JSONResponse([], status_code=404)
    return JSONResponse([
        {
            "url": "** [DHT] **",
            "status": 2,
            "tier": -1,
            "num_peers": 0,
            "num_seeds": 0,
            "num_leeches": 0,
            "num_downloaded": 0,
            "msg": "",
        },
    ])

# --------------------------------------------------------------------------- #
# add / delete
# --------------------------------------------------------------------------- #
# .torrent files are a few KiB; cap fetched/uploaded bodies well above that.
_MAX_TORRENT_BYTES = 20 * 1024 * 1024


def _host_is_public(host: str) -> bool:
    """True only if every A/AAAA record for host is a public address.

    Blocks SSRF to loopback/private/link-local/reserved ranges (e.g. the cloud
    metadata endpoint) when Sonarr/Radarr hand us an indexer download URL.
    """
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return False
    return True


async def _fetch_torrent_url(url: str) -> bytes:
    """Fetch a .torrent over HTTP with SSRF and size protection.

    Redirects are followed manually so each hop's host is re-validated, and the
    body is streamed with a hard size cap so a huge response can't exhaust RAM.
    """
    async with httpx.AsyncClient(follow_redirects=False, timeout=60) as c:
        for _ in range(5):  # bounded redirect chain
            parsed = urlparse(url)
            if parsed.scheme not in ("http", "https") or not parsed.hostname:
                raise ValueError(f"unsupported torrent URL: {url!r}")
            if not _host_is_public(parsed.hostname):
                raise ValueError(f"refusing to fetch internal address: {parsed.hostname}")
            async with c.stream("GET", url) as r:
                if r.is_redirect and "location" in r.headers:
                    url = urljoin(url, r.headers["location"])
                    continue
                r.raise_for_status()
                buf = bytearray()
                async for chunk in r.aiter_bytes(65536):
                    buf.extend(chunk)
                    if len(buf) > _MAX_TORRENT_BYTES:
                        raise ValueError("torrent file exceeds size limit")
                return bytes(buf)
        raise ValueError("too many redirects fetching torrent URL")


async def _create_or_adopt(create, infohash: str | None) -> dict:
    """Add the torrent to TorBox, or adopt the copy TorBox already has.

    TorBox refuses a second add of the same infohash with "Download already
    queued". That is not a failure — the torrent is sitting in the account,
    usually finished — so find it in the listing and carry on, rather than
    dropping Sonarr/Radarr's grab on the floor.
    """
    try:
        return await create()
    except TorBoxDuplicateError:
        if not infohash:
            raise
        for entry in await client.my_list():
            if str(entry.get("hash", "")).lower() == infohash.lower():
                log.info("TorBox already had %s — adopting id=%s", infohash, entry.get("id"))
                return {"torrent_id": entry.get("id"), "hash": entry.get("hash"),
                        "name": entry.get("name")}
        raise


async def _add_magnet(magnet: str, category: str) -> None:
    infohash = bencode.infohash_from_magnet(magnet)
    data = await _create_or_adopt(lambda: client.add_magnet(magnet), infohash)
    _record_added(data, infohash, category, name_hint=_magnet_name(magnet))


async def _add_torrent_bytes(content: bytes, category: str) -> None:
    infohash = bencode.infohash_from_torrent(content)
    name = bencode.torrent_name(content)
    data = await _create_or_adopt(lambda: client.add_torrent_file(content), infohash)
    _record_added(data, infohash, category, name_hint=name)


def _magnet_name(magnet: str) -> str | None:
    from urllib.parse import parse_qs, urlparse
    dn = parse_qs(urlparse(magnet).query).get("dn")
    return dn[0] if dn else None


def _record_added(data: dict, infohash: str | None, category: str, name_hint: str | None) -> None:
    tb_hash = str(data.get("hash", "")).lower() or None
    hash_ = (infohash or tb_hash)
    if not hash_:
        log.warning("Could not determine infohash for added torrent: %s", data)
        return
    existing = store.get(hash_)
    t = existing or Torrent(hash=hash_, name=name_hint or data.get("name") or hash_)
    t.torbox_id = data.get("torrent_id", t.torbox_id)
    t.category = category or t.category
    if name_hint and (not t.name or t.name == t.hash):
        t.name = name_hint
    if not t.added_on:
        t.added_on = int(time.time())
    t.save_path = os.path.join(settings.save_path_base, t.category) if t.category else settings.save_path_base
    if t.state in ("", STATE_QUEUED) or existing is None:
        t.state = STATE_QUEUED
    store.upsert(t)
    if existing is None:
        store.add_event(t.hash, t.name, t.category, "added",
                        detail=f"sent to TorBox (id={t.torbox_id})", size=t.size)
    log.info("Queued %s (torbox_id=%s category=%s)", t.name, t.torbox_id, t.category)


@api.post("/api/v2/torrents/add")
async def torrents_add(request: Request) -> Response:
    form = await request.form()
    category = form.get("category", "") or ""
    if category:
        store.set_category(category, os.path.join(settings.save_path_base, category))

    added = 0
    # URLs / magnets (newline-separated).
    urls_raw = form.get("urls", "") or ""
    for line in urls_raw.splitlines():
        url = line.strip()
        if not url:
            continue
        try:
            if url.startswith("magnet:"):
                await _add_magnet(url, category)
            elif url.startswith("http://") or url.startswith("https://"):
                content = await _fetch_torrent_url(url)
                await _add_torrent_bytes(content, category)
            else:
                continue
            added += 1
        except Exception as exc:  # noqa: BLE001
            log.exception("Failed to add url %s: %s", url, exc)

    # Uploaded .torrent files (field name "torrents").
    for upload in form.getlist("torrents"):
        try:
            # Read one byte past the cap to detect oversize without buffering it all.
            content = await upload.read(_MAX_TORRENT_BYTES + 1)
            if len(content) > _MAX_TORRENT_BYTES:
                raise ValueError("uploaded torrent exceeds size limit")
            await _add_torrent_bytes(content, category)
            added += 1
        except Exception as exc:  # noqa: BLE001
            log.exception("Failed to add uploaded torrent: %s", exc)

    if added == 0:
        return PlainTextResponse("Fails.", status_code=200)
    return PlainTextResponse("Ok.")


def _delete_local(t: Torrent) -> None:
    """Remove the downloaded content (file or root folder) from local disk."""
    # A torrent we gave its own folder is removed by that folder; otherwise by
    # each top-level name TorBox reported.
    made_root = worker._root_folder(t.name, t.files)
    roots = {made_root} if made_root else worker._top_segments(t.files)
    for root in roots:
        if not root:
            continue
        try:
            # Refuses paths that escape download_dir (e.g. a file named "../x").
            path = worker._safe_dest(t.category, root)
        except ValueError as exc:
            log.warning("Refusing unsafe delete for %s: %s", t.name, exc)
            continue
        try:
            if os.path.isdir(path):
                shutil.rmtree(path, ignore_errors=True)
            elif os.path.isfile(path):
                os.remove(path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Could not delete %s: %s", path, exc)


@api.post("/api/v2/torrents/delete")
async def torrents_delete(request: Request) -> Response:
    form = await request.form()
    hashes = form.get("hashes", "") or ""
    delete_files = (form.get("deleteFiles", "false") or "false").lower() in {"true", "1"}
    targets = store.all() if hashes == "all" else [store.get(h) for h in hashes.split("|")]

    for t in targets:
        if not t:
            continue
        if delete_files:
            _delete_local(t)
        if settings.delete_from_torbox_on_remove and t.torbox_id:
            try:
                await client.control(t.torbox_id, "delete")
            except Exception as exc:  # noqa: BLE001
                log.warning("TorBox delete failed for %s: %s", t.torbox_id, exc)
        store.delete(t.hash)
        worker.forget(t.hash)
        # Sonarr/Radarr remove a download right after importing it, so for a
        # completed torrent this event effectively means "transferred".
        detail = "files deleted" if delete_files else "files kept"
        event = "removed" if t.state == STATE_COMPLETED else "abandoned"
        store.add_event(t.hash, t.name, t.category, event, detail=detail, size=t.size)
        log.info("Removed %s (deleteFiles=%s)", t.name, delete_files)
    return PlainTextResponse("Ok.")


# --------------------------------------------------------------------------- #
# no-op endpoints Sonarr/Radarr may call — accept and ignore.
# --------------------------------------------------------------------------- #
_NOOP_PATHS = [
    "pause", "resume", "recheck", "reannounce", "setForceStart",
    "setSuperSeeding", "topPrio", "bottomPrio", "setShareLimits",
    "setAutoManagement", "setLocation", "rename", "addTags", "removeTags",
    "toggleSequentialDownload",
]


def _register_noops() -> None:
    for name in _NOOP_PATHS:
        async def _noop() -> Response:  # noqa: ANN202
            return PlainTextResponse("Ok.")
        api.add_api_route(f"/api/v2/torrents/{name}", _noop, methods=["POST"])


_register_noops()
