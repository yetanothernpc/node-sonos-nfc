"""The card maker's Jukebox tab: how the jukebox is doing, and the settings a parent might change.

Status comes from what the other services already leave lying around: systemd's view of each
service, the small status files in the runtime directory, the Sonos HTTP API and the Pi itself.
Each part is gathered on its own, so one that can't be read shows as unknown and the rest still
shows.

Settings are written to usersettings.json, the same file the other services read. The card maker
doesn't run as root, so it can't restart them itself: it writes the names of the services to
restart into a request file, and a small root service (deploy/restart-requested.sh, started by
jukebox-restart.path) restarts those on its fixed list.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import socket
import time
import urllib.parse

LOG = logging.getLogger("jukebox-cards")

# (unit, what it is to a person)
SERVICES = (
    ("sonos-http-api", "Sonos connection"),
    ("jukebox-nfc", "Card reader program"),
    ("pcscd", "Card reader driver"),
    ("jukebox-controls", "Buttons and knob"),
    ("jukebox-display", "Screen"),
    ("jukebox-cards", "Card maker"),
)
# Must match the list in deploy/restart-requested.sh
RESTARTABLE = {unit for unit, _ in SERVICES}
REQUEST_FILE = "restart-request"
TIMERS = ("jukebox-update", "jukebox-health")

TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class SettingsError(ValueError):
    pass


# --- settings ---

def _quiet_time(raw):
    """The quiet_time section, including the older quietTime* names the prototype used."""
    legacy = {}
    for old, new in (("quietTimeEnabled", "enabled"), ("quietTimeStart", "start"),
                     ("quietTimeEnd", "end"), ("quietTimeNfcCommand", "card_command")):
        if old in raw:
            legacy[new] = raw[old]
    if "quietTimePresetName" in raw:
        legacy["preset"] = ("" if raw.get("quietTimePresetEnabled") is False
                            else raw["quietTimePresetName"])
    quiet = {"enabled": False, "start": "21:00", "end": "07:30", "card_command": "",
             "preset": ""}
    quiet.update(legacy)
    quiet.update(raw.get("quiet_time") or {})
    return quiet


def editable(raw):
    """The settings the Jukebox tab shows, from the whole of usersettings.json."""
    controls = raw.get("controls") or {}
    encoder = controls.get("encoder") or {}
    display = raw.get("display") or {}
    beep = raw.get("reader_beep")
    if beep is None:
        beep = not raw.get("cardReaderBeepDisabled", False)
    quiet = _quiet_time(raw)
    return {
        "room": raw.get("sonos_room", ""),
        "quiet_time": {k: quiet[k] for k in ("enabled", "start", "end", "card_command",
                                             "preset")},
        "reader_beep": bool(beep),
        "controls": {
            "leds": bool(controls.get("leds", True)),
            "steady_buttons": controls.get("button_sensitivity", "normal") == "low",
            "reboot_hold_s": int(controls.get("reboot_hold_s", 6)),
            "knob_invert": bool(encoder.get("invert", False)),
            "volume_step": int(encoder.get("volume_step", 2)),
        },
        "display": {"idle_timeout_s": int(display.get("idle_timeout_s", 300))},
    }


def _number(value, name, low, high):
    try:
        number = int(value)
    except (TypeError, ValueError) as err:
        raise SettingsError("%s must be a whole number" % name) from err
    if not low <= number <= high:
        raise SettingsError("%s must be between %d and %d" % (name, low, high))
    return number


def _text(value, name, longest):
    text = str(value or "").strip()
    if len(text) > longest:
        raise SettingsError("%s is too long" % name)
    return text


def clean(body):
    """Check what the Jukebox tab sent; returns it tidied, or raises SettingsError."""
    if not isinstance(body, dict):
        raise SettingsError("Nothing to save")
    quiet = body.get("quiet_time") or {}
    controls = body.get("controls") or {}
    display = body.get("display") or {}
    for key, label in (("start", "Quiet time start"), ("end", "Quiet time end")):
        if not TIME.match(str(quiet.get(key, "")).strip()):
            raise SettingsError("%s must be a time like 21:00" % label)
    hold = _number(controls.get("reboot_hold_s", 6), "The restart hold", 0, 30)
    if 0 < hold < 3:
        raise SettingsError("The restart hold must be 0 (off) or at least 3 seconds")
    return {
        "quiet_time": {
            "enabled": bool(quiet.get("enabled")),
            "start": str(quiet["start"]).strip(),
            "end": str(quiet["end"]).strip(),
            "card_command": _text(quiet.get("card_command"), "The quiet time card command",
                                  300),
            "preset": _text(quiet.get("preset"), "The bedtime preset", 100),
        },
        "reader_beep": bool(body.get("reader_beep", True)),
        "controls": {
            "leds": bool(controls.get("leds", True)),
            "steady_buttons": bool(controls.get("steady_buttons")),
            "reboot_hold_s": hold,
            "knob_invert": bool(controls.get("knob_invert")),
            "volume_step": _number(controls.get("volume_step", 2), "The volume step", 1, 10),
        },
        "display": {
            "idle_timeout_s": _number(display.get("idle_timeout_s", 300),
                                      "The screen timeout", 0, 24 * 3600),
        },
    }


def apply(raw, wanted):
    """usersettings.json with the cleaned settings in, and which services must restart.
    Everything else in the file is left as it was."""
    before = editable(raw)
    out = {k: v for k, v in raw.items()
           if not k.startswith("quietTime") and k != "cardReaderBeepDisabled"}
    out["quiet_time"] = {**(raw.get("quiet_time") or {}), **wanted["quiet_time"]}
    out["reader_beep"] = wanted["reader_beep"]
    controls = dict(raw.get("controls") or {})
    controls["leds"] = wanted["controls"]["leds"]
    controls["button_sensitivity"] = "low" if wanted["controls"]["steady_buttons"] else "normal"
    controls["reboot_hold_s"] = wanted["controls"]["reboot_hold_s"]
    controls["encoder"] = {**(controls.get("encoder") or {}),
                           "invert": wanted["controls"]["knob_invert"],
                           "volume_step": wanted["controls"]["volume_step"]}
    out["controls"] = controls
    out["display"] = {**(raw.get("display") or {}), **wanted["display"]}

    restart = []
    if (before["quiet_time"], before["reader_beep"]) != (wanted["quiet_time"],
                                                        wanted["reader_beep"]):
        restart.append("jukebox-nfc")
    if before["controls"] != wanted["controls"]:
        restart.append("jukebox-controls")
    if before["display"] != wanted["display"]:
        restart.append("jukebox-display")
    return out, restart


def read_json(path):
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("%s doesn't hold settings" % path)
    return data


def write_json(path, data):
    """Write the whole file at once, keeping the last version as .bak."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    if os.path.exists(path):
        shutil.copymode(path, tmp)
        shutil.copy2(path, path + ".bak")
    os.replace(tmp, path)


