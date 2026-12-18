# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli basic command line interface for opsi

client-action plugin
"""

from __future__ import annotations

import math
import sys
from pathlib import Path

import rich_click as click
from click.core import ParameterSource
from opsi.exception import OpsiError
from opsi.logging import get_logger

from opsicli.cli_helpers import OPSICLIGroup
from opsicli.config import config
from opsicli.decorators import dry_run_capable
from opsicli.io import deprecation_warning
from opsicli.messagebus import DEFAULT_START_TIMEOUT, EventMessagebusConnection, wait_for_product_installations
from opsicli.plugin import OPSICLIPlugin

from .client_action_worker import ClientActionArgs
from .execute_worker import ExecuteWorker
from .host_control_worker import HostControlWorker
from .set_action_request_worker import SetActionRequestArgs, SetActionRequestWorker

__version__ = "0.5.1"
__description__ = "This command can be used to manage opsi client actions."

logger = get_logger("opsicli")


@click.group(cls=OPSICLIGroup, name="client-action", short_help="Manage client actions")
@click.version_option(__version__, message="opsi-cli plugin client-action, version %(version)s")
@click.pass_context
@click.option("--clients", help="list of client IDs (see --input-separator) or 'all' for all clients.")
@click.option("--client-groups", help="list of client groups (see --input-separator).")
@click.option("--clients-from-depots", help="Select clients from specified depots (see --input-separator).")
@click.option("--exclude-clients", help="list of client IDs to exclude (see --input-separator).")
@click.option("--exclude-client-groups", help="list of client groups to exclude (see --input-separator).")
@click.option(
	"--where-action-request",
	help="Limit to clients with specified actionRequests set for any product (see --input-separator).",
)
@click.option(
	"--only-online",
	help="Limit to clients connected to the messagebus.",
	is_flag=True,
	default=False,
)
@click.option("--ip-addresses", help="list of IP addresses or networks (see --input-separator).")
@click.option(
	"--exclude-ip-addresses",
	help="list of IP addresses or networks to exclude (see --input-separator).",
)
@dry_run_capable
def cli(ctx: click.Context, **kwargs: str | bool | None) -> None:
	"""
	Manage opsi client actions.
	"""
	logger.trace("client-action command group")
	ctx.obj = ClientActionArgs(**kwargs)  # ty: ignore[invalid-argument-type]


@cli.command(name="set-action-request", short_help="Set action requests for opsi clients")
@click.pass_context
@click.option(
	"--where-failed",
	help="Set this to add actionRequests where the selected products failed.",
	is_flag=True,
	default=False,
)
@click.option(
	"--where-outdated",
	help="Set this to add actionRequests where the selected products are outdated.",
	is_flag=True,
	default=False,
)
@click.option(
	"--where-installed",
	help="Set this to add actionRequests where the selected products are installed.",
	is_flag=True,
	default=False,
)
@click.option(
	"--where-unknown",
	help="Set this to add actionRequests where the selected products are unknown.",
	is_flag=True,
	default=False,
)
@click.option(
	"--where-not-installed",
	help="Set this to add actionRequests where the selected products are uninstalled, unknown or blank.",
	is_flag=True,
	default=False,
)
@click.option(
	"--uninstall-where-only-uninstall",
	help="If this is set, any installed package which only has an uninstall script will be set to uninstall.",
	is_flag=True,
	default=False,
)
@click.option(
	"--exclude-products",
	help="Do not set actionRequests for these products (see --input-separator).",
)
@click.option(
	"--products",
	help="Set actionRequests for these products (see --input-separator).",
)
@click.option(
	"--product-groups",
	help="Set actionRequests for the products of these product groups (see --input-separator).",
)
@click.option(
	"--exclude-product-groups",
	help="Do not set actionRequests for these product groups (see --input-separator).",
)
@click.option(
	"--include-netboot",
	help="Include netboot products.",
	is_flag=True,
	default=False,
)
@click.option(
	"--request-type",
	help="Deprecated, please use `--set-action-request`.",
	show_default=False,
	default=None,
	hidden=True,
)
@click.option(
	"--set-action-request",
	help="The action request to set.",
	show_default=True,
	default="setup",
)
@click.option(
	"--set-action-progress",
	help="The action progress to set.",
	show_default=True,
	default=None,
)
@click.option(
	"--set-action-result",
	help="The action result to set.",
	show_default=True,
	default=None,
)
@click.option(
	"--set-installation-status",
	help="The action progress to set.",
	show_default=True,
	default=None,
)
@click.option(
	"--setup-on-action",
	help="If an actionRequest has been set for a client, also set these products to setup (see --input-separator).",
)
@click.option(
	"--process",
	help="Process the action requests immediately.",
	is_flag=True,
	default=False,
)
@click.option(
	"--process-visibility",
	type=click.Choice(["visible", "hidden"], case_sensitive=False),
	help="The visibility of action processing on the client. Client default, if not specified.",
	default=None,
)
@dry_run_capable
def set_action_request(ctx: click.Context, **kwargs: str | bool) -> None:
	"""
	Set action requests for OPSI clients with dependencies.
	"""
	worker = SetActionRequestWorker(ctx.obj)

	request_type = kwargs.pop("request_type", None)
	if request_type:
		deprecation_warning("The `--request-type` option is deprecated, please use `--set-action-request` instead.\n")
		kwargs["set_action_request"] = request_type

	worker.set_action_request(SetActionRequestArgs(**kwargs))  # ty: ignore[invalid-argument-type]


@cli.command(name="trigger-event", short_help="Trigger an event for selected clients")
@click.pass_context
@click.argument("products", nargs=-1)
@click.option(
	"--event",
	help="The type of event to trigger",
	show_default=True,
	default="on_demand",
)
@click.option(
	"--wakeup",
	help="Wakeup clients if not online (instead of event trigger)",
	is_flag=True,
	default=False,
)
@click.option(
	"--wakeup-timeout",
	help="Number of seconds to wait for client to wake up (0 = do not wait)",
	type=float,
	default=60.0,
)
@click.option(
	"--wait-for-installation",
	help="Subscribe before triggering, then wait for PRODUCTS to finish on every selected client.",
	is_flag=True,
)
@click.option(
	"--ignore-trigger-errors",
	help="Warn on trigger request errors and keep waiting for installation events. Requires --wait-for-installation.",
	is_flag=True,
)
@click.option(
	"--installation-status",
	help="Status to wait for with --wait-for-installation.",
	type=click.Choice(["installed", "not_installed"]),
	default="installed",
	show_default=True,
)
@click.option(
	"--start-timeout",
	help="Seconds to wait for the first installation to start with --wait-for-installation.",
	type=click.FloatRange(min=0),
	default=DEFAULT_START_TIMEOUT,
	show_default=True,
)
@click.option(
	"--timeout",
	help="Seconds to wait for completion after installation starts with --wait-for-installation.",
	type=click.FloatRange(min=0),
	default=None,
)
@dry_run_capable
def trigger_event(
	ctx: click.Context,
	event: str,
	wakeup: bool,
	wakeup_timeout: float,
	products: tuple[str, ...],
	wait_for_installation: bool,
	ignore_trigger_errors: bool,
	installation_status: str,
	start_timeout: float,
	timeout: float | None,
) -> None:
	"""
	Trigger an event, optionally waiting for PRODUCTS to finish on all selected clients.
	"""
	if wait_for_installation and not products:
		raise click.UsageError("--wait-for-installation requires at least one product.")
	if not wait_for_installation:
		if ignore_trigger_errors:
			raise click.UsageError("--ignore-trigger-errors requires --wait-for-installation.")
		if products:
			raise click.UsageError("PRODUCTS require --wait-for-installation.")
		if any(
			ctx.get_parameter_source(name) == ParameterSource.COMMANDLINE for name in ("installation_status", "start_timeout", "timeout")
		):
			raise click.UsageError("--installation-status, --start-timeout and --timeout require --wait-for-installation.")
	if not math.isfinite(start_timeout) or (timeout is not None and not math.isfinite(timeout)):
		raise click.UsageError("--start-timeout and --timeout must be finite.")

	worker = HostControlWorker(ctx.obj)

	def trigger() -> None:
		"""Trigger once, optionally leaving installation events to determine success."""
		try:
			worker.trigger_event(event, wakeup, wakeup_timeout=wakeup_timeout)
		except (OpsiError, OSError, RuntimeError) as err:
			if not ignore_trigger_errors:
				raise
			logger.warning("Failed to trigger event %r; ignoring trigger error and continuing to wait for installations: %s", event, err)

	if not wait_for_installation or config.dry_run:
		trigger()
		if wait_for_installation:
			logger.notice("Installation wait skipped in dry-run mode")
		return

	wait_for_product_installations(
		EventMessagebusConnection(),
		worker.clients,
		products,
		installation_status=installation_status,
		timeout=timeout,
		start_timeout=start_timeout,
		on_subscribed=trigger,
	)


@cli.command(
	name="execute",
	short_help="Execute a command on selected clients",
	context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.pass_context
@click.argument("command", nargs=-1)
@click.option("--shell", help="Execute command in a shell", is_flag=True, default=False)
@click.option("--host-names/--no-host-names", help="Prepend the host name on output", is_flag=True, default=True)
@click.option(
	"--encoding",
	help=(
		"Encoding to be used for decoding incoming data. "
		"'auto' automatically attempts to find the correct encoding (default). "
		"'raw' does not decode the data at all."
	),
	type=str,
	default="auto",
)
@click.option("--timeout", help="Number of seconds until command should be interrupted (0 = no timeout)", type=float, default=0.0)
@click.option("--concurrent", help="Maximum number of concurrent executions", type=int, default=100)
@click.option(
	"--opsi-script",
	help=(
		"Execute opsi-script on selected clients. "
		"Provide the opsi-script content directly or specify a file path. "
		"No command is needed when using this option. "
		"Use --opsi-script-log-level to filter logs in the execution summary."
	),
	type=str,
)
@click.option(
	"--opsi-script-log-level",
	type=click.IntRange(1, 8),
	default=4,
	help="Specify the log level to filter (1 to 8). Only available with --opsi-script",
	show_default=True,
)
@dry_run_capable
def execute(
	ctx: click.Context,
	command: tuple[str, ...],
	shell: bool,
	host_names: bool,
	encoding: str,
	timeout: float,
	concurrent: int,
	opsi_script: str,
	opsi_script_log_level: int,
) -> None:
	"""
	Executes a command or opsi-script on selected clients.
	"""
	if not command and not opsi_script:
		raise click.UsageError("Missing argument 'COMMAND...' or '--opsi-script' option.")

	if opsi_script:
		try:
			opsi_script.encode("utf-8", errors="strict")
		except UnicodeEncodeError:
			raise ValueError("The opsi-script content is not valid UTF-8")

	worker = ExecuteWorker(ctx.obj)
	exit_code = worker.execute(
		command,
		timeout=timeout,
		shell=shell,
		concurrent=concurrent,
		show_host_names=host_names,
		encoding=encoding,
		opsiscript=opsi_script,
		opsiscript_log_level=opsi_script_log_level,
	)
	sys.exit(exit_code)


@cli.command(
	name="shutdown",
	short_help="Shutdown selected clients",
	context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.pass_context
@dry_run_capable
def shutdown(ctx: click.Context) -> None:
	"""
	opsi-cli client-action shutdown clients
	"""
	HostControlWorker(ctx.obj).shutdown_clients()


@cli.command(
	name="reboot",
	short_help="Reboot selected clients",
	context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.pass_context
@dry_run_capable
def reboot(ctx: click.Context) -> None:
	"""
	opsi-cli client-action reboot clients
	"""
	HostControlWorker(ctx.obj).reboot_clients()


@cli.command(
	name="wakeup",
	short_help="Wake up selected clients",
	context_settings={"ignore_unknown_options": True, "allow_interspersed_args": False},
)
@click.pass_context
@click.option(
	"--wakeup-timeout",
	help="Seconds to wait for clients to wake up (0 = do not wait). Per client when --max-concurrent is set.",
	type=float,
	default=0.0,
)
@click.option(
	"--max-concurrent",
	help=(
		"Maximum clients waiting to connect at once (0 = unlimited). "
		"A slot is freed on connection, failure or timeout. Requires a positive --wakeup-timeout."
	),
	type=click.IntRange(min=0),
	default=0,
	show_default=True,
)
@dry_run_capable
def wakeup(ctx: click.Context, wakeup_timeout: float, max_concurrent: int) -> None:
	"""
	opsi-cli client-action wake up clients
	"""
	if max_concurrent and (not math.isfinite(wakeup_timeout) or wakeup_timeout <= 0):
		raise click.UsageError("--max-concurrent requires a positive, finite --wakeup-timeout")
	HostControlWorker(ctx.obj).wakeup_clients(wakeup_timeout, max_concurrent)


@cli.command(name="process-actions", short_help="Process action requests for selected clients")
@click.pass_context
@click.option("--products", help="Product IDs to process (see --input-separator).")
@click.option("--exclude-products", help="Exclude these products (see --input-separator).")
@click.option("--product-groups", help="Product groups to process (see --input-separator).")
@click.option("--exclude-product-groups", help="Exclude these product groups (see --input-separator).")
@click.option(
	"--process-visibility",
	type=click.Choice(["visible", "hidden"], case_sensitive=False),
	help="The visibility of action processing on the client. Client default, if not specified.",
	default=None,
)
@dry_run_capable
def process_actions(ctx: click.Context, **kwargs: str | bool | None) -> None:
	"""
	Process action requests for selected clients.
	"""
	worker = SetActionRequestWorker(ctx.obj)
	worker.process_actions(SetActionRequestArgs(**kwargs))  # ty: ignore[invalid-argument-type]


# This class keeps track of the plugins meta-information
class ClientActionPlugin(OPSICLIPlugin):
	name: str = "Client Action"
	description: str = __description__
	version: str = __version__
	cli = cli
	flags: list[str]

	def __init__(self, path: Path) -> None:
		super().__init__(path)
		self.flags: list[str] = ["protected"]
