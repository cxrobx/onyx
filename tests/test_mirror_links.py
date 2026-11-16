import importlib.util
import json
import unittest
from onyx.mirror.crypto import Keys, deflate_raw
from onyx.mirror.links import page_link, link_host
from onyx.mirror.errors import MirrorNotConfigured

class MirrorLinkTests(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "needs the mirror extra")
    def test_only_a_published_page_gets_a_credential_free_link(self):
        keys = Keys.derive(bytes(range(32)))
        path = "Artifacts/Project/Some guide.html"
        id = keys.ident("page:" + path)
        index = {"v": 1, "pages": [{"path": path, "id": id}]}
        blob = keys.seal(keys.ident("index"), deflate_raw(json.dumps(index).encode()))
        link = page_link("https://mirror.test", blob, keys, path)
        self.assertEqual(link, "https://mirror.test/open/" + id)
        self.assertNotIn("Artifacts", link)
        with self.assertRaises(MirrorNotConfigured):
            page_link("https://mirror.test", blob, keys, "Artifacts/Excluded.html")

    def test_link_hosts_cannot_smuggle_credentials_or_paths(self):
        for host in ["http://mirror.test", "https://token@mirror.test", "https://mirror.test:443", "https://mirror.test/base", "https://mirror.test?token=x", "https://mirror.test#x"]:
            with self.subTest(host=host), self.assertRaises(MirrorNotConfigured): link_host(host)

    @unittest.skipUnless(importlib.util.find_spec("cryptography"), "needs the mirror extra")
    def test_cli_prints_only_the_link_and_refuses_an_unpublished_page(self):
        import io
        import tempfile
        from pathlib import Path
        from contextlib import redirect_stdout, redirect_stderr
        from types import SimpleNamespace
        from unittest.mock import patch
        from onyx.mirror import cli
        from onyx.mirror.crypto import b64url_encode
        from onyx.mirror.secrets import MemorySecrets
        from onyx.mirror.publish import sealed_index_path
        keys = Keys.derive(bytes(range(32)))
        path = "Artifacts/A.html"
        id = keys.ident("page:" + path)
        blob = keys.seal(keys.ident("index"), deflate_raw(json.dumps({"v": 1, "pages": [{"path": path, "id": id}]}).encode()))
        secrets = MemorySecrets({"master_key": b64url_encode(bytes(range(32))), "worker_url": "https://mirror.test"})
        with tempfile.TemporaryDirectory() as tmp, patch.object(cli, "_r2", return_value=SimpleNamespace(destination="test")):
            root = Path(tmp)
            (root / "mirror.toml").write_text('enabled = true\ninclude = ["Artifacts"]\n')
            sealed_index_path(root, "test").write_bytes(blob)
            out, err = io.StringIO(), io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                result = cli.main(["link", path], secrets=secrets, data_dir=root)
            self.assertEqual(result, 0)
            self.assertEqual(out.getvalue(), "https://mirror.test/open/" + id + "\n")
            out = io.StringIO()
            with redirect_stdout(out), redirect_stderr(err):
                result = cli.main(["link", "Artifacts/Excluded.html"], secrets=secrets, data_dir=root)
            self.assertEqual(result, 2)
            self.assertEqual(out.getvalue(), "")

    def test_separate_link_host_does_not_change_or_require_pairing_secrets(self):
        import tempfile
        from pathlib import Path
        from onyx.mirror.links import configured_base
        class NoSecrets:
            def get(self, _): raise AssertionError("link override must not read credentials")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config = root / "artifact-links.toml"
            config.write_text('base_url = "https://links.test"\n')
            self.assertEqual(configured_base(root, NoSecrets()), "https://links.test")
            for content in ['base_url = "http://links.test"', 'base_url = 42', 'broken', 'other = "https://links.test"']:
                config.write_text(content)
                with self.assertRaises(MirrorNotConfigured): configured_base(root, NoSecrets())
