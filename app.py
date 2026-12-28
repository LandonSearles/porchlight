"""Porchlight, a home dashboard: live Tapo and Blink cameras, shortcuts and server stats."""
import asyncio, base64, contextlib, getpass, hashlib, hmac, html, ipaddress, json, logging
import os, re, secrets, sys, time
from collections import deque
from pathlib import Path
from urllib.parse import quote, urlparse, parse_qs

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

DATA = Path(os.environ.get("DATA_DIR", "/data"))
PORT = int(os.environ.get("PORT", "8200"))
LAN = os.environ.get("LAN", "")
RTSP_PORT = int(os.environ.get("RTSP_PORT", "554"))
HERE = Path(__file__).parent
BLINK_LIVE_SECONDS = 90
GAME_PORTS = range(25565, 25601)
GAME_NAMES = json.loads(os.environ.get("GAME_NAMES") or "{}")
# Where each brand keeps its HD and small local streams.
BRANDS = {
    "tapo": ("stream1", "stream2"),
    "reolink": ("Preview_01_main", "Preview_01_sub"),
    "amcrest": ("cam/realmonitor?channel=1&subtype=0", "cam/realmonitor?channel=1&subtype=1"),
    "hikvision": ("Streaming/Channels/101", "Streaming/Channels/102"),
    "other": None,
}
log = logging.getLogger("porchlight")


# ---------- settings on disk ----------
def write_private(path, obj):
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(obj, f, indent=2)
    os.replace(tmp, path)


class Config:
    path = DATA / "config.json"

    def __init__(self):
        self.d = {
            "secret": secrets.token_hex(32),
            "password": None,
            "tapo": [],  # every local-stream camera, whatever its brand
            "games": {},
            "ui": {},
            "links": [],  # filled in from what's running, the first time it starts
        }
        if self.path.exists():
            self.d.update(json.loads(self.path.read_text()))
        else:
            self.save()

    def save(self):
        write_private(self.path, self.d)


