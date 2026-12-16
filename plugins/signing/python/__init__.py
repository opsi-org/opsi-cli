# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli signing plugin (OTW16 package signing)
"""

from __future__ import annotations

import datetime
import getpass
import os
import sys
from collections.abc import Callable, Iterator
from contextlib import suppress
from pathlib import Path
from typing import TYPE_CHECKING, Any

import rich_click as click
from opsi.crypt.signing import (
	SIGNING_TRUST_LOCAL_FILE,
	SIGNING_TRUST_SHIPPED_FILE,
	SigningAlgorithm,
	SigningError,
	describe_signer_certificate,
	get_pending_key_file,
	install_signing_identity,
	load_cert_chain,
	load_signing_identity,
	load_trust_store,
	request_signing_certificate,
	resolve_signing_passphrase,
)
from opsi.crypt.ssl import cert_fingerprint_sha256
from opsi.logging import get_logger
from opsi.opsi.package import (
	OpsiPackage,
	add_signature_to_package,
	create_package_md5_file,
	create_package_zsync_file,
	read_package_signature_file,
	remove_signature_entries,
	sign_package_archive,
	verify_package_archive,
)

if TYPE_CHECKING:
	from cryptography.x509 import Certificate

from opsicli.cli_helpers import OPSICLIGroup
from opsicli.config import config
from opsicli.decorators import dry_run_capable
from opsicli.io import OutputType, console_print
from opsicli.plugin import OPSICLIPlugin

__version__ = "0.2.0"
__description__ = "Request a package-signing certificate and sign OPSI packages"

logger = get_logger("opsicli")


def _candidate_users() -> Iterator[str | None]:
	yield from (os.environ.get(var) for var in ("SUDO_USER", "LOGNAME", "USER"))
	with suppress(OSError):
		yield os.getlogin()
	with suppress(OSError, KeyError):
		yield getpass.getuser()


def _detect_identity() -> tuple[str, bool]:
	"""
	Best-effort guess at the actual person running this, for cert request's default CN.
	Returns (identity, reliable). reliable=False means this fell back to the OPSI service
	account configured in opsi-cli's own config file - that account is typically shared, so it
	does not identify a specific signer and the caller should warn and suggest --name.
	"""
	for user in _candidate_users():
		if user and user != "root":
			return user, True
	if config.username:
		return config.username, False
	return "root", False


def _ask_passphrase(prompt_text: str, *, confirm: bool) -> Callable[[], str]:
	"""Asks for a passphrase, but only if python-opsi finds none in the environment and the mode is interactive."""

	def ask() -> str:
		if not config.interactive:
			raise click.ClickException(
				"A passphrase is required. Set OPSI_SIGNING_PASSPHRASE_FILE or OPSI_SIGNING_PASSPHRASE, or run in interactive mode."
			)
		return click.prompt(prompt_text, hide_input=True, confirmation_prompt=confirm)

	return ask


@click.group(cls=OPSICLIGroup, name="signing", short_help="Sign OPSI packages")
@click.version_option(__version__, message="opsi-cli plugin signing, version %(version)s")
@click.pass_context
def cli(ctx: click.Context) -> None:
	"""
	opsi-cli signing command.
	Manage package-signing certificates and sign/verify OPSI packages with them.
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
@click.option(
	"--name",
	default=None,
	help="The real signer's name/identity to embed as the certificate's CN. Use this whenever "
	"opsi-cli runs under a shared/service account (root, a generic service login) - there is "
	"then no reliable way to auto-detect who is actually signing.",
)
@click.option("--organization", default=None, help="Organization name to embed in the certificate (optional).")
@click.option(
	"--algorithm",
	type=click.Choice([SigningAlgorithm.ML_DSA_87.value, SigningAlgorithm.ECDSA_SHA384.value]),
	default=SigningAlgorithm.ML_DSA_87.value,
	show_default=True,
	help="Signing key method.",
)
@click.option(
	"--out",
	required=True,
	type=click.Path(dir_okay=False, path_type=Path),
	help="Where to write the CSR (PEM). Send it to uib or your own CA.",
)
@click.option(
	"--no-passphrase",
	is_flag=True,
	default=False,
	help="Store the private key unencrypted instead of asking for a passphrase. Not recommended.",
)
@click.option("--force", is_flag=True, default=False, help="Overwrite an existing CSR file and an existing pending key (discards it).")
def request_cert(name: str | None, organization: str | None, algorithm: str, out: Path, no_passphrase: bool, force: bool) -> None:
	"""
	opsi-cli signing cert request subcommand.
	Generates a new key pair locally and writes a CSR file. The private key never leaves this
	machine. Send the CSR to uib or your own CA; once you get a signed certificate back, run
	'opsi-cli signing cert install <file>' to finish setting up the signing identity.
	"""
	# Checked here as well as by python-opsi, so that this happens before the passphrase is asked for
	pending_key_file = get_pending_key_file()
	if out.exists() and not force:
		raise click.ClickException(f"'{out}' already exists. Pass --force to overwrite it.")
	if pending_key_file.exists() and not force:
		raise click.ClickException(f"'{pending_key_file}' already exists. Pass --force to discard it and request a new one.")

	if name:
		identity = name
	else:
		identity, reliable = _detect_identity()
		if not reliable:
			console_print(
				f"Warning: could not determine the actual signer; using '{identity}', the OPSI "
				"service account this connection is configured with - not a specific person. "
				"Pass --name to set the real signer's identity explicitly."
			)

	passphrase = None
	if no_passphrase:
		console_print("Warning: storing the private key unencrypted, as requested with --no-passphrase.")
	else:
		try:
			passphrase = resolve_signing_passphrase(_ask_passphrase("New signing key passphrase", confirm=True))
		except SigningError as exc:
			raise click.ClickException(str(exc)) from exc

	signing_algorithm = SigningAlgorithm(algorithm)
	try:
		key_file = request_signing_certificate(
			identity, organization, csr_file=out, algorithm=signing_algorithm, passphrase=passphrase, overwrite=force
		)
	except SigningError as exc:
		raise click.ClickException(str(exc)) from exc

	console_print(f"Created a new {signing_algorithm} key pair; the private key is stored at '{key_file}'.")
	console_print(f"Wrote the CSR to '{out}'. Send it to uib or your own CA, then run 'opsi-cli signing cert install <file>'.")


