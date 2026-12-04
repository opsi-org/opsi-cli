# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
test_main
"""

from pathlib import Path

import pytest
from opsi.exception import OpsiServiceConnectionError, OpsiServiceTimeoutError, OpsiServiceVerificationError
from opsi.opsi.service.client import ServiceClient

from opsicli.__main__ import LogLevel
from tests.utils import run_cli


@pytest.mark.parametrize(
	("part, complete"),
	(("deb", "debug"), ("er", "error"), ("5", 5), ("0", 0)),
)
def test_log_level(part: str, complete: str | int) -> None:
	log_level = LogLevel()
	completion = log_level.shell_complete(None, None, part)  # ty: ignore[invalid-argument-type]
	assert complete == completion.pop().value


@pytest.mark.parametrize(
	("address", "error", "configured_service", "show_hint"),
	[
		(None, None, False, True),
		("https://localhost:4447", OpsiServiceTimeoutError("Read timed out"), False, False),
		("https://localhost:4447", OpsiServiceConnectionError("Connection refused"), False, True),
		("https://127.0.0.1:4447", OpsiServiceConnectionError("Connection refused"), False, True),
		("https://remote.example:4447", OpsiServiceConnectionError("Connection refused"), False, False),
		("https://localhost:4447", OpsiServiceConnectionError("Connection refused"), True, False),
		("https://localhost:4447", OpsiServiceTimeoutError("Read timed out"), True, False),
		("https://localhost:4447", OpsiServiceVerificationError("Certificate error"), False, False),
	],
)
def test_service_connection_error_hint(
	address: str | None,
	error: Exception | None,
	configured_service: bool,
	show_hint: bool,
	monkeypatch: pytest.MonkeyPatch,
	tmp_path: Path,
) -> None:
	client = ServiceClient(address=address)
	if error:

		def fail_connect(connect_messagebus: bool = False) -> None:
			raise error

		monkeypatch.setattr(client, "connect", fail_connect)
	monkeypatch.setattr("opsicli.opsiservice.get_service_client", lambda **kwargs: client)

	exit_code, _stdout, stderr = run_cli(
		[
			"--no-color",
			f"--config-file-system={tmp_path / 'system.yaml'}",
			f"--config-file-user={tmp_path / 'user.yaml'}",
			*(["--service", "https://localhost:4447"] if configured_service else []),
			"jsonrpc",
			"execute",
			"host_getObjects",
		],
		service_config=False,
	)

	assert exit_code != 0
	assert ("No config service configured" in stderr) is show_hint
	assert ("Service address undefined" if error is None else str(error)) in stderr