def hash_password(pw, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return base64.b64encode(salt).decode() + "$" + base64.b64encode(h).decode()


def check_password(pw, stored):
    salt = base64.b64decode(stored.split("$")[0])
    return hmac.compare_digest(hash_password(pw, salt), stored)


# ---------- how each household has arranged its page ----------
THEMES = ("slate", "ocean", "forest", "plum", "sand", "black", "contrast")
BUILT_IN = {"links": "Shortcuts", "games": "Minecraft", "stats": "Server"}
STATS = ("cpu", "mem", "storage", "system", "network", "temp", "uptime")


def clean_ui(u):
    """Keep only settings the page understands, so a bad save can't break it."""
    u = u if isinstance(u, dict) else {}

    def pick(key, allowed, src=u):
        return src.get(key) if src.get(key) in allowed else allowed[0]

    def text(v, size):
        return " ".join(str(v or "").split())[:size]

    sections, seen = [], set()
    for x in u.get("sections") if isinstance(u.get("sections"), list) else []:
        if not isinstance(x, dict) or len(sections) >= 24:
            continue
        sid, kind = str(x.get("id", "")), x.get("type")
        if not re.fullmatch(r"[a-z0-9]{1,16}", sid) or sid in seen or kind not in ("cams", *BUILT_IN):
            continue
        if (kind in BUILT_IN or sid in BUILT_IN) and sid != kind:
            continue
        seen.add(sid)
        sections.append({"id": sid, "type": kind, "name": text(x.get("name"), 30) or BUILT_IN.get(kind, "Cameras"),
                         "width": pick("width", ("full", "half"), x), "hidden": x.get("hidden") is True})
    default = [{"id": "links", "type": "links", "name": "Shortcuts"},
               {"id": "outdoor", "type": "cams", "name": "Outdoor"}, {"id": "indoor", "type": "cams", "name": "Indoor"},
               {"id": "games", "type": "games", "name": "Minecraft"}, {"id": "stats", "type": "stats", "name": "Server"}]
    any_cams = any(x["type"] == "cams" for x in sections)
    for x in default:  # everything built in is always there, though it may be hidden
        if x["id"] not in seen and not (x["type"] == "cams" and any_cams):
            sections.append({**x, "width": "full", "hidden": False})
    key = re.compile(r"[bn]:[\w-]{1,40}").fullmatch
    cams = {k: {"place": str(v.get("place") or "")[:16], "hidden": v.get("hidden") is True}
            for k, v in list(u.get("cams").items())[:200] if key(k) and isinstance(v, dict)
            } if isinstance(u.get("cams"), dict) else {}
    accent = str(u.get("accent") or "")
    stats = u.get("stats") if isinstance(u.get("stats"), dict) else {}
    show = [x for x in stats["show"] if x in STATS] if isinstance(stats.get("show"), list) else list(STATS)
    return {
        "title": text(u.get("title"), 30) or "Porchlight",
        "theme": pick("theme", THEMES), "mode": pick("mode", ("auto", "light", "dark")),
        "accent": accent.lower() if re.fullmatch(r"#[0-9a-fA-F]{6}", accent) else "",
        "corners": pick("corners", ("round", "soft", "square")), "camsize": pick("camsize", ("medium", "small", "large")),
        "linkstyle": pick("linkstyle", ("cards", "compact")), "hideoff": u.get("hideoff") is True,
        "sections": sections, "cams": cams,
        "order": [k for k in u["order"] if isinstance(k, str) and key(k)][:200] if isinstance(u.get("order"), list) else [],
        "stats": {"style": pick("style", ("bars", "rings", "numbers", "graphs"), stats), "show": list(dict.fromkeys(show))},
    }


# ---------- video relay ----------
def mime_for(init):
    """Build the exact codec string the browser needs from the MP4 header."""
    codecs = []
    i = init.find(b"avcC")
    if i > 0:
        codecs.append("avc1.%02x%02x%02x" % tuple(init[i + 5 : i + 8]))
    i = init.find(b"hvcC")
    if i > 0:
        b = init[i + 4 :]
        compat = int(f"{int.from_bytes(b[2:6], 'big'):032b}"[::-1], 2)
        tier = "H" if b[1] & 0x20 else "L"
        cons = b[6:12].rstrip(b"\0")
        codecs.append(
            f"hvc1.{['', 'A', 'B', 'C'][b[1] >> 6]}{b[1] & 31}.{compat:X}.{tier}{b[12]}"
            + "".join(f".{x:X}" for x in cons)
        )
    if b"mp4a" in init:
        codecs.append("mp4a.40.2")
    return f'video/mp4; codecs="{",".join(codecs)}"'


class Relay:
    """One ffmpeg per camera, shared by every open browser.

    Cameras only allow a couple of connections, so viewers never connect to
    them directly. Every fragment starts on a keyframe, which means a viewer
    can join, or skip, at any fragment.
    """

    all = {}

    def __init__(self, key, args, feeder=None, limit=None):
        self.key, self.args, self.feeder, self.limit = key, args, feeder, limit
        self.clients, self.init, self.proc = set(), None, None
        self.task = asyncio.create_task(self.run())

    @classmethod
    def join(cls, key, args, feeder=None, limit=None):
        relay = cls.all.get(key)
        if relay is None:
            relay = cls.all[key] = cls(key, args, feeder, limit)
        q = asyncio.Queue(maxsize=12)
        if relay.init:
            q.put_nowait(relay.init)
        relay.clients.add(q)
        return relay, q

    def leave(self, q):
        self.clients.discard(q)
        if not self.clients:
            asyncio.get_running_loop().call_later(4, self.stop_if_idle)

    def stop_if_idle(self):
        if not self.clients:
            self.task.cancel()

    def send(self, item):
        for q in self.clients:
            if q.full():
                q.get_nowait()
            q.put_nowait(item)

    async def box(self):
        r = self.proc.stdout
        head = await r.readexactly(8)
        size = int.from_bytes(head[:4], "big")
        if size == 1:
            head += await r.readexactly(8)
            size = int.from_bytes(head[8:], "big")
        return head[4:8], head + await r.readexactly(size - len(head))

    async def pump(self):
        init = b""
        frag = b""
        while True:
            # the first picture can take a while on a waking Blink camera
            kind, data = await asyncio.wait_for(self.box(), 40 if not self.init else 20)
            if kind in (b"ftyp", b"moov"):
                init += data
                if kind == b"moov":
                    self.init = init
                    self.send(init)
            elif kind == b"moof":
                frag = data
            elif kind == b"mdat":
                self.send(frag + data)

    async def run(self):
        feed = err = None
        reason = "The camera stopped sending video."
        tail = []
        try:
            self.proc = await asyncio.create_subprocess_exec(
                "ffmpeg", "-hide_banner", "-loglevel", "error", *self.args,
                "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "copy",
                "-c:a", "aac", "-ar", "44100", "-ac", "1", "-b:a", "64k",
                "-f", "mp4", "-movflags", "frag_keyframe+empty_moov+default_base_moof",
                "pipe:1",
                stdin=asyncio.subprocess.PIPE if self.feeder else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )

            async def errors():
                async for line in self.proc.stderr:
                    tail.append(line.decode(errors="replace"))
                    del tail[:-20]

            err = asyncio.create_task(errors())
            if self.feeder:
                feed = asyncio.create_task(self.feeder(self.proc.stdin))
            async with asyncio.timeout(self.limit):
                await self.pump()
        except asyncio.CancelledError:
            reason = None
        except asyncio.IncompleteReadError:
            if err:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(err, 2)
            text = "".join(tail)
            if feed and feed.done() and not feed.cancelled() and feed.exception():
                log.warning("%s: %r", self.key, feed.exception())
                reason = "Blink didn't start the live view. Wait a few seconds and try again."
            elif "401" in text or "nauthorized" in text:
                reason = "The camera rejected the username or password."
            elif re.search("refused|timed out|No route|unreachable", text):
                reason = "Can't reach the camera. Check its IP address and that it's powered on."
        except TimeoutError:
            reason = "Live view ended to save battery." if self.limit and self.init else "The camera didn't send any video."
        except Exception:
            log.exception("relay %s", self.key)
        finally:
            if Relay.all.get(self.key) is self:
                del Relay.all[self.key]
            if self.proc and self.proc.returncode is None:
                self.proc.kill()
            for t in (feed, err):
                if t:
                    t.cancel()
            await asyncio.gather(*(t for t in (feed, err) if t), return_exceptions=True)
            if self.proc:
                await self.proc.wait()
            if reason:
                log.info("%s ended: %s", self.key, reason)
            self.send({"end": reason or "Reconnecting\u2026"})


def camera_url(cam, quality):
    login = quote(cam["user"], safe="")
    if cam["password"]:
        login += ":" + quote(cam["password"], safe="")
    if login:
        login += "@"
    brand = cam.get("brand", "tapo")
    if brand == "other":
        u = urlparse(cam["ip"])
        path = u.path + (f"?{u.query}" if u.query else "")
        return f"rtsp://{login}{u.hostname}:{u.port or RTSP_PORT}{path}"
    return f"rtsp://{login}{cam['ip']}:{RTSP_PORT}/{BRANDS[brand][quality == 'sd']}"


def camera_args(cam, quality):
    return [
        "-rtsp_transport", "tcp", "-timeout", "8000000", "-fflags", "+genpts",
        "-use_wallclock_as_timestamps", "1", "-i", camera_url(cam, quality),
    ]


# ---------- Minecraft servers ----------
async def minecraft_ping(port, host="127.0.0.1"):
    """Ask a Minecraft server for its status, as the game's server list does.

    Returns None if nothing is on the port, or {"ok": False} if something is
    but it doesn't answer, which is what a frozen server looks like.
    """
    try:
        r, w = await asyncio.wait_for(asyncio.open_connection(host, port), 2)
    except (OSError, TimeoutError):
        return None

    def varint(n):
        out = b""
        while True:
            out += bytes([n & 127 | (128 if n > 127 else 0)])
            n >>= 7
            if not n:
                return out

    async def read_varint():
        n = 0
        for i in range(5):
            b = (await r.readexactly(1))[0]
            n |= (b & 127) << 7 * i
            if b < 128:
                return n
        raise ValueError

    try:
        name = host.encode()
        hello = b"\0" + varint(767) + varint(len(name)) + name + port.to_bytes(2, "big") + b"\1"
        w.write(varint(len(hello)) + hello + b"\1\0")
        async with asyncio.timeout(6):
            await read_varint()
            await read_varint()
            size = await read_varint()
            if size > 2_000_000:
                raise ValueError
            d = json.loads(await r.readexactly(size))
        players = d.get("players") or {}
        return {
            "ok": True, "online": int(players.get("online", 0)), "max": int(players.get("max", 0)),
            "who": [str(p.get("name", ""))[:20] for p in (players.get("sample") or [])[:12]],
        }
    except (OSError, TimeoutError, ValueError, TypeError, AttributeError, asyncio.IncompleteReadError):
        return {"ok": False}
    finally:
        w.close()


class Games:
    def __init__(self, cfg):
        self.cfg, self.now = cfg, {}

    async def loop(self):
        while True:
            try:
                saved = self.cfg.d["games"]
                ports = sorted({*GAME_PORTS, *map(int, saved)})
                found = await asyncio.gather(*map(minecraft_ping, ports))
                self.now = {str(p): x for p, x in zip(ports, found) if x}
                # Only a real answer adds a server, so other software isn't listed.
                new = [p for p, x in self.now.items() if x["ok"] and p not in saved]
                for p in new:
                    saved[p] = GAME_NAMES.get(p, f"Minecraft on {p}")
                if new:
                    self.cfg.save()
            except Exception:
                log.exception("minecraft status")
            await asyncio.sleep(30)

    def list(self):
        return [{"id": p, "name": n, **(self.now.get(p) or {"off": True})}
                for p, n in sorted(self.cfg.d["games"].items(), key=lambda x: int(x[0]))]


# ---------- Blink ----------
class BlinkLink:
    path = DATA / "blink.json"

    def __init__(self):
        self.status, self.message = "signed_out", ""
        self.blink = self.session = None
        self.lock = asyncio.Lock()

    async def fresh(self, data):
        from blinkpy.auth import Auth
        from blinkpy.blinkpy import Blink

        if self.session:
            await self.session.close()
        self.session = ClientSession()
        self.blink = Blink(refresh_rate=55, session=self.session)
        self.blink.auth = Auth(data, no_prompt=True, session=self.session, callback=self.save)

    def save(self):
        # Blink's own login token is kept; the account password never is.
        d = {k: v for k, v in self.blink.auth.login_attributes.items() if k != "password"}
        write_private(self.path, d)

    def ready(self):
        self.blink.auth.data["password"] = None
        self.save()
        self.status, self.message = "ready", ""

    async def sign_in(self, email, password):
        from blinkpy.auth import BlinkTwoFARequiredError

        async with self.lock:
            await self.fresh({"username": email, "password": password})
            try:
                ok = await self.blink.start()
            except BlinkTwoFARequiredError:
                self.status, self.message = "needs_code", ""
                return
            except Exception:
                log.exception("blink sign in")
                self.status, self.message = "signed_out", "Couldn't reach Blink. Try again in a minute."
                return
            if ok:
                self.ready()
            else:
                self.status = "signed_out"
                self.message = "Blink didn't accept that sign-in. Check the email and password."

    async def send_code(self, code):
        async with self.lock:
            if self.status != "needs_code":
                return
            try:
                ok = await self.blink.send_2fa_code(code)
            except Exception:
                log.exception("blink code")
                ok = False
            if ok:
                self.ready()
            else:
                self.message = "That code didn't work. Try again, or start over for a new one."

    async def sign_out(self):
        async with self.lock:
            self.path.unlink(missing_ok=True)
            self.status, self.message = "signed_out", ""
            if self.session:
                await self.session.close()
            self.blink = self.session = None

    async def resume(self):
        from blinkpy import api

        async with self.lock:
            await self.fresh(json.loads(self.path.read_text()))
            auth = self.blink.auth
            token = await api.oauth_refresh_token(auth, auth.refresh_token, auth.hardware_id)
            if not token:
                raise PermissionError
            await auth._process_token_data(token)
            self.save()
            self.blink.setup_urls()
            await self.blink.get_homescreen()
            self.blink.last_refresh = int(time.time())
            if not await self.blink.setup_post_verify():
                raise ConnectionError
            self.status, self.message = "ready", ""

    async def loop(self):
        from blinkpy.auth import UnauthorizedError

        fails = 0
        while True:
            wait = 60
            try:
                if self.status == "ready":
                    async with self.lock:
                        if self.blink:
                            await self.blink.refresh()
                elif self.status in ("signed_out", "error") and self.path.exists():
                    await self.resume()
                fails = 0
            except (PermissionError, UnauthorizedError):
                fails += 1
                self.status = "error"
                self.message = "Blink signed this dashboard out. Sign in again in Settings."
                wait = min(3600, 120 * 2**fails)
            except Exception as e:
                log.warning("blink refresh: %r", e)
                if self.status != "ready":
                    self.status, self.message = "error", "Can't reach Blink right now. Retrying."
            await asyncio.sleep(wait)

    def camera(self, cid):
        if self.blink and self.status == "ready":
            for cam in self.blink.cameras.values():
                if str(cam.camera_id) == cid:
                    return cam
        raise web.HTTPNotFound()

    def list(self):
        out = []
        if self.blink and self.status == "ready":
            for name, cam in self.blink.cameras.items():
                ts = parse_qs(urlparse(cam.thumbnail or "").query).get("ts", [None])[0]
                img = cam.image_from_cache
                out.append({
                    "id": str(cam.camera_id), "name": name,
                    "photo": hashlib.md5(img).hexdigest()[:10] if img else None,
                    "taken": int(ts) if ts and ts.isdigit() else None,
                    "clip": hashlib.md5((cam.clip or "").encode()).hexdigest()[:10]
                    if cam.video_from_cache else None,
                    "battery_low": str(cam.battery_state or "").lower() == "low",
                })
        return out

    async def snap(self, cid):
        cam = self.camera(cid)
        before = cam.thumbnail
        async with self.lock:
            await cam.snap_picture()
            for _ in range(5):
                await asyncio.sleep(5)
                self.blink.last_refresh -= 60  # due again, without re-downloading everything
                await self.blink.refresh()
                cam = self.camera(cid)
                if cam.thumbnail != before:
                    return True
        return False

    def feeder(self, cid):
        async def feed(stdin):
            try:
                async with await self.camera(cid).init_livestream() as stream:
                    async with contextlib.aclosing(stream.iter_mpegts()) as chunks:
                        async for chunk in chunks:
                            stdin.write(chunk)
                            await stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass
            finally:
                stdin.close()  # lets ffmpeg finish, so the viewer hears about it

        return feed


# ---------- finding apps on this server ----------
KNOWN_APPS = {
    "AMP": r"^amp\b|cubecoders", "AdGuard Home": "adguard", "Pi-hole": "pi-?hole", "Immich": "immich",
    "Jellyfin": "jellyfin", "Plex": r"\bplex\b", "Emby": r"\bemby\b", "Jellyseerr": "jellyseerr",
    "Overseerr": "overseerr", "Seerr": r"\bseerr\b", "Sonarr": "sonarr", "Radarr": "radarr",
    "Lidarr": "lidarr", "Prowlarr": "prowlarr", "Bazarr": "bazarr", "SABnzbd": "sabnzbd",
    "qBittorrent": "qbittorrent", "Transmission": r"transmission web", "Home Assistant": "home assistant",
    "Nextcloud": "nextcloud", "Portainer": "portainer", "Homarr": "homarr", "Grafana": "grafana",
    "Uptime Kuma": "uptime kuma", "Nginx Proxy Manager": "nginx proxy manager", "Vaultwarden": "vaultwarden",
    "Paperless": "paperless", "Frigate": "frigate", "Gitea": "gitea", "Syncthing": "syncthing",
    "Cockpit": r"\bcockpit\b", "Proxmox": "proxmox", "TrueNAS": "truenas", "Webmin": "webmin",
}
# Never web pages, and some of these log or block strangers who knock.
SKIP_PORTS = {21, 22, 23, 25, 53, 111, 139, 445, 465, 587, 853, 993, 995, 2049, 3306, 5432, 6379, 27017, *GAME_PORTS}
PLAIN_TITLES = re.compile(r"(please )?(log ?in|sign ?in|home|index|welcome|dashboard|loading.*|)", re.I)


def listening_ports():
    """Ports open to the network. Ones only this server can reach are left out."""
    ports = set()
    for name in ("tcp", "tcp6"):
        with contextlib.suppress(OSError):
            for line in Path(f"/proc/net/{name}").read_text().splitlines()[1:]:
                local, state = line.split()[1], line.split()[3]
                addr, port = local.split(":")
                local_only = addr.endswith("7F") if len(addr) == 8 else (
                    addr == "0" * 24 + "01000000" or addr.startswith("0" * 16 + "FFFF0000") and addr.endswith("7F"))
                if state == "0A" and not local_only:
                    ports.add(int(port, 16))
    return sorted(ports - SKIP_PORTS - {PORT})


def app_name(title, body, port):
    title = re.sub(r"\s+", " ", html.unescape(title)).strip()
    plain = PLAIN_TITLES.fullmatch(title)
    # The page's text is only a clue when its title says nothing useful,
    # because dashboards often mention other apps by name.
    for text in (title, body) if plain else (title,):
        for name, pattern in KNOWN_APPS.items():
            if re.search(pattern, text, re.I):
                return name
    return f"Port {port}" if plain else re.split(r" [-|\u2013\u2014\u00b7] ", title)[0][:40]


async def look_at(session, port):
    for scheme in ("http", "https"):
        path = "/"
        try:
            for _ in range(5):
                async with session.get(f"{scheme}://127.0.0.1:{port}{path}", ssl=False, allow_redirects=False) as r:
                    to = urlparse(r.headers.get("Location", ""))
                    if r.status in (301, 302, 303, 307, 308):
                        if (to.scheme and to.scheme != scheme) or (to.port or port) != port:
                            break  # leads to another app, or to HTTPS on this port
                        path = "/" + to.path.lstrip("/") + (f"?{to.query}" if to.query else "")
                        continue
                    page = (await r.content.read(200_000)).decode(errors="replace")
                    if r.status == 401 or (r.status < 400 and "html" in r.headers.get("Content-Type", "")):
                        t = re.search(r"<title[^>]*>(.*?)</title>", page, re.S | re.I)
                        return {"name": app_name(t[1] if t else "", page, port),
                                "url": str(port) if scheme == "http" else f"https:{port}"}
                    break
        except TimeoutError:
            return None  # something is there, but it isn't a web page
        except (ClientError, OSError, ValueError):
            pass
    return None


async def find_apps():
    async with ClientSession(timeout=ClientTimeout(total=4)) as session:
        found = await asyncio.gather(*(look_at(session, p) for p in listening_ports()))
    apps = {}
    for app in found:  # lowest port first, so an app's extra panels don't crowd the list
        if app:
            apps.setdefault(app["name"], app)
    return list(apps.values())


async def first_run(cfg):
    if "found_apps" in cfg.d:
        return
    try:
        if not cfg.d["links"]:
            apps = await find_apps()
            if not cfg.d["links"]:  # unless one was added by hand meanwhile
                cfg.d["links"] = [{"id": secrets.token_hex(4), **a} for a in apps[:24]]
        cfg.d["found_apps"] = True
        cfg.save()
    except Exception:
        log.exception("finding apps")


# ---------- server stats ----------
class Stats:
    def __init__(self):
        self.last, self.cpu = self.ticks(), 0
        self.net_last, self.net = (time.monotonic(), *self.traffic()), (0, 0)
        self.history = deque(maxlen=240)  # one hour, every 15 seconds

    @staticmethod
    def ticks():
        v = [int(x) for x in Path("/proc/stat").read_text().split("\n")[0].split()[1:9]]
        return sum(v), v[3] + v[4]

    @staticmethod
    def traffic():
        """Bytes in and out of the network card that reaches the internet."""
        with contextlib.suppress(OSError, ValueError, IndexError):
            card = next((l.split()[0] for l in Path("/proc/net/route").read_text().splitlines()[1:]
                         if l.split()[1] == "00000000"), None)
            for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
                name, _, rest = line.partition(":")
                if name.strip() == card:
                    v = rest.split()
                    return int(v[0]), int(v[8])
        return 0, 0

    @staticmethod
    def temperature():
        """The hottest processor sensor, or None on machines without one."""
        temps = []
        for chip in Path("/sys/class/hwmon").glob("*"):
            with contextlib.suppress(OSError):
                if (chip / "name").read_text().strip() in ("coretemp", "k10temp", "zenpower", "cpu_thermal"):
                    for t in chip.glob("temp*_input"):
                        with contextlib.suppress(OSError, ValueError):
                            temps.append(int(t.read_text()) / 1000)
        return round(max(temps)) if temps else None

    @staticmethod
    def memory():
        mem = {l.split(":")[0]: int(l.split()[1]) for l in Path("/proc/meminfo").read_text().splitlines()}
        return {"used": (mem["MemTotal"] - mem["MemAvailable"]) * 1024, "total": mem["MemTotal"] * 1024}

    async def loop(self):
        n = 0
        while True:
            await asyncio.sleep(5)
            now = self.ticks()
            total, idle = now[0] - self.last[0], now[1] - self.last[1]
            self.cpu = round(100 * (1 - idle / total)) if total else 0
            self.last = now
            t, rx, tx = time.monotonic(), *self.traffic()
            gap = t - self.net_last[0]
            self.net = (max(0, int((rx - self.net_last[1]) / gap)), max(0, int((tx - self.net_last[2]) / gap)))
            self.net_last = (t, rx, tx)
            if n % 3 == 0:
                m = self.memory()
                self.history.append([int(time.time()), self.cpu, round(100 * m["used"] / m["total"]), *self.net])
            n += 1

    def read(self):
        def disk(p):
            s = os.statvfs(p)
            used = (s.f_blocks - s.f_bfree) * s.f_frsize
            return {"used": used, "total": used + s.f_bavail * s.f_frsize}

        return {
            "cpu": self.cpu, "mem": self.memory(), "system": disk("/"), "storage": disk(DATA),
            "same_drive": os.stat("/").st_dev == os.stat(DATA).st_dev or disk("/") == disk(DATA),
            "network": {"down": self.net[0], "up": self.net[1]}, "temp": self.temperature(),
            "uptime": float(Path("/proc/uptime").read_text().split()[0]),
        }


async def port_open(host, port, timeout=1.5):
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        w.close()
        return True
    except (OSError, TimeoutError):
        return False


async def is_there(host):
    """Whether a device exists at all: even a refused connection proves it does."""
    async def knock(port):
        try:
            _, w = await asyncio.wait_for(asyncio.open_connection(host, port), 2)
            w.close()
            return True
        except ConnectionRefusedError:
            return True
        except (OSError, TimeoutError):
            return False

    return any(await asyncio.gather(*map(knock, (RTSP_PORT, 443, 80, 2020, 8800))))


# ---------- web ----------
routes = web.RouteTableDef()
OPEN = {"/login", "/api/login", "/healthz", "/icon.png", "/manifest.json"}  # phones fetch the last two without signing in
ICON = base64.b64decode(
    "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"
    "QmCC"
)
CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
       "img-src 'self' data:; media-src 'self' blob:; connect-src 'self' ws: wss:; frame-ancestors 'none'")


