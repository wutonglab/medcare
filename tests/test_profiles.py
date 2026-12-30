import contextlib, io, json, os, subprocess, tempfile, unittest
from pathlib import Path
from unittest.mock import patch
from medcare_engine import cli, family, gateway, profiles, sync


class MultiProfileAndTriageTests(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)

    def _run_cli(self, argv: list[str]) -> dict:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            cli.main(argv)
        return json.loads(buf.getvalue())

    def test_backward_compat_without_profiles_json(self):
        pdir = self.base / "legacy_case"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(pdir), orca_bot_dir="", server_name="medcare"))
        self.assertFalse((pdir / "profiles.json").exists())

        mf = profiles.load_manifest(pdir)
        self.assertEqual(mf, {"schema": "medcare-profiles.v1", "default_profile": None, "profiles": {}})
        self.assertEqual(profiles.resolve_profile_dir(pdir), pdir.resolve())

        ls = self._run_cli(["profile", "list", str(pdir)])
        self.assertFalse(ls["manifest_exists"])
        self.assertEqual(ls["profiles"], [])
        self.assertTrue(ls["legacy_root"]["core_complete"])

        snap_out = self.base / "legacy_records.json"
        res = sync.publish_snapshot(pdir, snap_out)
        self.assertIsNone(res["profile"])
        payload = json.loads(snap_out.read_text(encoding="utf-8"))
        self.assertIsNone(payload["profile"])
        self.assertIn("records/labs/results.csv", payload["files"])

        with self.assertRaises(ValueError):
            profiles.resolve_profile_dir(pdir, "unregistered")

    def test_coexistence_root_and_secondary_zero_cross_leakage_and_cli_wiring(self):
        repo = self.base / "family_repo"
        cli.cmd_init(cli.argparse.Namespace(patient_dir=str(repo), orca_bot_dir="", server_name="medcare"))
        alpha_labs = (
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-03-01,08:00,血液,生化,总胆红素,μmol/L,18.0,3.4-20.5,已核,alpha_slip,1\n"
        )
        (repo / "records/labs/results.csv").write_text(alpha_labs, encoding="utf-8")
        (repo / "records/timeline.md").write_text("# CaseAlpha Root Timeline\n- Alpha-only marker\n", encoding="utf-8")

        p_alpha = self._run_cli([
            "profile", "init", str(repo), "case-alpha",
            "--name", "CaseAlpha", "--sex", "M", "--birth-year", "1956",
            "--label", "Case Alpha Primary", "--root", ".", "--set-default",
        ])
        self.assertEqual(p_alpha["root"], ".")
        self.assertEqual(p_alpha["created_files"], [])
        self.assertEqual((repo / "records/labs/results.csv").read_text(encoding="utf-8"), alpha_labs)

        p_beta = self._run_cli([
            "profile", "init", str(repo), "case-beta",
            "--name", "CaseBeta", "--sex", "F", "--birth-year", "1958",
            "--label", "Case Beta Secondary",
        ])
        self.assertEqual(p_beta["root"], "profiles/case-beta")
        beta_dir = repo / "profiles/case-beta"
        for req in (
            "records/timeline.md",
            "records/labs/results.csv",
            "records/medications.csv",
            "records/events.csv",
            "records/vitals_io.csv",
            "records/exams.csv",
            "records/updates/.gitkeep",
            "imaging/index.csv",
            "imaging/reports.md",
        ):
            self.assertTrue((beta_dir / req).is_file(), f"missing {req}")
        hdr = (beta_dir / "records/labs/results.csv").read_text(encoding="utf-8").splitlines()[0].split(",")
        self.assertEqual(len(hdr), 11)
        (beta_dir / "records/timeline.md").write_text("# CaseBeta Secondary Timeline\n- Beta-only marker\n", encoding="utf-8")

        batch_beta = self.base / "beta_batch.csv"
        batch_beta.write_text(
            "date,sample_time,specimen,panel,test,unit,result_as_recorded,ref_range,review,source,locator\n"
            "2026-04-10,07:30,血液,生化,总胆红素,μmol/L,92.5↑,3.4-20.5,已核,beta_slip,1\n",
            encoding="utf-8",
        )
        add_res = self._run_cli(["add-labs", str(repo), "--from-csv", str(batch_beta), "--profile", "case-beta"])
        self.assertEqual(add_res["added"], 1)
        self.assertNotIn("beta_slip", (repo / "records/labs/results.csv").read_text(encoding="utf-8"))
        self.assertIn("beta_slip", (beta_dir / "records/labs/results.csv").read_text(encoding="utf-8"))

        ls = self._run_cli(["profile", "list", str(repo)])
        self.assertEqual(ls["default_profile"], "case-alpha")
        self.assertEqual([x["slug"] for x in ls["profiles"]], ["case-alpha", "case-beta"])
        self.assertTrue(all(x["files"]["core_complete"] for x in ls["profiles"]))

        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "init"],
            cwd=repo, check=True, stdout=subprocess.DEVNULL,
        )
        git_sha = sync.head(repo)

        snap_a = self.base / "snap_alpha.json"
        snap_b = self.base / "snap_beta.json"
        sync.publish_snapshot(repo, snap_a)
        with patch.dict(os.environ, {"MEDCARE_PROFILE": "case-beta"}):
            with patch.object(sync, "fetch", return_value=git_sha):
                gateway.publish(snap_b, patient_dir=str(repo), expected_repo="org/synthetic", strict_git=True)

        da = json.loads(snap_a.read_text(encoding="utf-8"))
        db = json.loads(snap_b.read_text(encoding="utf-8"))
        self.assertEqual(da["commit"], git_sha)
        self.assertEqual(db["commit"], git_sha)
        self.assertEqual(da["profile"], "case-alpha")
        self.assertEqual(db["profile"], "case-beta")
        self.assertIn("Alpha-only marker", da["files"]["records/timeline.md"])
        self.assertNotIn("Beta-only marker", json.dumps(da))
        self.assertNotIn("beta_slip", json.dumps(da))
        self.assertIn("Beta-only marker", db["files"]["records/timeline.md"])
        self.assertNotIn("Alpha-only marker", json.dumps(db))
        self.assertNotIn("alpha_slip", json.dumps(db))

        rep_b = self.base / "reports_beta"
        family.build_zero_layer_papers(db["files"], git_sha, rep_b, age=68.0, sex="F")
        rnd = self._run_cli([
            "render-reports", str(repo), "--reports-dir", str(rep_b),
            "--age", "68", "--sex", "F", "--profile", "case-beta",
        ])
        self.assertEqual(rnd["check6_verdict"], "PASS")
        val = self._run_cli([
            "verify-all", str(repo), "--reports-dir", str(rep_b),
            "--age", "68", "--sex", "F", "--profile", "case-beta",
        ])
        self.assertEqual(val["overall_verdict"], "PASS")

    def test_triage_identity_matched_unknown_ambiguous_conflict(self):
        repo = self.base / "triage_repo"
        profiles.init_profile(
            repo, "case-alpha", name="CaseAlpha", sex="M", birth_year=1956, aliases=["Alpha^Case"]
        )
        profiles.init_profile(
            repo, "case-beta", name="CaseBeta", sex="F", birth_year=1960
        )

        m1 = profiles.triage_identity(repo, name="CaseAlpha", sex="男", birth_year=1956)
        self.assertEqual(m1["status"], "MATCHED")
        self.assertFalse(m1["blocked"])
        self.assertEqual(m1["profile"], "case-alpha")

        m2 = self._run_cli([
            "triage", str(repo), "--name", "Alpha Case", "--sex", "M", "--age", "69", "--as-of-year", "2026"
        ])
        self.assertEqual(m2["status"], "MATCHED")
        self.assertEqual(m2["profile"], "case-alpha")

        u1 = profiles.triage_identity(repo, name="CaseGamma", sex="F", birth_year=1970)
        self.assertEqual(u1["status"], "UNKNOWN")
        self.assertTrue(u1["blocked"])
        self.assertIsNone(u1["profile"])

        c_sex = profiles.triage_identity(repo, name="CaseBeta", sex="M", birth_year=1960)
        self.assertEqual(c_sex["status"], "CONFLICT")
        self.assertTrue(any("sex mismatch" in r for r in c_sex["reasons"]))

        c_by = profiles.triage_identity(repo, name="CaseBeta", sex="F", birth_year=1964)
        self.assertEqual(c_by["status"], "CONFLICT")
        self.assertTrue(any("birth_year mismatch" in r for r in c_by["reasons"]))

        c_age = profiles.triage_identity(repo, name="CaseBeta", sex="F", age=40, as_of_year=2026)
        self.assertEqual(c_age["status"], "CONFLICT")
        self.assertTrue(any("age mismatch" in r for r in c_age["reasons"]))

        profiles.init_profile(repo, "case-dup-1", name="CaseShared", sex="F", birth_year=1955)
        profiles.init_profile(repo, "case-dup-2", name="CaseShared", sex="F", birth_year=1985)
        amb = profiles.triage_identity(repo, name="CaseShared", sex="F")
        self.assertEqual(amb["status"], "AMBIGUOUS")
        self.assertEqual(amb["candidates"], ["case-dup-1", "case-dup-2"])

        disamb = profiles.triage_identity(repo, name="CaseShared", sex="F", birth_year=1985)
        self.assertEqual(disamb["status"], "MATCHED")
        self.assertEqual(disamb["profile"], "case-dup-2")

    def test_slug_and_root_path_traversal_and_symlink_rejection(self):
        repo = self.base / "sec_repo"
        repo.mkdir()
        bad_slugs = ["", ".", "..", "../evil", "a/b", "a\\b", "CaseUpper", "-lead", "_lead", "a" * 49, "ok\n"]
        for bad in bad_slugs:
            with self.subTest(slug=bad):
                with self.assertRaises(ValueError):
                    profiles.validate_slug(bad)
                with self.assertRaises(ValueError):
                    profiles.init_profile(repo, bad, name="CaseAlpha")
                if bad:
                    with self.assertRaises(ValueError):
                        profiles.resolve_profile_dir(repo, bad)

        for bad_root in ["../outside", "/tmp/outside", "profiles/../../outside", "a\\b"]:
            with self.subTest(root=bad_root):
                with self.assertRaises(ValueError):
                    profiles.init_profile(repo, "case-sec", name="CaseSec", root=bad_root)

        (repo / "profiles.json").write_text(json.dumps({
            "schema": "medcare-profiles.v1",
            "default_profile": None,
            "profiles": {
                "escape": {
                    "root": "../../outside",
                    "display_label": "Escape",
                    "identity": {"name": "CaseEscape", "sex": "", "birth_year": None, "aliases": []},
                    "created_at": "2026-01-01T00:00:00Z",
                }
            },
        }), encoding="utf-8")
        with self.assertRaises(ValueError):
            profiles.load_manifest(repo)

        outside = self.base / "outside_dir"
        outside.mkdir()
        (repo / "profiles.json").unlink()
        (repo / "profiles").mkdir()
        (repo / "profiles/sym").symlink_to(outside)
        with self.assertRaises(ValueError):
            profiles.init_profile(repo, "sym", name="CaseSym")

    def test_refresh_sh_medcare_profile_env_routing_and_slug_guard(self):
        from medcare_engine.viewer import ENGINE_ROOT

        script = ENGINE_ROOT / "scripts/refresh.sh"
        bad_run = subprocess.run(
            ["bash", str(script), str(self.base), "org/repo"],
            env={**os.environ, "MEDCARE_PROFILE": "../evil", "MEDCARE_INSTALL_DEST": str(self.base / "dest")},
            capture_output=True, text=True,
        )
        self.assertEqual(bad_run.returncode, 2)
        self.assertIn("invalid MEDCARE_PROFILE slug", bad_run.stderr)

        repo = self.base / "gw_repo"
        profiles.init_profile(repo, "case-alpha", name="CaseAlpha", root=".", set_default=True)
        profiles.init_profile(repo, "case-beta", name="CaseBeta")
        (repo / "profiles/case-beta/records/timeline.md").write_text("# Beta GW\n", encoding="utf-8")
        subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, stdout=subprocess.DEVNULL)
        subprocess.run(["git", "add", "."], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "-m", "init"],
            cwd=repo, check=True, stdout=subprocess.DEVNULL,
        )
        sha = sync.head(repo)
        out_gw = self.base / "gw_beta.json"
        buf = io.StringIO()
        with patch.object(sync, "fetch", return_value=sha), contextlib.redirect_stdout(buf):
            gateway.main(["publish", str(out_gw), "--patient-dir", str(repo), "--repo", "org/synthetic", "--profile", "case-beta"])
        gw_res = json.loads(buf.getvalue())
        self.assertEqual(gw_res["profile"], "case-beta")
        self.assertEqual(gw_res["commit"], sha)
        self.assertIn("Beta GW", json.loads(out_gw.read_text(encoding="utf-8"))["files"]["records/timeline.md"])