def request_restart(runtime_dir, names):
    """Ask the root helper to restart these services ("reboot" restarts the Pi)."""
    names = [n for n in names if n in RESTARTABLE or n == "reboot"]
    if not names:
        return []
    if not runtime_dir or not os.path.isdir(runtime_dir):
        raise OSError("there's no runtime directory to leave the request in")
    path = os.path.join(runtime_dir, REQUEST_FILE)
    try:
        with open(path, encoding="utf-8") as f:
            pending = f.read().split()
    except OSError:
        pending = []
    names = list(dict.fromkeys(pending + names))
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(" ".join(names) + "\n")
    os.replace(tmp, path)
    return names


# --- status ---

def parse_systemctl_show(text):
    """`systemctl show` output for several units: one dict per unit, by Id."""
    units = {}
    for block in text.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        if fields.get("Id"):
            units[fields["Id"]] = fields
    return units


THROTTLE_BITS = (
    (0, "Power supply too weak right now"),
    (16, "The power supply has been too weak since the last restart"),
    (3, "Too hot: running slower right now"),
    (19, "Has been too hot since the last restart"),
)


def epoch(value):
    """A time from `systemctl show --timestamp=unix` ("@1766393400"), or None."""
    value = str(value or "").strip()
    if value.startswith("@"):
        try:
            return int(float(value[1:]))
        except ValueError:
            return None
    return None


def throttle_messages(value):
    """What `vcgencmd get_throttled` (throttled=0x50000) means, in words."""
    try:
        bits = int(str(value).split("=")[-1], 16)
    except ValueError:
        return []
    now_bits = {0, 3}
    messages = []
    for bit, message in THROTTLE_BITS:
        # Don't say "since the last restart" as well as "right now" for the same thing
        if bits & (1 << bit) and not (bit >= 16 and bits & (1 << (bit - 16))
                                      and (bit - 16) in now_bits):
            messages.append(message)
    return messages


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def _status_file(runtime_dir, name):
    text = _read(os.path.join(runtime_dir or "", name))
    try:
        return json.loads(text) if text else None
    except ValueError:
        return None