def sign(cfg, exp):
    # Tied to the password hash, so changing the password signs everyone out.
    key = (cfg.d["secret"] + (cfg.d["password"] or "")).encode()
    return f"{exp}." + hmac.new(key, str(exp).encode(), "sha256").hexdigest()


def signed_in(req):
    exp = req.cookies.get("dash", "").split(".")[0]
    return (exp.isdigit() and int(exp) > time.time()
            and hmac.compare_digest(sign(req.app["cfg"], int(exp)), req.cookies["dash"]))


@web.middleware
async def guard(req, handler):
    origin = req.headers.get("Origin")
    ws = req.headers.get("Upgrade", "").lower() == "websocket"
    if (ws or req.method not in ("GET", "HEAD")) and origin and urlparse(origin).netloc != req.host:
        raise web.HTTPForbidden()
    if req.path not in OPEN and not signed_in(req):
        if req.path == "/":
            raise web.HTTPFound("/login")
        raise web.HTTPUnauthorized()
    resp = await handler(req)
    if not resp.prepared:
        resp.headers.setdefault("Cache-Control", "no-store")
        resp.headers["Content-Security-Policy"] = CSP
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


@routes.get("/healthz")
async def health(req):
    return web.Response(text="ok")


@routes.get("/")
async def index(req):
    return web.FileResponse(HERE / "index.html")


