# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli basic command line interface for opsi

backup plugin
"""

import configparser
import socket
from datetime import datetime
from pathlib import Path
from typing import Literal, cast

import rich_click as click
from opsi.logging import get_logger

from opsicli.cli_helpers import OPSICLIGroup
from opsicli.config import config
from opsicli.decorators import dry_run_capable
from opsicli.io import OutputType, console_print, get_progress, prompt, write_output
from opsicli.plugin import OPSICLIPlugin

from .backup_writer import OBJECT_CLASS_ATTRIBUTES, build_backup_data, write_backup_file
from .legacy_reader import LegacyFileBackendReader
from .metadata import COMMAND_METADATA

__version__ = "0.1.0"
__description__ = "This command can be used to create opsi backups"

DEFAULT_BASE_DIR = Path("/var/lib/opsi/config")
DEFAULT_HOST_KEY_FILE = Path("/etc/opsi/pckeys")
OPSI_CONF = Path("/etc/opsi/opsi.conf")

logger = get_logger("opsicli")


def parse_backup_filename(backup_file: Path) -> tuple[Literal["msgpack", "json"], Literal["lz4", "gz"] | None, bool]:
	"""Determine encoding, compression and encryption from the file extension, like `opsiconfd backup` does."""
	suffixes = [suffix.strip(".") for suffix in backup_file.suffixes[-3:]]

	encrypted = bool(suffixes) and suffixes[-1] == "aes"
	if encrypted:
		suffixes.pop()

	compression = None
	if suffixes and suffixes[-1] in ("lz4", "gz"):
		compression = suffixes.pop()
	elif suffixes and suffixes[-1] not in ("msgpack", "json"):
		raise click.UsageError(f"Invalid compression {suffixes[-1]!r}, valid compressions are 'lz4' and 'gz'.")

	encoding = suffixes.pop() if suffixes else ""
	if encoding not in ("msgpack", "json"):
		raise click.UsageError(f"Invalid encoding {encoding!r}, valid encodings are 'msgpack' and 'json'.")
	return encoding, cast(Literal["lz4", "gz"] | None, compression), encrypted


def get_opsi_conf_host_id(opsi_conf: Path = OPSI_CONF) -> str | None:
	"""Return the host id configured in opsi.conf if available."""
	if not opsi_conf.is_file():
		return None
	parser = configparser.RawConfigParser(interpolation=None, strict=False)
	try:
		parser.read(opsi_conf, encoding="utf-8")
	except configparser.Error as err:
		logger.warning("Failed to read %s: %s", opsi_conf, err)
		return None
	return parser.get("host", "id", fallback=None)


def resolve_config_server_id(depot_ids: list[str], explicit_id: str | None = None) -> str:
	"""
	Find the legacy depot which becomes the config server.
	Without an explicit ID the host id from opsi.conf and the FQDN are tried, a single depot is used as fallback.
	"""
	if explicit_id:
		explicit_id = explicit_id.strip().lower()
		if explicit_id not in depot_ids:
			raise click.UsageError(f"Config server {explicit_id!r} not found in legacy file backend. Depots found: {', '.join(depot_ids)}")
		return explicit_id

	for get_candidate in (get_opsi_conf_host_id, socket.getfqdn):
		candidate = (get_candidate() or "").strip().lower()
		if candidate in depot_ids:
			return candidate
	if len(depot_ids) == 1:
		return depot_ids[0]
	raise click.UsageError(
		"Cannot determine the config server. "
		f"Depots found in legacy file backend: {', '.join(depot_ids) or 'none'}. Please use --config-server-id."
	)


@click.group(cls=OPSICLIGroup, name="backup", short_help="Create opsi backups")
@click.version_option(__version__, message="opsi-cli plugin backup, version %(version)s")
@click.pass_context
@dry_run_capable
def cli(ctx: click.Context) -> None:
	"""
	opsi-cli backup command.
	This command can be used to create opsi backups.
	"""
	logger.trace("backup command")


@cli.command(name="from-file-backend", short_help="Convert a legacy file backend to an opsiconfd backup")
@click.argument("output", type=click.Path(path_type=Path), required=False)
@click.option(
	"--base-dir",
	help="Data directory of the legacy file backend",
	type=click.Path(file_okay=False, dir_okay=True, path_type=Path),
	default=DEFAULT_BASE_DIR,
	show_default=True,
)
@click.option(
	"--host-key-file",
	help="Legacy host key file",
	type=click.Path(dir_okay=False, path_type=Path),
	default=DEFAULT_HOST_KEY_FILE,
	show_default=True,
)
@click.option("--config-server-id", help="ID of the depot which becomes the config server. Default: host id from opsi.conf, FQDN", type=str)
@click.option(
	"--password",
	help="Encrypt the backup. Without a value the password is requested interactively.",
	is_flag=False,
	flag_value="",
	default=None,
)
@click.option("--overwrite", help="Overwrite an existing backup file", is_flag=True, default=False)
def from_file_backend(
	output: Path | None,
	base_dir: Path,
	host_key_file: Path,
	config_server_id: str | None,
	password: str | None,
	overwrite: bool,
) -> None:
	"""
	Read a legacy file backend (opsi < 4.3) and write its data into an opsiconfd backup file.

	The legacy data is only read. The backup can be restored on an opsi 4.3 server with "opsiconfd restore".
	OUTPUT is the backup file or a directory. The encoding, compression and encryption are
	derived from the file extension, e.g. "legacy.msgpack.lz4.aes" (default: opsiconfd-backup-legacy-<time>.msgpack.lz4).
	"""
	metadata = COMMAND_METADATA.get("backup_from-file-backend")

	if password == "":
		password = str(prompt("Please enter password", password=True))
		if password != str(prompt("Please repeat password", password=True)):
			raise click.UsageError("Passwords do not match.")
		if not password:
			raise click.UsageError("Empty password.")

	def default_filename() -> str:
		now = datetime.now().strftime("%Y%m%d-%H%M%S")
		return f"opsiconfd-backup-legacy-{now}.msgpack.lz4{'.aes' if password else ''}"

	backup_file = output or Path(default_filename())
	if backup_file.is_dir():
		backup_file = backup_file / default_filename()
	backup_file = backup_file.absolute()
	encoding, compression, encrypted = parse_backup_filename(backup_file)
	if encrypted and not password:
		raise click.UsageError("The file extension '.aes' requires --password.")
	if backup_file.exists() and not overwrite:
		raise click.UsageError(f"Backup file '{backup_file}' already exists, use --overwrite to replace.")

	reader = LegacyFileBackendReader(base_dir=base_dir, host_key_file=host_key_file)
	for directory in ("clients", "depots", "products"):
		if not (base_dir / directory).is_dir():
			raise click.ClickException(f"Legacy file backend directory not found: {base_dir / directory}")
	server_id = resolve_config_server_id(reader.depot_ids(), config_server_id)
	reader.config_server_id = server_id
	console_print(f"Using {server_id!r} as config server")

	with get_progress() as progress:
		task = progress.add_task("Reading legacy file backend", total=None)
		legacy_data = reader.read()
		progress.update(task, total=1, completed=1)

		missing_keys = [host.id for host in legacy_data.hosts if not host.to_hash().get("opsiHostKey")]
		if missing_keys:
			console_print(
				f"No host key found for {len(missing_keys)} host(s): {', '.join(missing_keys[:10])}{' ...' if len(missing_keys) > 10 else ''}",
				output_type=OutputType.WARNING_MESSAGE,
			)

		if config.dry_run:
			console_print(f"Backup file '{backup_file}' would be created.", output_type=OutputType.WARNING_MESSAGE)
		else:
			task = progress.add_task(f"Writing backup file {backup_file.name}", total=None)
			write_backup_file(
				backup_file,
				build_backup_data(legacy_data, server_id),
				encoding=encoding,
				compression=compression,
				password=password,
				overwrite=overwrite,
			)
			progress.update(task, total=1, completed=1)

	if not config.dry_run:
		console_print(f"Backup file '{backup_file}' successfully created.")
	counts = legacy_data.counts()
	write_output(
		data=[{"object_class": obj_class, "count": counts[attribute]} for attribute, obj_class in OBJECT_CLASS_ATTRIBUTES.items()],
		metadata=metadata,
	)


class BackupPlugin(OPSICLIPlugin):
	name: str = "Backup"
	description: str = __description__
	version: str = __version__
	cli = cli
	flags: list[str]

	def __init__(self, path: Path) -> None:
		super().__init__(path)
		self.flags = []
