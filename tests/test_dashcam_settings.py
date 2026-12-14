#!/usr/bin/env python3
"""Tests for run/dashcam_settings.py (the web UI's settings backend) and
www/html/cgi-bin/settings.sh.
Run: python3 tests/test_dashcam_settings.py

Works on temporary files; nothing is remounted and no real nmcli,
bluetoothctl or systemctl is run (subprocess.run is faked where needed)."""

import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "run"))
import dashcam_settings as ds  # noqa: E402

SAMPLE = os.path.join(REPO, "pi-gen-sources", "00-dashcam-usb-tweaks", "files",
                      "dashcam-usb_setup_variables.conf.sample")
CGI = os.path.join(REPO, "www", "html", "cgi-bin", "settings.sh")
SCRIPT = os.path.join(REPO, "run", "dashcam_settings.py")


def read(path):
    with open(path) as fh:
        return fh.read()


def bash_value(assignment, key="X", array=False):
    """What bash makes of an assignment (a line or several)."""
    show = f'printf "%s|" "${{{key}[@]}}"' if array else f'printf %s "${key}"'
    r = subprocess.run(["bash", "-c", assignment + "\n" + show], capture_output=True, text=True,
                       env={"PATH": os.environ["PATH"], "HOME": "/h"})
    return r.stdout


def done(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess([], returncode, stdout, stderr)


class FakeRun:
    """Stands in for subprocess.run: answers by the longest matching argv
    prefix and records every call."""

    def __init__(self, handlers=None):
        self.handlers = dict(handlers or {})
        self.calls = []

    def __call__(self, argv, **kw):
        argv = list(argv)
        self.calls.append(argv)
        best = None
        for prefix in self.handlers:
            if tuple(argv[:len(prefix)]) == prefix and (best is None or len(prefix) > len(best)):
                best = prefix
        if best is None:
            return done()
        res = self.handlers[best]
        return res(argv, kw) if callable(res) else res

    def called(self, *prefix):
        return [c for c in self.calls if tuple(c[:len(prefix)]) == prefix]


def which_all(name, **kw):
    return f"/usr/bin/{name}"


# ---------------------------------------------------------------------------
# Reading the file
# ---------------------------------------------------------------------------

class ParseTest(unittest.TestCase):
    def test_values(self):
        text = "\n".join([
            "export A=plain",
            "export B='single quoted # not a comment'",
            'export C="double"   # trailing comment',
            "#export D=commented",
            "  export E=",
            "export F=('--a' \"--b c\")",
            'export G="$HOME/x"',
            "H=bare",
            "export A=second",
        ])
        p = ds.parse_config(text)
        self.assertEqual(p["A"]["value"], "second")
        self.assertEqual(p["A"]["line"], 8)
        self.assertEqual(p["B"]["value"], "single quoted # not a comment")
        self.assertEqual(p["C"]["value"], "double")
        self.assertNotIn("D", p)
        self.assertEqual(p["E"]["value"], "")
        self.assertEqual(p["F"]["value"], ["--a", "--b c"])
        self.assertTrue(p["G"]["dynamic"])
        self.assertEqual(p["G"]["value"], '"$HOME/x"')
        self.assertFalse(p["B"]["dynamic"])
        self.assertEqual(p["H"]["value"], "bare")

    def test_same_as_bash(self):
        """Plain values come out exactly as bash sees them."""
        cases = ["abc#def", r"a\ b", 'x"y z"', "'a'\"b\"c", '"a#b" # c', "foo # c", r"\$x",
                 r'"q\"uote"', r'"back\\slash"', "''", '"é ü"', "a=b", "'it'\\''s'", "#lead",
                 r'"keep \n as is"', "50%", "a,b:c", '"  spaced  "', "x;", "y # z 'unclosed"]
        for raw in cases:
            value, dynamic = ds.parse_value(raw)
            self.assertFalse(dynamic, raw)
            self.assertEqual(value, bash_value(f"export X={raw}"), raw)

    def test_dynamic(self):
        for raw in ["$HOME", '"it\'s $HOME"', "`id`", "~/x", "$(date)", '"${A:-b}"', "a$B",
                    "($HOME b)"]:
            value, dynamic = ds.parse_value(raw)
            self.assertTrue(dynamic, raw)
        self.assertEqual(ds.parse_value("$(date) # when")[0], "$(date)")

    def test_multiline_values(self):
        text = ("export A='line one\nline two'\n"
                "export R=(\n  --one   # first\n  'two words'\n)\n"
                "export B=after\n")
        assigns = ds.assignments(text.splitlines())
        self.assertEqual([(a[0], a[1], a[2]) for a in assigns],
                         [("A", 0, 1), ("R", 2, 5), ("B", 6, 6)])
        p = ds.parse_config(text)
        self.assertEqual(p["A"]["value"], bash_value(text, "A"))
        self.assertEqual("|".join(p["R"]["value"]) + "|", bash_value(text, "R", array=True))
        self.assertEqual(p["B"]["value"], "after")

    def test_unclosed_quote_at_end(self):
        p = ds.parse_config("export A='never closed\nexport B=1\n")
        self.assertTrue(p["A"]["dynamic"])
        self.assertIn("B", p)  # the rest of the file isn't swallowed

    def test_sample_parses(self):
        p = ds.parse_config(read(SAMPLE))
        self.assertEqual(p["SSID"]["value"], "your_ssid")
        self.assertEqual(p["CAM_SIZE"]["value"], "40G")
        self.assertEqual(p["TEMPERATURE_POSTARCHIVE"]["value"], "true")
        for key, e in p.items():
            self.assertFalse(e["dynamic"], key)

    def test_every_sample_variable_has_a_field(self):
        """All options in the sample file can be set from the UI."""
        keys = set(re.findall(r"^\s*#?\s*export\s+([A-Za-z_][A-Za-z0-9_]*)=", read(SAMPLE), re.M))
        self.assertEqual(sorted(keys - set(ds.FIELDS)), [])

    def test_every_field_is_used_by_a_script(self):
        """Catches typos in the option names."""
        texts = []
        for d in ("run", "setup", os.path.join("www", "html", "cgi-bin"), "pi-gen-sources"):
            for root, _dirs, files in os.walk(os.path.join(REPO, d)):
                for n in files:
                    if n != "dashcam_settings.py" and not n.endswith(".pyc"):
                        with open(os.path.join(root, n), errors="replace") as fh:
                            texts.append(fh.read())
        everything = "\n".join(texts)
        unused = [k for k in ds.FIELDS if not re.search(rf"\b{k}\b", everything)]
        self.assertEqual(unused, [])

    def test_schema(self):
        ids = set()
        for g in ds.GROUPS:
            self.assertNotIn(g["id"], ids)
            ids.add(g["id"])
            for s in g["sections"]:
                for f in s["fields"]:
                    self.assertIn(f["type"], ("string", "secret", "bool", "int", "enum", "size",
                                              "array", "text"), f["key"])
                    self.assertIn(f["apply"], ("now", "restart", "setup", "initial"), f["key"])
                    for k in f.get("show_if", {}) | s.get("show_if", {}):
                        self.assertIn(k, ds.FIELDS, f["key"])
                    if f["type"] == "enum":
                        self.assertIn(f.get("default", f["options"][0][0]),
                                      [o[0] for o in f["options"]], f["key"])
                    if "pattern" in f:
                        re.compile(f["pattern"])
                    if "default" in f and f["default"]:
                        self.assertEqual(ds.validate(f["key"], f["default"]), f["default"], f["key"])
        # json-serializable for the browser
        json.dumps(ds.GROUPS)


class QuoteTest(unittest.TestCase):
    def test_round_trip_through_bash(self):
        for value in ["simple", "with space", "it's", "$HOME", "`id`", 'a"b', "back\\slash",
                      "", "50%", "a;b|c&d", "ünïcode", "#hash", "~tilde", "trailing\\"]:
            line = ds.render_assignment("X", value)
            self.assertEqual(bash_value(line), value, line)
            self.assertEqual(ds.parse_config(line)["X"]["value"], value)

    def test_random_round_trip(self):
        rnd = random.Random(1234)
        alphabet = "abcXYZ019 '\"\\$`#;&|<>(){}[]*?~!%=:,.-_\té€"
        lines = []
        values = []
        for i in range(300):
            v = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 12)))
            values.append(v)
            lines.append(ds.render_assignment(f"V{i}", v))
        text = "\n".join(lines)
        parsed = ds.parse_config(text)
        script = text + "\n" + "\n".join(f'printf "%s\\0" "$V{i}"' for i in range(len(values)))
        out = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
        self.assertEqual(out.split("\0")[:-1], values)
        for i, v in enumerate(values):
            self.assertEqual(parsed[f"V{i}"], {"value": v, "dynamic": False, "line": i})

    def test_array(self):
        line = ds.render_assignment("X", ["--a", "b c", "it's"])
        self.assertEqual(bash_value(line, array=True), "--a|b c|it's|")
        self.assertEqual(ds.parse_config(line)["X"]["value"], ["--a", "b c", "it's"])


# ---------------------------------------------------------------------------
# Editing the file
# ---------------------------------------------------------------------------

