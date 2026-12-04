# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
test_opsiservice
"""

import time
from typing import Any
from unittest.mock import patch

import pytest
from opsi.exception import OpsiServiceConnectionError, OpsiServiceTimeoutError
from opsi.opsi.service.client import ServiceClient
from requests.exceptions import ConnectionError as RequestsConnectionError
from requests.exceptions import ReadTimeout

from opsicli.cache import cache
from opsicli.config import config
from opsicli.opsiservice import get_service_connection, get_session_cache_key, reset_service_connection

from .utils import admin_service_config


class MockServiceClient:
	addresses = ("https://testhost:4447",)

	def register_connection_listener(self, listener: Any) -> None:
		pass

	def connect(self) -> None:
		pass


def test_get_session_cache_key() -> None:
	assert get_session_cache_key("https://testhost:4447", "testuser") == "opsiconfd-session|https://testhost:4447|testuser"
	assert get_session_cache_key("https://testhost:4447", None) == "opsiconfd-session|https://testhost:4447|"


@pytest.mark.opsi_service
def test_get_service_connection() -> None:
	with admin_service_config():
		local_connection = get_service_connection()
		assert local_connection
		result = local_connection.jsonrpc("backend_getInterface")
		assert "host_getObjects" in str(result)


@pytest.mark.opsi_service
def test_get_service_connection_session_handling() -> None:
	with admin_service_config() as (address, username, _password):
		service_client = get_service_connection()  # first connection
		assert service_client.username == username
		assert service_client.base_url == address

		session_cookie1 = cache.get(get_session_cache_key(address, username))
		assert session_cookie1

		reset_service_connection()
		get_service_connection()  # second connection
		session_cookie2 = cache.get(get_session_cache_key(address, username))

		assert session_cookie1 == session_cookie2

		# Change username, session cookie should not be reused
		config.username = "other_user"
		reset_service_connection()
		assert cache.get(get_session_cache_key(address, config.username)) is None

		with pytest.raises(Exception, match="Unauthorized"):
			get_service_connection()


@pytest.mark.opsi_service
def test_get_service_connection_session_expired() -> None:
	with admin_service_config():
		session_lifetime = 1
		session_cookie = "aDummySessionCookie"
		session_cache_key = get_session_cache_key(config.service, config.username)
		cache.set(session_cache_key, f"opsiconfd-session={session_cookie}", session_lifetime)

		wait_time = session_lifetime + 1
		time.sleep(wait_time)
		connection = get_service_connection()
		assert connection

		session_cookie_new = cache.get(session_cache_key)

		assert session_cookie_new != session_cookie


def test_get_service_connection_uses_totp_value() -> None:
	config.service = "https://testhost:4447"
	config.username = "testuser"
	config.password = "testpassword"
	config.totp = True
	config.totp_value = "123456"

	with patch("opsicli.opsiservice.prompt") as mock_prompt, patch("opsicli.opsiservice.get_service_client") as mock_get_service_client:
		mock_get_service_client.return_value = MockServiceClient()

		get_service_connection()

	mock_prompt.assert_not_called()
	mock_get_service_client.assert_called_once()
	assert mock_get_service_client.call_args.kwargs["totp"] == "123456"


def test_service_connection_uses_30_second_setup_read_timeout() -> None:
	config.service = "https://testhost:4447"
	config.username = "testuser"
	config.password = "testpassword"

	with (
		patch("requests.sessions.Session.request", side_effect=ReadTimeout("Read timed out")) as request,
		pytest.raises(OpsiServiceTimeoutError, match="Read timed out"),
	):
		get_service_connection(verify="accept_all")

	assert request.call_args.kwargs["method"] == "HEAD"
	assert request.call_args.kwargs["timeout"] == (30, 30)


def test_unavailable_local_service_suggests_configuring_service() -> None:
	client = ServiceClient(address="https://localhost:4447", verify="accept_all")
	with (
		patch("opsicli.opsiservice.get_service_client", return_value=client),
		patch("requests.sessions.Session.request", side_effect=RequestsConnectionError("Connection refused")),
		pytest.raises(OpsiServiceConnectionError, match="No config service configured") as error,
	):
		get_service_connection()

	assert "Connection refused" in str(error.value)


def test_get_service_connection_prompts_for_totp_without_totp_value() -> None:
	config.service = "https://testhost:4447"
	config.username = "testuser"
	config.password = "testpassword"
	config.totp = True

	with (
		patch("opsicli.opsiservice.prompt", return_value="654321") as mock_prompt,
		patch("opsicli.opsiservice.get_service_client") as mock_get_service_client,
	):
		mock_get_service_client.return_value = MockServiceClient()

		get_service_connection()

	mock_prompt.assert_called_once_with("Enter the TOTP", password=True)
	mock_get_service_client.assert_called_once()
	assert mock_get_service_client.call_args.kwargs["totp"] == "654321"
