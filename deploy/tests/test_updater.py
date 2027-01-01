"""Exercise the Linux updater in temporary directories without GitHub or systemd mutations."""

import base64
import hashlib
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from textwrap import dedent

UPDATER = Path(__file__).resolve().parents[1] / "update.sh"
SHA_A, SHA_B, SHA_C = [letter * 40 for letter in "abc"]


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="neorouter updater ")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.root, self.state, self.bin = [self.base / name for name in ("root", "state", "bin")]
        self.bin.mkdir()
        self.exec_log = self.base / "services.log"
        self.fixture = self.base / "fixture.json"
        self.env = os.environ | {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "NEOROUTER_ROOT": str(self.root),
            "NEOROUTER_UPDATE_STATE_DIR": str(self.state),
            "NEOROUTER_GITHUB_REPO": "example/test",
            "NEOROUTER_SMOKE_KEY": "nr_fixture",
            "NEOROUTER_RELEASE_TOKEN_FILE": str(self.base / "absent-token"),
            "FIXTURE": str(self.fixture),
            "EXEC_LOG": str(self.exec_log),
        }
        self.script("python3.12", r"""
            #!/usr/bin/env bash
            set -eu
            [[ "$1 $2" == '-m venv' ]]
            mkdir -p "$3/bin"
            printf '#!/bin/sh\nexit 0\n' > "$3/bin/python"
            chmod +x "$3/bin/python"
        """)
        self.script("sudo", """
            #!/usr/bin/env python3
            import os, sys
            from pathlib import Path
            assert sys.argv[1:3] == ["-n", "/usr/bin/systemctl"]
            with open(os.environ["EXEC_LOG"], "a") as f:
                print(*sys.argv[3:], file=f)
            if sys.argv[3:] == ["start", "neorouter-migrate.service"]:
                assert (Path(os.environ["NEOROUTER_ROOT"]) / "migration/backend/alembic.ini").is_file()
        """)
        self.script("sleep", """
            #!/usr/bin/env sh
            exit 0
        """)
        self.script("curl", """
            #!/usr/bin/env python3
            import json, os, shutil, sys
            from pathlib import Path

            opts = sys.argv[1:]
            path = next(x for x in opts if x.startswith(("http://", "https://")))
            cfg = json.loads(Path(os.environ["FIXTURE"]).read_text())
            root = Path(os.environ["NEOROUTER_ROOT"])
            if "/contents/RELEASE?" in path:
                print(json.dumps({"content": cfg["pointer"]}))
                sys.exit()
            if "/releases/tags/" in path:
                assert path.endswith(f'/releases/tags/neorouter-{cfg["sha"]}')
                print(json.dumps({"assets": [{"id": 42, "name": f'neorouter-{cfg["sha"]}.tar.gz'}]}))
                sys.exit()
            if path.endswith("/releases/assets/42"):
                assert "--location" in opts and "Accept: application/octet-stream" in opts
                shutil.copyfile(cfg["archive"], opts[opts.index("-o") + 1])
                sys.exit()
            cur = (root / "current").resolve(strict=True)
            sha = cur.name
            if path.endswith("/v1/models"):
                assert 'header = "Authorization: Bearer nr_fixture"' in sys.stdin.read()
                assert (cur / "backend/deploy/worker-claim-enabled").read_text().strip() == "0"
                print('{"object":"list","data":[]}')
            elif path.endswith("/health/worker"):
                if sha == cfg.get("bad_worker"):
                    sys.exit(22)
                print(json.dumps({"status": "ready", "build_sha": sha}))
            elif path.endswith("/health/ready"):
                print(json.dumps({"status": "ready", "build_sha": sha}))
            elif path.endswith("/api/version"):
                print(json.dumps({"build_sha": sha}))
            elif path.endswith("/"):
                print((cur / "frontend/dist/index.html").read_text())
            else:
                raise AssertionError(path)
        """)

    def script(self, name, contents):
        target = self.bin / name
        target.write_text(dedent(contents).lstrip(), encoding="utf-8")
        target.chmod(0o755)

    def release(self, sha, *, revision="rev_a", bad_digest=False, bad_frontend=False, bad_worker=False):
        archive = self.base / f"neorouter-{sha}.tar.gz"
        with tarfile.open(archive, "w:gz") as tar:
            for name, body in {
                "release.json": json.dumps({"build_sha": sha, "schema_revision": revision}),
                "backend/alembic.ini": "",
                "backend/requirements-release.txt": "",
                "frontend/dist/index.html": f'<meta name="neorouter-build" content="{SHA_C if bad_frontend else sha}">',
            }.items():
                data = body.encode()
                info = tarfile.TarInfo(name)
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, BytesIO(data))
        digest = "0" * 64 if bad_digest else hashlib.sha256(archive.read_bytes()).hexdigest()
        self.fixture.write_text(json.dumps({"sha": sha, "archive": str(archive), "bad_worker": sha if bad_worker else None,
                                            "pointer": base64.b64encode(f"{sha} {digest}\n".encode()).decode()}), encoding="utf-8")
        return digest

    def execute(self, succeeds=True):
        run = subprocess.run(["bash", UPDATER], env=self.env, text=True, capture_output=True, timeout=30)
        if succeeds:
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        else:
            self.assertNotEqual(run.returncode, 0, run.stdout + run.stderr)
        return run.stdout + run.stderr

    def asserted_active(self, sha, digest):
        self.assertEqual((self.root / "current").resolve(), self.root / "releases" / sha)
        self.assertEqual((self.state / "active").read_text().strip(), f"{sha} {digest}")
        self.assertEqual((self.root / "current/backend/deploy/worker-claim-enabled").read_text().strip(), "1")
        self.assertFalse((self.state / "pending").exists())

    def test_first_activation_upgrade_rollback_to_retained_and_noop(self):
        digest_a = self.release(SHA_A)
        pointer_a = self.fixture.read_text()
        self.execute()
        self.asserted_active(SHA_A, digest_a)
        self.assertIn("start neorouter-migrate.service", self.exec_log.read_text())
        digest_b = self.release(SHA_B)
        self.execute()
        self.asserted_active(SHA_B, digest_b)
        service_log = self.exec_log.read_text()
        self.assertEqual(service_log.count("start neorouter-migrate.service"), 1)
        self.execute()
        self.assertEqual(self.exec_log.read_text(), service_log)
        self.fixture.write_text(pointer_a)
        self.execute()
        self.asserted_active(SHA_A, digest_a)

    def test_checksum_rejected_without_stopping_services(self):
        digest_a = self.release(SHA_A)
        self.execute()
        service_log = self.exec_log.read_text()
        self.release(SHA_B, bad_digest=True)
        self.assertIn("FAILED", self.execute(False))
        self.assertEqual(self.exec_log.read_text(), service_log)
        self.asserted_active(SHA_A, digest_a)

    def test_mismatched_ui_verifies_rollback_and_failure_backoff(self):
        digest_a = self.release(SHA_A)
        self.execute()
        self.release(SHA_B, bad_frontend=True)
        error = self.execute(False)
        self.assertIn("frontend build SHA probe failed", error)
        self.assertIn("restoring previous release", error)
        self.asserted_active(SHA_A, digest_a)
        service_log = self.exec_log.read_text()
        self.assertIn("failure backoff", self.execute())
        self.assertEqual(self.exec_log.read_text(), service_log)

    def test_failed_initial_heartbeat_restores_no_release(self):
        self.release(SHA_A, bad_worker=True)
        self.assertIn("gated worker heartbeat probe failed", self.execute(False))
        self.assertFalse((self.root / "current").exists())
        self.assertFalse((self.state / "active").exists())
        self.assertFalse((self.state / "pending").exists())
        self.assertFalse((self.root / "releases" / SHA_A).exists())

    def test_interrupted_switch_recovers_before_polling(self):
        digest_a = self.release(SHA_A)
        self.execute()
        candidate = self.root / "releases" / SHA_B
        candidate.mkdir()
        current = self.root / "current"
        current.unlink()
        current.symlink_to(candidate)
        (self.state / "pending").write_text(f"{SHA_B} {'1' * 64} {SHA_A} switch\n")
        self.assertIn("restoring previous release", self.execute())
        self.asserted_active(SHA_A, digest_a)
        self.assertFalse(candidate.exists())

    def test_revision_change_rejected_without_touching_services(self):
        digest_a = self.release(SHA_A)
        self.execute()
        service_log = self.exec_log.read_text()
        self.release(SHA_B, revision="rev_b")
        self.assertIn("schema change blocked", self.execute(False))
        self.assertEqual(self.exec_log.read_text(), service_log)
        self.asserted_active(SHA_A, digest_a)


if __name__ == "__main__":
    unittest.main(verbosity=2)
