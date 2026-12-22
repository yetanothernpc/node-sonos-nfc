"""Tests for the card maker's Jukebox tab: status and settings."""

import json
import os
import subprocess
import sys
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import cards_app  # noqa: E402
import jukebox  # noqa: E402

# The prototype's usersettings.json, with its old names for quiet time and the beep
PROTOTYPE = {
    "sonos_http_api": "http://localhost:5005",
    "sonos_room": "Lara",
    "reset_repeat": True,
    "quietTimeStart": "21:00",
    "quietTimeEnd": "07:30",
    "quietTimeEnabled": True,
    "quietTimeNfcCommand": "command:say/Go to bed!",
    "quietTimePresetEnabled": True,
    "quietTimePresetName": "bedtime",
    "cardReaderBeepDisabled": True,
    "controls": {"i2c_bus": 22, "encoder": {"address": "0x36", "invert": True},
                 "buttons": [{"address": "0x6F", "action": "previous"}]},
}

SYSTEMCTL_SHOW = """Id=sonos-http-api.service
ActiveState=active
SubState=running
NRestarts=0
ActiveEnterTimestamp=@1766394000
UnitFileState=enabled

Id=jukebox-nfc.service
ActiveState=failed
SubState=failed
NRestarts=5
UnitFileState=enabled

Id=jukebox-display.service
ActiveState=inactive
SubState=dead
UnitFileState=disabled

Id=jukebox-update.timer
ActiveState=active
NextElapseUSecRealtime=@1766460600

Id=jukebox-update.service
Result=success
ExecMainExitTimestamp=@1766374270
"""


class SettingsTest(unittest.TestCase):
    def test_reads_the_prototypes_old_names(self):
        s = jukebox.editable(PROTOTYPE)
        self.assertEqual(s["quiet_time"], {
            "enabled": True, "start": "21:00", "end": "07:30",
            "card_command": "command:say/Go to bed!", "preset": "bedtime"})
        self.assertFalse(s["reader_beep"])
        self.assertTrue(s["controls"]["knob_invert"])
        self.assertEqual(s["controls"]["reboot_hold_s"], 6)
        self.assertEqual(s["display"]["idle_timeout_s"], 300)

    def wanted(self, **changes):
        body = jukebox.editable(PROTOTYPE)
        for path, value in changes.items():
            section, key = path.split("__") if "__" in path else (None, path)
            (body[section] if section else body)[key] = value
        return jukebox.clean(body)

    def test_saving_unchanged_settings_restarts_nothing(self):
        out, restart = jukebox.apply(PROTOTYPE, self.wanted())
        self.assertEqual(restart, [])
        # ...but does move to the new names, keeping what they say
        self.assertNotIn("quietTimeStart", out)
        self.assertNotIn("cardReaderBeepDisabled", out)
        self.assertEqual(jukebox.editable(out), jukebox.editable(PROTOTYPE))

    def test_only_the_services_that_use_a_change_restart(self):
        _, restart = jukebox.apply(PROTOTYPE, self.wanted(quiet_time__end="08:00"))
        self.assertEqual(restart, ["jukebox-nfc"])
        _, restart = jukebox.apply(PROTOTYPE, self.wanted(controls__leds=False))
        self.assertEqual(restart, ["jukebox-controls"])
        out, restart = jukebox.apply(PROTOTYPE, self.wanted(controls__steady_buttons=True))
        self.assertEqual(restart, ["jukebox-controls"])
        self.assertEqual(out["controls"]["button_sensitivity"], "low")
        self.assertTrue(jukebox.editable(out)["controls"]["steady_buttons"])
        _, restart = jukebox.apply(PROTOTYPE, self.wanted(display__idle_timeout_s=600))
        self.assertEqual(restart, ["jukebox-display"])

    def test_everything_else_in_the_file_is_kept(self):
        out, _ = jukebox.apply(PROTOTYPE, self.wanted(controls__volume_step=4))
        self.assertEqual(out["sonos_room"], "Lara")
        self.assertEqual(out["controls"]["i2c_bus"], 22)
        self.assertEqual(out["controls"]["buttons"], PROTOTYPE["controls"]["buttons"])
        self.assertEqual(out["controls"]["encoder"]["address"], "0x36")
        self.assertEqual(out["controls"]["encoder"]["volume_step"], 4)

    def test_bad_values_are_refused_with_a_reason(self):
        for path, value, words in (
                ("quiet_time__start", "25:00", "time like 21:00"),
                ("quiet_time__end", "", "time like 21:00"),
                ("controls__volume_step", 0, "between 1 and 10"),
                ("controls__volume_step", "lots", "whole number"),
                ("controls__reboot_hold_s", 1, "at least 3"),
                ("display__idle_timeout_s", -60, "between")):
            with self.subTest(path=path, value=value):
                with self.assertRaises(jukebox.SettingsError) as caught:
                    self.wanted(**{path: value})
                self.assertIn(words, str(caught.exception))

    def test_writing_keeps_a_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "usersettings.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"old": 1}, f)
            jukebox.write_json(path, {"new": "café"})
            self.assertEqual(jukebox.read_json(path), {"new": "café"})
            self.assertEqual(jukebox.read_json(path + ".bak"), {"old": 1})


class RestartRequestTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.request = os.path.join(self.tmp.name, jukebox.REQUEST_FILE)

    def read(self):
        with open(self.request, encoding="utf-8") as f:
            return f.read().split()

    def test_requests_add_up_and_unknown_names_are_dropped(self):
        jukebox.request_restart(self.tmp.name, ["jukebox-nfc", "rm -rf /"])
        jukebox.request_restart(self.tmp.name, ["jukebox-controls", "jukebox-nfc"])
        self.assertEqual(self.read(), ["jukebox-nfc", "jukebox-controls"])

    def run_helper(self, contents):
        bin_dir = os.path.join(self.tmp.name, "bin")
        os.makedirs(bin_dir, exist_ok=True)
        log = os.path.join(self.tmp.name, "systemctl.log")
        fake = os.path.join(bin_dir, "systemctl")
        with open(fake, "w", encoding="utf-8") as f:
            f.write('#!/bin/sh\necho "$@" >> "%s"\n' % log)
        os.chmod(fake, 0o755)
        if contents is not None:
            with open(self.request, "w", encoding="utf-8") as f:
                f.write(contents)
        result = subprocess.run(
            [os.path.join(os.path.dirname(HERE), "deploy", "restart-requested.sh")],
            env={**os.environ, "PATH": bin_dir + ":" + os.environ["PATH"],
                 "JUKEBOX_RESTART_REQUEST": self.request},
            capture_output=True, text=True, timeout=10, check=True)
        calls = text_of(log).splitlines() if os.path.exists(log) else []
        return calls, result.stdout

    def test_the_root_helper_restarts_only_listed_services(self):
        calls, out = self.run_helper("jukebox-nfc ssh jukebox-display\n")
        self.assertEqual(calls, ["try-restart jukebox-nfc.service jukebox-display.service"])
        self.assertIn("Ignoring a request to restart 'ssh'", out)
        self.assertFalse(os.path.exists(self.request))

    def test_the_root_helper_reboots(self):
        calls, _ = self.run_helper("jukebox-nfc reboot\n")
        self.assertEqual(calls, ["reboot"])

    def test_the_root_helper_ignores_a_link(self):
        os.symlink("/etc/hostname", self.request)
        calls, _ = self.run_helper(None)
        self.assertEqual(calls, [])
        self.assertFalse(os.path.lexists(self.request))


class StatusPartsTest(unittest.TestCase):
    def test_systemctl_show(self):
        units = jukebox.parse_systemctl_show(SYSTEMCTL_SHOW)
        self.assertEqual(units["jukebox-nfc.service"]["NRestarts"], "5")
        self.assertEqual(units["jukebox-update.timer"]["NextElapseUSecRealtime"],
                         "@1766460600")
        self.assertEqual(jukebox.epoch("@1766460600"), 1766460600)
        self.assertIsNone(jukebox.epoch(""))
        self.assertIsNone(jukebox.epoch("n/a"))

    def test_power_warnings(self):
        self.assertEqual(jukebox.throttle_messages("throttled=0x0"), [])
        self.assertEqual(jukebox.throttle_messages("throttled=0x50000"),
                         ["The power supply has been too weak since the last restart"])
        self.assertEqual(jukebox.throttle_messages("throttled=0x50005"),
                         ["Power supply too weak right now"])
        self.assertEqual(jukebox.throttle_messages("nonsense"), [])

    def test_problems_in_words(self):
        found = jukebox.problems({
            "sonos": {"room": "Lara", "rooms": ["Kitchen"], "room_found": False},
            "services": [{"name": "Screen", "enabled": True, "state": "failed"},
                         {"name": "Card maker", "enabled": False, "state": "inactive"}],
            "reader": {"readers": 0},
            "buttons": {"offline": ["Button next"]},
            "system": {"power": ["Power supply too weak right now"], "temp_c": 82},
            "update": {"rolled_back": "abc1234"},
        })
        self.assertEqual(found, [
            "Sonos doesn't know a room called Lara",
            "Screen isn't running (failed)",
            "No card reader is plugged in",
            "Button next isn't answering",
            "Power supply too weak right now",
            "The Pi is very hot (82°C)",
            "The last update didn't work, so the jukebox went back to the version before",
        ])

    def test_system_status_reads_this_machine(self):
        info = jukebox.system_status()
        self.assertIn("hostname", info)
        self.assertIn("disk_gb", info)


