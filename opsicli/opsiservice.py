# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli Basic command line interface for opsi

opsi service
"""

from functools import lru_cache
from urllib.parse import urlparse

from opsi.exception import (
	OpsiServiceAuthenticationError,
	OpsiServiceConnectionError,
	OpsiServicePermissionError,
	OpsiServiceTimeoutError,
	OpsiServiceVerificationError,
)
from opsi.logging import get_logger
from opsi.opsi.service.client import ServiceClient, ServiceConnectionListener, get_service_client
from opsi.opsi.service.model.object import OpsiDepotserver
from opsi.time import unix_timestamp

from opsicli import __version__
from opsicli.cache import cache
from opsicli.config import config
from opsicli.io import prompt

logger = get_logger("opsicli")


def get_session_cache_key(base_url: str, username: str | None) -> str:
	return f"opsiconfd-session|{base_url}|{username or ''}"


class OpsiCliConnectionListener(ServiceConnectionListener):
	def connection_established(self, service_client: ServiceClient) -> None:
		logger.trace("Connection has been established, cookies: %s", service_client._session.cookies)
		cookies = [cookie for cookie in service_client._session.cookies if cookie.domain and cookie.name == "opsiconfd-session"]
		if not cookies:
			logger.warning("No session cookie received")
			return
		cookie = cookies[0]
		current_timestamp = unix_timestamp()
		seconds_left = round(cookie.expires or 0 - current_timestamp)
		if seconds_left <= 0:
			logger.warning("Session cookie expired")
			return
		logger.debug("Session cookie expires in %d seconds", seconds_left)
		if seconds_left > 10:
			cache.set(
				get_session_cache_key(service_client.base_url, "" if config.sso else service_client.username),
				f"opsiconfd-session={cookie.value}",
				seconds_left - 10,
			)


def get_depot_connection(depot: OpsiDepotserver) -> ServiceClient:
	"""
	Returns a connection to the depot.
	"""
	url = urlparse(depot.repositoryRemoteUrl)
	hostname = url.hostname

	if hostname is None:
		raise ValueError("Hostname could not be parsed from the repository URL.")

	if isinstance(hostname, bytes):
		hostname = hostname.decode("utf-8")

	if ":" in hostname:  # IPv6 address
		hostname = f"[{hostname}]"

	connection = get_service_client(
		address=f"https://{hostname}:{url.port or 4447}",
		username=depot.id,
		password=depot.opsiHostKey,
		user_agent=f"opsi-cli/{__version__}",
		jsonrpc_create_methods=False,
		jsonrpc_create_objects=False,
	)
	return connection


@lru_cache
def get_service_connection(verify: str | None = None, attempt: int = 1) -> ServiceClient:
	address: str | None = None
	username: str | None = None
	password: str | None = None

	if config.service:
		service_conf = config.get_service_by_name(config.service)
		if service_conf:
			address = service_conf.url
			username = service_conf.username
			password = service_conf.password
		else:
			address = config.service

	if config.username:
		username = config.username
	if config.password:
		password = config.password

	totp: str | None = None
	session_cookie = None
	session_cache_key = None
	if address:
		address = ServiceClient.normalize_service_address(address)[0]
		session_cache_key = get_session_cache_key(address, "" if config.sso else username)
		if session_cache_key:  # None if previous session expired
			session_cookie = cache.get(session_cache_key) or None
	if session_cookie:
		logger.info("Reusing session cookie from cache (%s, %s)", address, username)
	elif not config.sso:
		if username and not password and config.interactive:
			password = str(prompt(f"Please enter the password for {username}@{address}", password=True))
		if config.totp_value:
			totp = config.totp_value
		elif config.totp:
			totp = str(prompt("Enter the TOTP", password=True))

	new_service_client = get_service_client(
		address=address,
		username=username,
		password=password,
		totp=totp,
		sso=config.sso,
		user_agent=f"opsi-cli/{__version__}",
		session_lifetime=config.session_lifetime,
		session_cookie=session_cookie,
		keep_session_on_disconnect=True,
		jsonrpc_create_methods=True,
		jsonrpc_create_objects=True,
		auto_connect=False,
		verify=verify,
		connect_timeout=30,
	)

	if not new_service_client.addresses:
		raise OpsiServiceConnectionError("Service address undefined. No config service configured, use opsi-cli config service add")

	new_service_client.register_connection_listener(OpsiCliConnectionListener())
	try:
		new_service_client.connect()
	except (OpsiServiceAuthenticationError, OpsiServicePermissionError) as err:
		logger.debug("Authentication failed: %s", err)
		if not session_cache_key or attempt > 1:
			raise
		logger.warning("Authentication failed with session cookie, trying again without it")
		cache.delete(name=session_cache_key, store=True)
		return get_service_connection(verify=verify, attempt=attempt + 1)
	except OpsiServiceVerificationError as err:
		if new_service_client.ca_cert_file and new_service_client.ca_cert_file.exists():
			raise OpsiServiceVerificationError(
				f"{err}. Please check or remove the certificate file '{new_service_client.ca_cert_file}'"
			) from err
		raise
	except OpsiServiceConnectionError as err:
		if (
			not config.service
			and not isinstance(err, OpsiServiceTimeoutError)
			and ServiceClient.is_local_address(new_service_client.base_url)
		):
			raise OpsiServiceConnectionError(f"{err}\nNo config service configured, use opsi-cli config service add") from err
		raise

	service_client = new_service_client
	return service_client


def reset_service_connection() -> None:
	get_service_connection.cache_clear()
