# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
websocket functions
"""

from __future__ import annotations

import asyncio
import os
import re
import selectors
import shutil
import sys
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from threading import Event, Lock
from types import FrameType
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from opsi.logging import DEBUG, get_logger
from opsi.opsi.messagebus import (
	CONNECTION_USER_CHANNEL,
	ChannelSubscriptionEventMessage,
	ChannelSubscriptionRequestMessage,
	EventMessage,
	FileChunkMessage,
	FileDownloadAbortRequestMessage,
	FileDownloadInformationMessage,
	FileDownloadRequestMessage,
	FileTransferErrorMessage,
	GeneralErrorMessage,
	JSONRPCRequestMessage,
	JSONRPCResponseMessage,
	Message,
	ProcessDataReadMessage,
	ProcessDataWriteMessage,
	ProcessErrorMessage,
	ProcessStartEventMessage,
	ProcessStartRequestMessage,
	ProcessStopEventMessage,
	ProcessStopRequestMessage,
	TerminalCloseEventMessage,
	TerminalDataReadMessage,
	TerminalDataWriteMessage,
	TerminalErrorMessage,
	TerminalOpenEventMessage,
	TerminalOpenRequestMessage,
	TerminalResizeRequestMessage,
)
from opsi.opsi.service.client import Messagebus, MessagebusListener
from opsi.opsi.service.model.type import to_host_id
from opsi.system.info import is_windows
from rich.color import Color
from rich.text import Text

from opsicli.config import config
from opsicli.io import COLORS, LOG_COLORS, OutputType, console_print, read_input_raw_bin, write_output
from opsicli.opsiservice import get_service_connection
from opsicli.types import OutputFormat
from opsicli.utils import raw_terminal

if TYPE_CHECKING:
	from collections.abc import Collection

if is_windows():
	import win32console
else:
	import fcntl
	from signal import SIGWINCH, signal

CHANNEL_SUB_TIMEOUT = 15.0
# Has to exceed the messagebus ping timeout (10s): if the websocket is closed from another thread,
# the websocket thread may only notice it after its select() call timed out.
MESSAGEBUS_DISCONNECT_TIMEOUT = 15.0
JSONRPC_TIMEOUT = 15.0
PROCESS_START_TIMEOUT = 15.0
DEFAULT_START_TIMEOUT = 600

logger = get_logger("opsicli")


def log_message(message: Message, direction: Literal["in", "out"]) -> None:
	logger.info("%s message of type %s", "Received" if direction == "in" else "Sending", message.type)
	if not logger.isEnabledFor(DEBUG):
		return
	debug_string = ""
	for key, value in message.to_dict().items():
		debug_string += f"\t{key}: {value}\n"
	logger.debug(debug_string)


class MessagebusConnection(MessagebusListener):
	def __init__(self, verify: str | None = None) -> None:
		MessagebusListener.__init__(self)
		self.channel_subscription_events: dict[str, Event] = {}
		self.subscribed_channels: list[str] = []
		self.initial_subscription_event = Event()
		self.connection_closed_event = Event()
		self.service_client = get_service_connection(verify)

	def messagebus_connection_closed(self, messagebus: Messagebus) -> None:
		self.connection_closed_event.set()

	def send_message(self, message: Message) -> None:
		log_message(message, direction="out")
		self.service_client.messagebus.send_message(message)

	def message_received(self, message: Message) -> None:
		log_message(message, direction="in")
		try:
			callback_name = f"_on_{message.type}"
			if hasattr(self, callback_name):
				callback = getattr(self, callback_name)
				callback(message)
			else:
				logger.debug("No available callback for event of message %r", message.type)
		except Exception as err:
			logger.error(err, exc_info=True)  # noqa: G201

	def _on_channel_subscription_event(self, message: ChannelSubscriptionEventMessage) -> None:
		self.subscribed_channels = message.subscribed_channels
		if not self.initial_subscription_event.is_set():
			self.initial_subscription_event.set()
		for channel in message.subscribed_channels:
			if channel in self.channel_subscription_events:
				self.channel_subscription_events[channel].set()

	def subscribe_to_channel(self, channel: str | list[str]) -> None:
		channels = channel if isinstance(channel, list) else [channel]
		if not channels:
			raise ValueError("No channels to subscribe to")

		channels = [c for c in channels if c not in self.subscribed_channels]
		if not channels:
			logger.debug("Already subscribed to all channels (%s)", self.subscribed_channels)
			return

		try:
			for c in channels:
				self.channel_subscription_events[c] = Event()

			logger.notice("Subscribing to channels: %s", channels)
			message = ChannelSubscriptionRequestMessage(
				sender=CONNECTION_USER_CHANNEL, operation="add", channel="service:messagebus", channels=channels
			)
			self.send_message(message)
			for c in channels:
				if not self.channel_subscription_events[c].wait(CHANNEL_SUB_TIMEOUT):
					raise ConnectionError(f"Could not subscribe to channel {c}")
		finally:
			for c in channels:
				self.channel_subscription_events.pop(c, None)

	def _disconnect(self, messagebus: Messagebus) -> None:
		logger.debug("Disconnecting from messagebus.")
		# On close, the messagebus adds a reconnect delay meant for lost connections.
		# The (cached) service client may be reconnected right away, so suppress it for a deliberate disconnect.
		reconnect_wait = (messagebus.reconnect_wait_min, messagebus.reconnect_wait_max)
		messagebus.reconnect_wait_min = messagebus.reconnect_wait_max = 0
		self.connection_closed_event.clear()
		try:
			self.service_client.disconnect_messagebus()
			# The websocket close callback can run in the messagebus thread after disconnect returned.
			if not self.connection_closed_event.wait(MESSAGEBUS_DISCONNECT_TIMEOUT):
				logger.warning("Timed out after %s seconds waiting for messagebus connection to close", MESSAGEBUS_DISCONNECT_TIMEOUT)
		finally:
			messagebus.reconnect_wait_min, messagebus.reconnect_wait_max = reconnect_wait

	@contextmanager
	def connection(self) -> Generator[MessagebusConnection]:
		messagebus = self.service_client.messagebus
		with self.register(messagebus):
			try:
				# Only a new websocket connection sends the initial session channel subscription event
				already_connected = self.service_client.messagebus_connected
				self.service_client.connect_messagebus()
				if not already_connected and not self.initial_subscription_event.wait(CHANNEL_SUB_TIMEOUT):
					raise ConnectionError("Failed to subscribe to session channel.")
				yield self
			finally:
				if self.service_client.messagebus_connected:
					self._disconnect(messagebus)
				# Session subscriptions end with the websocket; a reconnect sends a new subscription event.
				self.initial_subscription_event.clear()
				self.subscribed_channels = []


EventProgressCallback = Callable[[EventMessage, Literal["start", "result"]], None]


class EventMessagebusConnection(MessagebusConnection):
	"""Receive messagebus events and wait for matching event data."""

	def __init__(self) -> None:
		super().__init__()
		self.event_types: set[str] = set()
		self.event_data_any: list[dict[str, Any]] = []  # Match any data dict (OR).
		self.event_data_all: list[dict[str, Any]] = []  # Match all data dicts (AND).
		self.event_start_data: list[dict[str, Any]] = []
		self._waiting_for_event = False
		self._on_progress: EventProgressCallback | None = None
		self._output_type: Literal["message", "event"] | None = None
		self.event_started_event = Event()
		self.event_found_event = Event()
		self.result: list[EventMessage] = []

	def _on_event(self, message: EventMessage) -> None:
		if self.event_types and message.event not in self.event_types:
			logger.debug("Received event of unhandled type: %s", message.event)
			return

		if self._output_type:
			data = {"event": message.event} | dict(message.data) if self._output_type == "event" else message.to_dict()
			write_output(data, default_output_format=OutputFormat.PRETTY_JSON, force_newline=True)

		# A trigger RPC can still be running after the terminal event arrives.
		if self._waiting_for_event and self.event_found_event.is_set():
			return

		for event_data in self.event_data_any:
			if all(message.data.get(attr) == val for attr, val in event_data.items()):
				logger.notice("Received event with matching data: %s (data=%s)", message, message.data)
				if self._waiting_for_event:
					if self._on_progress:
						self._on_progress(message, "result")
					self.result = [message]
					self.event_found_event.set()
					self.event_started_event.set()
				return
		for event_data in self.event_data_all:
			if all(message.data.get(attr) == val for attr, val in event_data.items()):
				logger.notice("Received event with matching data: %s (data=%s)", message, message.data)
				if self._waiting_for_event:
					if self._on_progress:
						self._on_progress(message, "result")
					self.result.append(message)
					if len(self.event_data_all) == 1:
						self.event_found_event.set()
					else:
						self.event_data_all.remove(event_data)
					self.event_started_event.set()
				return

		if self._waiting_for_event and any(
			all(message.data.get(attr) == val for attr, val in event_data.items()) for event_data in self.event_start_data
		):
			if self._on_progress:
				self._on_progress(message, "start")
			self.event_started_event.set()
			return

		logger.debug("Received event with non matching data: %s (data=%s)", message, message.data)

	def output_events(
		self, types: set[str] | None, output_type: Literal["message", "event"] = "event", timeout: float | None = None
	) -> None:
		"""Print events until the optional timeout expires."""
		self.event_types = types or set()
		self._output_type = output_type
		with self.connection():
			self.subscribe_to_channel([f"event:{evt}" for evt in self.event_types])
			start = time.time()
			while True:
				if timeout and time.time() - start > timeout:
					logger.debug("Timeout reached")
					break
				time.sleep(1)

	def wait_for_event(
		self,
		type: str,
		data_any: list[dict[str, Any]] | None = None,
		data_all: list[dict[str, Any]] | None = None,
		timeout: float | None = None,
		start_data: list[dict[str, Any]] | None = None,
		start_timeout: float | None = None,
		on_progress: EventProgressCallback | None = None,
		on_subscribed: Callable[[], None] | None = None,
	) -> list[EventMessage]:
		"""Wait for matching events, optionally triggering work after subscription is confirmed."""
		self.event_types = {type}
		self.event_data_any = data_any or []
		self.event_data_all = list(data_all or [])
		self.event_start_data = start_data or []
		self._on_progress = on_progress
		self._waiting_for_event = True
		logger.notice("Waiting for event of type %r to occur", self.event_types)
		logger.info("Listening until any of %s is found or all of %s is found", self.event_data_any, self.event_data_all)
		try:
			with self.connection():
				self.subscribe_to_channel([f"event:{evt}" for evt in self.event_types])
				if on_subscribed:
					on_subscribed()
				if self.event_start_data and not self.event_started_event.wait(start_timeout):
					raise TimeoutError(f"Timed out after waiting {start_timeout:0.1f} seconds for the start event")
				if not self.event_found_event.wait(timeout):
					raise TimeoutError(f"Timed out after waiting {timeout:0.1f} seconds for events")
				return self.result
		finally:
			self._waiting_for_event = False
			self._on_progress = None
			self.result = []
			self.event_started_event.clear()
			self.event_found_event.clear()


def wait_for_product_installations(
	connection: EventMessagebusConnection,
	clients: Collection[str],
	products: Collection[str],
	installation_status: str = "installed",
	timeout: float | None = None,
	start_timeout: float = DEFAULT_START_TIMEOUT,
	on_subscribed: Callable[[], None] | None = None,
) -> None:
	"""Report installation progress and require success for every client/product pair."""
	data_any = [
		{"clientId": client, "productId": product, "installationStatus": "unknown", "actionResult": "failed"}
		for client in sorted(set(clients))
		for product in sorted(set(products))
	]
	data_all = [
		{
			"clientId": entry["clientId"],
			"productId": entry["productId"],
			"installationStatus": installation_status,
			"actionResult": "successful",
		}
		for entry in data_any
	]
	start_data = [{"clientId": client, "installationStatus": "unknown"} for client in sorted(set(clients))]

	def report_progress(message: EventMessage, phase: Literal["start", "result"]) -> None:
		"""Print a start or result update for the matching installation."""
		status = "started" if phase == "start" else "failed" if message.data["actionResult"] == "failed" else "completed successfully"
		console_print(
			f"Installation {status} for {message.data['productId']} on {message.data['clientId']}.", file=sys.stdout, markup=False
		)

	try:
		result = connection.wait_for_event(
			type="productOnClient_updated",
			data_any=data_any,
			data_all=data_all,
			timeout=timeout,
			start_data=start_data,
			start_timeout=start_timeout,
			on_progress=report_progress,
			on_subscribed=on_subscribed,
		)
	except TimeoutError as err:
		msg = f"Waiting for installation events failed: {err}"
		logger.error(msg)
		raise RuntimeError(msg) from None

	for entry in result:
		write_output(entry.data, default_output_format=OutputFormat.PRETTY_JSON)
	if result[0].data.get("installationStatus") == "unknown":
		logger.error("Installation failed")
		raise RuntimeError("Installation failed")


class JSONRPCMessagebusConnection(MessagebusConnection):
	def __init__(self) -> None:
		MessagebusConnection.__init__(self)
		self.jsonrpc_response_events: dict[str | int, Event] = {}
		self.jsonrpc_responses: dict[str | int, Any] = {}

	def _on_jsonrpc_response(self, message: JSONRPCResponseMessage) -> None:
		logger.notice("Received jsonrpc response message")
		self.jsonrpc_responses[message.rpc_id] = {"error": message.error} if message.error else message.result
		self.jsonrpc_response_events[message.rpc_id].set()

	def jsonrpc(self, channels: list[str], method: str, params: tuple | None = None, timeout: float = JSONRPC_TIMEOUT) -> dict[str, Any]:
		results: dict[str, Any] = {}
		rpc_ids: dict[str, str | int] = {}
		for channel in channels:
			message = JSONRPCRequestMessage(
				method=method,
				params=params or (),
				api_version="2.0",
				sender=CONNECTION_USER_CHANNEL,
				channel=channel,
			)
			self.jsonrpc_response_events[message.rpc_id] = Event()
			rpc_ids[channel] = message.rpc_id
			self.send_message(message)
		logger.notice("Sent jsonrpc-request, awaiting response...")
		for channel, rpc_id in rpc_ids.items():
			if not self.jsonrpc_response_events[rpc_id].wait(timeout):
				results[channel] = TimeoutError("Timed out waiting for jsonrpc response.")
			elif not self.jsonrpc_responses[rpc_id]:
				results[channel] = ConnectionError("Failed to receive jsonrpc response.")
			else:
				results[channel] = self.jsonrpc_responses[rpc_id]
			if rpc_id in self.jsonrpc_responses:
				del self.jsonrpc_responses[rpc_id]
			if rpc_id in self.jsonrpc_response_events:
				del self.jsonrpc_response_events[rpc_id]
		return results


@dataclass
class MessagebusProcess:
	process_id: str
	write_function: Callable
	send_message: Callable
	start_request: ProcessStartRequestMessage
	start_request_time: float = 0.0
	start_event: ProcessStartEventMessage | None = None
	start_event_time: float = 0.0
	stop_event: ProcessStopEventMessage | None = None
	stop_time: float = 0.0
	error: ProcessErrorMessage | str | None = None
	prefix_color: Color | None = None
	last_data_created = 0
	stderr_buffer: bytearray = field(default_factory=bytearray)
	stdout_buffer: bytearray = field(default_factory=bytearray)
	stdin_data: bytearray = field(default_factory=bytearray)
	max_buffer_size: int = 100_000
	process_lock: Lock = field(default_factory=Lock)

	@property
	def locale_encoding(self) -> str:
		if self.start_event and self.start_event.locale_encoding:
			return self.start_event.locale_encoding
		return "utf-8"

	@property
	def host_name(self) -> str | None:
		if self.start_request:
			return self.start_request.channel.removeprefix("host:")
		return None

	def on_start_event(self, start_event: ProcessStartEventMessage) -> None:
		with self.process_lock:
			self.start_event = start_event
			self.start_event_time = time.time()
			if not self.stdin_data:
				return

			pos = 0
			chunk_size = 32768
			while pos < len(self.stdin_data):
				self.send_message(
					ProcessDataWriteMessage(
						process_id=self.process_id,
						sender=CONNECTION_USER_CHANNEL,
						channel=self.start_request.channel,
						stdin=bytes(self.stdin_data[pos : pos + chunk_size]),
					)
				)
				pos += chunk_size
			self.send_message(
				ProcessDataWriteMessage(
					process_id=self.process_id,
					sender=CONNECTION_USER_CHANNEL,
					channel=self.start_request.channel,
					stdin=b"",
				)
			)

	def on_stop_event(self, stop_event: ProcessStopEventMessage) -> None:
		with self.process_lock:
			self.stop_event = stop_event
			self.stop_time = time.time()
			self._write_all_out()

	def on_error(self, error: ProcessErrorMessage | str) -> None:
		with self.process_lock:
			if self.error:
				# Only the first error is relevant, subsequent errors are ignored
				return
			self.error = error
			self.stop_time = time.time()
			self._write_all_out()
			error_str = str(error.error.message) if isinstance(error, ProcessErrorMessage) else error
			self.write_function(
				data=(error_str + "\n").encode(self.locale_encoding),
				stream="stderr",
				data_encoding=self.locale_encoding,
				host_name=self.host_name,
				prefix_color=self.prefix_color,
				is_error=True,
			)

	def on_data_read(self, message: ProcessDataReadMessage) -> None:
		if message.created < self.last_data_created:
			raise ValueError("Received ProcessDataReadMessage with older timestamp than previous ProcessDataReadMessage.")
		self.last_data_created = message.created

		with self.process_lock:
			for buffer, data, stream in (
				(self.stdout_buffer, message.stdout, "stdout"),
				(self.stderr_buffer, message.stderr, "stderr"),
			):
				buffer.extend(data)
				idx = buffer.rfind(b"\n")
				if idx == -1 and len(buffer) > self.max_buffer_size:
					idx = self.max_buffer_size
				if idx != -1:
					self.write_function(
						data=buffer[: idx + 1],
						stream=stream,
						data_encoding=self.locale_encoding,
						host_name=self.host_name,
						prefix_color=self.prefix_color,
					)
					if buffer == self.stdout_buffer:
						self.stdout_buffer = buffer[idx + 1 :]
					else:
						self.stderr_buffer = buffer[idx + 1 :]

	def _write_all_out(self) -> None:
		for buffer in self.stdout_buffer, self.stderr_buffer:
			if len(buffer):
				self.write_function(
					data=buffer,
					stream="stdout" if buffer == self.stdout_buffer else "stderr",
					data_encoding=self.locale_encoding,
					host_name=self.host_name,
					prefix_color=self.prefix_color,
				)
				if buffer == self.stdout_buffer:
					self.stdout_buffer = bytearray()
				else:
					self.stderr_buffer = bytearray()


class ProcessMessagebusConnection(MessagebusConnection):
	def __init__(self) -> None:
		self.out_lock = Lock()
		self.show_host_names = False
		self.max_host_name_length = 0
		self.data_encoding = "auto"
		self.output_encoding = "cp437" if is_windows() else "utf-8"
		self.processes: dict[str, MessagebusProcess] = {}
		self.color_position = 0
		MessagebusConnection.__init__(self)

	def _on_process_data_read(self, message: ProcessDataReadMessage) -> None:
		logger.debug("Received process data read message")
		self.processes[message.process_id].on_data_read(message)

	def _on_process_stop_event(self, message: ProcessStopEventMessage) -> None:
		logger.debug("Received process stop event message")
		self.processes[message.process_id].on_stop_event(message)

	def _on_process_start_event(self, message: ProcessStartEventMessage) -> None:
		logger.debug("Received process start event message")
		self.processes[message.process_id].on_start_event(message)

	def _on_process_error(self, message: ProcessErrorMessage) -> None:
		logger.debug("Received process error message")
		self.processes[message.process_id].on_error(message)

	def get_host_name(self, process_id: str) -> str | None:
		if process := self.processes.get(process_id):
			return process.host_name
		return None

	def write_out(
		self,
		*,
		data: bytes,
		stream: Literal["stdout", "stderr"],
		data_encoding: str | None,
		host_name: str | None = None,
		prefix_color: Color | None = None,
		is_error: bool = False,
	) -> None:
		if not data:
			return

		if self.data_encoding == "raw":
			use_encoding = None
		elif self.data_encoding == "auto":
			use_encoding = data_encoding or "utf-8"
		else:
			use_encoding = self.data_encoding

		write = sys.stdout.buffer.write if stream == "stdout" else sys.stderr.buffer.write
		flush = sys.stdout.flush if stream == "stdout" else sys.stderr.flush

		with self.out_lock:
			if self.show_host_names and host_name:
				host_name = host_name.ljust(self.max_host_name_length)
				line_prefix = f"{host_name} | "
				if prefix_color:
					ansi = ";".join(prefix_color.get_ansi_codes(foreground=True))
					line_prefix = f"\x1b[1;{ansi};22m{line_prefix}\x1b[0m"
				b_line_prefix = line_prefix.encode(use_encoding or self.output_encoding)

				lines = data.split(b"\n")
				last_idx = len(lines) - 1
				data = b""
				for idx, line in enumerate(lines):
					if idx != last_idx:
						data += b_line_prefix
					if is_error and use_encoding:
						line = b"\x1b[1;31;22m" + line + b"\x1b[0m"
					data += line
					if idx != last_idx:
						data += b"\n"
			elif is_error and use_encoding:
				data = b"\x1b[1;31;22m" + data + b"\x1b[0m"

			if use_encoding and use_encoding != self.output_encoding:
				data = data.decode(use_encoding).encode(self.output_encoding)

			write(data)
			flush()

	def execute_processes(
		self,
		*,
		channels: list[str],
		command: tuple[str, ...],
		shell: bool = False,
		concurrent: int = 100,
		show_host_names: bool = True,
		timeout: float = 0.0,
		encoding: str = "auto",
	) -> int:
		self.show_host_names = show_host_names
		self.data_encoding = encoding
		start_timeout = PROCESS_START_TIMEOUT
		if timeout > 0 and timeout < start_timeout:
			start_timeout = timeout

		self.processes = {}

		uniq_channels = list(set(channels))
		if len(uniq_channels) != len(channels):
			raise RuntimeError("Duplicate channels in list of channels.")

		stdin_data = bytearray(read_input_raw_bin())

		color = config.color
		for channel in channels:
			prefix_color = Color.parse(COLORS[self.color_position]) if color else None
			self.color_position += 1
			if self.color_position >= len(COLORS):
				self.color_position = 0
			message = ProcessStartRequestMessage(
				command=command,
				sender=CONNECTION_USER_CHANNEL,
				channel=channel,
				shell=shell,
			)
			self.processes[message.process_id] = MessagebusProcess(
				process_id=message.process_id,
				write_function=self.write_out,
				send_message=self.send_message,
				start_request=message,
				prefix_color=prefix_color,
				stdin_data=stdin_data,
			)
			self.max_host_name_length = max(
				self.max_host_name_length,
				len(self.get_host_name(message.process_id) or ""),
			)

		while True:
			num_running_processes = 0
			waiting_processes: list[MessagebusProcess] = []
			for process in self.processes.values():
				if process.stop_time:
					# Process completed or failed
					continue

				if process.start_event_time:
					# Start event received, but no stop event yet
					wait_time = time.time() - process.start_event_time
					if timeout <= 0 or wait_time < timeout:
						num_running_processes += 1
						continue

					logger.warning(
						"Timeout reached after %0.2f seconds while waiting for process to end on %r",
						wait_time,
						process.host_name,
					)
					process.on_error("Process timeout")
					self.send_message(
						ProcessStopRequestMessage(
							process_id=process.process_id,
							sender=CONNECTION_USER_CHANNEL,
							channel=process.start_request.channel,
						)
					)
					continue

				if process.start_request_time:
					# Start request was sent, but no start event received yet
					wait_time = time.time() - process.start_request_time
					if wait_time < start_timeout:
						num_running_processes += 1
						continue

					logger.warning(
						"Timeout reached after %0.2f seconds while waiting for process to start on %r",
						wait_time,
						process.host_name,
					)
					process.on_error("Failed to start process")

				elif not process.start_request_time:
					# Start request not sent yet
					waiting_processes.append(process)

			if not num_running_processes and not waiting_processes:
				break

			start_new_processes = min(len(waiting_processes), max(0, concurrent - num_running_processes))
			for idx in range(start_new_processes):
				if waiting_processes[idx].start_request_time:
					raise RuntimeError("Start request already sent")
				logger.debug("Sending process start request")
				waiting_processes[idx].start_request_time = time.time()
				self.send_message(waiting_processes[idx].start_request)

			time.sleep(0.5)

		exit_code = 0
		errors = []
		for process in self.processes.values():
			if exit_code == 0 and process.stop_event and process.stop_event.exit_code != 0:
				exit_code = process.stop_event.exit_code
			if process.error:
				errors.append(process.error)
		if exit_code == 0 and errors:
			exit_code = 1
		return exit_code


class TerminalMessagebusConnection(MessagebusConnection):
	def __init__(self, terminal_id: str | None = None, shell: str | None = None) -> None:
		MessagebusConnection.__init__(self)
		self.terminal_id = terminal_id or str(uuid4())
		self.shell: str | None = shell
		self._should_close = Event()
		self._terminal_write_channel: str | None = None
		self._terminal_read_channel: str | None = None
		self._terminal_open_event = Event()
		self._terminal_error: Exception | None = None
		self._ctrl_c_times: list[float] = []
		self._application_mode = False
		self._is_windows = is_windows()

	def _on_terminal_open_event(self, message: TerminalOpenEventMessage) -> None:
		if message.terminal_id != self.terminal_id:
			logger.error("Received message for invalid terminal id: %s", message.to_dict())
			return
		self._terminal_write_channel = message.back_channel
		self._terminal_open_event.set()

	def _on_terminal_data_read(self, message: TerminalDataReadMessage) -> None:
		if message.terminal_id != self.terminal_id:
			logger.error("Received message for invalid terminal id: %s", message.to_dict())
			return

		if self._is_windows:
			chars = list(message.data)
			for idx, char in enumerate(chars):
				if char == 27 and chars[idx + 1] == 91 and chars[idx + 2] == 63 and chars[idx + 3] == 49:
					# ESC[?1
					if chars[idx + 4] == 104:
						if not self._application_mode:
							logger.debug("Enter application mode")
							self._application_mode = True
					else:
						if self._application_mode:
							logger.debug("Exit application mode")
							self._application_mode = False
			sys.stdout.buffer.write(message.data)
			sys.stdout.flush()
		else:
			sys.stdout.buffer.write(message.data)
			sys.stdout.flush()

	def _on_terminal_error(self, message: TerminalErrorMessage) -> None:
		if message.terminal_id != self.terminal_id:
			logger.error("Received message for invalid terminal id: %s", message.to_dict())
			return
		error = f"Received terminal error: {message.error.message}"
		logger.error(error)
		self._terminal_error = RuntimeError(message.error.message)
		self.initial_subscription_event.set()
		self._terminal_open_event.set()

	def _on_general_error(self, message: GeneralErrorMessage) -> None:
		error = f"Received general error: {message.error.message}"
		logger.error(error)
		self._terminal_error = RuntimeError(message.error.message)
		self.initial_subscription_event.set()
		self._terminal_open_event.set()

	def _on_terminal_close_event(self, message: TerminalCloseEventMessage) -> None:
		if message.terminal_id != self.terminal_id:
			logger.error("Received message for invalid terminal id: %s", message.to_dict())
			return
		logger.notice("Received terminal close event - shutting down")
		self.close("Terminal closed by remote")

	def _on_resize(self, signum: int = 0, frame: FrameType | None = None) -> None:
		assert self._terminal_write_channel
		size = shutil.get_terminal_size()
		message = TerminalResizeRequestMessage(
			sender=CONNECTION_USER_CHANNEL,
			channel=self._terminal_write_channel,
			terminal_id=self.terminal_id,
			rows=size.lines,
			cols=size.columns,
		)
		logger.notice("Requesting to resize terminal with id %s (rows=%d, cols=%d)", self.terminal_id, size.lines, size.columns)
		self.send_message(message)

	def open_terminal(self, channel: str) -> None:
		self._terminal_read_channel = f"session:{self.terminal_id}"
		self.subscribe_to_channel(self._terminal_read_channel)
		size = shutil.get_terminal_size()
		message = TerminalOpenRequestMessage(
			sender=CONNECTION_USER_CHANNEL,
			channel=channel,
			terminal_id=self.terminal_id,
			back_channel=self._terminal_read_channel,
			rows=size.lines,
			cols=size.columns,
			shell=self.shell,
		)
		logger.notice("Requesting to open terminal with id %s", self.terminal_id)
		self.send_message(message)

		if (not self._terminal_open_event.wait(CHANNEL_SUB_TIMEOUT) or self._terminal_write_channel is None) and not self._terminal_error:
			self._terminal_error = ConnectionError("Timed out waiting for terminal to open")
		self._terminal_open_event.clear()  # Prepare for catching the next terminal_open_event

	def close(self, message: str) -> None:
		self._should_close.set()
		sys.stdout.write(f"\r\n> {message} <\r\n")

	def run_terminal(self, target: str) -> None:
		target = target.lower()

		self.service_client.connect()
		connected_host_ids = self.service_client.host_getMessagebusConnectedIds()  # ty: ignore[missing-attribute]
		depots = self.service_client.host_getObjects(attributes=["id", "type"], type="OpsiDepotserver")  # ty: ignore[missing-attribute]
		configserver_id = next(depot.id for depot in depots if depot.getType() == "OpsiConfigserver")
		depotserver_ids = [depot.id for depot in depots]

		logger.debug("Connected host IDs: %s", connected_host_ids)
		logger.debug("Configserver ID: %s", configserver_id)
		logger.debug("Depotserver IDs: %s", depotserver_ids)

		host_id = to_host_id(configserver_id if target == "configserver" else target)
		if host_id != configserver_id and host_id not in connected_host_ids:
			raise ConnectionError(f"Host {host_id} is currently not connected to messagebus")

		if host_id in depotserver_ids:
			channel = f"service:depot:{host_id}:terminal"
		else:
			channel = f"host:{host_id}"

		if not self._is_windows:
			flags = fcntl.fcntl(sys.stdin, fcntl.F_GETFL)
			fcntl.fcntl(sys.stdin, fcntl.F_SETFL, flags | os.O_NONBLOCK)
			selector = selectors.DefaultSelector()
			selector.register(sys.stdin, selectors.EVENT_READ)

			signal(SIGWINCH, self._on_resize)

		with self.connection():
			self.open_terminal(channel)
			if self._terminal_error:
				raise self._terminal_error
			if self._should_close.is_set():
				return
			assert self._terminal_write_channel
			logger.notice("Return to local shell with 'exit' or 'Ctrl+D'")
			with raw_terminal():
				if self._is_windows:
					con_buf_in = win32console.GetStdHandle(-10)  # STD_INPUT_HANDLE /  CONIN$

				while not self._should_close.is_set():
					if self._terminal_error:
						raise self._terminal_error
					data = b""
					if self._is_windows:
						if con_buf_in.GetNumberOfConsoleInputEvents() == 0:
							time.sleep(0.005)
							continue
						for event in con_buf_in.ReadConsoleInput(1024):
							# https://timgolden.me.uk/pywin32-docs/PyINPUT_RECORD.html
							if event.EventType == 1:  # KEY_EVENT
								if event.KeyDown:
									# https://www.gnu.org/software/screen/manual/html_node/Input-Translation.html
									mchr = b"O" if self._application_mode else b"["
									if event.VirtualScanCode == 72:  # Cursor up
										data += b"\033" + mchr + b"A"
									elif event.VirtualScanCode == 80:  # Cursor down
										data += b"\033" + mchr + b"B"
									elif event.VirtualScanCode == 77:  # Cursor right
										data += b"\033" + mchr + b"C"
									elif event.VirtualScanCode == 75:  # Cursor left
										data += b"\033" + mchr + b"D"
									elif event.VirtualScanCode == 71:  # Pos 1
										data += b"\033[H"
									elif event.VirtualScanCode == 79:  # End
										data += b"\033[F"
									elif event.VirtualScanCode == 73:  # Page up
										data += b"\033[5~"
									elif event.VirtualScanCode == 81:  # Page down
										data += b"\033[6~"
									else:
										data += event.Char.encode("utf-8")
							elif event.EventType == 4:  # WINDOW_BUFFER_SIZE_EVENT
								self._on_resize()
						if not data:
							continue
					else:
						if not selector.select(0.005):
							continue
						data = sys.stdin.buffer.read()

					if not data:
						self._should_close.set()
						break

					if data == b"\x03":  # Ctrl+C
						now = time.time()
						self._ctrl_c_times = [t for t in self._ctrl_c_times if t > now - 1]
						self._ctrl_c_times.append(now)
						if len(self._ctrl_c_times) > 3:
							logger.notice("Ctrl+C was pressed 3 times in a second - closing terminal")
							self._should_close.set()
							break

					message = TerminalDataWriteMessage(
						sender=CONNECTION_USER_CHANNEL,
						channel=self._terminal_write_channel,
						terminal_id=self.terminal_id,
						data=data,
					)
					self.send_message(message)


class FileTransferMessagebusConnection(MessagebusConnection):
	log_pattern = re.compile(r"^\[(\d+)\]\s+")
	chunk_size: int = 1000
	current_color: str = "white"

	def __init__(self, host_id: str, log_type: str, log_level: int = 6, live: bool = False, follow: bool = False) -> None:
		super().__init__()
		self.host_id = host_id
		self.log_type = log_type
		self.log_level = log_level
		self._current_log_level = self.log_level
		self.live = live
		self.follow = follow
		self.file_id: str = str(uuid4())
		self._download_complete_event = asyncio.Event()
		self._error: Exception | None = None
		self._buffer: list[str] = []
		self.channel = self._get_channel()
		self._lock = Lock()

	def _get_configserver_id(self) -> str:
		depots = self.service_client.host_getObjects(attributes=[], type="OpsiConfigserver")  # ty: ignore[missing-attribute]
		return depots[0].id

	def _get_channel(self) -> str:
		connected_host_ids = self.service_client.host_getMessagebusConnectedIds()  # ty: ignore[missing-attribute]
		configserver_id = self._get_configserver_id()
		host_id = to_host_id(self.host_id)

		if host_id != configserver_id and host_id not in connected_host_ids:
			raise ConnectionError(f"Host {host_id} is currently not connected to messagebus")

		if self.log_type in ("opsiclientd", "opsi-script"):
			if self.live:
				return f"host:{host_id}"
			return f"service:depot:{configserver_id}:filetransfer"
		return f"service:depot:{host_id}:filetransfer"

	def send_file_download_request(self, path: str) -> None:
		message = FileDownloadRequestMessage(
			file_id=self.file_id,
			path=path,
			sender=CONNECTION_USER_CHANNEL,
			channel=self.channel,
			chunk_size=self.chunk_size,
			follow=self.follow,
		)
		self.send_message(message)

	def _on_file_download_response(self, message: FileDownloadInformationMessage) -> None:
		logger.debug(f"File download started: {message}")

	def _process_line(self, line: str) -> None:
		match = self.log_pattern.match(line)
		if match:
			log_level = match.group(1)
			self._current_log_level = int(log_level)
			if self._current_log_level <= self.log_level:
				self.current_color = LOG_COLORS.get(log_level, "white")
				console_print(Text(line, style=self.current_color), output_type=OutputType.DATA)
		else:
			if self._current_log_level <= self.log_level:
				console_print(Text(line, style=self.current_color), output_type=OutputType.DATA)

	def _on_file_chunk(self, message: FileChunkMessage) -> None:
		with self._lock:
			if self._error:
				return

			self._buffer.append(message.data.decode("utf-8"))
			buffer_str = "".join(self._buffer)

			if "\n" in buffer_str:
				lines = buffer_str.split("\n")
				self._buffer = [lines.pop()]
				for line in lines:
					self._process_line(line)

			if message.last and not self.follow:
				if self._buffer:
					self._process_line("".join(self._buffer))
					self._buffer = []
				logger.info("File download completed")
				self._download_complete_event.set()

	def _on_file_transfer_error(self, message: FileTransferErrorMessage) -> None:
		with self._lock:
			self._error = RuntimeError(message.error.message)
			self._download_complete_event.set()

	async def view_file(self, file_path: str) -> None:
		with self.connection():
			self.send_file_download_request(file_path)
			try:
				if self.follow:
					await self._download_complete_event.wait()
				else:
					await asyncio.wait_for(self._download_complete_event.wait(), timeout=5)
				if self._error:
					logger.error(f"Error: {self._error!s}")
					raise self._error
			except TimeoutError:
				logger.info("Download complete event timed out")
				self.abort_file_download()
			finally:
				self.cleanup()

	def abort_file_download(self) -> None:
		with self._lock:
			if self.file_id:
				message = FileDownloadAbortRequestMessage(sender=CONNECTION_USER_CHANNEL, channel=self.channel, file_id=self.file_id)
				self.send_message(message)
				logger.info(f"File download aborted for file_id: {self.file_id}")
				self._download_complete_event.set()

	def cleanup(self) -> None:
		with self._lock:
			self.file_id = str(uuid4())
			self._download_complete_event.clear()
			self._error = None
			self._buffer.clear()
			logger.info("Resources cleaned up")
