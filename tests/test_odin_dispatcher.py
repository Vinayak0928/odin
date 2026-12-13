import os
from unittest.mock import patch

from tests.helpers.cli_loader import load_script


def test_is_runnable_subcommand_requires_executable_file(tmp_path):
    cli = load_script("odin")
    sub = tmp_path / "odin-demo"
    sub.write_text("#!/bin/sh\n")
    # Windows chmod does not implement Unix execute bits.
    with patch.object(os, "access", return_value=False):
        assert cli._is_runnable_subcommand(sub) is False
        assert cli._is_runnable_subcommand(cli.SCRIPTS_DIR / "odin-notes") is True
    with patch.object(os, "access", return_value=True):
        assert cli._is_runnable_subcommand(sub) is True