def system_status(root="/"):
    info = {"hostname": socket.gethostname()}
    uptime = _read("/proc/uptime")
    if uptime:
        info["up_s"] = int(float(uptime.split()[0]))
    temp = _read("/sys/class/thermal/thermal_zone0/temp")
    if temp and temp.strip().lstrip("-").isdigit():
        info["temp_c"] = round(int(temp) / 1000, 1)
    meminfo = _read("/proc/meminfo") or ""
    mem = {line.split(":")[0]: int(line.split()[1]) for line in meminfo.splitlines()
           if line.split()[1:2] and line.split()[1].isdigit()}
    if "MemTotal" in mem and "MemAvailable" in mem:
        info["memory_mb"] = {"total": mem["MemTotal"] // 1024,
                             "free": mem["MemAvailable"] // 1024}
    try:
        disk = shutil.disk_usage(root)
        info["disk_gb"] = {"total": round(disk.total / 1e9, 1), "free": round(disk.free / 1e9, 1)}
    except OSError:
        pass
    for line in (_read("/proc/net/wireless") or "").splitlines()[2:]:
        parts = line.split()
        if len(parts) > 3:
            try:
                info["wifi_dbm"] = int(float(parts[3]))
            except ValueError:
                pass
            break
    return info


def wifi_words(dbm):
    if dbm is None:
        return None
    if dbm >= -60:
        return "good"
    if dbm >= -70:
        return "OK"
    return "weak"


def problems(status):
    """Plain sentences for anything that needs attention, most important first."""
    found = []
    sonos = status.get("sonos") or {}
    if sonos.get("error"):
        found.append("Can't reach the Sonos connection: %s" % sonos["error"])
    elif sonos.get("room") and not sonos.get("room_found"):
        found.append("Sonos doesn't know a room called %s" % sonos["room"])
    for service in status.get("services", []):
        if service["enabled"] and service["state"] != "active":
            found.append("%s isn't running (%s)" % (service["name"], service["state"]))
    reader = status.get("reader") or {}
    if reader.get("readers") == 0:
        found.append("No card reader is plugged in")
    buttons = status.get("buttons") or {}
    for name in buttons.get("offline") or []:
        found.append("%s isn't answering" % name)
    system = status.get("system") or {}
    found.extend(system.get("power") or [])
    if system.get("temp_c", 0) >= 80:
        found.append("The Pi is very hot (%.0f°C)" % system["temp_c"])
    disk = system.get("disk_gb")
    if disk and disk["free"] < 1:
        found.append("The SD card is nearly full")
    update = status.get("update") or {}
    if update.get("rolled_back"):
        found.append("The last update didn't work, so the jukebox went back to the version "
                     "before")
    return found


class Jukebox:
    def __init__(self, settings_path, runtime_dir, state_dir, app_dir, http=None,
                 run=None):
        self.settings_path = settings_path
        self.runtime_dir = runtime_dir
        self.state_dir = state_dir
        self.app_dir = app_dir
        self.http = http
        self._run = run or self._subprocess

    # --- settings ---

    def settings(self):
        return editable(read_json(self.settings_path))

    def save(self, body):
        wanted = clean(body)
        raw = read_json(self.settings_path)
        out, restart = apply(raw, wanted)
        if out != raw:
            write_json(self.settings_path, out)
            LOG.info("Settings saved; restarting %s", ", ".join(restart) or "nothing")
        if restart:
            request_restart(self.runtime_dir, restart)
        return restart

    def restart(self, name):
        if name not in RESTARTABLE and name != "reboot":
            raise SettingsError("Can't restart %s" % name)
        LOG.info("Asked to restart %s", name)
        return request_restart(self.runtime_dir, [name])

    # --- status ---

    @staticmethod
    async def _subprocess(*args, timeout=5):
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            raise
        return out.decode(errors="replace")

    async def _quietly(self, *args):
        try:
            return await self._run(*args)
        except (OSError, asyncio.TimeoutError):
            return ""

    def _sonos(self):
        try:
            raw = read_json(self.settings_path)
        except (OSError, ValueError):
            raw = {}
        api = str(raw.get("sonos_http_api") or "http://127.0.0.1:5005").rstrip("/")
        room = (_read(os.path.join(self.state_dir or "", "room")) or "").strip() or \
            raw.get("sonos_room", "")
        return api, room

    async def _get_json(self, url):
        import aiohttp  # pylint: disable=import-outside-toplevel

        async with self.http.get(url, timeout=aiohttp.ClientTimeout(total=4)) as res:
            res.raise_for_status()
            return await res.json(content_type=None)

    async def sonos_status(self):
        api, room = self._sonos()
        info = {"room": room}
        if self.http is None:
            return info
        try:
            zones = await self._get_json(api + "/zones")
            rooms = sorted({m.get("roomName") for zone in zones
                            for m in zone.get("members", []) if m.get("roomName")})
            info["rooms"] = rooms
            info["room_found"] = room in rooms
            if info["room_found"]:
                state = await self._get_json("%s/%s/state" % (api, urllib.parse.quote(room)))
                info["playing"] = state.get("playbackState")
                info["volume"] = state.get("volume")
        except Exception as err:  # pylint: disable=broad-except
            info["error"] = str(err) or type(err).__name__
        return info

    async def presets(self):
        api, room = self._sonos()
        if self.http is None or not room:
            return []
        try:
            names = await self._get_json("%s/%s/preset/%s" % (
                api, urllib.parse.quote(room), "__list_the_presets__"))
        except Exception:  # pylint: disable=broad-except
            return []
        return sorted(n for n in names if isinstance(n, str)) if isinstance(names, list) \
            else []

    async def services_status(self):
        units = [unit + ".service" for unit, _ in SERVICES]
        units += [t + ".timer" for t in TIMERS] + [t + ".service" for t in TIMERS]
        shown = parse_systemctl_show(await self._quietly(
            "systemctl", "show", "--timestamp=unix", "--property=Id,ActiveState,SubState,NRestarts,"
            "ActiveEnterTimestamp,UnitFileState,Result,ExecMainExitTimestamp,LastTriggerUSec,"
            "NextElapseUSecRealtime", *units))
        services = []
        for unit, name in SERVICES:
            info = shown.get(unit + ".service", {})
            services.append({
                "unit": unit,
                "name": name,
                "state": info.get("ActiveState", "unknown"),
                "detail": info.get("SubState", ""),
                "since": epoch(info.get("ActiveEnterTimestamp")),
                "restarts": int(info.get("NRestarts") or 0),
                # pcscd is started by its socket, so it shows as "indirect"
                "enabled": info.get("UnitFileState") in ("enabled", "static", "indirect"),
            })
        timers = {}
        for name in TIMERS:
            timer = shown.get(name + ".timer", {})
            service = shown.get(name + ".service", {})
            timers[name] = {
                "on": timer.get("ActiveState") == "active",
                "last": epoch(service.get("ExecMainExitTimestamp"))
                or epoch(timer.get("LastTriggerUSec")),
                "result": service.get("Result", ""),
                "next": epoch(timer.get("NextElapseUSecRealtime")),
            }
        return services, timers

    async def version(self):
        text = await self._quietly("git", "-C", self.app_dir, "log", "-1",
                                   "--format=%h%x09%cs%x09%s")
        branch = (await self._quietly("git", "-C", self.app_dir, "rev-parse",
                                      "--abbrev-ref", "HEAD")).strip()
        parts = text.strip().split("\t", 2)
        if len(parts) < 3:
            return {}
        return {"commit": parts[0], "date": parts[1], "subject": parts[2], "branch": branch}

    async def power(self):
        if not shutil.which("vcgencmd"):
            return []
        return throttle_messages(await self._quietly("vcgencmd", "get_throttled"))

    async def status(self):
        (services, timers), sonos, version, power = await asyncio.gather(
            self.services_status(), self.sonos_status(), self.version(), self.power())
        system = system_status()
        system["power"] = power
        system["wifi"] = wifi_words(system.get("wifi_dbm"))
        bad = (_read(os.path.join(self.state_dir or "", "bad-app")) or "").strip()
        status = {
            "at": time.time(),
            "services": services,
            "sonos": sonos,
            "reader": _status_file(self.runtime_dir, "nfc-status.json"),
            "buttons": _status_file(self.runtime_dir, "controls-status.json"),
            "screen": _status_file(self.runtime_dir, "display.json"),
            "update": {**timers.get("jukebox-update", {}), "version": version,
                       "rolled_back": bad[:7] if bad else ""},
            "health": timers.get("jukebox-health", {}),
            "system": system,
        }
        status["problems"] = problems(status)
        return status