@routes.get("/login")
async def login_page(req):
    if signed_in(req):
        raise web.HTTPFound("/")
    return web.FileResponse(HERE / "login.html")


@routes.get("/icon.png")
async def icon(req):
    return web.Response(body=ICON, content_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


@routes.get("/manifest.json")
async def manifest(req):
    return web.json_response({
        "name": "Porchlight", "short_name": "Porchlight", "start_url": "/", "scope": "/", "display": "standalone",
        "background_color": "#12171c", "theme_color": "#12171c",
        "icons": [{"src": "/icon.png", "sizes": "180x180", "type": "image/png"}],
    })


def too_many(req):
    """Count this password try, and refuse it after 8 in 5 minutes."""
    tries, now = req.app["tries"], time.time()
    recent = [t for t in tries.get(req.remote, []) if now - t < 300]
    if len(recent) >= 8:
        return web.json_response({"error": "Too many tries. Wait 5 minutes."}, status=429)
    tries[req.remote] = recent + [now]  # counted first, so parallel guesses can't slip by
    return None


def with_cookie(cfg):
    exp = int(time.time() + 90 * 86400)
    resp = web.json_response({})
    resp.set_cookie("dash", sign(cfg, exp), max_age=90 * 86400, httponly=True, samesite="Lax")
    return resp


@routes.post("/api/login")
async def login(req):
    cfg = req.app["cfg"]
    if (wait := too_many(req)) is not None:
        return wait
    pw = str((await req.json()).get("password", ""))
    if not cfg.d["password"] or not await asyncio.to_thread(check_password, pw, cfg.d["password"]):
        return web.json_response({"error": "Wrong password."}, status=401)
    req.app["tries"].pop(req.remote, None)
    return with_cookie(cfg)


@routes.get("/api/state")
async def state(req):
    cfg, blink = req.app["cfg"], req.app["blink"]
    return web.json_response({
        "ui": clean_ui(cfg.d.get("ui")),
        "stats": req.app["stats"].read(),
        "links": cfg.d["links"],
        "games": req.app["games"].list(),
        "tapo": [{"brand": "tapo", "place": "indoor", **{k: v for k, v in c.items() if k != "password"}}
                 for c in cfg.d["tapo"]],
        "blink": {"status": blink.status, "message": blink.message, "cameras": blink.list()},
    })


@routes.post("/api/ui")
async def save_ui(req):
    cfg = req.app["cfg"]
    cfg.d["ui"] = clean_ui(await req.json())
    cfg.save()
    return web.json_response(cfg.d["ui"])


@routes.get("/api/history")
async def history(req):
    return web.json_response(list(req.app["stats"].history))


@routes.post("/api/password")
async def change_password(req):
    b, cfg = await req.json(), req.app["cfg"]
    if (wait := too_many(req)) is not None:
        return wait
    if not await asyncio.to_thread(check_password, str(b.get("old", "")), cfg.d["password"]):
        return bad("That isn't your current password.")
    req.app["tries"].pop(req.remote, None)
    if len(str(b.get("new", ""))) < 8:
        return bad("Use at least 8 characters.")
    cfg.d["password"] = await asyncio.to_thread(hash_password, str(b["new"]))
    cfg.save()
    return with_cookie(cfg)  # every other device has to sign in again


@routes.post("/api/logout")
async def logout(req):
    resp = web.json_response({})
    resp.del_cookie("dash")
    return resp


@routes.post("/api/links/order")
async def order_links(req):
    want, cfg = await req.json(), req.app["cfg"]
    rank = {str(x): i for i, x in enumerate(want)} if isinstance(want, list) else {}
    cfg.d["links"].sort(key=lambda l: rank.get(l["id"], len(rank)))
    cfg.save()
    return web.json_response({})


@routes.get("/api/links/status")
async def link_status(req):
    async def one(link):
        url = link["url"]
        if re.fullmatch(r"(https:)?\d+", url):
            return await port_open("127.0.0.1", int(url.split(":")[-1]))
        u = urlparse(url)
        return await port_open(u.hostname, u.port or (443 if u.scheme == "https" else 80))

    links = req.app["cfg"].d["links"]
    up = await asyncio.gather(*map(one, links))
    return web.json_response({l["id"]: ok for l, ok in zip(links, up)})


@routes.post("/api/links/find")
async def find_links(req):
    have = {l["url"] for l in req.app["cfg"].d["links"]}
    return web.json_response({"found": [a for a in await find_apps() if a["url"] not in have]})


def bad(msg):
    return web.json_response({"error": msg}, status=400)


@routes.post("/api/links")
async def save_link(req):
    b, cfg = await req.json(), req.app["cfg"]
    name, url = str(b.get("name", "")).strip()[:40], str(b.get("url", "")).strip()
    if not name:
        return bad("Give the shortcut a name.")
    if re.fullmatch(r"(https:)?\d{1,9}", url):
        if not 0 < int(url.split(":")[-1]) < 65536:
            return bad("That port number isn't valid.")
    else:
        if "://" not in url:
            url = "http://" + url
        try:
            u = urlparse(url)
            u.port
        except ValueError:
            return bad("That address isn't valid.")
        if u.scheme not in ("http", "https") or not u.hostname:
            return bad("Enter a web address or a port number.")
    item = {"id": b.get("id") or secrets.token_hex(4), "name": name, "url": url}
    upsert(cfg.d["links"], item)
    cfg.save()
    return web.json_response({})


def upsert(items, item):
    for i, x in enumerate(items):
        if x["id"] == item["id"]:
            items[i] = item
            return
    items.append(item)


@routes.delete("/api/{kind:links|tapo}/{id}")
async def remove(req):
    cfg, kind = req.app["cfg"], req.match_info["kind"]
    cfg.d[kind] = [x for x in cfg.d[kind] if x["id"] != req.match_info["id"]]
    cfg.save()
    return web.json_response({})


@routes.post("/api/games")
async def save_game(req):
    b, cfg = await req.json(), req.app["cfg"]
    name, port = str(b.get("name", "")).strip()[:40], str(b.get("id", "")).strip()
    if not name:
        return bad("Give the server a name.")
    if not port.isdigit() or not 0 < int(port) < 65536:
        return bad("That port number isn't valid.")
    cfg.d["games"][str(int(port))] = name
    cfg.save()
    return web.json_response({})


@routes.delete("/api/games/{id}")
async def remove_game(req):
    cfg = req.app["cfg"]
    cfg.d["games"].pop(req.match_info["id"], None)
    cfg.save()
    return web.json_response({})


@routes.post("/api/tapo")
async def save_tapo(req):
    b, cfg = await req.json(), req.app["cfg"]
    old = next((c for c in cfg.d["tapo"] if c["id"] == b.get("id")), {})
    cam = {
        "id": old.get("id") or secrets.token_hex(4),
        "name": str(b.get("name", "")).strip()[:40],
        "ip": str(b.get("ip", "")).strip(),
        "user": str(b.get("user", "")).strip(),
        "password": str(b.get("password") or old.get("password", "")),
    }
    cam["brand"] = b.get("brand") if b.get("brand") in BRANDS else "tapo"
    place = str(b.get("place") or old.get("place") or "")
    cam["place"] = place if re.fullmatch(r"[a-z0-9]{1,16}", place) else "indoor"
    host, port = cam["ip"], RTSP_PORT
    if cam["brand"] == "other":
        if not cam["name"]:
            return bad("Give the camera a name.")
        try:
            u = urlparse(cam["ip"])
            host, port = u.hostname, u.port or RTSP_PORT
        except ValueError:
            host = None
        if not host or u.scheme != "rtsp" or re.search(r"\s", cam["ip"]):
            return bad("The stream address should look like rtsp://192.168.1.50:554/live.")
        if u.username:
            return bad("Leave the login out of the address and use the username and password boxes.")
    else:
        if not all(cam.values()):
            return bad("Fill in every field.")
        try:
            ipaddress.IPv4Address(host)
        except ValueError:
            return bad("The IP address should look like 192.168.1.50.")
    if not await port_open(host, port, 3):
        if not await is_there(host):
            return bad(f"There's no device at {host}. Check the IP address and that the camera is on.")
        if cam["brand"] == "tapo":
            return bad("The camera is there, but its streaming is turned off. In the Tapo app, create a Camera "
                       "Account and turn on Third-Party Compatibility, then try again. Battery-powered models "
                       "can't stream this way.")
        return bad("The device is there, but its streaming is turned off. Turn on RTSP in the camera's settings.")
    p = await asyncio.create_subprocess_exec(
        "ffprobe", "-v", "error", "-rtsp_transport", "tcp", "-timeout", "8000000",
        "-select_streams", "v:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
        camera_url(cam, "sd"), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), 20)
    except TimeoutError:
        p.kill()
        out, err = b"", b""
    codec = out.decode().strip()
    if not codec:
        if b"401" in err or b"nauthorized" in err:
            return bad("The camera rejected that login."
                       + (" Use its Camera Account, not your Tapo app login." if cam["brand"] == "tapo" else ""))
        if b"404" in err:
            return bad("The camera has no stream at that address."
                       + ("" if cam["brand"] == "other" else " Set the brand to Other and enter its RTSP address."))
        return bad("The camera answered but didn't send video. Check that RTSP is turned on in its settings.")
    if codec.split()[0] not in ("h264", "hevc"):
        return bad(f"This camera sends {codec.split()[0].upper()} video. Switch it to H.264 in its settings.")
    upsert(cfg.d["tapo"], cam)
    cfg.save()
    for q in ("hd", "sd"):  # drop any stream still using old details
        if r := Relay.all.get(f"tapo-{cam['id']}-{q}"):
            r.task.cancel()
    return web.json_response({})


