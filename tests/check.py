"""Run with python tests/check.py. Use the plugin's exact lock, outside its install directory."""

import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

root = Path(__file__).resolve().parents[1]
with TemporaryDirectory() as tmp:
    deps = Path(tmp) / "requirements.txt"
    subprocess.run(
        [
            "uv",
            "export",
            "--locked",
            "--script",
            "plugins/agent-breakroom/breakroom.py",
            "-o",
            deps,
            "--quiet",
        ],
        cwd=root,
        check=True,
    )
    result = subprocess.run(
        [
            "uv",
            "run",
            "--with-requirements",
            deps,
            "python",
            "-m",
            "unittest",
            "discover",
            "-s",
            "tests",
            "-v",
        ],
        cwd=root,
        check=False,
    )
    raise SystemExit(result.returncode)