class ApplyChangesTest(unittest.TestCase):
    def test_in_place_after_sample_and_appended(self):
        text = "# head\nexport SSID='old'\n#export ARCHIVE_DELAY=20\n# tail\n"
        out = ds.apply_changes(text, {"SSID": "new net", "ARCHIVE_DELAY": "30", "NEWVAR": "x"})
        self.assertEqual(out.splitlines(), [
            "# head", "export SSID='new net'", "#export ARCHIVE_DELAY=20", "export ARCHIVE_DELAY=30",
            "# tail", "", ds.UI_MARKER, "export NEWVAR=x"])
        # a second append goes into the same block
        out2 = ds.apply_changes(out, {"OTHER": "y"})
        self.assertEqual(out2.count(ds.UI_MARKER), 1)
        self.assertTrue(out2.endswith("export NEWVAR=x\nexport OTHER=y\n"))

    def test_sample_with_space_after_hash(self):
        out = ds.apply_changes("# export DATA_DRIVE=/dev/sda\n# more\n", {"DATA_DRIVE": "/dev/sdb"})
        self.assertEqual(out, "# export DATA_DRIVE=/dev/sda\nexport DATA_DRIVE=/dev/sdb\n# more\n")

    def test_clear_comments_out(self):
        out = ds.apply_changes("export A=1\nexport A=2\n", {"A": None})
        self.assertEqual(out, "#export A=1\n#export A=2\n")
        self.assertNotIn("A", ds.parse_config(out))
        self.assertEqual(ds.apply_changes("export B=1\n", {"A": None}), "export B=1\n")

    def test_duplicates_collapse(self):
        out = ds.apply_changes("export A=1\nexport B=x\nexport A=2\n", {"A": "3"})
        self.assertEqual(out, "#export A=1\nexport B=x\nexport A=3\n")

    def test_indent_and_bare_assignment(self):
        out = ds.apply_changes("  export A=1\nB=2\n", {"A": "x", "B": "y"})
        self.assertEqual(out, "  export A=x\nexport B=y\n")

    def test_old_names_are_replaced(self):
        out = ds.apply_changes("export archiveserver=nas\n", {"ARCHIVE_SERVER": "nas2"})
        self.assertEqual(out, "#export archiveserver=nas\nexport ARCHIVE_SERVER=nas2\n")
        # DATA_DRIVE has two old names
        out = ds.apply_changes("export usb_drive=/dev/sda\nexport USB_DRIVE=/dev/sdb\n# end\n",
                               {"DATA_DRIVE": "/dev/sdc"})
        self.assertEqual(out, "#export usb_drive=/dev/sda\n#export USB_DRIVE=/dev/sdb\n"
                              "export DATA_DRIVE=/dev/sdc\n# end\n")
        out = ds.apply_changes("export camsize=30G\nexport CAM_SIZE=40G\n", {"CAM_SIZE": "50G"})
        self.assertEqual(out, "#export camsize=30G\nexport CAM_SIZE=50G\n")
        out = ds.apply_changes("export camsize=30G\n", {"CAM_SIZE": None})
        self.assertEqual(out, "#export camsize=30G\n")

    def test_multiline_value_replaced_whole(self):
        text = ("export A=1\nexport RCLONE_FLAGS=(\n  --one\n  --two\n)\n"
                "export WIFIPASS='first\nsecond'\nexport Z=9\n")
        out = ds.apply_changes(text, {"RCLONE_FLAGS": ["--three"], "WIFIPASS": "new"})
        self.assertEqual(out, "export A=1\nexport RCLONE_FLAGS=(--three)\nexport WIFIPASS=new\n"
                              "export Z=9\n")
        self.assertEqual(bash_value(out, "Z"), "9")
        cleared = ds.apply_changes(text, {"RCLONE_FLAGS": None})
        self.assertEqual(bash_value(cleared, "RCLONE_FLAGS", array=True), "|")
        self.assertEqual(bash_value(cleared, "WIFIPASS"), "first\nsecond")

    def test_unchanged_keeps_spelling(self):
        text = "export SSID=\"home\"  # mine\n"
        self.assertEqual(ds.apply_changes(text, {"SSID": "home"}), text)
        # a dynamic value is replaced even if the text looks the same
        self.assertEqual(ds.apply_changes("export A=$B\n", {"A": "$B"}), "export A='$B'\n")

    def test_untouched_text_is_kept(self):
        text = read(SAMPLE)
        self.assertEqual(ds.apply_changes(text, {}), text)
        out = ds.apply_changes(text, {"BMW_LIVE": "true"})
        self.assertEqual(len(out.splitlines()), len(text.splitlines()) + 1)
        self.assertEqual(ds.parse_config(out)["BMW_LIVE"]["value"], "true")
        self.assertTrue(ds.apply_changes("export A=1", {"A": "2"}) == "export A=2")

    def test_every_field_round_trips_through_bash(self):
        """Setting every option at once gives a file bash reads back right."""
        changes = {}
        for k, f in ds.FIELDS.items():
            if f["type"] == "array":
                changes[k] = ["--x", "y z"]
            elif f["type"] == "bool":
                changes[k] = "true"
            elif f["type"] == "enum":
                changes[k] = f["options"][-1][0]
            else:
                changes[k] = f"v '{k}' $x"
        out = ds.apply_changes(read(SAMPLE), changes)
        p = ds.parse_config(out)
        for k, v in changes.items():
            self.assertEqual(p[k]["value"], v, k)
        keys = [k for k in changes if not isinstance(changes[k], list)]
        script = out + "\n" + "\n".join(f'printf "%s\\0" "${k}"' for k in keys)
        got = subprocess.run(["bash", "-c", script], capture_output=True, text=True).stdout
        self.assertEqual(got.split("\0")[:-1], [changes[k] for k in keys])


# ---------------------------------------------------------------------------
# Validation and what the browser gets
# ---------------------------------------------------------------------------

class ValidateTest(unittest.TestCase):
    def test_types(self):
        self.assertEqual(ds.validate("BMW_LIVE", True), "true")
        self.assertEqual(ds.validate("ARCHIVE_DELAY", " 25 "), "25")
        self.assertEqual(ds.validate("ARCHIVE_DELAY", 25), "25")
        self.assertIsNone(ds.validate("ARCHIVE_DELAY", ""))
        self.assertIsNone(ds.validate("SNAPSHOT_MODE", ""))
        self.assertIsNone(ds.validate("SENTRY_CASE", ""))
        self.assertEqual(ds.validate("SENTRY_CASE", "2"), "2")
        self.assertIsNone(ds.validate("SSID", None))
        self.assertEqual(ds.validate("RCLONE_FLAGS", "--a\n\n--b c"), ["--a", "--b c"])
        self.assertEqual(ds.validate("RCLONE_FLAGS", [" --a "]), ["--a"])
        self.assertEqual(ds.validate("WIFIPASS", " spaced pass "), " spaced pass ")
        self.assertEqual(ds.validate("WIFIPASS", ""), "")
        self.assertEqual(ds.validate("BMW_OBD_DEVICE", "ble:00:1D:A5:68:98:8B"), "ble:00:1D:A5:68:98:8B")
        self.assertEqual(ds.validate("AP_IP", "192.168.66.1"), "192.168.66.1")

    def test_rejected(self):
        for key, bad in [("BMW_LIVE", "yes"), ("ARCHIVE_DELAY", "-1"), ("ARCHIVE_DELAY", "x"),
                         ("ARCHIVE_DELAY", 1.5), ("ARCHIVE_SYSTEM", "ftp"), ("AP_PASS", "short"),
                         ("AP_PASS", "password"), ("TESSIE_VIN", "123"), ("SSID", "a\nb"),
                         ("SSID", "a\rb"), ("SSID", "a\0b"), ("bad-name", "x"), ("1X", "x"),
                         ("BMW_OBD_DEVICE", "nonsense"), ("BMW_LIVE_MAX_TEMP", "200"),
                         ("RCLONE_FLAGS", 5), ("RCLONE_FLAGS", ["a\nb"]), ("SSID", {"a": 1}),
                         ("DASHCAM_USB_HOSTNAME", "-bad"), ("AP_IP", "x.y")]:
            with self.assertRaises(ValueError, msg=f"{key}={bad!r}"):
                ds.validate(key, bad)

    def test_sizes(self):
        """Only what setup's dehumanize can work with."""
        for good in ["40G", "500M", "100", "4GB", "512K", "0"]:
            self.assertEqual(ds.validate("CAM_SIZE", good), good)
        for bad in ["1.5G", "40g", "50%", "40T", "lots", "G"]:
            with self.assertRaises(ValueError, msg=bad):
                ds.validate("MUSIC_SIZE", bad)

    def test_error_starts_with_label(self):
        """The UI puts the message next to the field with that label."""
        with self.assertRaises(ValueError) as cm:
            ds.validate("ARCHIVE_DELAY", "x")
        self.assertTrue(str(cm.exception).startswith(ds.FIELDS["ARCHIVE_DELAY"]["label"] + ":"))

    def test_unknown_keys(self):
        self.assertEqual(ds.validate("MY_OWN_VAR", " value "), "value")
        self.assertEqual(ds.validate("MY_API_TOKEN", " keep spaces "), " keep spaces ")
        for reserved in ["PATH", "LD_PRELOAD", "BASH_ENV", "IFS", "HOME", "PYTHONPATH", "SUDO_USER"]:
            with self.assertRaises(ValueError, msg=reserved):
                ds.validate(reserved, "x")
        with self.assertRaisesRegex(ValueError, "set CAM_SIZE instead"):
            ds.validate("camsize", "40G")
        with self.assertRaisesRegex(ValueError, "set DATA_DRIVE instead"):
            ds.validate("usb_drive", "/dev/sda")


