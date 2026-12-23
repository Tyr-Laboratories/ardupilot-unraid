# AP_FLAKE8_CLEAN
'''
The environment of every real git a test runs, and a scratch repository to run
it on. A test run from a git hook or `git rebase -x` inherits GIT_DIR,
GIT_WORK_TREE and the rest of `git rev-parse --local-env-vars`, and a bare
`git init` or `git commit` in a scratch directory then re-initialises or
commits to the caller's repository instead: it has set core.bare on the real
infra repository once. So a test never passes os.environ to git as it is.
'''

import os
import subprocess

import replica

# the scratch repository's git runs without the developer's global or system config (gpg signing, hooks)
GIT_ENV = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
GIT_USER = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]


def git_env():
    '''os.environ without the variables that locate a repository (replica.git_env), and with GIT_ENV's config isolation.'''
    return {**replica.git_env(), **GIT_ENV}


def git(repo, *args, **kwargs):
    '''git -C repo args, in git_env(); its stdout, stripped. CalledProcessError if git fails.'''
    return subprocess.run(["git", "-C", repo, *GIT_USER, *args], check=True, stdout=subprocess.PIPE, text=True,
                          env=git_env(), **kwargs).stdout.strip()


def make_tools_repo(repo):
    '''A repository at repo with one commit holding Tools/autotest/autotest.py; that commit's SHA.'''
    os.makedirs(os.path.join(repo, "Tools", "autotest"))
    with open(os.path.join(repo, "Tools", "autotest", "autotest.py"), "w", encoding="utf-8") as f:
        f.write("# stub\n")
    git(repo, "init", "-q")
    git(repo, "add", "Tools")
    git(repo, "commit", "-q", "-m", "stub")
    return git(repo, "rev-parse", "HEAD")
