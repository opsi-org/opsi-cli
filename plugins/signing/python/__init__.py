# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli signing plugin (OTW16 package signing)
"""

from pathlib import Path

import rich_click as click
from opsi.logging import get_logger

from opsicli.cli_helpers import OPSICLIGroup
from opsicli.plugin import OPSICLIPlugin

__version__ = "0.2.0"
__description__ = "Request a package-signing certificate and sign opsi packages"

logger = get_logger("opsicli")


@click.group(cls=OPSICLIGroup, name="signing", short_help="Sign opsi packages")
@click.version_option(__version__, message="opsi-cli plugin signing, version %(version)s")
@click.pass_context
def cli(ctx: click.Context) -> None:
	"""
	opsi-cli signing command.
	Manage package-signing certificates and sign/verify opsi packages with them.
	"""
	logger.trace("signing command")


@cli.group(name="cert", short_help="Manage package-signing certificates")
@click.pass_context
def cert_group(ctx: click.Context) -> None:
	"""
	opsi-cli signing cert command.
	"""
	logger.trace("signing cert command")


@cert_group.command(name="request", short_help="Create a key pair and a certificate signing request")
def request_cert() -> None:
	"""
	opsi-cli signing cert request subcommand.
	"""
	raise click.ClickException("Not implemented yet.")


@cert_group.command(name="install", short_help="Check and store an issued signing certificate")
@click.argument("file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def install_cert(file: Path) -> None:
	"""
	opsi-cli signing cert install subcommand.
	"""
	raise click.ClickException("Not implemented yet.")


@cert_group.command(name="issue", short_help="Sign a CSR with the intermediate CA (issuer side)")
@click.argument("csr", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--ca-cert", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path), help="Certificate of the intermediate CA, and any certificates above it, without the root.")
@click.option("--ca-key", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="PKCS#8 PEM file of the intermediate CA. Selects the key source 'file'.")
@click.option("--ca-config", type=click.Path(exists=True, dir_okay=False, path_type=Path), help="signing.toml with [key] source = 'external'. Selects the key source 'external'.")
@click.option("--purpose", type=click.Choice(["package", "repository-metadata"]), default="package", show_default=True, help="Purpose of the certificate.")
@click.option("--days", type=int, default=365, show_default=True, help="Validity in days. Maximum 730.")
@click.option("--out", type=click.Path(dir_okay=False, path_type=Path), help="Chain file: signer certificate first, then the intermediate certificates.")
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation prompt before signing.")
def issue_cert(csr: Path, ca_cert: Path, ca_key: Path | None, ca_config: Path | None, purpose: str, days: int, out: Path | None, yes: bool) -> None:
	"""
	opsi-cli signing cert issue subcommand.
	"""
	raise click.ClickException("Not implemented yet.")


@cert_group.command(name="revoke", short_help="Block a certificate fingerprint")
@click.argument("path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def revoke(path: Path) -> None:
	"""
	opsi-cli signing cert revoke subcommand.
	"""
	raise click.ClickException("Not implemented yet.")


@cli.group(name="package", short_help="Sign and verify opsi packages")
@click.pass_context
def package_group(ctx: click.Context) -> None:
	"""
	opsi-cli signing package command.
	"""
	logger.trace("signing package command")


@package_group.command(name="sign", short_help="Sign one or more opsi packages")
@click.argument("package_paths", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--replace", is_flag=True, default=False, help="Discard all existing signatures first, instead of adding to them.")
def sign_package(package_paths: tuple[Path, ...], replace: bool) -> None:
	"""
	opsi-cli signing package sign subcommand.
	"""
	raise click.ClickException("Not implemented yet.")


@package_group.command(name="unsign", short_help="Remove signatures from one or more opsi packages")
@click.argument("package_paths", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--expired", is_flag=True, default=False, help="Remove entries whose signer certificate is expired.")
@click.option("--signer", multiple=True, help="Remove entries whose signer certificate has this subject (exact match, repeatable).")
@click.option("--fingerprint", multiple=True, help="Remove the entry of the signer certificate with this SHA-256 fingerprint (repeatable).")
@click.option("--all", "all_", is_flag=True, default=False, help="Remove all signature entries.")
@click.option("--dry-run", is_flag=True, default=False, help="List the entries that would be removed, without changing the package.")
def unsign_package(
	package_paths: tuple[Path, ...], expired: bool, signer: tuple[str, ...], fingerprint: tuple[str, ...], all_: bool, dry_run: bool
) -> None:
	"""
	opsi-cli signing package unsign subcommand.
	"""
	raise click.ClickException("Not implemented yet.")


@package_group.command(name="verify", short_help="Verify an opsi package's signature")
@click.argument("package_path", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def verify_package(package_path: Path) -> None:
	"""
	opsi-cli signing package verify subcommand.
	"""
	raise click.ClickException("Not implemented yet.")


class SigningPlugin(OPSICLIPlugin):
	name: str = "signing"
	description: str = __description__
	version: str = __version__
	cli = cli

	def __init__(self, path: Path) -> None:
		super().__init__(path)
