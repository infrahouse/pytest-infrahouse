import json
import logging
import subprocess
from importlib.resources import files
from pathlib import Path
from typing import Any, Callable, Dict

import pytest

pytest_plugins = "pytester"

# Configure logging for tests
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)

LOG = logging.getLogger(__name__)


class VariablesPlan:
    """
    Plan a fixture module's ``variables.tf`` alone, to check its validation rules offline.

    Only ``variables.tf`` is copied into a scratch directory: with no provider and no resource,
    ``terraform plan`` evaluates the variables' validation rules and nothing else. It needs no
    credentials and creates nothing in AWS.

    :param module_name: Name of the fixture module's directory in ``pytest_infrahouse/data``,
        e.g. ``eks``.
    :param workdir: Empty scratch directory to plan in.
    """

    def __init__(self, module_name: str, workdir: Path):
        self._module_name = module_name
        self._workdir = workdir

    # --- Public methods ---

    @staticmethod
    def message(process: subprocess.CompletedProcess) -> str:
        """
        Terraform's diagnostics on one line.

        Terraform draws a box around a diagnostic and wraps its lines, so a message the test
        looks for may span lines.

        :param process: A finished ``terraform plan``.
        :return: Its stderr and stdout, with the box and the line breaks replaced by spaces.
        """
        text = f"{process.stderr} {process.stdout}"
        return " ".join(text.replace("│", " ").split())

    def plan(self, values: Dict[str, Any]) -> subprocess.CompletedProcess:
        """
        Plan the module's variables with the given values.

        :param values: Variable values, as a ``.tfvars.json`` file holds them.
        :return: The finished ``terraform plan``, with its output decoded. Its return code is
            non-zero when a value fails validation.
        """
        source = files("pytest_infrahouse").joinpath(
            f"data/{self._module_name}/variables.tf"
        )
        self._workdir.joinpath("variables.tf").write_text(source.read_text())
        self._workdir.joinpath("values.tfvars.json").write_text(json.dumps(values))
        self._terraform("init", "-input=false", "-no-color").check_returncode()
        return self._terraform(
            "plan", "-input=false", "-no-color", "-var-file=values.tfvars.json"
        )

    # --- Private methods ---

    def _terraform(self, *args: str) -> subprocess.CompletedProcess:
        """
        Run terraform in the scratch directory.

        :param args: Terraform's command and its options.
        :return: The finished process, with its output decoded.
        """
        return subprocess.run(
            ["terraform", *args],
            cwd=self._workdir,
            capture_output=True,
            text=True,
            check=False,
        )


@pytest.fixture()
def variables_plan(tmp_path: Path) -> Callable[[str], VariablesPlan]:
    """
    Make a :class:`VariablesPlan` of a fixture module, in the test's temporary directory.

    :param tmp_path: pytest's temporary directory of the test.
    :return: A function that takes the module's name and returns its :class:`VariablesPlan`.
    """

    def make(module_name: str) -> VariablesPlan:
        return VariablesPlan(module_name, tmp_path)

    return make


# Pytest hooks
# More details on
# https://pytest-with-eric.com/hooks/pytest-hooks/#Test-Running-runtest-Hooks
def pytest_runtest_logstart(nodeid, location):
    """Log when a test starts."""
    LOG.info(f"TEST STARTED: {nodeid}")


def pytest_runtest_logfinish(nodeid, location):
    """Log when a test finishes."""
    LOG.info(f"TEST ENDED: {nodeid}")
