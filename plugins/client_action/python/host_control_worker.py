# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli basic command line interface for opsi

trigger_event_worker
"""

from __future__ import annotations

from math import isfinite
from threading import Condition, Event
from time import monotonic
from typing import TYPE_CHECKING

from opsi.logging import get_logger
from opsi.opsi.messagebus import EventMessage

from opsicli.config import config
from opsicli.io import OutputType, console_print
from opsicli.messagebus import MessagebusConnection
from opsicli.utils import evaluate_rpc_dict_result

from .client_action_worker import ClientActionArgs, ClientActionWorker

if TYPE_CHECKING:
	from opsi.opsi.service.client import Messagebus

logger = get_logger("opsicli")


class WaitForHostsMessagebusConnection(MessagebusConnection):
	def __init__(self) -> None:
		MessagebusConnection.__init__(self)
		self.waiting_for_hosts: set[str] = set()
		self.hosts_found_event = Event()

	def _on_event(self, message: EventMessage) -> None:
		if message.event != "host_connected":
			return
		logger.info("Host %s connected to messagebus", message.data["host"]["id"])
		if message.data["host"]["id"] in self.waiting_for_hosts:
			self.waiting_for_hosts.remove(message.data["host"]["id"])
		if not self.waiting_for_hosts:
			self.hosts_found_event.set()

	def wait_for_hosts(self, hosts: set[str], timeout: float | None = None) -> tuple[dict[str, str | None], dict[str, str | None]]:
		logger.notice("Waiting for %d hosts to connect", len(hosts))
		succeeded: dict[str, str | None] = {}
		failed: dict[str, str | None] = {}
		try:
			self.waiting_for_hosts = hosts.copy()
			# Installation waiting may already own the shared messagebus connection.
			with self.register(self.service_client.messagebus) if self.service_client.messagebus_connected else self.connection():
				self.subscribe_to_channel("event:host_connected")

				for host_id in self.service_client.jsonrpc("host_getMessagebusConnectedIds"):
					if host_id in self.waiting_for_hosts:
						logger.info("Host %s already connected", host_id)
						self.waiting_for_hosts.remove(host_id)

				if self.waiting_for_hosts:
					self.hosts_found_event.wait(timeout)

				succeeded = {host_id: None for host_id in hosts if host_id not in self.waiting_for_hosts}
				failed = {host_id: "Host did not connect in time" for host_id in self.waiting_for_hosts}

				if not failed:
					logger.notice("All hosts are connected")
				else:
					logger.error("Only %d of %d hosts connected after timeout %s", len(succeeded), len(hosts), timeout)
					for client in failed:
						logger.info("Host %s did not connect in time", client)
		finally:
			self.waiting_for_hosts = set()
			self.hosts_found_event.clear()

		return succeeded, failed


class ConcurrentWakeupMessagebusConnection(MessagebusConnection):
	"""Wake clients while limiting the number waiting to connect."""

	def __init__(self) -> None:
		super().__init__()
		self.condition = Condition()
		self.hosts: set[str] = set()
		self.connected_hosts: dict[str, float] = {}

	def _on_event(self, message: EventMessage) -> None:
		if message.event == "host_connected":
			with self.condition:
				host_id = message.data["host"]["id"]
				if host_id in self.hosts:
					self.connected_hosts.setdefault(host_id, monotonic())
					self.condition.notify_all()

	def messagebus_connection_closed(self, messagebus: Messagebus) -> None:
		super().messagebus_connection_closed(messagebus)
		with self.condition:
			self.condition.notify_all()

	def wakeup_hosts(self, hosts: set[str], max_concurrent: int, timeout: float) -> tuple[dict[str, str | None], dict[str, str | None]]:
		"""
		Wake hosts and wait for each to connect or time out.

		At most `max_concurrent` hosts are waited for at the same time.
		The timeout starts when a host is woken up, not when the method is called.
		A host that is already connected to the messagebus counts as successful without being woken up.

		Parameters
		----------
		hosts : set[str]
			The IDs of the hosts to wake up.

		max_concurrent : int
			Maximum number of hosts waiting to connect at once. Must be positive.

		timeout : float
			Seconds to wait for each host to connect. Must be positive and finite.

		Returns
		-------
		tuple[dict[str, str | None], dict[str, str | None]] : The succeeded hosts and the failed hosts with an error message.

		Raises
		------
		ValueError
			If `max_concurrent` or `timeout` is not positive or the timeout is not finite.

		ConnectionError
			If the messagebus connection is closed while waiting.
		"""
		if max_concurrent <= 0 or not isfinite(timeout) or timeout <= 0:
			raise ValueError("A positive max_concurrent and a positive, finite timeout are required")
		# pending: not woken yet, active: woken and waiting, mapped to the deadline (monotonic time)
		pending = hosts.copy()
		active: dict[str, float] = {}
		succeeded: dict[str, str | None] = {}
		failed: dict[str, str | None] = {}

		with self.condition:
			self.hosts = hosts.copy()
			self.connected_hosts.clear()
		with self.connection():
			self.subscribe_to_channel("event:host_connected")
			connected = self.service_client.jsonrpc("host_getMessagebusConnectedIds")
			with self.condition:
				for host_id in hosts.intersection(connected):
					self.connected_hosts.setdefault(host_id, monotonic())

			while pending or active:
				with self.condition:
					if self.connection_closed_event.is_set():
						raise ConnectionError("Messagebus connection closed while waiting for clients")

					# Hosts that were already connected do not need a wakeup
					for host_id in pending & self.connected_hosts.keys():
						pending.discard(host_id)
						succeeded[host_id] = None

					# Release the slot of every active host that connected in time or ran into its deadline
					now = monotonic()
					for host_id, deadline in list(active.items()):
						if host_id in self.connected_hosts and self.connected_hosts[host_id] <= deadline:
							del active[host_id]
							succeeded[host_id] = None
						elif deadline <= now:
							del active[host_id]
							failed[host_id] = "Host did not connect in time"

					# Fill the free slots with the next pending hosts
					batch = set(sorted(pending)[: max_concurrent - len(active)])
					pending.difference_update(batch)
					active.update({host_id: now + timeout for host_id in batch})
					if not batch:
						# Sleep until a host connects (notify) or the earliest deadline is reached
						if active:
							self.condition.wait(max(0, min(active.values()) - monotonic()))
						continue

				# Sent outside the lock so that incoming events are not blocked during the RPC.
				# A connection event arriving in the meantime is evaluated in the next loop pass.

				logger.notice("Waking up clients %s", batch)
				result = self.service_client.jsonrpc("hostControl_start", [batch])
				sent, errors = evaluate_rpc_dict_result(result, log_success=False)
				for host_id in batch:
					if host_id in errors:
						active.pop(host_id, None)
						failed[host_id] = errors[host_id]
					elif host_id not in sent:
						active.pop(host_id, None)
						failed[host_id] = "No wakeup result returned"

		return succeeded, failed


class HostControlWorker(ClientActionWorker):
	def __init__(self, args: ClientActionArgs) -> None:
		super().__init__(args, default_all=False, error_if_no_clients_online=False)

	def divide_clients_by_reachable(self) -> tuple[set[str], set[str]]:
		all_reachable = set(self.service.jsonrpc("host_getMessagebusConnectedIds"))
		selected_reachable = self.clients.intersection(all_reachable)
		selected_unreachable = self.clients - selected_reachable
		logger.info("Number of reachable selected clients: %s", len(selected_reachable))
		logger.info("Number of not reachable selected clients: %s", len(selected_unreachable))
		return selected_reachable, selected_unreachable

	def trigger_event_on_clients(self, event: str, clients: set[str]) -> tuple[dict[str, str | None], dict[str, str | None]]:
		logger.notice("Triggering event %r on clients %s", event, clients)
		if config.dry_run or not clients:
			return ({c: None for c in clients}, {})

		result = self.service.jsonrpc("hostControl_fireEvent", [event, clients], read_timeout=60)
		return evaluate_rpc_dict_result(result)

	def _wakeup_clients(self, clients: set[str], wakeup_timeout: float = 0) -> tuple[dict[str, str | None], dict[str, str | None]]:
		logger.notice("Waking up clients %s", clients)
		if config.dry_run or not clients:
			return ({c: None for c in clients}, {})

		result = self.service.jsonrpc("hostControl_start", [clients])
		# "result": "sent" in case of successfully sent (but no control over if the package reaches its destination!)
		succeeded, failed = evaluate_rpc_dict_result(result, log_success=False)

		logger.notice("Sent wakeup package to %d of %d clients", len(succeeded), len(clients))

		if wakeup_timeout <= 0:
			return succeeded, failed

		mbus_connection = WaitForHostsMessagebusConnection()
		return mbus_connection.wait_for_hosts(clients, timeout=wakeup_timeout)

	def trigger_event(self, event: str = "on_demand", wakeup: bool = False, wakeup_timeout: float = 60.0) -> None:
		reachable_clients, unreachable_clients = self.divide_clients_by_reachable()
		errors = []

		if unreachable_clients:
			if wakeup:
				failed = self._wakeup_clients(unreachable_clients, wakeup_timeout=wakeup_timeout)[1]
				if failed:
					err = "\n".join(f"{client}: {error}" for client, error in failed.items())
					msg = f"Failed to wake up {len(failed)} clients:\n{err}"
					logger.error(msg)
					errors.append(msg)
				else:
					logger.notice("Successfully woke up all not reachable clients")
				reachable_clients, unreachable_clients = self.divide_clients_by_reachable()
			else:
				err = "\n".join(unreachable_clients)
				msg = f"Could not reach {len(unreachable_clients)} clients:\n{err}"
				logger.error(msg)
				errors.append(msg)

		client_count = len(reachable_clients)

		if reachable_clients:
			failed = self.trigger_event_on_clients(event, reachable_clients)[1]
			if failed:
				err = "\n".join(f"{client}: {error}" for client, error in failed.items())
				msg = f"Failed to trigger event on {len(failed)} of {client_count} reachable clients:\n{err}"
				logger.error(msg)
				errors.append(msg)

		msg = f"Successfully triggered event on {client_count} clients"
		logger.notice(msg)
		console_print(msg + "\n", style="green", output_type=OutputType.MESSAGE)

		if errors:
			raise RuntimeError("\n".join(errors))

	def shutdown_clients(self) -> None:
		if not self.clients:
			return

		client_count = len(self.clients)

		if config.dry_run:
			logger.notice("Shutdown skipped")
			console_print(f"Shutdown skipped: would shutdown {client_count} clients.", output_type=OutputType.WARNING_MESSAGE)
			return

		logger.notice("Shutting down clients %s", self.clients)
		result = self.service.jsonrpc("hostControl_shutdown", [self.clients])
		failed = evaluate_rpc_dict_result(result)[1]

		if not failed:
			msg = f"Successfully shutdown {client_count} clients"
			logger.notice(msg)
			console_print(msg + "\n", style="green", output_type=OutputType.MESSAGE)
			return

		err = "\n".join(f"{client}: {error}" for client, error in failed.items())
		raise RuntimeError(f"Failed to shutdown {len(failed)} of {client_count} clients:\n{err}")

	def reboot_clients(self) -> None:
		if not self.clients:
			return

		client_count = len(self.clients)

		if config.dry_run:
			logger.notice("Reboot skipped")
			console_print(f"Reboot skipped: would reboot {client_count} clients.", output_type=OutputType.WARNING_MESSAGE)
			return

		logger.notice("Rebooting clients %s", self.clients)
		result = self.service.jsonrpc("hostControl_reboot", [self.clients])
		failed = evaluate_rpc_dict_result(result)[1]

		if not failed:
			msg = f"Successfully rebooted {client_count} clients"
			logger.notice(msg)
			console_print(msg + "\n", style="green", output_type=OutputType.MESSAGE)
			return

		err = "\n".join(f"{client}: {error}" for client, error in failed.items())
		raise RuntimeError(f"Failed to reboot {len(failed)} of {client_count} clients:\n{err}")

	def wakeup_clients(self, wakeup_timeout: float = 0, max_concurrent: int = 0) -> None:
		if max_concurrent < 0:
			raise ValueError("max_concurrent must be non-negative")
		if max_concurrent and (not isfinite(wakeup_timeout) or wakeup_timeout <= 0):
			raise ValueError("A positive, finite wakeup_timeout is required when max_concurrent is set")
		if not self.clients:
			return

		client_count = len(self.clients)

		if config.dry_run:
			logger.notice("Wakeup skipped")
			console_print(f"Wakeup skipped: would wake {client_count} clients.", output_type=OutputType.WARNING_MESSAGE)
			return

		if max_concurrent:
			failed = ConcurrentWakeupMessagebusConnection().wakeup_hosts(self.clients, max_concurrent, wakeup_timeout)[1]
		else:
			failed = self._wakeup_clients(self.clients, wakeup_timeout=wakeup_timeout)[1]

		if not failed:
			msg = f"Successfully woke {client_count} clients"
			logger.notice(msg)
			console_print(msg + "\n", output_type=OutputType.MESSAGE)
			return

		err = "\n".join(f"{client}: {error}" for client, error in failed.items())
		raise RuntimeError(f"Failed to wake {len(failed)} of {client_count} clients:\n{err}")
