import json
import os
import subprocess
import unittest

import test_system


class TestDoctorLinkTargets(test_system.Base):
    def test_resolves_install_notes_and_block_references(self):
        clean = self.run_script("doctor.py", ["--json"])
        self.write("notes/Sensor.md", "# Sensor\n\n[[Outside source]]\n")
        self.write("notes/manual.txt", "attachment")
        self.write("memory/Note.md", "# Note\n")
        self.write(
            "memory/Decisions.md",
            "- **Decision:** use X · affects: [[Sensor]], [[notes/Sensor]], [[Note^block|Label]], [[notes/manual.txt]]\n",
        )
        result = self.run_script("doctor.py")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b"memory wikilinks", result.stdout)
        self.assertEqual(self.run_script("doctor.py", ["--json"]).stdout, clean.stdout)


class TestDoctorExcludedTargets(test_system.Base):
    def test_ignores_target_directories_and_links_outside_the_install(self):
        self.write(".git/Private.md", "# Ignored\n")
        self.write("notes/worktree/.git", "gitdir: synthetic\n")
        self.write("notes/worktree/.claude", "marker\n")
        self.write("notes/example/.claude/Hidden.md", "# Ignored\n")
        outside = os.path.join(self.tmp, "outside")
        os.makedirs(outside)
        with open(os.path.join(outside, "Escaped.md"), "w", encoding="utf-8") as file:
            file.write("# Outside the install\n")
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(outside, self.path("notes", "external"))
        else:
            os.symlink(outside, self.path("notes", "external"), target_is_directory=True)
        targets = ("Private", "Hidden", "Escaped", "notes/external/Escaped",
                   "notes/worktree/.git", "notes/worktree/.claude")
        self.write("memory/Boundary.md", ", ".join("[[%s]]" % name for name in targets) + "\n")
        expected = ["memory/Boundary.md -> " + name for name in targets]
        direct = subprocess.run(
            [test_system.PY, "-c", "import doctor, json; print(json.dumps(doctor.broken_memory_links()))"],
            cwd=self.path(".claude", "scripts"), env=self.env(), capture_output=True, check=True,
        )
        self.assertEqual(json.loads(direct.stdout), expected)


if __name__ == "__main__":
    unittest.main()