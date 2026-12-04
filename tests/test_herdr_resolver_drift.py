#!/usr/bin/env python3
"""Pin relay-lite/tools/herdr_resolver.py to the canonical home-repo SHA-256."""
import hashlib
import pathlib
import sys
import unittest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / 'tools'))
import herdr_resolver  # noqa: E402

CANONICAL_SHA256 = '3e6d4c242bed32ad464298a3d05692c6767ecb6528679855cb3543481b196b3f'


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

    def test_windows_platform_gate_skips_unix_socket_without_getuid(self):
        import types
        from unittest import mock

        win_os = types.SimpleNamespace(name='nt', environ=herdr_resolver.os.environ, path=herdr_resolver.os.path)
        win_sock = types.SimpleNamespace(AF_INET=herdr_resolver.socket.AF_INET, SOCK_STREAM=herdr_resolver.socket.SOCK_STREAM)
        with mock.patch.object(herdr_resolver, 'os', win_os), mock.patch.object(herdr_resolver, 'socket', win_sock):
            self.assertIsNone(herdr_resolver.resolve_socket_path('s1', env={'HC_TERMINAL_ID': 't3'}))
            hc = herdr_resolver.resolve_env(env={'HC_TERMINAL_ID': 't3', 'HC_SESSION': 's1'}, lookup_labels=True)
            self.assertEqual((hc.runtime, hc.terminal_id, hc.pane_id, hc.socket_path), ('hc', 't3', 't3', None))
            tui = herdr_resolver.resolve_env(env={'HERDR_PANE_ID': 'w1:p1', 'HERDR_SESSION': 's1'})
            self.assertEqual((tui.runtime, tui.in_env, tui.pane_id), ('tui', True, 'w1:p1'))
            with self.assertRaises(herdr_resolver.ResolverError):
                herdr_resolver.HcRpcClient('s1', env={})


if __name__ == '__main__':
    unittest.main()
