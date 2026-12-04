#!/usr/bin/env python3
"""Pin relay-lite/tools/herdr_resolver.py to the canonical home-repo SHA-256."""
import hashlib
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'tools'))
import herdr_resolver  # noqa: E402

CANONICAL_SHA256 = '1be66ac2110c03238f5c9b687c5488fca61b518ee95e8d817c0245c999abfc5e'


class TestHerdrResolverDrift(unittest.TestCase):
    def test_vendored_herdr_resolver_matches_canonical_sha256(self):
        resolver_path = pathlib.Path(herdr_resolver.__file__).resolve()
        digest = hashlib.sha256(resolver_path.read_bytes()).hexdigest()
        self.assertEqual(digest, CANONICAL_SHA256)

    def test_smoke_resolve_env_and_clean_child_env(self):
        hc = herdr_resolver.resolve_env(env={'HC_TERMINAL_ID': 't3', 'HC_SESSION': 's1'})
        self.assertEqual((hc.runtime, hc.terminal_id, hc.pane_id), ('hc', 't3', 't3'))
        cleaned = herdr_resolver.clean_child_env(
            {'PATH': '/usr/bin', 'HERDR_PANE_ID': 'w1:p1', 'CLAUDECODE': '1', 'XDG_CONFIG_HOME': '/tmp/x'},
            for_launch=True,
        )
        self.assertEqual(cleaned['DISABLE_AUTOUPDATER'], '1')
        self.assertEqual(cleaned['XDG_CONFIG_HOME'], '/tmp/x')
        self.assertNotIn('HERDR_PANE_ID', cleaned)


if __name__ == '__main__':
    unittest.main()
