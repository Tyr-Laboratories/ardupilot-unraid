#!/usr/bin/env python3
# AP_FLAKE8_CLEAN
'''
list_tests.py SUITE...: print test.<Suite>.<name>, one per line, for each
test the suite runs: its tests() minus its disabled_tests(), the suite class
built as the replica service builds it to list a suite
(_LIST_SUBTESTS_SNIPPET in docker/autotest/app.py). Run it from the root of
an ArduPilot tree; proof.py tests runs it in a throwaway ap-build-local:latest
container on a git archive of the tree's Tools/.
'''

import sys

sys.path.insert(0, "Tools/autotest")

import autotest  # noqa: E402
from vehicle_test_suite import Test  # noqa: E402


def suite_tests(suite):
    '''The names of the tests that test.<suite> runs, in its own order.'''
    tester = autotest.tester_class_map["test." + suite]("/bin/true", None)
    disabled = tester.disabled_tests()
    names = []
    for test in tester.tests():
        if not isinstance(test, Test):
            test = Test(test)
        if test.name not in disabled:
            names.append(test.name)
    return names


def main(suites):
    for suite in suites:
        for name in suite_tests(suite):
            print(f"test.{suite}.{name}")


if __name__ == "__main__":
    main(sys.argv[1:])