class CurrentValuesTest(unittest.TestCase):
    def test_values_and_other(self):
        text = ("export SSID=home\nexport WIFIPASS=pw\nexport AP_PASS=\n"
                "export usb_drive=/dev/sda\nexport RCLONE_FLAGS=--single\n"
                "export MY_VAR=hello\nexport MY_TOKEN=abc\nexport EMPTY_KEY=\n"
                "export camsize=30G\nexport TESLAUSB_HOSTNAME=old\n")
        values, other = ds.current_values(text)
        self.assertEqual(values["SSID"], {"value": "home", "dynamic": False})
        self.assertEqual(values["WIFIPASS"], {"set": True})
        self.assertEqual(values["AP_PASS"], {"set": False})
        self.assertEqual(values["DATA_DRIVE"]["value"], "/dev/sda")
        self.assertEqual(values["CAM_SIZE"]["value"], "30G")
        self.assertEqual(values["DASHCAM_USB_HOSTNAME"]["value"], "old")
        self.assertEqual(values["RCLONE_FLAGS"]["value"], ["--single"])
        self.assertEqual(other, {"MY_VAR": {"value": "hello", "dynamic": False},
                                 "MY_TOKEN": {"set": True}, "EMPTY_KEY": {"set": False}})
        self.assertNotIn("abc", json.dumps([values, other]))
        self.assertNotIn("pw", json.dumps(values))

    def test_new_name_wins(self):
        values, _ = ds.current_values("export CAM_SIZE=40G\nexport camsize=30G\n")
        self.assertEqual(values["CAM_SIZE"]["value"], "40G")


# ---------------------------------------------------------------------------
# Saving
# ---------------------------------------------------------------------------

class SaveTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conf = os.path.join(self.dir.name, "dashcam-usb_setup_variables.conf")
        self.backups = os.path.join(self.dir.name, "backups")
        with open(self.conf, "w") as fh:
            fh.write("export SSID='home'\nexport WIFIPASS='secret pw'\nexport CAM_SIZE=40G\n")
        os.chmod(self.conf, 0o640)
        self.env = mock.patch.dict(os.environ, {
            "DASHCAM_SETTINGS_FILE": self.conf, "DASHCAM_SETTINGS_BACKUPS": self.backups,
            "DASHCAM_SETTINGS_NO_REMOUNT": "1"})
        self.env.start()
        self.patches = [mock.patch.object(ds, "sync_primary_wifi", return_value=["wifi synced"]),
                        mock.patch.object(ds, "setup_running", return_value=False),
                        mock.patch.object(ds, "has_network_manager", return_value=False)]
        self.sync = self.patches[0].start()
        self.running = self.patches[1].start()
        self.patches[2].start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.env.stop()
        self.dir.cleanup()

    def web(self, action, body=None, raw=None):
        buf = io.StringIO()
        stdin = io.StringIO(raw if raw is not None else json.dumps(body or {}))
        with redirect_stdout(buf), mock.patch.object(sys, "stdin", stdin):
            rc = ds.main(["web", action])
        return rc, json.loads(buf.getvalue())

    def test_get(self):
        rc, out = self.web("get")
        self.assertEqual(rc, 0)
        self.assertEqual(out["values"]["WIFIPASS"], {"set": True})
        self.assertNotIn("secret pw", json.dumps(out))
        self.assertEqual(out["values"]["SSID"]["value"], "home")
        self.assertTrue(any(g["id"] == "network" for g in out["groups"]))
        self.assertEqual(out["file"]["path"], self.conf)
        self.assertTrue(out["file"]["exists"])
        self.assertFalse(out["setup_running"])

    def test_set_writes_backs_up_and_reports(self):
        rc, out = self.web("set", {"values": {"BMW_LIVE": True, "AP_SSID": "car", "CAM_SIZE": None}})
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["changed"], ["AP_SSID", "BMW_LIVE", "CAM_SIZE"])
        self.assertEqual(out["apply"], ["restart", "setup"])
        text = read(self.conf)
        self.assertIn("export BMW_LIVE=true", text)
        self.assertIn("#export CAM_SIZE=40G", text)
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o640)
        backups = os.listdir(self.backups)
        self.assertEqual(len(backups), 1)
        self.assertEqual(os.stat(os.path.join(self.backups, backups[0])).st_mode & 0o777, 0o600)
        self.assertIn("secret pw", read(os.path.join(self.backups, backups[0])))
        self.assertEqual(out["settings"]["values"]["BMW_LIVE"]["value"], "true")
        self.assertTrue(any("Previous settings saved" in n for n in out["notes"]))
        self.sync.assert_not_called()
        r = subprocess.run(["bash", "-euc", f'source "{self.conf}"; echo "$WIFIPASS"'],
                           capture_output=True, text=True)
        self.assertEqual(r.stdout.strip(), "secret pw")

    def test_wifi_change_syncs_network(self):
        rc, out = self.web("set", {"values": {"WIFIPASS": "new password"}})
        self.assertEqual(rc, 0, out)
        self.assertEqual(out["changed"], ["WIFIPASS"])
        self.assertEqual(out["apply"], ["now"])
        self.sync.assert_called_once()
        self.assertIn("wifi synced", out["notes"])

    def test_bad_value_changes_nothing(self):
        before = read(self.conf)
        rc, out = self.web("set", {"values": {"BMW_LIVE": True, "ARCHIVE_DELAY": "soon"}})
        self.assertEqual(rc, 1)
        self.assertIn("whole number", out["error"])
        self.assertEqual(read(self.conf), before)
        self.assertFalse(os.path.exists(self.backups))

    def test_nothing_to_save(self):
        for body in ({"values": {}}, {}, {"values": []}):
            rc, out = self.web("set", body)
            self.assertEqual(rc, 1, body)
            self.assertIn("nothing to save", out["error"])

    def test_unchanged_save(self):
        rc, out = self.web("set", {"values": {"SSID": "home"}})
        self.assertEqual(rc, 0)
        self.assertEqual(out["changed"], [])
        self.assertFalse(os.path.exists(self.backups))

    def test_refused_while_setup_runs(self):
        self.running.return_value = True
        before = read(self.conf)
        rc, out = self.web("set", {"values": {"BMW_LIVE": True}})
        self.assertEqual(rc, 1)
        self.assertIn("setup is running", out["error"])
        self.assertEqual(read(self.conf), before)

    def test_unsourceable_result_is_rejected(self):
        with open(self.conf, "a") as fh:
            fh.write("export BROKEN=$UNSET_VARIABLE_XYZ\n")
        before = read(self.conf)
        rc, out = self.web("set", {"values": {"BMW_LIVE": True}})
        self.assertEqual(rc, 1)
        self.assertIn("wouldn't load", out["error"])
        self.assertEqual(read(self.conf), before)
        self.assertEqual([n for n in os.listdir(self.dir.name) if n.startswith(".settings-")], [])

    def test_new_file_is_created_private(self):
        os.unlink(self.conf)
        rc, out = self.web("set", {"values": {"SSID": "x"}})
        self.assertEqual(rc, 0, out)
        self.assertEqual(read(self.conf), f"\n{ds.UI_MARKER}\nexport SSID=x\n"[1:])
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o600)
        self.assertFalse(os.path.exists(self.backups))  # nothing to back up

    def test_backups_are_unique_and_pruned(self):
        with mock.patch.object(ds, "BACKUPS_KEPT", 3):
            for i in range(5):
                self.assertEqual(self.web("set", {"values": {"ARCHIVE_DELAY": str(30 + i)}})[0], 0)
        names = os.listdir(self.backups)
        self.assertEqual(len(names), 3)
        # the newest three: the files before the 3rd, 4th and 5th saves
        kept = sorted(read(os.path.join(self.backups, n)) for n in names)
        self.assertEqual([re.search(r"ARCHIVE_DELAY=(\d+)", t)[1] for t in kept], ["31", "32", "33"])

    def test_no_backups_when_disabled(self):
        with mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_BACKUPS": ""}):
            rc, out = self.web("set", {"values": {"BMW_LIVE": True}})
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(self.backups))

    def test_bad_json(self):
        rc, out = self.web("set", raw="{not json")
        self.assertEqual(rc, 1)
        self.assertIn("error", out)
        rc, out = self.web("set", raw="[1, 2]")
        self.assertEqual(rc, 1)
        self.assertIn("JSON object", out["error"])

    def test_unexpected_errors_still_answer_json(self):
        with mock.patch.object(ds, "web_get", side_effect=KeyError("boom")):
            rc, out = self.web("get")
        self.assertEqual(rc, 1)
        self.assertIn("KeyError", out["error"])

    def test_cli(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(ds.main(["set", "ARCHIVE_DELAY=45", "SSID="]), 0)
        self.assertIn("wifi synced", buf.getvalue())   # the notes are printed
        buf = io.StringIO()
        with redirect_stdout(buf):
            self.assertEqual(ds.main(["get", "ARCHIVE_DELAY"]), 0)
        self.assertEqual(buf.getvalue().strip(), "45")
        self.assertEqual(ds.main(["get", "SSID"]), 1)
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(ds.main(["set", "NOEQUALS"]), 2)
            self.assertEqual(ds.main(["set", "ARCHIVE_DELAY=x"]), 1)

    def test_runs_as_a_script(self):
        r = subprocess.run([sys.executable, SCRIPT, "get", "SSID"], capture_output=True, text=True)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "home"), r.stderr)


class ConfigPathTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.new = os.path.join(self.dir.name, "dashcam-usb_setup_variables.conf")
        self.old = os.path.join(self.dir.name, "teslausb_setup_variables.conf")
        self.patches = [mock.patch.object(ds, "CONFIG_FILE", self.new),
                        mock.patch.object(ds, "OLD_CONFIG_FILE", self.old),
                        mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_FILE": ""})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def test_paths(self):
        self.assertEqual(ds.config_path(), self.new)        # neither: the new name
        open(self.old, "w").close()
        self.assertEqual(ds.config_path(), self.old)        # only the old one
        os.unlink(self.old)
        open(self.new, "w").close()
        os.symlink(self.new, self.old)
        self.assertEqual(ds.config_path(), self.new)        # migrated: old is a link
        os.unlink(self.new)
        real = os.path.join(self.dir.name, "real.conf")
        open(real, "w").close()
        os.symlink(real, self.new)
        self.assertEqual(ds.config_path(), real)            # a link is followed


class WritableTest(unittest.TestCase):
    """Remounting around a write."""

    def setUp(self):
        self.env = mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_NO_REMOUNT": ""})
        self.env.start()
        self.sleep = mock.patch.object(ds.time, "sleep")
        self.sleep.start()

    def tearDown(self):
        self.sleep.stop()
        self.env.stop()

    def run_block(self, mounts, run):
        notes = []
        with mock.patch.object(ds, "mount_of", side_effect=lambda p: mounts[p]), \
                mock.patch.object(ds.subprocess, "run", run):
            with ds.writable(list(mounts), notes):
                run.calls.append(["<block>"])
        return notes

    def test_read_only_is_remounted_and_restored(self):
        run = FakeRun()
        notes = self.run_block({"/root/x.conf": ("/", True), "/root/y": ("/", True)}, run)
        self.assertEqual(run.calls, [["mount", "-o", "remount,rw", "/"], ["<block>"], ["sync"],
                                     ["mount", "-o", "remount,ro", "/"]])
        self.assertEqual(notes, [])

    def test_writable_is_left_alone(self):
        run = FakeRun()
        self.run_block({"/mutable/x": ("/mutable", False)}, run)
        self.assertEqual(run.calls, [["<block>"]])

    def test_busy_filesystem_is_reported(self):
        run = FakeRun({("mount", "-o", "remount,ro"): done(returncode=32, stderr="/ busy")})
        notes = self.run_block({"/root/x": ("/", True)}, run)
        self.assertEqual(len(run.called("mount", "-o", "remount,ro")), 5)
        self.assertEqual(len(notes), 1)
        self.assertIn("/ busy", notes[0])

    def test_remount_failure_raises(self):
        run = FakeRun({("mount", "-o", "remount,rw"): done(returncode=32, stderr="denied")})
        with self.assertRaisesRegex(OSError, "denied"):
            self.run_block({"/root/x": ("/", True)}, run)
        self.assertEqual(run.called("<block>"), [])

    def test_restored_after_an_error(self):
        run = FakeRun()
        with mock.patch.object(ds, "mount_of", return_value=("/", True)), \
                mock.patch.object(ds.subprocess, "run", run):
            with self.assertRaises(RuntimeError):
                with ds.writable(["/root/x"], []):
                    raise RuntimeError()
        self.assertEqual(run.calls[-1], ["mount", "-o", "remount,ro", "/"])

    def test_mount_of(self):
        out = "/      ro,relatime\n"
        with mock.patch.object(ds.subprocess, "run", FakeRun({("findmnt",): done(out)})):
            self.assertEqual(ds.mount_of("/root/x.conf"), ("/", True))
        with mock.patch.object(ds.subprocess, "run", FakeRun({("findmnt",): done("/mutable rw,noatime")})):
            self.assertEqual(ds.mount_of("/mutable/x"), ("/mutable", False))
        # "ro" has to be an option of its own, not part of one
        with mock.patch.object(ds.subprocess, "run", FakeRun({("findmnt",): done("/ rw,errors=remount-ro")})):
            self.assertEqual(ds.mount_of("/x"), ("/", False))


# ---------------------------------------------------------------------------
# Applying
# ---------------------------------------------------------------------------

class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.run = FakeRun()
        self.patches = [mock.patch.object(ds.subprocess, "run", self.run),
                        mock.patch.object(ds, "unit_active", return_value=False),
                        mock.patch.object(ds, "setup_finished", return_value=True),
                        mock.patch.object(ds.os.path, "exists", return_value=True)]
        self.active = self.patches[1].start()
        self.finished = self.patches[2].start()
        self.patches[0].start()
        self.patches[3].start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_restart_takes_drives_from_the_car_first(self):
        out = ds.apply("restart")
        self.assertTrue(out["ok"])
        (call,) = self.run.called("systemd-run")
        self.assertIn(ds.RESTART_UNIT, call)
        script = call[-1]
        self.assertLess(script.index("systemctl stop"), script.index("disable_gadget.sh"))
        self.assertLess(script.index("disable_gadget.sh"), script.index("systemctl start"))

    def test_restart_refused_while_busy(self):
        self.active.side_effect = lambda unit: unit == ds.RESTART_UNIT
        with self.assertRaisesRegex(ValueError, "already restarting"):
            ds.apply("restart")
        self.active.side_effect = lambda unit: unit == ds.SETUP_UNIT
        with self.assertRaisesRegex(ValueError, "setup is running"):
            ds.apply("restart")
        self.assertEqual(self.run.calls, [])

    def test_setup_on_a_finished_board_upgrades(self):
        out = ds.apply("setup")
        self.assertIn("reboots", out["message"])
        (call,) = self.run.called("systemd-run")
        self.assertEqual(call[-3:], ["/bin/bash", ds.SETUP_SCRIPT, "upgrade"])
        self.assertIn(ds.SETUP_UNIT, call)

    def test_setup_on_an_unfinished_board(self):
        self.finished.return_value = False
        ds.apply("setup")
        (call,) = self.run.called("systemd-run")
        self.assertEqual(call[-2:], ["/bin/bash", ds.SETUP_SCRIPT])
        self.assertIn("--setenv=NO_REBOOT_PROMPT=1", call)

    def test_setup_errors(self):
        self.active.side_effect = lambda unit: unit == ds.SETUP_UNIT
        with self.assertRaisesRegex(ValueError, "already running"):
            ds.apply("setup")
        self.active.side_effect = None
        self.run.handlers[("systemd-run",)] = done(returncode=1, stderr="Unit exists")
        with self.assertRaisesRegex(OSError, "Unit exists"):
            ds.apply("setup")
        with self.assertRaisesRegex(ValueError, "unknown action"):
            ds.apply("reboot")
        with self.assertRaisesRegex(ValueError, "unknown action"):
            ds.apply(None)

    def test_update_upgrades_a_finished_board(self):
        out = ds.apply("update")
        self.assertIn("reboot", out["message"])
        (call,) = self.run.called("systemd-run")
        self.assertEqual(call[-3:], ["/bin/bash", ds.SETUP_SCRIPT, "upgrade"])

    def test_update_refused_on_unfinished_or_busy_board(self):
        self.finished.return_value = False
        with self.assertRaisesRegex(ValueError, "hasn't finished"):
            ds.apply("update")
        self.finished.return_value = True
        self.active.side_effect = lambda unit: unit == ds.SETUP_UNIT
        with self.assertRaisesRegex(ValueError, "already running"):
            ds.apply("update")
        self.assertEqual(self.run.calls, [])


class SetupLogTest(unittest.TestCase):
    """setup-log: setup's journal, a batch at a time, by cursor."""

    def entry(self, cursor, message, t=1765700000000000):
        return json.dumps({"__CURSOR": cursor, "__REALTIME_TIMESTAMP": str(t), "MESSAGE": message})

    def setUp(self):
        self.journal = []
        self.run = FakeRun({
            ("journalctl",): lambda argv, kw: done("\n".join(self.journal) + "\n"),
            ("systemctl", "show", "--value", "-p", "InvocationID"): done("abc123\n"),
            ("systemctl", "show", "--value", "-p", "ActiveEnterTimestampMonotonic"): done("41500000\n"),
            ("systemctl", "is-system-running"): done("running\n"),
        })
        self.patches = [mock.patch.object(ds.subprocess, "run", self.run),
                        mock.patch.object(ds, "setup_running", return_value=True),
                        mock.patch.object(ds, "boot_id", return_value="boot-1")]
        self.running = [p.start() for p in self.patches][1]

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_first_call_reads_this_run(self):
        self.journal = [self.entry("c1", "preparing for full upgrade"),
                        self.entry("c2", "configuring nginx", 1765700001500000)]
        out = ds.setup_log({})
        self.assertEqual(out["lines"], [{"t": 1765700000.0, "m": "preparing for full upgrade"},
                                        {"t": 1765700001.5, "m": "configuring nginx"}])
        self.assertEqual(out["cursor"], "c2")
        self.assertTrue(out["running"])
        self.assertFalse(out["more"])
        self.assertEqual(out["boot_id"], "boot-1")
        self.assertEqual(out["system"], "running")
        self.assertEqual(out["reboot_wait"], 72)   # 41.5 s to boot + 30
        (call,) = self.run.called("journalctl")
        self.assertIn("_SYSTEMD_INVOCATION_ID=abc123", call)
        self.assertIn("INVOCATION_ID=abc123", call)

    def test_cursor_continues_and_survives_the_unit(self):
        self.journal = [self.entry("c3", "upgrade finished")]
        out = ds.setup_log({"cursor": "c2"})
        (call,) = self.run.called("journalctl")
        self.assertEqual(call[call.index("--after-cursor") + 1], "c2")
        self.assertIn(ds.SETUP_UNIT + ".service", call)
        self.assertNotIn("reboot_wait", out)
        self.assertEqual(out["cursor"], "c3")
        self.journal = []
        self.assertEqual(ds.setup_log({"cursor": "c3"})["cursor"], "c3")   # nothing new

    def test_not_running_shows_the_last_run(self):
        self.running.return_value = False
        out = ds.setup_log({})
        self.assertFalse(out["running"])
        (call,) = self.run.called("journalctl")
        self.assertIn("-b", call)
        self.assertEqual(self.run.called("systemctl", "show", "--value", "-p", "InvocationID"), [])

    def test_messages_are_cleaned(self):
        countdown = "rebooting in 2 seconds\rrebooting in 1 seconds\r"
        self.journal = [
            json.dumps({"__CURSOR": "c1", "MESSAGE": list(countdown.encode())}),
            self.entry("c2", "\x1b[1;32mOK\x1b[0m done"),
            self.entry("c3", ""),
            "not json",
        ]
        out = ds.setup_log({})
        self.assertEqual([x["m"] for x in out["lines"]], ["rebooting in 1 seconds", "OK done"])
        self.assertIsNone(out["lines"][0]["t"])
        self.assertEqual(out["cursor"], "c3")   # empty lines still move the cursor on

    def test_batches(self):
        self.journal = [self.entry(f"c{i}", f"line {i}") for i in range(ds.SETUP_LOG_BATCH + 5)]
        out = ds.setup_log({})
        self.assertEqual(len(out["lines"]), ds.SETUP_LOG_BATCH)
        self.assertTrue(out["more"])
        self.assertEqual(out["cursor"], f"c{ds.SETUP_LOG_BATCH - 1}")

    def test_bad_cursor_and_journal_errors(self):
        for bad in (5, "a\nb", "x" * 2000):
            with self.assertRaisesRegex(ValueError, "bad cursor"):
                ds.setup_log({"cursor": bad})
        self.run.handlers[("journalctl",)] = done(returncode=1, stderr="Failed to seek to cursor")
        with self.assertRaisesRegex(OSError, "seek to cursor"):
            ds.setup_log({"cursor": "c1"})

    def test_reboot_wait_bounds(self):
        for mono, want in (("", ds.REBOOT_WAIT_DEFAULT), ("0", ds.REBOOT_WAIT_DEFAULT),
                           ("5000000", 45), ("400000000", 180), ("junk", ds.REBOOT_WAIT_DEFAULT)):
            self.run.handlers[("systemctl", "show", "--value", "-p",
                               "ActiveEnterTimestampMonotonic")] = done(mono)
            self.assertEqual(ds.reboot_wait(), want, mono)


# ---------------------------------------------------------------------------
# Software update
# ---------------------------------------------------------------------------

SHA_A = "a" * 40
SHA_B = "b" * 40


def gh_commit(sha, message, date="2026-12-01T10:00:00Z"):
    return {"sha": sha, "commit": {"message": message, "committer": {"date": date}}}


class UpdateCheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.version = os.path.join(self.tmp.name, "dashcam-usb.version")
        self.conf = os.path.join(self.tmp.name, "conf")
        with open(self.conf, "w") as fh:
            fh.write("export ARCHIVE_SYSTEM=none\n")
        self.github = {}
        self.patches = [
            mock.patch.object(ds, "VERSION_FILE", self.version),
            mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_FILE": self.conf}),
            mock.patch.object(ds, "setup_finished", return_value=True),
            mock.patch.object(ds, "setup_running", return_value=False),
            mock.patch.object(ds, "github_get", side_effect=self.fake_github),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def fake_github(self, path):
        self.github.setdefault("calls", []).append(path)
        return self.github[path]

    def write_version(self, commit=SHA_A, repo="gwmullin"):
        with open(self.version, "w") as fh:
            fh.write(f"REPO={repo}\nREPO_NAME=bmwUSB\nBRANCH=main-dev\nCOMMIT={commit}\n"
                     "INSTALLED=1765400000\n")

    def test_version_file(self):
        self.assertIsNone(ds.read_version_file())
        self.write_version()
        v = ds.read_version_file()
        self.assertEqual(v, {"repo": "gwmullin", "repo_name": "bmwUSB", "branch": "main-dev",
                             "commit": SHA_A, "installed": 1765400000})
        self.write_version(commit="not-a-sha")
        self.assertEqual(ds.read_version_file()["commit"], "")

    def test_update_source_follows_setup(self):
        self.assertEqual(ds.update_source(), {"repo": "gwmullin", "repo_name": "bmwUSB",
                                              "branch": "main-dev"})
        parsed = ds.parse_config("export REPO=me\nexport BRANCH=dev\n")
        self.assertEqual(ds.update_source(parsed)["branch"], "dev")
        self.assertEqual(ds.update_source(parsed)["repo"], "me")
        parsed = ds.parse_config("export BRANCH=dev\nexport SNAPSHOTS_ENABLED=false\n")
        self.assertEqual(ds.update_source(parsed)["branch"], "no-snapshots")

    def test_up_to_date(self):
        self.write_version(SHA_A)
        self.github["/repos/gwmullin/bmwUSB/commits/main-dev"] = gh_commit(SHA_A, "latest\n\nbody")
        out = ds.update_check()
        self.assertEqual(out["status"], "up-to-date")
        self.assertEqual(out["latest"]["message"], "latest")
        self.assertEqual(len(self.github["calls"]), 1)

    def test_updates_available_lists_newest_first(self):
        self.write_version(SHA_A)
        self.github["/repos/gwmullin/bmwUSB/commits/main-dev"] = gh_commit(SHA_B, "two")
        self.github[f"/repos/gwmullin/bmwUSB/compare/{SHA_A}...{SHA_B}"] = {
            "ahead_by": 2, "behind_by": 0,
            "commits": [gh_commit("c" * 40, "one"), gh_commit(SHA_B, "two")]}
        out = ds.update_check()
        self.assertEqual(out["status"], "available")
        self.assertEqual(out["ahead_by"], 2)
        self.assertEqual([c["message"] for c in out["commits"]], ["two", "one"])

    def test_unknown_without_a_recorded_commit_or_from_another_repo(self):
        self.github["/repos/gwmullin/bmwUSB/commits/main-dev"] = gh_commit(SHA_B, "two")
        self.assertEqual(ds.update_check()["status"], "unknown")   # no version file
        self.write_version(commit="")
        self.assertEqual(ds.update_check()["status"], "unknown")
        self.write_version(repo="someone-else")
        self.assertEqual(ds.update_check()["status"], "unknown")

    def test_web_actions(self):
        self.write_version(SHA_A)
        self.github["/repos/gwmullin/bmwUSB/commits/main-dev"] = gh_commit(SHA_A, "latest")
        for action, key in (("version", "installed"), ("update-check", "status")):
            buf = io.StringIO()
            with redirect_stdout(buf), mock.patch.object(sys, "stdin", io.StringIO("")):
                self.assertEqual(ds.main(["web", action]), 0)
            self.assertIn(key, json.loads(buf.getvalue()))

    def test_github_errors_are_readable(self):
        import urllib.error
        # setUp swaps github_get out, so call the real one kept below
        err = urllib.error.HTTPError("u", 403, "rate limited", {}, None)
        with mock.patch.object(ds.urllib.request, "urlopen", side_effect=err):
            with self.assertRaisesRegex(ValueError, "rate limit"):
                self.real_github_get("/x")
        err.close()
        with mock.patch.object(ds.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("no route")):
            with self.assertRaisesRegex(OSError, "couldn't reach GitHub"):
                self.real_github_get("/x")

    real_github_get = staticmethod(ds.github_get)


class SetupFinishedTest(unittest.TestCase):
    def test_markers(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.object(ds, "BOOT_DIR", d):
            self.assertFalse(ds.setup_finished())
            open(os.path.join(d, "TESLAUSB_SETUP_FINISHED"), "w").close()
            self.assertTrue(ds.setup_finished())
            os.unlink(os.path.join(d, "TESLAUSB_SETUP_FINISHED"))
            open(os.path.join(d, "DASHCAM_USB_SETUP_FINISHED"), "w").close()
            self.assertTrue(ds.setup_finished())

    def test_unit_active(self):
        run = FakeRun({("systemctl", "is-active"): done(returncode=3)})
        with mock.patch.object(ds.subprocess, "run", run), \
                mock.patch.object(ds.shutil, "which", which_all):
            self.assertFalse(ds.unit_active("x"))
            run.handlers[("systemctl", "is-active")] = done()
            self.assertTrue(ds.setup_running())
        self.assertEqual(run.calls[-1], ["systemctl", "is-active", "--quiet", ds.SETUP_UNIT + ".service"])
        with mock.patch.object(ds.shutil, "which", return_value=None):
            self.assertFalse(ds.unit_active("x"))


# ---------------------------------------------------------------------------
# Wi-Fi
# ---------------------------------------------------------------------------

NM_CONNECTIONS = ("HomeNet:uuid-home:802-11-wireless:yes\n"
                  "DASHCAM USB WIFI:uuid-ap:802-11-wireless:no\n"
                  "Wired connection 1:uuid-eth:802-3-ethernet:yes\n"
                  r"Work\:Net:uuid-work:802-11-wireless:no" "\n")
NM_DETAILS = {"uuid-home": "HomeNet\ninfrastructure\n", "uuid-ap": "DASHCAM USB WIFI\nap\n",
              "uuid-work": "Work:Net\n\n"}
NM_SCAN = (" :HomeNet:70:WPA2:2437 MHz\n"
           "*:HomeNet:55:WPA2:5180 MHz\n"
           " :Cafe:90::2412 MHz\n"
           " ::40:WPA2:2462 MHz\n"
           r" :Neighbor\:s:30:WPA1 WPA2:2412 MHz" "\n"
           "garbage\n")


def nm_run(extra=None):
    handlers = {
        ("nmcli", "-t", "-f", "RUNNING", "general"): done("running\n"),
        ("nmcli", "-t", "-e", "yes", "-f", "NAME,UUID,TYPE,ACTIVE"): done(NM_CONNECTIONS),
        ("nmcli", "-t", "-g"): lambda argv, kw: done(NM_DETAILS.get(argv[-1], "")),
        ("nmcli", "-t", "-e", "yes", "-f", "IN-USE,SSID,SIGNAL,SECURITY,FREQ"): done(NM_SCAN),
        ("nmcli", "connection", "add"): done(
            "Connection 'Cafe' (0f5d6a3c-1111-2222-3333-444455556666) successfully added.\n"),
    }
    handlers.update(extra or {})
    return FakeRun(handlers)


class WifiNetworkManagerTest(unittest.TestCase):
    def setUp(self):
        self.run = nm_run()
        self.patches = [mock.patch.object(ds.subprocess, "run", self.run),
                        mock.patch.object(ds.shutil, "which", which_all),
                        mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_NO_REMOUNT": "1"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_saved(self):
        saved = ds.wifi_saved()
        self.assertEqual([(n["id"], n["ssid"], n["active"], n["access_point"]) for n in saved], [
            ("uuid-home", "HomeNet", True, False), ("uuid-ap", "DASHCAM USB WIFI", False, True),
            ("uuid-work", "Work:Net", False, False)])

    def test_scan(self):
        nets = ds.wifi_scan()
        self.assertEqual([(n["ssid"], n["signal"], n["in_use"], n["saved"]) for n in nets], [
            ("HomeNet", 70, True, True), ("Cafe", 90, False, False), ("Neighbor:s", 30, False, False)])
        self.assertEqual(nets[1]["security"], "")
        self.assertEqual(nets[2]["security"], "WPA1 WPA2")
        self.assertEqual(nets[1]["freq"], 2412)
        self.assertTrue(self.run.called("nmcli", "-t", "-e", "yes", "-f",
                                        "IN-USE,SSID,SIGNAL,SECURITY,FREQ", "device", "wifi", "list",
                                        "--rescan", "yes"))

    def test_add_new_and_connect(self):
        out = ds.wifi_add({"ssid": "Cafe", "password": "12345678", "connect": True})
        self.assertTrue(out["ok"])
        (add,) = self.run.called("nmcli", "connection", "add")
        self.assertEqual(add[add.index("ssid") + 1], "Cafe")
        self.assertEqual(add[add.index("802-11-wireless.hidden") + 1], "no")
        self.assertEqual(add[add.index("wifi-sec.psk") + 1], "12345678")
        self.assertEqual(self.run.called("nmcli", "connection", "up"),
                         [["nmcli", "connection", "up", "uuid", "0f5d6a3c-1111-2222-3333-444455556666"]])

    def test_add_existing_modifies_it(self):
        ds.wifi_add({"ssid": "Work:Net", "password": "p" * 63})
        (mod,) = self.run.called("nmcli", "connection", "modify")
        self.assertEqual(mod[3], "uuid-work")
        self.assertNotIn("802-11-wireless.hidden", mod)   # left as it was
        self.assertEqual(self.run.called("nmcli", "connection", "add"), [])
        self.assertEqual(self.run.called("nmcli", "connection", "up"), [])
        ds.wifi_add({"ssid": "HomeNet", "hidden": True})
        mod = self.run.called("nmcli", "connection", "modify")[-1]
        self.assertEqual(mod[mod.index("802-11-wireless.hidden") + 1], "yes")
        self.assertNotIn("wifi-sec.psk", mod)              # no password: keep the saved one

    def test_add_never_touches_the_access_point(self):
        ds.wifi_add({"ssid": "DASHCAM USB WIFI", "password": "12345678"})
        self.assertEqual(self.run.called("nmcli", "connection", "modify"), [])
        self.assertEqual(len(self.run.called("nmcli", "connection", "add")), 1)

    def test_add_errors(self):
        for body in [{}, {"ssid": ""}, {"ssid": "x" * 33}, {"ssid": "é" * 17}, {"ssid": "a\nb"},
                     {"ssid": 5}, {"ssid": "a", "password": "short"}, {"ssid": "a", "password": "p" * 64},
                     {"ssid": "a", "password": "a\nbcdefghi"}, {"ssid": "a", "password": 12345678}]:
            with self.assertRaises(ValueError, msg=body):
                ds.wifi_add(body)
        ds.wifi_add({"ssid": "a", "password": "ab" * 32})   # a raw 64-hex-digit key is fine
        self.run.handlers[("nmcli", "connection", "add")] = done(returncode=4, stderr="Error: bad")
        with self.assertRaisesRegex(OSError, "bad"):
            ds.wifi_add({"ssid": "new"})

    def test_failed_connect_is_a_note(self):
        self.run.handlers[("nmcli", "connection", "up")] = done(returncode=4, stderr="no network")
        out = ds.wifi_add({"ssid": "Cafe", "connect": True})
        self.assertTrue(any("no network" in n for n in out["notes"]))

    def test_remove(self):
        out = ds.wifi_remove({"id": "uuid-work"})
        self.assertTrue(out["ok"])
        self.assertEqual(self.run.called("nmcli", "connection", "delete"),
                         [["nmcli", "connection", "delete", "uuid", "uuid-work"]])
        with self.assertRaisesRegex(ValueError, "access point"):
            ds.wifi_remove({"id": "uuid-ap"})
        with self.assertRaisesRegex(ValueError, "no such"):
            ds.wifi_remove({"id": "uuid-nope"})
        with self.assertRaises(ValueError):
            ds.wifi_remove({})

    def test_sync_primary_wifi(self):
        with mock.patch.object(ds, "wifi_add", return_value={"ok": True}) as add:
            notes = ds.sync_primary_wifi("export SSID='My Net'\nexport WIFIPASS='pa ss#word'\n")
            add.assert_called_once_with({"ssid": "My Net", "password": "pa ss#word"})
            self.assertIn("My Net", notes[0])
            add.reset_mock()
            notes = ds.sync_primary_wifi("export SSID=Open\n")
            add.assert_called_once_with({"ssid": "Open", "password": ""})
            add.reset_mock()
            self.assertEqual(ds.sync_primary_wifi("export WIFIPASS=x\n"), [])
            notes = ds.sync_primary_wifi("export SSID=a\nexport WIFIPASS=$PW\n")
            self.assertIn("shell expression", notes[0])
            add.assert_not_called()
            add.side_effect = ValueError("Wi-Fi passwords are 8-63 characters")
            notes = ds.sync_primary_wifi("export SSID=a\nexport WIFIPASS=short\n")
            self.assertIn("Couldn't add", notes[0])


class WifiWpaSupplicantTest(unittest.TestCase):
    """Boards without NetworkManager."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.conf = os.path.join(self.dir.name, "wpa_supplicant.conf")
        with open(self.conf, "w") as fh:
            fh.write('ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev\ncountry=US\n\n'
                     'network={\n\tssid="Home"\n\tpsk=1111\n}\n')

        def passphrase(argv, kw):
            return done(f'network={{\n\tssid="{argv[1]}"\n\t#psk="{kw["input"].strip()}"\n'
                        f'\tpsk={"ab" * 32}\n}}\n')
        self.run = FakeRun({("wpa_passphrase",): passphrase,
                            ("nmcli",): done(returncode=8)})
        self.patches = [mock.patch.object(ds.subprocess, "run", self.run),
                        mock.patch.object(ds, "WPA_CONF", self.conf),
                        mock.patch.object(ds, "has_network_manager", return_value=False),
                        mock.patch.object(ds, "wifi_backend", return_value={
                            "kind": "wpa_supplicant", "store": self.conf, "iface": None,
                            "legacy": True}),
                        mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_NO_REMOUNT": "1"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def test_add_replace_and_remove(self):
        out = ds.wifi_add({"ssid": "Cafe", "password": "12345678", "hidden": True})
        self.assertEqual([n["ssid"] for n in out["saved"]], ["Home", "Cafe"])
        text = read(self.conf)
        self.assertIn(f"psk={'ab' * 32}", text)
        self.assertNotIn("12345678", text)          # only the derived key is stored
        self.assertIn("scan_ssid=1", text)
        self.assertTrue(text.startswith("ctrl_interface="))
        self.assertTrue(self.run.called("wpa_cli", "reconfigure"))
        out = ds.wifi_add({"ssid": "Home"})         # replaced, now open
        self.assertEqual([n["ssid"] for n in out["saved"]], ["Cafe", "Home"])
        self.assertIn("key_mgmt=NONE", read(self.conf))
        self.assertNotIn("psk=1111", read(self.conf))
        out = ds.wifi_remove({"id": "Cafe"})
        self.assertEqual([n["ssid"] for n in out["saved"]], ["Home"])
        self.assertEqual(os.stat(self.conf).st_mode & 0o777, 0o600)

    def test_odd_names_are_hex(self):
        name = 'say "hi"'
        ds.wifi_add({"ssid": name, "password": "12345678"})
        self.assertIn("ssid=" + name.encode().hex(), read(self.conf))
        self.assertIn('say "hi"', [n["ssid"] for n in ds.wifi_saved()])
        ds.wifi_remove({"id": 'say "hi"'})
        self.assertNotIn('say "hi"', [n["ssid"] for n in ds.wifi_saved()])

    def test_new_file(self):
        os.unlink(self.conf)
        ds.wifi_add({"ssid": "Cafe"})
        self.assertTrue(read(self.conf).startswith("ctrl_interface=DIR=/var/run/wpa_supplicant"))

    def test_iw_scan_fallback(self):
        iw = ("BSS aa:bb:cc:dd:ee:ff(on wlan0) -- associated\n\tfreq: 2437\n"
              "\tsignal: -50.00 dBm\n\tSSID: Home\n\tRSN:\t * Version: 1\n"
              "BSS 11:22:33:44:55:66(on wlan0)\n\tsignal: -80.00 dBm\n\tSSID: Cafe\n")
        self.run.handlers[("iw", "dev", "wlan0", "scan")] = done(iw)
        with mock.patch.object(ds, "wifi_iface", return_value="wlan0"), \
                mock.patch.object(ds.shutil, "which", which_all):
            nets = ds.wifi_scan()
        self.assertEqual([(n["ssid"], n["in_use"], n["saved"]) for n in nets],
                         [("Home", True, True), ("Cafe", False, False)])
        with mock.patch.object(ds, "wifi_iface", return_value=None):
            with self.assertRaises(OSError):
                ds.wifi_scan()


class WifiParseTest(unittest.TestCase):
    def test_nm_split(self):
        self.assertEqual(ds.nm_split(r"*:My\:Net:80:WPA2:2437 MHz"),
                         ["*", "My:Net", "80", "WPA2", "2437 MHz"])
        self.assertEqual(ds.nm_split(r"a\\:b"), ["a\\", "b"])

    def test_iw_scan(self):
        out = ("BSS aa:bb:cc:dd:ee:ff(on wlan0) -- associated\n\tfreq: 2437\n"
               "\tsignal: -50.00 dBm\n\tSSID: Home\n\tRSN:\t * Version: 1\n"
               "BSS 11:22:33:44:55:66(on wlan0)\n\tsignal: -80.00 dBm\n\tSSID: Cafe\n\tWPA:\t x\n")
        nets = ds.parse_iw_scan(out)
        self.assertEqual([(n["ssid"], n["signal"], n["security"], n["in_use"], n["freq"]) for n in nets],
                         [("Home", 100, "WPA2", True, 2437), ("Cafe", 40, "WPA", False, None)])

    def test_wpa_networks(self):
        text = 'ctrl_interface=x\nnetwork={\n\tssid="A"\n\tpsk=1\n}\nnetwork={\n\tssid=4243\n}\n'
        self.assertEqual(ds.wpa_networks(text), [(1, 4, "A"), (5, 7, "BC")])


# ---------------------------------------------------------------------------
# Bluetooth
# ---------------------------------------------------------------------------

class BluetoothTest(unittest.TestCase):
    def setUp(self):
        self.fake = types.SimpleNamespace(
            bt_devices=mock.Mock(return_value=[
                {"address": "00:1D:A5:68:98:8B", "name": "OBDII", "likely_obd": True, "ble": False},
                {"address": "AA:BB:CC:DD:EE:FF", "name": "Phone", "likely_obd": False, "ble": False}]),
            bt_pair=mock.Mock(return_value=(True, "Pairing successful")))
        self.run = FakeRun({("bluetoothctl", "devices", "Paired"): done(
            "Device 00:1d:a5:68:98:8b OBDII\n")})
        self.patches = [mock.patch.object(ds, "bmwobd", return_value=self.fake),
                        mock.patch.object(ds.subprocess, "run", self.run),
                        mock.patch.object(ds.shutil, "which", which_all)]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def test_scan_marks_paired(self):
        devs = ds.bt_scan(3)
        self.fake.bt_devices.assert_called_once_with(3)
        self.assertEqual([d["paired"] for d in devs], [True, False])

    def test_older_bluetoothctl(self):
        self.run.handlers[("bluetoothctl", "devices", "Paired")] = done("Invalid command\n")
        self.run.handlers[("bluetoothctl", "paired-devices")] = done("Device AA:BB:CC:DD:EE:FF Phone\n")
        self.assertEqual([d["paired"] for d in ds.bt_scan(1)], [False, True])

    def test_scan_needs_bluez(self):
        with mock.patch.object(ds.shutil, "which", return_value=None):
            with self.assertRaisesRegex(OSError, "isn't installed"):
                ds.bt_scan(1)

    def test_pair(self):
        out = ds.bt_pair({"address": "00:1d:a5:68:98:8b"})
        self.fake.bt_pair.assert_called_once_with("00:1D:A5:68:98:8B", "1234", ble=None)
        self.assertEqual(out, {"ok": True, "output": "Pairing successful"})
        ds.bt_pair({"address": "00:1D:A5:68:98:8B", "pin": "0000"})
        self.assertEqual(self.fake.bt_pair.call_args[0][1], "0000")
        for bad in [{}, {"address": "nope"}, {"address": "00:1D:A5:68:98"}]:
            with self.assertRaises(ValueError):
                ds.bt_pair(bad)

    def test_remove(self):
        self.run.handlers[("bluetoothctl", "remove")] = done("Device has been removed\n")
        out = ds.bt_remove({"address": "aa:bb:cc:dd:ee:ff"})
        self.assertEqual(out, {"ok": True, "output": "Device has been removed"})
        self.assertEqual(self.run.calls[-1], ["bluetoothctl", "remove", "AA:BB:CC:DD:EE:FF"])
        with self.assertRaises(ValueError):
            ds.bt_remove({"address": "x; reboot"})

    def test_missing_bmwobd(self):
        self.patches[0].stop()
        try:
            with tempfile.TemporaryDirectory() as d, mock.patch.object(ds, "HERE", d), \
                    mock.patch.dict(sys.modules, {"bmwobd": None}):
                with self.assertRaisesRegex(OSError, "bmwobd.py"):
                    ds.bmwobd()
        finally:
            self.patches[0].start()

    def test_real_bmwobd_has_what_we_use(self):
        """The functions used from run/bmwobd.py exist there."""
        self.patches[0].stop()
        try:
            mod = ds.bmwobd()
        finally:
            self.patches[0].start()
        self.assertTrue(callable(mod.bt_devices))
        self.assertTrue(callable(mod.bt_pair))


# ---------------------------------------------------------------------------
# The CGI script
# ---------------------------------------------------------------------------

FAKE_SUDO = r"""#!/bin/bash
# stands in for sudo: answers like dashcam_settings.py web ACTION would
[ "$1" = "-n" ] && [ "$2" = "/root/bin/dashcam_settings.py" ] && [ "$3" = "web" ] || exit 99
body=$(cat)
if [ -n "${FAKE_FAIL:-}" ]; then printf '%s' "$FAKE_FAIL"; exit 1; fi
printf '{"action":"%s","body":%s}\n' "$4" "${body:-null}"
"""


class CgiTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        sudo = os.path.join(self.dir.name, "sudo")
        with open(sudo, "w") as fh:
            fh.write(FAKE_SUDO)
        os.chmod(sudo, 0o755)

    def tearDown(self):
        self.dir.cleanup()

    def cgi(self, method="GET", query="", body="", ctype="application/json", length=None, **env):
        e = {"PATH": f"{self.dir.name}:{os.environ['PATH']}", "REQUEST_METHOD": method,
             "QUERY_STRING": query, "CONTENT_TYPE": ctype,
             "CONTENT_LENGTH": str(len(body.encode()) if length is None else length)}
        e.update(env)
        r = subprocess.run(["bash", CGI], input=body, capture_output=True, text=True, env=e)
        head, _, payload = r.stdout.replace("\r\n", "\n").partition("\n\n")
        status = head.splitlines()[0]
        return status, head, json.loads(payload)

    def test_routes(self):
        status, head, out = self.cgi()
        self.assertEqual((status, out["action"]), ("HTTP/1.0 200 OK", "get"))
        self.assertIn("Cache-Control: no-store", head)
        for q in ("wifi-scan", "wifi-saved", "bt-scan"):
            self.assertEqual(self.cgi(query=q)[2]["action"], q)
        status, _, out = self.cgi("POST", body='{"values":{"A":"1"}}')
        self.assertEqual(out, {"action": "set", "body": {"values": {"A": "1"}}})
        for q in ("wifi-add", "wifi-remove", "bt-pair", "bt-remove", "apply"):
            self.assertEqual(self.cgi("POST", q, '{"x":1}')[2], {"action": q, "body": {"x": 1}})
        self.assertEqual(self.cgi("POST", "set", "{}", ctype="application/json; charset=UTF-8")[0][:12],
                         "HTTP/1.0 400")  # "set" isn't a query of its own

    def test_rejections(self):
        self.assertIn("405", self.cgi("GET", "apply")[0])
        self.assertIn("400", self.cgi("GET", "rm -rf")[0])
        self.assertIn("415", self.cgi("POST", "", "{}", ctype="text/plain")[0])
        self.assertIn("415", self.cgi("POST", "apply", "{}", ctype="")[0])
        self.assertIn("415", self.cgi("POST", "", "{}", ctype="application/x-www-form-urlencoded")[0])
        self.assertIn("400", self.cgi("POST", "", "{}", length=300000)[0])
        self.assertIn("400", self.cgi("POST", "", "{}", length="12; rm")[0])

    def test_charset_is_fine(self):
        status, _, out = self.cgi("POST", "", "{}", ctype="application/json;charset=utf-8")
        self.assertEqual((status, out["action"]), ("HTTP/1.0 200 OK", "set"))

    def test_helper_errors(self):
        status, _, out = self.cgi(FAKE_FAIL='{"error":"bad value"}')
        self.assertEqual((status, out), ("HTTP/1.0 400 Bad Request", {"error": "bad value"}))
        status, _, out = self.cgi(FAKE_FAIL=" ")
        self.assertIn("400", status)
        self.assertIn("error", out)

    def test_with_the_real_helper(self):
        """settings.sh -> dashcam_settings.py, as on the board but without sudo."""
        d = self.dir.name
        conf = os.path.join(d, "x.conf")
        with open(conf, "w") as fh:
            fh.write("export SSID=home\n")
        with open(os.path.join(d, "sudo"), "w") as fh:
            fh.write(f'#!/bin/bash\nshift 2\nexec {sys.executable} {SCRIPT} "$@"\n')
        env = {"DASHCAM_SETTINGS_FILE": conf, "DASHCAM_SETTINGS_NO_REMOUNT": "1",
               "DASHCAM_SETTINGS_BACKUPS": ""}
        status, _, out = self.cgi(**env)
        self.assertEqual(status, "HTTP/1.0 200 OK")
        self.assertEqual(out["values"]["SSID"]["value"], "home")
        status, _, out = self.cgi("POST", "", json.dumps({"values": {"ARCHIVE_DELAY": "x"}}), **env)
        self.assertIn("400", status)
        self.assertIn("whole number", out["error"])
        status, _, out = self.cgi("POST", "", json.dumps({"values": {"ARCHIVE_DELAY": "40"}}), **env)
        self.assertEqual(out["changed"], ["ARCHIVE_DELAY"])
        self.assertIn("export ARCHIVE_DELAY=40", read(conf))


class WifiWpaLegacyApTest(unittest.TestCase):
    """The older access point setup needs every network tagged id_str="AP1"."""

    def test_new_networks_get_the_tag(self):
        with tempfile.TemporaryDirectory() as d:
            conf = os.path.join(d, "wpa_supplicant.conf")
            with open(conf, "w") as fh:
                fh.write('ctrl_interface=DIR=/var/run/wpa_supplicant GROUP=netdev\n\n'
                         'network={\n\tssid="Home"\n\tpsk=1111\n  id_str="AP1"\n}\n')
            run = FakeRun({("wpa_passphrase",): done(f'network={{\n\tpsk={"ab" * 32}\n}}\n')})
            b = {"kind": "wpa_supplicant", "store": conf, "iface": "wlan0", "legacy": True}
            with mock.patch.object(ds.subprocess, "run", run), \
                    mock.patch.object(ds, "wifi_backend", return_value=b), \
                    mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_NO_REMOUNT": "1"}):
                ds.wifi_add({"ssid": "Cafe", "password": "12345678"})
            text = read(conf)
            cafe = text[text.index('ssid="Cafe"'):]
            self.assertIn('id_str="AP1"', cafe)
            self.assertTrue(run.called("wpa_cli", "-i", "wlan0", "reconfigure"))


class WifiNetplanTest(unittest.TestCase):
    """netplan boards (Armbian, Ubuntu server): networks added here go into
    a netplan file of their own."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        d = self.dir.name
        os.makedirs(os.path.join(d, "netplan"))
        self.own = os.path.join(d, "netplan", "60-dashcam-usb-wifi.yaml")
        self.image = os.path.join(d, "netplan", "30-wifis-dhcp.yaml")
        with open(self.image, "w") as fh:
            fh.write("network:\n  wifis:\n    wlan0:\n      dhcp4: true\n      access-points:\n"
                     "        adrift:\n          password: secret123\n")
        self.generated = os.path.join(d, "wpa-wlan0.conf")
        with open(self.generated, "w") as fh:
            fh.write('ctrl_interface=/run/wpa_supplicant\n\nnetwork={\n  ssid="adrift"\n  psk="secret123"\n}\n')
        self.backend = {"kind": "netplan", "store": self.own, "generated": self.generated, "iface": "wlan0"}
        self.run = FakeRun({("iw", "dev", "wlan0", "link"): done("Connected to aa (on wlan0)\n\tSSID: adrift\n")})
        self.patches = [mock.patch.object(ds.subprocess, "run", self.run),
                        mock.patch.object(ds.shutil, "which", which_all),
                        mock.patch.object(ds, "wifi_backend", return_value=self.backend),
                        mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_NO_REMOUNT": "1",
                                                     "DASHCAM_SETTINGS_BACKUPS": os.path.join(d, "bk")})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def test_add_and_list(self):
        out = ds.wifi_add({"ssid": "Cafe", "password": "12345678", "hidden": True})
        doc = json.loads(read(self.own))
        self.assertEqual(doc["network"]["version"], 2)
        dev = doc["network"]["wifis"]["wlan0"]
        self.assertTrue(dev["dhcp4"])
        self.assertEqual(dev["access-points"]["Cafe"], {"password": "12345678", "hidden": True})
        self.assertEqual(os.stat(self.own).st_mode & 0o777, 0o600)
        self.assertTrue(self.run.called("netplan", "generate"))
        self.assertTrue(self.run.called("wpa_cli", "-i", "wlan0", "reconfigure"))
        self.assertFalse(self.run.called("netplan", "apply"))
        # the image's network (from the generated config) and the new one
        self.assertEqual([(n["ssid"], n["active"]) for n in out["saved"]], [("adrift", True), ("Cafe", False)])
        ds.wifi_add({"ssid": "Open Net"})
        self.assertEqual(json.loads(read(self.own))["network"]["wifis"]["wlan0"]["access-points"]["Open Net"], {})

    def test_apply_when_wpa_supplicant_cant_be_reached(self):
        self.run.handlers[("wpa_cli",)] = done(returncode=1)
        ds.wifi_add({"ssid": "Cafe", "password": "12345678"})
        self.assertTrue(self.run.called("netplan", "apply"))

    def test_generate_failure_is_reported(self):
        self.run.handlers[("netplan", "generate")] = done(returncode=1, stderr="bad yaml")
        with self.assertRaisesRegex(OSError, "bad yaml"):
            ds.wifi_add({"ssid": "Cafe", "password": "12345678"})

    def test_remove_own(self):
        ds.wifi_add({"ssid": "Cafe", "password": "12345678"})
        out = ds.wifi_remove({"id": "Cafe"})
        self.assertNotIn("Cafe", json.loads(read(self.own))["network"]["wifis"]["wlan0"]["access-points"])
        self.assertEqual([n["ssid"] for n in out["saved"]], ["adrift"])

    def test_remove_from_the_images_file(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("python3-yaml isn't installed")
        out = ds.wifi_remove({"id": "adrift"})
        self.assertNotIn("adrift", read(self.image))
        self.assertIn("dhcp4: true", read(self.image))
        self.assertTrue(any("30-wifis-dhcp.yaml" in n for n in out["notes"]))
        self.assertTrue(os.listdir(os.path.join(self.dir.name, "bk")))          # old file kept

    def test_remove_from_the_images_file_without_yaml(self):
        with mock.patch.dict(sys.modules, {"yaml": None}):
            with self.assertRaisesRegex(ValueError, "30-wifis-dhcp.yaml"):
                ds.wifi_remove({"id": "adrift"})
        self.assertIn("adrift", read(self.image))

    def test_hand_edited_file(self):
        with open(self.own, "w") as fh:
            fh.write("network: [unclosed\n")
        with self.assertRaisesRegex(OSError, "changed by hand"):
            ds.wifi_add({"ssid": "Cafe", "password": "12345678"})


class WifiIwdTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.backend = {"kind": "iwd", "store": self.dir.name, "iface": "wlan0"}
        self.patches = [mock.patch.object(ds.subprocess, "run", FakeRun()),
                        mock.patch.object(ds, "wifi_backend", return_value=self.backend),
                        mock.patch.dict(os.environ, {"DASHCAM_SETTINGS_NO_REMOUNT": "1"})]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.dir.cleanup()

    def test_files(self):
        ds.wifi_add({"ssid": "Home Net", "password": "12345678"})
        self.assertEqual(read(os.path.join(self.dir.name, "Home Net.psk")), "[Security]\nPassphrase=12345678\n")
        ds.wifi_add({"ssid": "Café!", "hidden": True})
        name = "=" + "Café!".encode().hex() + ".open"
        self.assertEqual(read(os.path.join(self.dir.name, name)), "[Settings]\nHidden=true\n")
        self.assertEqual(sorted(n["ssid"] for n in ds.wifi_saved()), ["Café!", "Home Net"])
        # changing a network from secured to open replaces its file
        ds.wifi_add({"ssid": "Home Net"})
        self.assertEqual(sorted(os.listdir(self.dir.name)), sorted([name, "Home Net.open"]))
        ds.wifi_remove({"id": "Café!"})
        self.assertEqual(os.listdir(self.dir.name), ["Home Net.open"])


class WifiBackendTest(unittest.TestCase):
    def test_unmanaged_board(self):
        b = {"kind": "none", "store": None, "reason": "ConnMan manages Wi-Fi here"}
        with mock.patch.object(ds, "wifi_backend", return_value=b):
            self.assertEqual(ds.wifi_saved(), [])
            with self.assertRaisesRegex(OSError, "ConnMan"):
                ds.wifi_add({"ssid": "Cafe", "password": "12345678"})

    def test_networkmanager_first(self):
        with mock.patch.object(ds, "has_network_manager", return_value=True):
            self.assertEqual(ds.wifi_backend()["kind"], "networkmanager")

    def test_from_netcaps(self):
        nc = types.SimpleNamespace(wifi_backend=lambda: {"kind": "netplan", "store": "/x", "iface": "wlan0"})
        with mock.patch.object(ds, "has_network_manager", return_value=False), \
                mock.patch.object(ds, "netcaps", nc):
            self.assertEqual(ds.wifi_backend()["store"], ds.NETPLAN_WIFI_FILE)
        with mock.patch.object(ds, "has_network_manager", return_value=False), \
                mock.patch.object(ds, "netcaps", None):
            self.assertEqual(ds.wifi_backend()["store"], ds.WPA_CONF)

    def test_wifi_iface_skips_the_access_point(self):
        with mock.patch.object(ds.os, "listdir", return_value=["ap0", "eth0", "wlan0"]), \
                mock.patch.object(ds.os.path, "isdir", side_effect=lambda p: "eth0" not in p):
            self.assertEqual(ds.wifi_iface(), "wlan0")

    def test_network_action(self):
        nc = types.SimpleNamespace(detect=lambda: {"stack": "netplan-networkd", "ap": {"supported": True}})
        buf = io.StringIO()
        with mock.patch.object(ds, "netcaps", nc), redirect_stdout(buf):
            self.assertEqual(ds.main(["web", "network"]), 0)
        self.assertEqual(json.loads(buf.getvalue())["stack"], "netplan-networkd")
        buf = io.StringIO()
        with mock.patch.object(ds, "netcaps", None), redirect_stdout(buf):
            self.assertEqual(ds.main(["web", "network"]), 1)
        self.assertIn("re-run setup", json.loads(buf.getvalue())["error"])

    def test_sections_with_widgets(self):
        net = next(g for g in ds.GROUPS if g["id"] == "network")
        widgets = {s["id"]: s.get("widget") for s in net["sections"]}
        self.assertEqual(widgets["netcaps"], "network-caps")
        self.assertEqual(widgets["ap"], "ap-status")


if __name__ == "__main__":
    unittest.main()
