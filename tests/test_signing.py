# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
test_signing
"""

import pytest

from .utils import run_cli


@pytest.mark.parametrize(
	"command",
	(
		["signing", "--help"],
		["signing", "cert", "--help"],
		["signing", "cert", "request", "--help"],
		["signing", "cert", "install", "--help"],
		["signing", "cert", "issue", "--help"],
		["signing", "cert", "revoke", "--help"],
		["signing", "package", "--help"],
		["signing", "package", "sign", "--help"],
		["signing", "package", "unsign", "--help"],
		["signing", "package", "verify", "--help"],
	),
)
def test_signing_help_does_not_crash(command: list[str]) -> None:
	# Regression test: OPSICLIGroup runs every group's own callback even for `--help` at any
	# nesting level, so any availability check placed in a group callback (instead of inside each
	# leaf subcommand) would swallow help output entirely for everything below it.
	exit_code, stdout, _stderr = run_cli(command, service_config=False)
	assert exit_code == 0
	assert "GLOBAL OPTIONS" in stdout