@routes.post("/api/tapo/scan")
async def scan(req):
    try:
        net = ipaddress.ip_network(LAN, strict=False)
    except ValueError:
        return bad("Scanning isn't set up on this server. Type the IP address instead.")
    if net.num_addresses > 4096:
        return bad("This network is too large to scan. Type the IP address instead.")
    gate = asyncio.Semaphore(256)

    async def one(ip):
        # Tapo cameras answer on 2020 or 8800 even when streaming is off.
        async with gate:
            up = await asyncio.gather(*(port_open(str(ip), p) for p in (RTSP_PORT, 2020, 8800)))
        return {"ip": str(ip), "streaming": up[0]} if any(up) else None

    found = await asyncio.gather(*map(one, net.hosts()))
    have = {c["ip"] for c in req.app["cfg"].d["tapo"]}
    return web.json_response({"found": [x for x in found if x and x["ip"] not in have]})


@routes.post("/api/blink/{action:login|code|logout}")
async def blink_auth(req):
    b, blink = await req.json(), req.app["blink"]
    action = req.match_info["action"]
    if action == "login":
        await blink.sign_in(str(b.get("email", "")).strip(), str(b.get("password", "")))
    elif action == "code":
        await blink.send_code(str(b.get("code", "")).strip())
    else:
        await blink.sign_out()
    return web.json_response({"status": blink.status, "message": blink.message})


