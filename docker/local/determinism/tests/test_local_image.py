# AP_FLAKE8_CLEAN
'''
Pins on the local replica's image (docker/local) that the determinism proof
rests on, and its entrypoint's git config check. Runs with the rest of the
determinism tests (README.md, "Tests").
'''

import configparser
import os
import re
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

import classify
import proof
import replica

LOCAL = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GITCONFIG = "/etc/ardupilot/gitconfig"
ROOT_FILE = "/etc/passwd"       # a regular file of root's, here and in the image
IMAGE = "ap-build-local:latest"
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
IN_IMAGE_TIMEOUT_S = 300
# T28: the fork commit whose deterministic board found the image's pymavlink older than the trees' MAVLink XML; with
# the control and stock commits (classify.py), the trees the replica builds
H = "9222f279bf280120e04cf814bc877a97dedafb39"
PYMAVLINK_PINS = ("pymavlink==2.4.50", "MAVProxy==1.8.74")
# ap_git's whole body: one line, every git the entrypoint runs, as the service user
AP_GIT_BODY = '    gosu ardupilot env -u GIT_CONFIG_NOSYSTEM GIT_CONFIG_SYSTEM=/etc/ardupilot/gitconfig git "$@"'
# git named as a command, by absolute path (/usr/bin/git) or as git-<command> (git-config) too; not .git,
# ardupilot.git, ap_git, gitconfig or github
GIT = re.compile(r"(?<![\w.-])git(?![\w.])")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def commands(script):
    '''the lines of a shell script that are not blank or comments'''
    return [line for line in script.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def in_image(script, user, *mounts):
    '''script, run by sh in a throwaway container of IMAGE as user, with no
    network and the given -v mounts; its CompletedProcess. docker never pulls
    IMAGE, so a missing image fails at once without the network, and the run
    is given IN_IMAGE_TIMEOUT_S. The image's own
    git (2.34.1) differs from the host's: its git-submodule is a shell script
    that clears GIT_CONFIG_COUNT before it recurses.'''
    argv = ["docker", "run", "--rm", "--pull", "never", "--network", "none", "--user", user,
            "--tmpfs", "/tmp:rw,exec,mode=1777"]
    for mount in mounts:
        argv += ["-v", mount]
    return subprocess.run(argv + ["--entrypoint", "sh", IMAGE, "-c", script], capture_output=True, text=True,
                          timeout=IN_IMAGE_TIMEOUT_S)


def mavlink_definitions(repo, commit, dest):
    '''the commit of repo's modules/mavlink at commit, whose MAVLink message
    definitions host git extracts from repo's module store into
    dest/<that commit>/message_definitions/v1.0'''
    mavlink = subprocess.run(["git", "-C", repo, "rev-parse", f"{commit}:modules/mavlink"], capture_output=True,
                             text=True, check=True, env=replica.git_env()).stdout.strip()
    tree = os.path.join(dest, mavlink)
    if not os.path.isdir(tree):
        archive = subprocess.run(["git", "--git-dir", os.path.join(repo, ".git", "modules", "modules", "mavlink"),
                                  "archive", "--format=tar", mavlink, "message_definitions/v1.0"],
                                 capture_output=True, check=True, env=replica.git_env()).stdout
        os.makedirs(tree)
        subprocess.run(["tar", "-x", "-C", tree], input=archive, check=True)
    return mavlink


# Run by python3 -I in the image, with MAVLink commits as its arguments, H's first, whose message definitions are at
# /xml/<commit>/message_definitions/v1.0. The image's mavgen validates and generates each ardupilotmega.xml as the
# autotest's install_mavlink_module runs it (Lua, wire protocol 2.0, validation on, into a modules directory), then
# H's common.xml on its own: a line each, "valid, generated" when it wrote a Lua module for every message it found,
# else why not, with the first line of the reason it exited. Then the image's own ardupilotmega dialect, and its all
# dialect, the one the autotest connects with, each parse a NAMED_VALUE_STRING (11060) packed by a Python dialect
# mavgen generates from H's XML, as the firmware sends it
MAVLINK_PROBE = r'''import contextlib
import glob
import importlib
import importlib.util
import io
import os
import re
import sys

from pymavlink.generator import mavgen


def lua(xml, name):
    output = f"/tmp/gen/{name}/scripts/modules/mavlink"
    said = io.StringIO()
    try:
        with contextlib.redirect_stdout(said), contextlib.redirect_stderr(said):
            done = mavgen.mavgen(mavgen.Opts(output, wire_protocol="2.0", language="Lua"), [xml])
    except SystemExit as e:
        if isinstance(e.code, str):     # sys.exit("ERROR: " + the schema's error log)
            return "refused: " + e.code.splitlines()[0]
        done = f"exit {e.code}"
    found = re.search(r"^Found (\d+) MAVLink message types", said.getvalue(), re.M)
    made = len(glob.glob(f"{output}/mavlink_msg_*.lua"))
    if done is True and found and made == int(found.group(1)) and os.path.getsize(f"{output}/mavlink_msgs.lua"):
        return "valid, generated"
    return f"refused ({done}, {made} modules): " + (said.getvalue().strip().splitlines() or [""])[-1]


h = sys.argv[1]
definitions = "/xml/{}/message_definitions/v1.0/{}".format
for commit in sys.argv[1:]:
    print(commit, "ardupilotmega.xml:", lua(definitions(commit, "ardupilotmega.xml"), commit))
print(h, "common.xml:", lua(definitions(h, "common.xml"), h + "-common"))
frame = None
try:
    os.makedirs("/tmp/gen/packer")
    with contextlib.redirect_stdout(io.StringIO()):
        mavgen.mavgen(mavgen.Opts("/tmp/gen/packer/h.py", wire_protocol="2.0", language="Python", validate=False),
                      [definitions(h, "ardupilotmega.xml")])
    spec = importlib.util.spec_from_file_location("h", "/tmp/gen/packer/h.py")
    h_dialect = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(h_dialect)
    frame = h_dialect.MAVLink_named_value_string_message(1234, b"Lua String", b"Lua String Value").pack(
        h_dialect.MAVLink(None, srcSystem=1, srcComponent=1))
except Exception as e:
    print("packed: nothing,", type(e).__name__, e)
for name in ("ardupilotmega", "all"):
    try:
        dialect = importlib.import_module("pymavlink.dialects.v20." + name)
        for m in dialect.MAVLink(None).parse_buffer(frame) or []:
            fields = [repr(getattr(m, f, None)) for f in ("time_boot_ms", "name", "value")]
            print(f"decoded by {name}:", m.get_type(), m.get_msgId(), *fields)
    except Exception as e:
        print(f"decoded by {name}: nothing,", type(e).__name__, e)
'''


# Made in the image as the service user: stores of three repositories, where outer has a submodule at a jack7169 URL
# (middle) that has one at another (inner, depth 2); a git config with RT-150-style rewrites that map the jack7169
# account to the stores and allow git's file transport for submodules; and a home whose ~/.gitconfig has no include
NESTED_SUBMODULES = r'''set -e
G="git -c user.name=test -c user.email=test@example.com -c init.defaultBranch=main"
mkdir -p /tmp/stores/inner /tmp/stores/middle /tmp/stores/outer /tmp/home
for r in inner middle outer; do $G init -q /tmp/stores/$r; done
echo "depth 2" > /tmp/stores/inner/inner.txt
$G -C /tmp/stores/inner add inner.txt
$G -C /tmp/stores/inner commit -qm inner
for pair in middle:inner outer:middle; do
    p=${pair%%:*}
    c=${pair##*:}
    printf '[submodule "%s"]\n\tpath = %s\n\turl = https://github.com/jack7169/%s\n' $c $c $c > /tmp/stores/$p/.gitmodules
    $G -C /tmp/stores/$p update-index --add --cacheinfo 160000,$($G -C /tmp/stores/$c rev-parse HEAD),$c
    $G -C /tmp/stores/$p add .gitmodules
    $G -C /tmp/stores/$p commit -qm $p
done
printf '[url "file:///tmp/stores/"]\n\tinsteadOf = https://github.com/jack7169/\n[protocol "file"]\n\tallow = always\n' \
    > /tmp/gitconfig
printf '[user]\n\tname = no include here\n' > /tmp/home/.gitconfig
set +e
'''


def git_outside(script, name):
    '''the lines of a shell script that name git as a command, outside
    function name's definition: that definition is taken out once, at its
    place, so a copy of its lines elsewhere is reported'''
    found = re.search(rf"^{name}\(\) {{\n.*?\n}}$", script, re.M | re.S)
    if found is None:
        raise AssertionError(f"no function {name} in the script")
    return [line for line in commands(script[:found.start()] + script[found.end():]) if GIT.search(line)]


def function(script, name):
    '''the body of shell function name() { ... } in script, its lines up to
    the closing brace at the start of a line'''
    found = re.search(rf"^{name}\(\) {{\n(.*?)\n}}$", script, re.M | re.S)
    if found is None:
        raise AssertionError(f"no function {name} in the script")
    return found.group(1)


class LocalImageTest(unittest.TestCase):

    def test_service_git_includes_gitconfig(self):
        # WP8 hostile fix, follow-up: root writes RT-150's URL rewrites into GITCONFIG, and the service user's global
        # git config includes it; git on the shared repo, which keeps the service's environment, gets them only so
        dockerfile = read(os.path.join(LOCAL, "Dockerfile"))
        self.assertIn(f"gosu ardupilot git config --global include.path {GITCONFIG}", dockerfile)
        self.assertIn(f"git config --file {GITCONFIG} --add url.file:///nonexistent/blocked-by-RT-150/.insteadOf "
                      "https://github.com/jack7169/", dockerfile)
        self.assertNotIn(f"gosu ardupilot git config --file {GITCONFIG}", dockerfile)

    def test_entrypoint_requires_root_gitconfig(self):
        # WP8 hostile fix, follow-up: gitconfig-check.sh passes a regular file of root's, and refuses (exit 1, one line
        # on stderr naming the file) a missing file, one of another user's, a link to root's file, and a directory of
        # root's. The entrypoint runs it on GITCONFIG before anything else, so before its first git, and the image
        # installs it there
        found = os.lstat(ROOT_FILE)
        self.assertTrue(stat.S_ISREG(found.st_mode) and found.st_uid == 0, ROOT_FILE)
        check = os.path.join(LOCAL, "gitconfig-check.sh")
        with tempfile.TemporaryDirectory() as tmp:
            mine, link = os.path.join(tmp, "gitconfig"), os.path.join(tmp, "link")
            open(mine, "w").close()
            os.symlink(ROOT_FILE, link)
            for name, path in (("missing", os.path.join(tmp, "missing")), ("another user's", mine),
                               ("a link to root's", link), ("a directory of root's", "/")):
                with self.subTest(name):
                    proc = subprocess.run(["sh", check, path], capture_output=True, text=True)
                    self.assertEqual((proc.returncode, proc.stdout), (1, ""))
                    self.assertEqual(proc.stderr, f"[entrypoint] refusing to start: {path}, the git config with "
                                                  f"RT-150's URL rewrites, is not a regular file of root's that only "
                                                  f"root can write, others can read and the service user does read, "
                                                  f"in a directory only root can write\n")
            proc = subprocess.run(["sh", check, ROOT_FILE], capture_output=True, text=True)
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        entrypoint = read(os.path.join(LOCAL, "entrypoint.sh"))
        run = f"sh /usr/local/sbin/gitconfig-check.sh {GITCONFIG}\n"
        self.assertIn(run, entrypoint)
        commands = [line for line in entrypoint.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(commands[:4], ["set -e", f"PATH={SYSTEM_PATH}", "export PATH", run.strip()])
        self.assertLess(1, next(n for n, line in enumerate(commands) if GIT.search(line)))
        self.assertIn("COPY docker/local/gitconfig-check.sh /usr/local/sbin/\n", read(os.path.join(LOCAL, "Dockerfile")))

    def test_gitconfig_check_mode(self):
        # WP8 hostile fix, follow-up 2: gitconfig-check.sh also requires a file that root alone can write and the
        # service user can read: at mode 0600, 0640, 0664 or 0666 it refuses, at 0644 it passes. The files are the
        # test's own, so their owner is given as the check's optional second argument (root, 0, by default)
        check = os.path.join(LOCAL, "gitconfig-check.sh")
        with tempfile.TemporaryDirectory() as tmp:
            for mode, rc in ((0o600, 1), (0o640, 1), (0o664, 1), (0o666, 1), (0o644, 0)):
                with self.subTest(mode=oct(mode)):
                    path = os.path.join(tmp, f"gitconfig-{mode:o}")
                    open(path, "w").close()
                    os.chmod(path, mode)
                    proc = subprocess.run(["sh", check, path, str(os.getuid())], capture_output=True, text=True)
                    self.assertEqual((proc.returncode, proc.stdout, proc.stderr.count("\n")), (rc, "", rc))
            proc = subprocess.run(["sh", check, os.path.join(tmp, "gitconfig-644")], capture_output=True, text=True)
            self.assertEqual(proc.returncode, 1)        # not root's

    def test_entrypoint_git_as_service_user(self):
        # WP8 hostile fix, follow-up 2: no git the entrypoint runs does so as root. Every one goes through ap_git,
        # whose body runs it as the service user; no other line of the entrypoint names git
        entrypoint = read(os.path.join(LOCAL, "entrypoint.sh"))
        self.assert_git_as_service_user(entrypoint)
        self.assertGreaterEqual(len(re.findall(r"\bap_git\b", entrypoint)), 8)
        # fix round 2: the scan sees git however a line names it, by absolute path or as git-<command> too: each line,
        # added to the entrypoint to run as root, is the one it reports
        for line in ('        u=$(/usr/bin/git config --file "$cfg" remote.origin.url 2>/dev/null) || continue',
                     '/usr/lib/git-core/git-config --file "$cfg" remote.origin.url', 'git-config --list', 'git config --list',
                     AP_GIT_BODY):      # final round: a copy of ap_git's own line, outside it, is reported too
            with self.subTest(line=line):
                scratch = entrypoint.replace('\nexec "$@"', f'\n{line}\nexec "$@"')
                self.assertEqual(git_outside(scratch, "ap_git"), [line])

    def assert_git_as_service_user(self, entrypoint):
        '''ap_git's whole body is AP_GIT_BODY, and no line outside it names git
        as a command'''
        self.assertEqual(function(entrypoint, "ap_git"), AP_GIT_BODY)
        self.assertEqual(git_outside(entrypoint, "ap_git"), [])

    def test_entrypoint_git_body_is_one_line(self):
        # WP8 hostile fix, final round: ap_git's body must be exactly its one line. A root git added inside ap_git as a
        # second line fails the check, as does a copy of ap_git's own line outside it
        entrypoint = read(os.path.join(LOCAL, "entrypoint.sh"))
        root_git = "    /usr/bin/git config --global user.name root"
        for name, old, new in (("a second line in ap_git", AP_GIT_BODY + "\n}", f"{AP_GIT_BODY}\n{root_git}\n}}"),
                               ("a copy of its line outside", '\nexec "$@"', f'\n{AP_GIT_BODY}\nexec "$@"')):
            with self.subTest(name):
                self.assertEqual(entrypoint.count(old), 1)
                with self.assertRaises(AssertionError):
                    self.assert_git_as_service_user(entrypoint.replace(old, new))

    def test_in_image_never_pulls(self):
        # WP8 hostile fix, final round: in_image tells docker never to pull and gives the run a timeout, so a missing
        # image fails the test at once, without reaching the network
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(argv, 0, "", "")
        with mock.patch.object(subprocess, "run", fake_run):
            in_image("true", "ardupilot")
        (argv, kwargs), = calls
        self.assertEqual(argv[argv.index("--pull"):argv.index("--pull") + 2], ["--pull", "never"])
        self.assertLess(argv.index("--pull"), argv.index(IMAGE))
        self.assertEqual(kwargs.get("timeout"), IN_IMAGE_TIMEOUT_S)
        with mock.patch(f"{__name__}.IMAGE", "ap-build-local:no-such-tag"):
            proc = in_image("true", "ardupilot")
        self.assertEqual(proc.returncode, 125, proc.stderr)
        self.assertNotIn("Pulling", proc.stdout + proc.stderr)

    def test_entrypoint_git_loads_gitconfig(self):
        # WP8 hostile fix, follow-up 2: ap_git reads GITCONFIG as its system config, so the entrypoint's git rewrites a
        # jack7169 URL to the dead path even when ~/.gitconfig has lost its include. ap_git runs as written, with a
        # gosu that runs its command as the test's user, and GITCONFIG replaced by a scratch file of the rewrite.
        # Real git with no network: only git's file transport is allowed, so an https URL left as is would be
        # refused, never fetched
        body = function(read(os.path.join(LOCAL, "entrypoint.sh")), "ap_git")
        with tempfile.TemporaryDirectory() as tmp:
            home, config = os.path.join(tmp, "home"), os.path.join(tmp, "gitconfig")
            os.makedirs(home)
            with open(os.path.join(home, ".gitconfig"), "w", encoding="utf-8") as f:
                f.write("[user]\n\tname = no include here\n")
            with open(config, "w", encoding="utf-8") as f:
                f.write('[url "file:///nonexistent/blocked-by-RT-150/"]\n\tinsteadOf = https://github.com/jack7169/\n')
            script = ('gosu() { shift; "$@"; }\n'
                      f"ap_git() {{\n{body.replace(GITCONFIG, config)}\n}}\n"
                      "ap_git ls-remote https://github.com/jack7169/other\n")
            env = {"PATH": os.environ["PATH"], "HOME": home, "XDG_CONFIG_HOME": os.path.join(home, ".config"),
                   "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file"}
            proc = subprocess.run(["sh", "-c", script], env=env, capture_output=True, text=True)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("'/nonexistent/blocked-by-RT-150/other' does not appear to be a git repository", proc.stderr)
        self.assertIn(f"GIT_CONFIG_SYSTEM={GITCONFIG} ", body)

    def test_entrypoint_git_rewrites_nested_submodules(self):
        # WP8 hostile fix, follow-up 2, fix round 2: the entrypoint's git keeps RT-150's URL rewrites through
        # submodule recursion, in the image's git. `submodule update --init --recursive` through ap_git checks out a
        # submodule at a jack7169 URL whose own submodule, at depth 2, is at another, both rewritten to local stores,
        # with no include in ~/.gitconfig. ap_git runs as written, as the service user, with a gosu that runs its
        # command as that user, and GITCONFIG replaced by the scratch git config. No network, and only git's file
        # transport is allowed, so a URL left as https would be refused, never fetched
        body = function(read(os.path.join(LOCAL, "entrypoint.sh")), "ap_git")
        script = (NESTED_SUBMODULES + 'gosu() { shift; "$@"; }\n'
                  f"ap_git() {{\n{body.replace(GITCONFIG, '/tmp/gitconfig')}\n}}\n"
                  "export HOME=/tmp/home GIT_ALLOW_PROTOCOL=file\n"
                  "ap_git -C /tmp/stores/outer submodule update --init --recursive\n"
                  "echo exit $?; test -f /tmp/stores/outer/middle/inner/inner.txt && echo depth-2 checked out\n")
        proc = in_image(script, "ardupilot")
        self.assertEqual(proc.stdout.splitlines()[-2:], ["exit 0", "depth-2 checked out"], proc.stdout + proc.stderr)

    def test_gitconfig_check_directory(self):
        # WP8 hostile fix, follow-up 2, fix round 2: gitconfig-check.sh also requires the file's own directory to be the
        # owner's and writable by the owner alone: a directory its group or others can write is refused, 0755 passes.
        # The files and directories are the test's own, so their owner is given as the check's second argument
        check = os.path.join(LOCAL, "gitconfig-check.sh")
        with tempfile.TemporaryDirectory() as tmp:
            for mode, rc in ((0o775, 1), (0o757, 1), (0o755, 0)):
                with self.subTest(mode=oct(mode)):
                    held = os.path.join(tmp, f"dir-{mode:o}")
                    os.mkdir(held)
                    path = os.path.join(held, "gitconfig")
                    open(path, "w").close()
                    os.chmod(path, 0o644)
                    os.chmod(held, mode)
                    proc = subprocess.run(["sh", check, path, str(os.getuid())], capture_output=True, text=True)
                    self.assertEqual((proc.returncode, proc.stdout, proc.stderr.count("\n")), (rc, "", rc))

    def test_checks_agree_in_image(self):
        # WP8 hostile fix, follow-up 2, fix round 2: both git config checks, run as the image runs them, on fixtures
        # made as root in a throwaway container. gitconfig-check.sh runs as root, as the entrypoint runs it, and
        # app.py's _check_clean_gitconfig as the service user, as the service runs it. Both accept only root's 0644
        # file in root's 0755 directory, and both refuse every other owner, group, mode and directory case: the shell
        # check asks whether the service user can read the file as that user, not by its mode bits. No git runs
        cases = {   # name: shell lines, run as root, that make /fx/<name>/gitconfig; True if both checks accept it
            "root 0644 in root 0755": ("chmod 644 $f", True),
            "root 0600": ("chmod 600 $f", False),
            "root 0640": ("chmod 640 $f", False),
            "root 0664": ("chmod 664 $f", False),
            "root 0666": ("chmod 666 $f", False),
            "ardupilot's 0644": ("chmod 644 $f; chown ardupilot $f", False),
            "a link to root's file": ("rm $f; ln -s /etc/passwd $f", False),
            "missing": ("rm $f", False),
            "in a directory its group can write": ("chmod 644 $f; chmod 775 $d", False),
            "in a directory others can write": ("chmod 644 $f; chmod 757 $d", False),
            "in ardupilot's directory": ("chmod 644 $f; chown ardupilot $d", False),
            "root:ardupilot 0604": ("chmod 604 $f; chgrp ardupilot $f", False),
            "in a directory the service user cannot search": ("chmod 644 $f; chmod 700 $d", False),
        }
        script = "set -e\nmkdir -p /fx\nchmod 755 /fx\n"
        for n, (name, (make, _)) in enumerate(cases.items()):
            script += f"d=/fx/{n}; f=$d/gitconfig; mkdir $d; chmod 755 $d; touch $f; {make}\n"
        script += "set +e\n"
        for n in range(len(cases)):
            script += (f"sh /c.sh /fx/{n}/gitconfig 2>/dev/null; s=$?; "
                       f"gosu ardupilot python3 /check.py /fx/{n}/gitconfig 2>/dev/null; echo \"{n} $s $?\"\n")
        with tempfile.TemporaryDirectory() as tmp:
            probe = os.path.join(tmp, "check.py")
            with open(probe, "w", encoding="utf-8") as f:
                f.write("import sys\nsys.path.insert(0, '/t')\nimport app\napp.CLEAN_GITCONFIG = sys.argv[1]\n"
                        "app._check_clean_gitconfig()\n")
            os.chmod(probe, 0o644)
            proc = in_image(script, "root", f"{os.path.join(LOCAL, 'gitconfig-check.sh')}:/c.sh:ro",
                            f"{os.path.join(os.path.dirname(LOCAL), 'autotest')}:/t:ro", f"{probe}:/check.py:ro")
        verdicts = {}
        for line in proc.stdout.splitlines():
            n, shell, service = line.split()
            verdicts[list(cases)[int(n)]] = (shell == "0", service == "0")
        self.assertEqual(verdicts, {name: (ok, ok) for name, (_, ok) in cases.items()}, proc.stderr)

    def test_entrypoint_path(self):
        # WP8 hostile fix, final round: the entrypoint's tools resolve from the system's own directories, whatever PATH
        # the container is started with. Run as the image runs it, as root, with PATH starting at a directory of
        # planted tools that it and its check use, none of them runs and it starts. Its git config is made here as
        # root's 0644 file, as the image has it. No /host/extpos is mounted, so it seeds nothing and runs no git
        script = ("mkdir -p /etc/ardupilot /tmp/planted\n"
                  "printf '[protocol \"file\"]\\n\\tallow = always\\n' > /etc/ardupilot/gitconfig\n"
                  "chmod 644 /etc/ardupilot/gitconfig\n"
                  "for tool in find gosu id dirname git; do\n"
                  "    printf '#!/bin/sh\\necho %s >> /tmp/planted-ran\\n' $tool > /tmp/planted/$tool\n"
                  "    chmod 755 /tmp/planted/$tool\n"
                  "done\n"
                  "PATH=/tmp/planted:$PATH sh /entrypoint.sh echo started\n"
                  "echo \"planted tools run: $(cat /tmp/planted-ran 2>/dev/null | tr '\\n' ' ')\"\n")
        proc = in_image(script, "root", f"{os.path.join(LOCAL, 'entrypoint.sh')}:/entrypoint.sh:ro",
                        f"{os.path.join(LOCAL, 'gitconfig-check.sh')}:/usr/local/sbin/gitconfig-check.sh:ro")
        self.assertEqual(proc.stdout.splitlines(), ["started", "planted tools run: "], proc.stderr)

    def test_service_has_no_user_site(self):
        # WP8 hostile fix, follow-up: the service runs with PYTHONNOUSERSITE=1, so neither its own Python nor a
        # process that keeps its environment reads the user site-packages in its HOME. A fresh hostile run clears
        # the marker the service would leave at its start, so no proof run would catch this line going
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(read(os.path.join(LOCAL, "supervisord.conf")))
        environment = [item.strip() for item in config["program:autotest"]["environment"].split(",")]
        self.assertIn('PYTHONNOUSERSITE="1"', environment)

    def test_pins_pymavlink(self):
        # T28: the image pins pymavlink 2.4.50, the first release that holds the trees' own pymavlink commit: its
        # schema has the <superseded> element the trees' common.xml uses, and its dialects have NAMED_VALUE_STRING
        # (11060). MAVProxy stays at 1.8.74, which asks for pymavlink>=2.4.14. The image's manifest records both, so an
        # image built before the pin fails here
        requirements = read(os.path.join(LOCAL, "requirements.txt")).splitlines()
        manifest = in_image("cat /etc/ardupilot/image-manifest.txt", "ardupilot")
        frozen = manifest.stdout.partition("# pip freeze --all\n")[2].partition("# sha256\n")[0].splitlines()
        for pin in PYMAVLINK_PINS:
            with self.subTest(pin):
                self.assertIn(pin, requirements)
                self.assertIn(pin, frozen, manifest.stderr)

    def test_pymavlink_reads_the_trees(self):
        # T28: the image's pymavlink reads the MAVLink XML of every tree the replica builds, stock, control and H, in a
        # throwaway container of the image as the service user (MAVLINK_PROBE). 2.4.49's mavgen exits on the
        # <superseded> elements of their common.xml, and its dialects have no NAMED_VALUE_STRING. Host git
        # extracts each tree's message definitions from the mavlink module store of the extpos checkout (EXTPOS_REPO,
        # as for the replica)
        repo = proof.compose_env(os.environ)["EXTPOS_REPO"]
        with tempfile.TemporaryDirectory() as tmp:
            xml, probe = os.path.join(tmp, "xml"), os.path.join(tmp, "probe.py")
            commits = list(dict.fromkeys(mavlink_definitions(repo, commit, xml)
                                         for commit in (H, classify.CTRL, classify.STOCK)))
            with open(probe, "w", encoding="utf-8") as f:
                f.write(MAVLINK_PROBE)
            os.chmod(probe, 0o644)
            proc = in_image(f"python3 -I /probe.py {' '.join(commits)}", "ardupilot", f"{xml}:/xml:ro",
                            f"{probe}:/probe.py:ro")
        self.assertEqual(proc.stdout.splitlines(),
                         [f"{commit} ardupilotmega.xml: valid, generated" for commit in commits]
                         + [f"{commits[0]} common.xml: valid, generated"]
                         + [f"decoded by {dialect}: NAMED_VALUE_STRING 11060 1234 'Lua String' 'Lua String Value'"
                            for dialect in ("ardupilotmega", "all")], proc.stderr)


if __name__ == "__main__":
    unittest.main()
