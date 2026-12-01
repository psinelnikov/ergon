"""Bundle the plugin's guide and agent files into the package so an installed ergon finds them."""
import shutil
from pathlib import Path

from setuptools import setup
from setuptools.command.build_py import build_py

ROOT = Path(__file__).resolve().parent


class BuildPy(build_py):
    def run(self):
        super().run()
        out = Path(self.build_lib) / "ergon" / "_plugin"
        (out / "skills" / "ergon").mkdir(parents=True, exist_ok=True)
        (out / "agents").mkdir(parents=True, exist_ok=True)
        for f in (ROOT / "skills" / "ergon").glob("*.md"):  # SKILL.md and its reference files
            shutil.copy(f, out / "skills" / "ergon" / f.name)
        for f in (ROOT / "agents").glob("*.md"):
            shutil.copy(f, out / "agents" / f.name)


setup(cmdclass={"build_py": BuildPy})