@routes.get("/api/blink/{id}/photo")
async def photo(req):
    img = req.app["blink"].camera(req.match_info["id"]).image_from_cache
    if not img:
        raise web.HTTPNotFound()
    return web.Response(body=img, content_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@routes.get("/api/blink/{id}/clip")
async def clip(req):
    vid = req.app["blink"].camera(req.match_info["id"]).video_from_cache
    if not vid:
        raise web.HTTPNotFound()
    # Safari only plays video from servers that answer byte-range requests.
    rng = req.http_range
    if req.headers.get("Range") is None:
        return web.Response(body=vid, content_type="video/mp4", headers={"Accept-Ranges": "bytes"})
    start, stop, _ = slice(rng.start, rng.stop).indices(len(vid))
    if start >= stop:
        raise web.HTTPRequestRangeNotSatisfiable()
    return web.Response(status=206, body=vid[start:stop], content_type="video/mp4", headers={
        "Accept-Ranges": "bytes", "Content-Range": f"bytes {start}-{stop - 1}/{len(vid)}"})


@routes.post("/api/blink/{id}/snap")
async def snap(req):
    if await req.app["blink"].snap(req.match_info["id"]):
        return web.json_response({})
    return bad("The camera didn't send a new photo. Try again in a minute.")


@routes.get("/live/{kind:tapo|blink}/{id}")
async def live(req):
    kind, cid = req.match_info["kind"], req.match_info["id"]
    if kind == "tapo":
        cam = next((c for c in req.app["cfg"].d["tapo"] if c["id"] == cid), None)
        if not cam:
            raise web.HTTPNotFound()
        q = "hd" if req.query.get("q") == "hd" else "sd"
        spec = (f"tapo-{cid}-{q}", camera_args(cam, q))
    else:
        req.app["blink"].camera(cid)
        spec = (f"blink-{cid}", ["-f", "mpegts", "-i", "pipe:0"],
                req.app["blink"].feeder(cid), BLINK_LIVE_SECONDS)
    ws = web.WebSocketResponse(heartbeat=20, compress=False)
    await ws.prepare(req)
    relay, queue = Relay.join(*spec)

    async def out():
        first = True
        while True:
            item = await queue.get()
            if isinstance(item, dict):
                await ws.send_json(item)
                await ws.close()
                return
            if first:
                await ws.send_json({"mime": mime_for(item)})
                first = False
            await ws.send_bytes(item)

    sender = asyncio.create_task(out())
    try:
        async for msg in ws:
            if msg.type == WSMsgType.ERROR:
                break
    finally:
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)
        relay.leave(queue)
    return ws


async def background(app):
    tasks = [asyncio.create_task(app["blink"].loop()), asyncio.create_task(app["stats"].loop()),
             asyncio.create_task(app["games"].loop()), asyncio.create_task(first_run(app["cfg"]))]
    yield
    for r in list(Relay.all.values()):
        r.task.cancel()
        tasks.append(r.task)
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if app["blink"].session:
        await app["blink"].session.close()


def make_app():
    app = web.Application(middlewares=[guard], client_max_size=64 * 1024)
    app["cfg"], app["tries"], app["stats"] = Config(), {}, Stats()
    app["blink"], app["games"] = BlinkLink(), Games(app["cfg"])
    app.add_routes(routes)
    app.cleanup_ctx.append(background)
    return app


if __name__ == "__main__":
    if sys.argv[1:] == ["set-password"]:
        pw = getpass.getpass("") if sys.stdin.isatty() else sys.stdin.readline().rstrip("\n")
        if len(pw) < 8:
            sys.exit("Use at least 8 characters.")
        c = Config()
        c.d["password"] = hash_password(pw)
        c.save()
    elif sys.argv[1:] == ["has-password"]:
        sys.exit(0 if Config().d["password"] else 1)
    else:
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
        web.run_app(make_app(), port=PORT, access_log=None)