@cert_group.command(name="install", short_help="Check and store an issued signing certificate")
@click.argument("cert_file", type=click.Path(exists=True, dir_okay=False, path_type=Path))
def install_cert(cert_file: Path) -> None:
	"""
	opsi-cli signing cert install subcommand.
	Checks that the certificate chain in cert_file belongs to the key created by
	'cert request', then stores both together as the signing identity.
	"""
	try:
		cert_chain = load_cert_chain(cert_file)
		validity = install_signing_identity(cert_chain, passphrase=_ask_passphrase("Passphrase of the pending signing key", confirm=False))
	except SigningError as exc:
		raise click.ClickException(str(exc)) from exc

	info = describe_signer_certificate(cert_chain[0])
	console_print(f"Installed signing certificate for '{info.identity}'.")
	console_print(f"issuer: {info.issuer}")
	console_print(f"method: {info.algorithm}")
	console_print(f"valid: {info.not_valid_before} to {info.not_valid_after}")
	console_print(f"fingerprint: {info.fingerprint}")
	if validity.expires_soon:
		console_print(f"Warning: expires on {validity.valid_until}.")


@cert_group.command(name="issue", short_help="Sign a CSR with the intermediate CA (issuer side)")
@click.argument("csr", type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option(
	"--ca-cert",
	required=True,
	type=click.Path(exists=True, dir_okay=False, path_type=Path),
	help="Certificate of the intermediate CA, and any certificates above it, without the root.",
)
@click.option(
	"--ca-key",
	type=click.Path(exists=True, dir_okay=False, path_type=Path),
	help="PKCS#8 PEM file of the intermediate CA. Selects the key source 'file'.",
)
@click.option(
	"--ca-config",
	type=click.Path(exists=True, dir_okay=False, path_type=Path),
	help="signing.toml with [key] source = 'external'. Selects the key source 'external'.",
)
@click.option(
	"--purpose",
	type=click.Choice(["package", "repository-metadata"]),
	default="package",
	show_default=True,
	help="Purpose of the certificate.",
)
@click.option("--days", type=int, default=365, show_default=True, help="Validity in days. Maximum 730.")
@click.option(
	"--out",
	type=click.Path(dir_okay=False, path_type=Path),
	help="Chain file: signer certificate first, then the intermediate certificates.",
)
@click.option("--yes", is_flag=True, default=False, help="Skip the confirmation prompt before signing.")
def issue_cert(
	csr: Path, ca_cert: Path, ca_key: Path | None, ca_config: Path | None, purpose: str, days: int, out: Path | None, yes: bool
) -> None:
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


@cli.group(name="package", short_help="Sign and verify OPSI packages")
@click.pass_context
def package_group(ctx: click.Context) -> None:
	"""
	opsi-cli signing package command.
	"""
	logger.trace("signing package command")


@package_group.command(name="sign", short_help="Sign one or more OPSI packages")
@click.argument("package_paths", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--replace", is_flag=True, default=False, help="Discard all existing signatures first, instead of adding to them.")
def sign_package(package_paths: tuple[Path, ...], replace: bool) -> None:
	"""
	opsi-cli signing package sign subcommand.
	Signs each package with the locally-stored signing identity: adds a further signature next
	to any existing ones by default (replacing an existing signature from the same identity),
	or pass --replace to discard them all first and sign from scratch. Also (re)creates the
	package's .md5 and .zsync files.
	"""
	try:
		identity = load_signing_identity(passphrase=_ask_passphrase("Passphrase of the signing key", confirm=False))
	except SigningError as exc:
		raise click.ClickException(str(exc)) from exc

	exit_code = 0
	for package_path in package_paths:
		try:
			if replace or read_package_signature_file(package_path) is None:
				opsi_package = OpsiPackage(package_archive=package_path)
				result = sign_package_archive(opsi_package.product, package_path, identity.signer, identity.cert_chain)
			else:
				# Adds a further signature; replaces an existing entry from the same signer
				# (subject, issuer) and method instead of duplicating it.
				result = add_signature_to_package(package_path, identity.signer, identity.cert_chain)
			create_package_md5_file(package_path)
			create_package_zsync_file(package_path)
		except Exception as exc:
			exit_code = 1
			logger.exception("Failed to sign '%s'", package_path)
			console_print(f"Failed to sign '{package_path}': {exc}", output_type=OutputType.ERROR_MESSAGE)
			continue
		console_print(f"Signed '{package_path}' as '{result.signer}'.")
		if result.expires_soon:
			console_print(f"Warning: the signer certificate expires on {result.valid_until}.")
	sys.exit(exit_code)


@package_group.command(name="unsign", short_help="Remove signatures from one or more OPSI packages")
@click.argument("package_paths", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
@click.option("--expired", is_flag=True, default=False, help="Remove entries whose signer certificate is expired.")
@click.option("--signer", multiple=True, help="Remove entries whose signer certificate has this subject (exact match, repeatable).")
@click.option("--fingerprint", multiple=True, help="Remove the entry of the signer certificate with this SHA-256 fingerprint (repeatable).")
@click.option("--all", "all_", is_flag=True, default=False, help="Remove all signature entries.")
@dry_run_capable
def unsign_package(package_paths: tuple[Path, ...], expired: bool, signer: tuple[str, ...], fingerprint: tuple[str, ...], all_: bool) -> None:
	"""
	opsi-cli signing package unsign subcommand.
	Removes signature entries matching exactly one selection: --expired, --signer, --fingerprint
	or --all. A selection matching several entries removes all of them; if none remain,
	OPSI_SIGNATURE.json is removed entirely. Also (re)creates the package's .md5 and .zsync files,
	unless --dry-run is given.
	"""
	selected = [
		name
		for name, active in (("--expired", expired), ("--signer", bool(signer)), ("--fingerprint", bool(fingerprint)), ("--all", all_))
		if active
	]
	if len(selected) != 1:
		raise click.UsageError("Specify exactly one of --expired, --signer, --fingerprint or --all.")
	predicate = _unsign_predicate(expired=expired, signer=signer, fingerprint=fingerprint, all_=all_)

	exit_code = 0
	for package_path in package_paths:
		try:
			removed = remove_signature_entries(package_path, predicate, dry_run=config.dry_run)
		except Exception as exc:
			exit_code = 1
			logger.exception("Failed to unsign '%s'", package_path)
			console_print(f"Failed to unsign '{package_path}': {exc}", output_type=OutputType.ERROR_MESSAGE)
			continue
		if not removed:
			console_print(f"No matching signature entries in '{package_path}'.")
			continue
		verb = "Would remove" if config.dry_run else "Removed"
		for entry in removed:
			console_print(f"{verb} signature of '{entry.signer}' (fingerprint {entry.fingerprint}) from '{package_path}'.")
		if not config.dry_run:
			create_package_md5_file(package_path)
			create_package_zsync_file(package_path)
	sys.exit(exit_code)


def _unsign_predicate(
	*, expired: bool, signer: tuple[str, ...], fingerprint: tuple[str, ...], all_: bool
) -> Callable[[Certificate, dict[str, Any]], bool]:
	if all_:
		return lambda _cert, _entry: True
	if expired:
		now = datetime.datetime.now(datetime.UTC)
		return lambda cert, _entry: cert.not_valid_after_utc < now
	if signer:
		signers = set(signer)
		return lambda _cert, entry: entry.get("signer") in signers
	fingerprints = {value.lower() for value in fingerprint}
	return lambda cert, _entry: cert_fingerprint_sha256(cert) in fingerprints


@package_group.command(name="verify", short_help="Verify one or more OPSI packages' signatures")
@click.argument("package_paths", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path))
def verify_package(package_paths: tuple[Path, ...]) -> None:
	"""
	opsi-cli signing package verify subcommand.
	Verifies each package's signature against the trust store and shows, for every signature
	entry, the signer, fingerprint, method, validity and state (valid, expired, or a reason).
	Sets a non-zero exit code if a package's signature is not valid.
	"""
	trust_store = load_trust_store(shipped=SIGNING_TRUST_SHIPPED_FILE, local=SIGNING_TRUST_LOCAL_FILE)

	exit_code = 0
	for package_path in package_paths:
		try:
			result = verify_package_archive(package_path, trust_store)
		except Exception as exc:
			exit_code = 1
			logger.exception("Failed to verify '%s'", package_path)
			console_print(f"Failed to verify '{package_path}': {exc}", output_type=OutputType.ERROR_MESSAGE)
			continue
		console_print(f"{package_path}:")
		if not result.signers:
			console_print(f"  {result.reason or 'Not signed'}")
		for signer in result.signers:
			state = "valid" if signer.valid else "expired" if signer.expired else signer.reason or "invalid"
			console_print(f"  signer: {signer.identity}")
			console_print(f"  fingerprint: {signer.fingerprint_sha256}")
			console_print(f"  method: {signer.signature_algorithm}")
			console_print(f"  validity: {signer.not_valid_before} to {signer.not_valid_after}")
			console_print(f"  state: {state}")
		if not result.valid:
			exit_code = 1
	sys.exit(exit_code)


class SigningPlugin(OPSICLIPlugin):
	"""opsi-cli plugin for OPSI package-signing certificate management and package signing."""

	name: str = "signing"
	description: str = __description__
	version: str = __version__
	cli = cli

	def __init__(self, path: Path) -> None:
		super().__init__(path)
