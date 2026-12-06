from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_install_config_exposes_one_cli():
    pyproject = (ROOT / "pyproject.toml").read_text()
    problems = []
    if 'graphqna = "graphqna.cli.main:main"' not in pyproject:
        problems.append(
            "pyproject console script must be graphqna.cli.main:main"
        )
    if "scripts.cli" in pyproject:
        problems.append("pyproject still points at scripts.cli")
    if (ROOT / "scripts/cli.py").exists():
        problems.append("scripts/cli.py is a second CLI")
    setup = ROOT / "setup.py"
    if setup.exists() and "packages" in setup.read_text():
        problems.append(
            "setup.py packages=[\"graphqna\"] drops subpackages such as graphqna.cli"
        )
    if "[tool.setuptools.packages.find]" not in pyproject:
        problems.append(
            "pyproject must set [tool.setuptools.packages.find] so subpackages install"
        )
    assert not problems, (
        "Commit 0d85cce shipped two CLIs and a setup.py that installs only "
        "the top-level graphqna package. pip install . then has no graphqna.cli, "
        "and the console script targets scripts.cli, which is not installed.\n"
        + "\n".join(problems)
    )
