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

LOCAL = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
GITCONFIG = "/etc/ardupilot/gitconfig"
ROOT_FILE = "/etc/passwd"       # a regular file of root's, here and in the image
# git as a command word: not part of a path (.git, ardupilot.git) or of a name (ap_git, gitconfig-check.sh)
GIT = re.compile(r"(?<![\w./-])git(?![\w./-])")


def read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def commands(script):
    '''the lines of a shell script that are not blank or comments'''
    return [line for line in script.splitlines() if line.strip() and not line.lstrip().startswith("#")]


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
                                                  f"RT-150's URL rewrites, is not a regular file of root's, readable "
                                                  f"by all and writable by root alone\n")
            proc = subprocess.run(["sh", check, ROOT_FILE], capture_output=True, text=True)
            self.assertEqual((proc.returncode, proc.stdout, proc.stderr), (0, "", ""))
        entrypoint = read(os.path.join(LOCAL, "entrypoint.sh"))
        run = f"sh /usr/local/sbin/gitconfig-check.sh {GITCONFIG}\n"
        self.assertIn(run, entrypoint)
        commands = [line for line in entrypoint.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(commands[:2], ["set -e", run.strip()])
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
        # WP8 hostile fix, follow-up 2: no git in the image runs as root. Every git the entrypoint runs goes through
        # ap_git, whose body runs it as the service user; no other line of the entrypoint names git
        entrypoint = read(os.path.join(LOCAL, "entrypoint.sh"))
        body = function(entrypoint, "ap_git")
        self.assertTrue(body.strip().startswith("gosu ardupilot "), body)
        gits = [line for line in commands(entrypoint) if GIT.search(line)]
        self.assertEqual(gits, [line for line in body.splitlines() if GIT.search(line)])
        self.assertGreaterEqual(len(re.findall(r"\bap_git\b", entrypoint)), 8)

    def test_entrypoint_git_loads_gitconfig(self):
        # WP8 hostile fix, follow-up 2: ap_git loads GITCONFIG at command scope, so the entrypoint's git rewrites a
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
        self.assertIn(f"GIT_CONFIG_VALUE_0={GITCONFIG} ", body)

    def test_service_has_no_user_site(self):
        # WP8 hostile fix, follow-up: the service runs with PYTHONNOUSERSITE=1, so neither its own Python nor a
        # process that keeps its environment reads the user site-packages in its HOME. A fresh hostile run clears
        # the marker the service would leave at its start, so no proof run would catch this line going
        config = configparser.ConfigParser(interpolation=None)
        config.read_string(read(os.path.join(LOCAL, "supervisord.conf")))
        environment = [item.strip() for item in config["program:autotest"]["environment"].split(",")]
        self.assertIn('PYTHONNOUSERSITE="1"', environment)


if __name__ == "__main__":
    unittest.main()