def reply(data):
    async def handler(_request):
        return web.json_response(data)
    return handler


def text_of(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


class FakeSonos:
    def app(self):
        app = web.Application()
        app.router.add_get("/zones", reply(
            [{"members": [{"roomName": "Lara"}, {"roomName": "Kitchen"}]}]))
        app.router.add_get("/Lara/state", reply({"playbackState": "PLAYING", "volume": 30}))
        app.router.add_get("/Lara/preset/{name}", reply(["bedtime", "morning"]))
        return app


class JukeboxRoutesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.sonos = TestServer(FakeSonos().app())
        await self.sonos.start_server()
        self.settings = os.path.join(self.tmp.name, "usersettings.json")
        with open(self.settings, "w", encoding="utf-8") as f:
            json.dump({**PROTOTYPE,
                       "sonos_http_api": str(self.sonos.make_url("")).rstrip("/")}, f)
        self.runtime = os.path.join(self.tmp.name, "run")
        os.makedirs(self.runtime)
        with open(os.path.join(self.runtime, "nfc-status.json"), "w", encoding="utf-8") as f:
            json.dump({"readers": 1, "last_card": {"uid": "04ab", "at": "2026-12-22T09:00:00Z"}},
                      f)

        async def run(*args):
            if args[0] == "systemctl":
                return SYSTEMCTL_SHOW
            if args[:2] == ("git", "-C") and "log" in args:
                return "abc1234\t2026-12-22\tA change\n"
            if args[:2] == ("git", "-C"):
                return "main\n"
            raise OSError("not here")

        import aiohttp  # pylint: disable=import-outside-toplevel
        self.http = aiohttp.ClientSession()
        box = jukebox.Jukebox(self.settings, self.runtime, self.tmp.name, self.tmp.name,
                              http=self.http, run=run)
        maker = cards_app.CardMaker(self.tmp.name, {})
        self.addCleanup(maker.store.close)
        self.client = TestClient(TestServer(cards_app.make_app(maker, box)))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.http.close()
        await self.sonos.close()

    async def test_status(self):
        res = await self.client.get("/api/jukebox/status")
        st = await res.json()
        self.assertEqual(st["sonos"], {"room": "Lara", "rooms": ["Kitchen", "Lara"],
                                       "room_found": True, "playing": "PLAYING",
                                       "volume": 30})
        services = {s["unit"]: s for s in st["services"]}
        self.assertEqual(services["sonos-http-api"]["state"], "active")
        self.assertFalse(services["jukebox-display"]["enabled"])
        self.assertEqual(st["reader"]["readers"], 1)
        self.assertEqual(st["update"]["version"]["commit"], "abc1234")
        self.assertEqual(st["update"]["next"], 1766460600)
        self.assertEqual(st["update"]["last"], 1766374270)
        self.assertEqual(services["sonos-http-api"]["since"], 1766394000)
        self.assertEqual(st["problems"], ["Card reader program isn't running (failed)"])

    async def test_settings_round_trip_and_restart_request(self):
        res = await self.client.get("/api/jukebox/settings")
        body = await res.json()
        self.assertEqual(body["presets"], ["bedtime", "morning"])
        body["quiet_time"]["start"] = "20:30"
        res = await self.client.post("/api/jukebox/settings", json=body)
        self.assertEqual(await res.json(), {"restarted": ["jukebox-nfc"]})
        self.assertEqual(jukebox.read_json(self.settings)["quiet_time"]["start"], "20:30")
        with open(os.path.join(self.runtime, jukebox.REQUEST_FILE), encoding="utf-8") as f:
            self.assertEqual(f.read().split(), ["jukebox-nfc"])

    async def test_a_bad_setting_is_refused_and_nothing_written(self):
        before = text_of(self.settings)
        body = jukebox.editable(PROTOTYPE)
        body["quiet_time"]["start"] = "9pm"
        res = await self.client.post("/api/jukebox/settings", json=body)
        self.assertEqual(res.status, 400)
        self.assertIn("time like 21:00", (await res.json())["error"])
        self.assertEqual(text_of(self.settings), before)

    async def test_restart_buttons(self):
        res = await self.client.post("/api/jukebox/restart", json={"service": "jukebox-nfc"})
        self.assertEqual(res.status, 200)
        res = await self.client.post("/api/jukebox/restart", json={"service": "sshd"})
        self.assertEqual(res.status, 400)


if __name__ == "__main__":
    unittest.main()
