# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli package plugin
"""

from collections.abc import Callable
from pathlib import Path
from typing import Literal

import rich_click as click
from click.shell_completion import CompletionItem
from opsi.crypt.signing import (
	SIGNING_TRUST_LOCAL_FILE,
	SIGNING_TRUST_SHIPPED_FILE,
	SigningError,
	load_signing_identity,
	load_trust_store,
)
from opsi.logging import get_logger
from opsi.opsi.package import OpsiPackage, create_package_md5_file, create_package_zsync_file, sign_package_archive, verify_package_archive
from opsi.opsi.service.model.object import ProductDependency, ProductOnDepot
from opsi.system.file.temp import TempDir

from opsicli.cli_helpers import OPSICLIGroup
from opsicli.config import config
from opsicli.decorators import dry_run_capable
from opsicli.io import OutputType, console_print, get_progress, get_separated_entries, write_output
from opsicli.opsiservice import get_depot_connection, get_service_connection
from opsicli.plugin import OPSICLIPlugin
from opsicli.types import OutputFormat
from opsicli.utils import ProgressCallbackAdapter, create_nested_dict

from .metadata import COMMAND_METADATA
from .package_helpers import (
	check_locked_products,
	cleanup_packages_from_repo,
	download_depot_files,
	fix_custom_package_name,
	generate_control_files,
	get_depot_objects,
	get_product_on_depot_objects,
	handle_action_request,
	initialize_opsi_package,
	install_package,
	map_and_sort_packages,
	process_local_packages,
	uninstall_package,
	update_product_property_defaults_interactively,
	upload_to_repository,
)
from .package_progress import PackageProgressListener

__version__ = "0.3.0"
__description__ = "Manage opsi packages"

logger = get_logger("opsicli")

argument_source_dir = click.argument(
	"source_dir", type=click.Path(exists=True, file_okay=False, dir_okay=True, path_type=Path), default=Path(".")
)


def _ask_passphrase(prompt_text: str) -> Callable[[], str]:
	"""Asks for a passphrase, but only if python-opsi finds none in the environment and the mode is interactive."""

	def ask() -> str:
		if not config.interactive:
			raise click.ClickException(
				"A passphrase is required. Set OPSI_SIGNING_PASSPHRASE_FILE or OPSI_SIGNING_PASSPHRASE, or run in interactive mode."
			)
		return click.prompt(prompt_text, hide_input=True)

	return ask


def complete_package_path(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
	"""
	Completes the package archive file paths from the current directory or a user-specified directory.
	"""
	base_dir = Path(incomplete).parent if "/" in incomplete else Path(".")
	base_dir = base_dir.resolve()
	archive_extensions = [".opsi", ".tar.gz", ".zip", ".tgz", ".tar.bz2", ".tbz", ".tar.xz", ".txz"]
	if base_dir.is_dir():
		return [CompletionItem(str(file)) for ext in archive_extensions for file in base_dir.glob(f"*{Path(incomplete).name}*{ext}")]
	return []


@click.group(cls=OPSICLIGroup, name="package", short_help="Manage opsi packages")
@click.version_option(__version__, message="opsi-cli plugin package, version %(version)s")
@click.pass_context
@dry_run_capable
def cli(ctx: click.Context) -> None:
	"""
	opsi-cli package command.
	This command is used to manage opsi packages.
	"""
	logger.trace("package command")


@cli.command(short_help="Create an opsi package")
@argument_source_dir
@click.argument("destination_dir", type=click.Path(file_okay=False, dir_okay=True, path_type=Path), default=Path("."))
@click.option("-o", "--overwrite", is_flag=True, default=False, help="Overwrite existing package if it exists.")
@click.option("--follow-symlinks", is_flag=True, help="Flag to follow symlinks", default=False)
@click.option("--custom-name", type=str, help="Custom name for directories", default=None)
@click.option("--custom-only", is_flag=True, help="Flag to use only custom directories", default=False)
@click.option("--md5/--no-md5", is_flag=True, help="Flag to create md5 checksum for the package", default=True)
@click.option("--zsync/--no-zsync", is_flag=True, help="Flag to create zsync file for the package", default=True)
@click.option("--sign", is_flag=True, default=False, help="Sign the created package with the local signing identity.")
def make(
	source_dir: Path,
	destination_dir: Path,
	overwrite: bool,
	follow_symlinks: bool,
	custom_name: str,
	custom_only: bool,
	md5: bool,
	zsync: bool,
	sign: bool,
) -> None:
	"""
	opsi-cli package make subcommand.
	This subcommand is used to create an opsi package.
	With --sign, the signing identity is checked before anything is built, and the package is
	signed before the .md5 and .zsync files are created.
	"""
	logger.trace("make package")

	identity = None
	if sign:
		key_source = config.signing_key_source
		if key_source == "pkcs11":
			raise click.ClickException(
				"The key source 'pkcs11' is reserved and not implemented yet. Pass --signing-key-source auto, file or external."
			)
		try:
			identity = load_signing_identity(passphrase=_ask_passphrase("Passphrase of the signing key"), key_source=key_source)
		except SigningError as exc:
			raise click.ClickException(str(exc)) from exc

	with get_progress() as progress:
		progress_listener = PackageProgressListener(progress, "[cyan]Creating opsi package...")

		destination_dir.mkdir(parents=True, exist_ok=True)

		logger.info("Creating opsi package from source dir '%s'", source_dir)
		opsi_package = OpsiPackage()
		try:
			package_archive = opsi_package.create_package_archive(
				source_dir,
				destination=destination_dir,
				progress_listener=progress_listener,
				overwrite=overwrite,
				dereference=follow_symlinks,
				custom_name=custom_name,
				custom_only=custom_only,
			)
		except Exception as err:
			logger.error(err, exc_info=True)  # noqa: G201
			raise

		signature_result = None
		if identity:
			logger.info("Signing '%s'", package_archive)
			try:
				signature_result = sign_package_archive(opsi_package.product, package_archive, identity.signer, identity.cert_chain)
			except Exception as err:
				logger.error(err, exc_info=True)  # noqa: G201
				raise

		md5_file: Path | None = None
		zsync_file: Path | None = None
		try:
			if md5:
				logger.info("Creating md5sum file for '%s'", package_archive)
				md5_file = create_package_md5_file(
					package_archive, progress_callback=ProgressCallbackAdapter(progress, "[cyan]Creating md5sum file...").progress_callback
				)
			if zsync:
				logger.info("Creating zsync file for '%s'", package_archive)
				zsync_file = create_package_zsync_file(
					package_archive, progress_callback=ProgressCallbackAdapter(progress, "[cyan]Creating zsync file...").progress_callback
				)
		except Exception as err:
			logger.error(err, exc_info=True)  # noqa: G201
			raise

	console_print(f"The opsi package was created at '{package_archive}'", output_type=OutputType.MESSAGE)
	if identity and signature_result:
		console_print(f"Signed as '{signature_result.signer}' using the '{identity.source}' key source.", output_type=OutputType.MESSAGE)
		if signature_result.expires_soon:
			console_print(
				f"Warning: the signer certificate expires on {signature_result.valid_until}.", output_type=OutputType.WARNING_MESSAGE
			)
	if md5_file:
		console_print(f"The md5sum file was created at '{md5_file}'", output_type=OutputType.MESSAGE)
	if zsync_file:
		console_print(f"The zsync file was created at '{zsync_file}'", output_type=OutputType.MESSAGE)


def combine_products(product_dict: dict, product_on_depot_dict: dict) -> list:
	"""
	Returns a list of dictionaries, each has combined product and product on depot information
	"""
	combined_products = []
	for depot_id, products in product_on_depot_dict.items():
		for product_id in sorted(products):
			pod = products[product_id]
			product = product_dict.get(pod.productId, {}).get(pod.productVersion, {}).get(pod.packageVersion)
			if product:
				combined_products.append(
					{
						"depot_id": depot_id,
						"product_id": product_id,
						"name": product.name,
						"description": product.description,
						"product_version": product.productVersion,
						"package_version": product.packageVersion,
						"product_type": pod.productType,
					}
				)
	return combined_products


@cli.command(name="list", short_help="List opsi packages")
@click.option("--depots", help="Depot ID(s) (see --input-separator) or 'all'", default="all")
@click.option(
	"--product-type",
	type=click.Choice(["localboot", "netboot"], case_sensitive=False),
	help="Filter by product type",
	default=None,
)
@click.argument("product_ids", type=str, nargs=-1)
def package_list(depots: str, product_type: str, product_ids: list[str]) -> None:
	"""
	opsi-cli package list subcommand.
	This subcommand is used to list opsi packages.

	A list of product IDs can be specified to filter the output.
	In the product IDs, "*" can be used as a wildcard.
	"""
	logger.trace("list packages")
	depots = depots.strip() or "all"
	depot_list = [entry for entry in get_separated_entries(depots) if entry != "all"]

	if product_type:
		product_type = {"localboot": "LocalbootProduct", "netboot": "NetbootProduct"}.get(product_type.lower(), product_type)

	try:
		service_client = get_service_connection()
		product_list = service_client.jsonrpc("product_getObjects", [[], {"id": product_ids, "type": product_type}])
		product_on_depot_list = service_client.jsonrpc(
			"productOnDepot_getObjects", [[], {"depotId": depot_list, "productId": product_ids, "productType": product_type}]
		)
	except Exception as err:
		logger.error(err, exc_info=True)  # noqa: G201
		raise

	product_dict = create_nested_dict(product_list, ["id", "productVersion", "packageVersion"])
	product_on_depot_dict = create_nested_dict(product_on_depot_list, ["depotId", "productId"])

	combined_products = combine_products(product_dict, product_on_depot_dict)
	metadata = COMMAND_METADATA.get("package_list")
	write_output(combined_products, metadata=metadata, default_output_format=OutputFormat.TABLE)


@cli.command(short_help="Generate TOML from control file.")
@argument_source_dir
def control_to_toml(source_dir: Path) -> None:
	"""
	opsi-cli package control_to_toml subcommand.
	This subcommand is used to generate a TOML file from a control file.
	"""
	logger.trace("control-to-toml")

	opsi_package = OpsiPackage()
	try:
		control_file = opsi_package.find_and_parse_control_file(source_dir)
		control_toml = control_file.with_suffix(".toml")
		if control_toml.exists():
			raise FileExistsError(f"Control TOML '{control_toml}' already exists.")
		opsi_package.generate_control_file(control_toml)
	except Exception as err:
		logger.error(err, exc_info=True)  # noqa: G201
		raise

	console_print("Control TOML has been successfully generated.", output_type=OutputType.MESSAGE)


@cli.command(short_help="Show package information.")
@click.argument("packages", nargs=-1, required=True, type=str, shell_complete=complete_package_path)
def info(packages: list[str]) -> None:
	"""
	Show information about opsi packages.
	"""
	data = []
	trust_store = load_trust_store(shipped=SIGNING_TRUST_SHIPPED_FILE, local=SIGNING_TRUST_LOCAL_FILE)
	with TempDir() as temp_dir:
		local_packages = process_local_packages(packages, temp_dir)
		# path_to_opsipackage maps package paths to OpsiPackage objects (metadata)
		path_to_opsipackage = map_and_sort_packages(local_packages)
		for package, op in path_to_opsipackage.items():
			product_icon = next(iter(op.product_icons), None)
			try:
				verification = verify_package_archive(package, trust_store)
				signers = verification.signers
			except Exception as err:  # noqa: BLE001
				logger.warning("Failed to read the signature of '%s': %s", package, err)
				signers = []
			signatures = "; ".join(
				f"signer: {signer.identity}, fingerprint: {signer.fingerprint_sha256}, method: {signer.signature_algorithm}, "
				f"validity: {signer.not_valid_before} to {signer.not_valid_after}, "
				f"state: {'valid' if signer.valid else 'expired' if signer.expired else signer.reason or 'invalid'}"
				for signer in signers
			)
			data.append(
				{
					"package_path": str(package.resolve()),
					"package_filename": package.name,
					"product_id": op.product.id,
					"product_version": op.product.productVersion,
					"package_version": op.product.packageVersion,
					"product_name": op.product.name,
					"product_description": op.product.description,
					"product_advice": op.product.advice,
					"product_icon_exists": product_icon is not None,
					"product_icon_variant": product_icon.variant if product_icon else None,
					"product_icon_media_type": product_icon.mediaType if product_icon else None,
					"product_icon_width": product_icon.width if product_icon else None,
					"product_icon_height": product_icon.height if product_icon else None,
					"product_icon_size": product_icon.size if product_icon else None,
					"product_icon_hash": product_icon.hash if product_icon else None,
					"signature_count": len(signers),
					"signatures": signatures,
				}
			)

	write_output(
		data=data,
		metadata=COMMAND_METADATA.get("package_info"),
		default_output_format=OutputFormat.KEY_VALUE,
	)


@cli.command(short_help="Extract an opsi package.")
@click.argument("package_archive", required=True, type=str, shell_complete=complete_package_path)
@click.argument("destination_dir", type=click.Path(file_okay=False, dir_okay=True, path_type=Path), default=Path("."))
@click.option(
	"--new-product-id",
	type=str,
	default=None,
	help="A new product ID to replace the existing one in the control file.",
)
@click.option("-o", "--overwrite", is_flag=True, default=False, help="Overwrite destination directory if it exists.")
def extract(package_archive: str, destination_dir: Path, new_product_id: str, overwrite: bool) -> None:
	"""
	opsi-cli package extract subcommand.
	This subcommand is used to extract an opsi package.
	"""
	logger.trace("extract package")

	with TempDir() as temp_dir:
		local_package = Path(process_local_packages([package_archive], temp_dir)[0])

		destination_dir = destination_dir / local_package.stem
		if not overwrite and destination_dir.exists():
			raise FileExistsError(f"Destination directory '{destination_dir}' already exists.")
		destination_dir.mkdir(parents=True, exist_ok=True)

		with get_progress() as progress:
			logger.info("Extracting package archive for '%s'", destination_dir)
			opsi_package = OpsiPackage()
			try:
				opsi_package.extract_package_archive(
					local_package,
					destination=destination_dir,
					new_product_id=new_product_id,
					progress_listener=PackageProgressListener(progress, "[cyan]Extracting opsi package..."),
					custom_separated=True,
				)
			except Exception as err:
				logger.error(err, exc_info=True)  # noqa: G201
				raise

	console_print(f"Package archive has been successfully extracted at {destination_dir}", output_type=OutputType.MESSAGE)


@cli.group(name="meta-edit", short_help="Edit the metadata (control file) of an opsi source package.")
@click.pass_context
@dry_run_capable
def meta_edit(ctx: click.Context) -> None:
	"""
	This command edits the metadata (control file) of an opsi source package.
	"""
	logger.trace("meta-edit command")


@meta_edit.command(name="add-product-dependency", short_help="Add a product dependency to the control file of an opsi package.")
@argument_source_dir
@click.option(
	"--product-action",
	help="Action for which the dependency is needed.",
	required=True,
	type=click.Choice(["setup", "uninstall", "update", "always", "once", "custom"]),
)
@click.option("--required-product-id", help="ID of the required product.", required=True)
@click.option("--required-product-version", help="Version of the required product (optional).")
@click.option("--required-package-version", help="Package version of the required product (optional).")
@click.option(
	"--required-action",
	help="Required action for the dependent product.",
	type=click.Choice(["setup", "uninstall", "update", "always", "once", "custom"]),
)
@click.option(
	"--required-installation-status",
	help="Required installation status of the dependent product.",
	type=click.Choice(["installed", "not_installed"]),
)
@click.option(
	"--requirement-type",
	help="Specifies whether the dependency must be satisfied before or after the action is performed (optional).",
	type=click.Choice(["before", "after"]),
)
@click.pass_context
@dry_run_capable
def meta_edit_add_product_dependency(
	ctx: click.Context,
	source_dir: Path,
	product_action: str,
	required_product_id: str,
	required_product_version: str | None = None,
	required_package_version: str | None = None,
	required_action: str | None = None,
	required_installation_status: str | None = None,
	requirement_type: Literal["before", "after"] | None = None,
) -> None:
	"""
	opsi-cli package meta-edit add-product-dependency subcommand.
	This subcommand is used to add a product dependency to the control file of an opsi package.
	You have to specify either a required installation status or a required action.
	"""
	logger.trace("meta-edit add-product-dependency")

	if not required_action and not required_installation_status:
		raise click.UsageError("You must specify either a required action or a required installation status.")

	opsi_package = OpsiPackage()
	control_file = opsi_package.find_and_parse_control_file(source_dir)
	new_dependency = ProductDependency(
		productId=opsi_package.product.id,
		productVersion=opsi_package.product.productVersion,
		packageVersion=opsi_package.product.packageVersion,
		productAction=product_action,
		requiredProductId=required_product_id,
		requiredProductVersion=required_product_version,
		requiredPackageVersion=required_package_version,
		requiredAction=required_action,
		requiredInstallationStatus=required_installation_status,
		requirementType=requirement_type,
	)
	logger.notice("Adding product dependency: %s", new_dependency)
	product_dependencies = [
		dep
		for dep in opsi_package.product_dependencies
		if dep.productId != new_dependency.productId
		or dep.productAction != new_dependency.productAction
		or dep.requiredProductId != new_dependency.requiredProductId
	]
	product_dependencies.append(new_dependency)
	if config.dry_run:
		console_print(
			"Product dependency would be added to the control file.",
			output_type=OutputType.WARNING_MESSAGE,
		)
		return

	opsi_package.product_dependencies = product_dependencies
	opsi_package.generate_control_file(control_file)

	console_print("Product dependency has been successfully added to the control file.", output_type=OutputType.MESSAGE)


@meta_edit.command(name="remove-product-dependency", short_help="Remove a product dependency from the control file of an opsi package.")
@argument_source_dir
@click.option(
	"--product-action",
	help="Action for which the dependency is needed.",
	required=True,
	type=click.Choice(["setup", "uninstall", "update", "always", "once", "custom"]),
)
@click.option("--required-product-id", help="ID of the required product.", required=True)
@click.option("--ignore-missing", is_flag=True, help="Ignore if the product dependency does not exist.", default=False)
@click.pass_context
@dry_run_capable
def meta_edit_remove_product_dependency(
	ctx: click.Context, source_dir: Path, product_action: str, required_product_id: str, ignore_missing: bool = False
) -> None:
	"""
	opsi-cli package meta-edit remove-product-dependency subcommand.
	This subcommand is used to remove a product dependency from the control file of an opsi package.
	"""
	logger.trace("meta-edit remove-product-dependency")

	opsi_package = OpsiPackage()
	control_file = opsi_package.find_and_parse_control_file(source_dir)
	product_dependencies = [
		dep
		for dep in opsi_package.product_dependencies
		if dep.productId != opsi_package.product.id or dep.productAction != product_action or dep.requiredProductId != required_product_id
	]
	if len(product_dependencies) == len(opsi_package.product_dependencies):
		logger.info("No product dependency found for action '%s' and required product ID '%s'", product_action, required_product_id)
		if not ignore_missing:
			raise ValueError(
				f"No product dependency found for action '{product_action}' and required product ID '{required_product_id}'.",
			)
		console_print(
			f"No product dependency found for action '{product_action}' and required product ID '{required_product_id}'.",
			output_type=OutputType.MESSAGE,
		)
		return

	if config.dry_run:
		console_print(
			"The product dependency would be removed from the control file.",
			output_type=OutputType.WARNING_MESSAGE,
		)
		return

	logger.notice("Removing product dependency for action '%s' and required product ID '%s'", product_action, required_product_id)
	opsi_package.product_dependencies = product_dependencies
	opsi_package.generate_control_file(control_file)
	console_print("Product dependency has been successfully removed from the control file.", output_type=OutputType.MESSAGE)


@meta_edit.command(name="set-product-version", short_help="Set the version of a product in the control file of an opsi package.")
@click.argument("version", type=str, required=True)
@argument_source_dir
@click.pass_context
@dry_run_capable
def meta_edit_set_product_version(ctx: click.Context, source_dir: Path, version: str) -> None:
	"""
	opsi-cli package meta-edit set-product-version subcommand.
	This subcommand is used to set the version of a product in the control file of an opsi package.
	"""
	logger.trace("meta-edit set-product-version")

	opsi_package = OpsiPackage()
	control_file = opsi_package.find_and_parse_control_file(source_dir)
	if config.dry_run:
		console_print(
			f"The product version would be set to '{version}' in the control file.",
			output_type=OutputType.WARNING_MESSAGE,
		)
		return
	logger.notice(f"Setting product version to '{version}' in the control file.")
	opsi_package.product.productVersion = version
	opsi_package.generate_control_file(control_file)
	console_print(f"Product version has been successfully set to '{version}' in the control file.", output_type=OutputType.MESSAGE)


@meta_edit.command(name="set-package-version", short_help="Set the version of a package in the control file of an opsi package.")
@click.argument("version", type=str, required=True)
@argument_source_dir
@click.pass_context
@dry_run_capable
def meta_edit_set_package_version(ctx: click.Context, source_dir: Path, version: str) -> None:
	"""
	opsi-cli package meta-edit set-package-version subcommand.
	This subcommand is used to set the version of a package in the control file of an opsi package.
	"""
	logger.trace("meta-edit set-package-version")

	opsi_package = OpsiPackage()
	control_file = opsi_package.find_and_parse_control_file(source_dir)
	if config.dry_run:
		console_print(
			f"The package version would be set to '{version}' in the control file.",
			output_type=OutputType.WARNING_MESSAGE,
		)
		return
	logger.notice(f"Setting package version to '{version}' in the control file.")
	opsi_package.product.packageVersion = version
	opsi_package.generate_control_file(control_file)
	console_print(f"Package version has been successfully set to '{version}' in the control file.", output_type=OutputType.MESSAGE)


@cli.command(short_help="Install opsi packages.")
@click.argument("packages", nargs=-1, required=True, type=str, shell_complete=complete_package_path)
@click.option("--depots", help="Depot ID(s) (see --input-separator) or 'all'. Default is configserver.")
@click.option(
	"--update-properties",
	is_flag=True,
	help="Deprecated, please use `--properties ask`.",
	default=False,
	hidden=True,
)
@click.option(
	"--properties",
	type=click.Choice(["keep", "ask", "package"], case_sensitive=False),
	help=(
		"How to handle product property default values."
		"'keep' the current defaults, 'ask' for values interactively or use the defaults from the 'package'. The default is 'keep'."
	),
	default="keep",
)
@click.option("--force", is_flag=True, help="Force installation.", default=False)
@click.option("--new-product-id", help="Rename product for installation on depot.")
@click.option("--setup-where-installed", is_flag=True, help="Setup where installed.", default=False)
@click.option("--setup-where-installed-with-dependencies", is_flag=True, help="Setup where installed with dependencies.", default=False)
@click.option("--update-where-installed", is_flag=True, help="Update where installed.", default=False)
@dry_run_capable
def install(
	packages: list[str],
	depots: str,
	force: bool,
	new_product_id: str | None,
	update_properties: bool,
	properties: Literal["keep", "ask", "package"],
	setup_where_installed: bool,
	setup_where_installed_with_dependencies: bool,
	update_where_installed: bool,
) -> None:
	"""
	opsi-cli package install subcommand.
	This subcommand is used to install opsi packages.
	"""
	logger.trace("install package")
	if update_properties:
		console_print(
			"The `--update-properties` option is deprecated, please use `--properties ask` instead.\n",
			output_type=OutputType.WARNING_MESSAGE,
		)
		properties = "ask"

	service_client = get_service_connection()
	with TempDir() as temp_dir:
		local_packages = process_local_packages(packages, temp_dir)
		# path_to_opsipackage maps package paths to OpsiPackage objects (metadata)
		path_to_opsipackage = map_and_sort_packages(local_packages)
		depot_objects = get_depot_objects(service_client, depots)

		if new_product_id:
			for opsi_package in path_to_opsipackage.values():
				opsi_package.product.id = new_product_id

		if not force:
			check_locked_products(service_client, depot_objects, path_to_opsipackage)

		if properties == "ask":
			if not config.interactive:
				raise click.UsageError("Using --properties=ask is not possible in non-interactive mode.")

			update_product_property_defaults_interactively(path_to_opsipackage)

		for depot in depot_objects:
			depot_connection = get_depot_connection(depot)
			try:
				for package_path, opsi_package in path_to_opsipackage.items():
					dest_package_name = fix_custom_package_name(package_path)
					if new_product_id:
						dest_package_name = opsi_package.package_archive_name()

					if config.dry_run:
						console_print(
							f"Package '{package_path}' would be uploaded to and installed on depot '{depot.id}' as '{dest_package_name}'.",
							output_type=OutputType.WARNING_MESSAGE,
						)
						continue
					upload_to_repository(
						depot_connection=depot_connection,
						depot_id=depot.id,
						source_package=package_path,
						dest_package_name=dest_package_name,
						temp_dir=temp_dir,
					)

					property_default_values = {
						product_property.propertyId: product_property.defaultValues or []
						for product_property in opsi_package.product_properties
					}
					if properties == "keep":
						# Keep current property default values set on depot
						for product_property_state in service_client.jsonrpc(
							"productPropertyState_getObjects",
							[[], {"productId": opsi_package.product.id, "objectId": depot.id}],
						):
							property_default_values[product_property_state.propertyId] = product_property_state.values or []

					install_package(
						depot_connection=depot_connection,
						depot_id=depot.id,
						dest_package_name=dest_package_name,
						force=force,
						property_default_values=property_default_values,
						force_product_name=new_product_id,
					)

					if setup_where_installed or setup_where_installed_with_dependencies or update_where_installed:
						action_request = "update" if update_where_installed else "setup"
						dependency = setup_where_installed_with_dependencies if setup_where_installed_with_dependencies else False
						handle_action_request(
							service_client=service_client,
							depot_id=depot.id,
							product=opsi_package.product,
							action_request=action_request,
							dependency=dependency,
						)
			finally:
				depot_connection.disconnect()


def complete_installed_products(ctx: click.Context, param: click.Parameter, incomplete: str) -> list[CompletionItem]:
	"""
	Suggests installed products from the selected depots, limited to a maximum of 10 results.
	"""
	MAX_RESULTS = 10
	service_client = get_service_connection()
	depots = ctx.params.get("depots", "all")
	depot_list = [depot.id for depot in get_depot_objects(get_service_connection(), depots)]
	if not depot_list:
		return []
	installed_packages = get_product_on_depot_objects(service_client, tuple(depot_list))
	suggestions = [CompletionItem(pod.productId) for pod in installed_packages if pod.productId.startswith(incomplete)]
	return suggestions[:MAX_RESULTS]


@cli.command(short_help="Uninstall opsi products.")
@click.argument("product_ids", type=str, nargs=-1, required=True, shell_complete=complete_installed_products)
@click.option("--depots", help="Depot IDs (separated by a separator) or 'all'. Default is configserver.")
@click.option("--force", is_flag=True, help="Force uninstallation.", default=False)
@click.option("--keep-files", is_flag=True, help="Keep files on uninstallation.", default=False)
@click.option(
	"--purge",
	is_flag=True,
	help="Remove all corresponding metadata, like installation states and product property states.",
	default=False,
)
@dry_run_capable
def uninstall(product_ids: list[str], depots: str, force: bool, keep_files: bool, purge: bool) -> None:
	"""
	opsi-cli package uninstall subcommand.
	This subcommand is used to uninstall opsi products.
	"""
	logger.trace("Uninstall package")

	service_client = get_service_connection()
	depot_objects = get_depot_objects(service_client, depots)
	if not depot_objects:
		raise click.UsageError(f"No depots found for '{depots}'. Please specify valid depot IDs or 'all'.")

	product_ids_by_depot: dict[str, list[str]] = {}
	for pod in service_client.productOnDepot_getObjects(depotId=[depot.id for depot in depot_objects], productId=product_ids):  # ty: ignore[missing-attribute]
		if pod.depotId not in product_ids_by_depot:
			product_ids_by_depot[pod.depotId] = []
		product_ids_by_depot[pod.depotId].append(pod.productId)

	if config.dry_run:
		for depot_id, current_product_ids in product_ids_by_depot.items():
			console_print(
				f"Products {', '.join(current_product_ids)} would be uninstalled from depot '{depot_id}' with force={force} and keep_files={keep_files}.",
				output_type=OutputType.WARNING_MESSAGE,
			)
		if purge:
			console_print(
				f"Metadata for products {', '.join(product_ids)} would be purged from depot '{depot_id}'.",
				output_type=OutputType.WARNING_MESSAGE,
			)
		return

	if not product_ids_by_depot:
		if purge:
			service_client.product_purge(product_ids)  # ty: ignore[missing-attribute]
			return
		raise click.UsageError("No products found to uninstall.")

	for depot in depot_objects:
		product_ids = product_ids_by_depot.get(depot.id, [])
		if not product_ids:
			continue
		depot_connection = get_depot_connection(depot)
		try:
			for product_id in product_ids:
				cleanup_packages_from_repo(depot_connection=depot_connection, product_id=product_id)
				uninstall_package(
					depot_connection=depot_connection, depot_id=depot.id, product_id=product_id, force=force, delete_files=not keep_files
				)
		finally:
			depot_connection.disconnect()

	if purge:
		service_client.product_purge(product_ids)  # ty: ignore[missing-attribute]


@cli.command(short_help="Fetch installed product(s) from depot and create an .opsi package archive. Use 'all' for all products.")
@click.argument("product_ids", type=str, nargs=-1, required=True)
@click.option("--depot", help="Depot ID to fetch from. Default is configserver.")
@click.option("--destination-dir", type=click.Path(file_okay=False, dir_okay=True, path_type=Path), default=Path("."))
@click.option(
	"--properties",
	type=click.Choice(["keep", "ask", "package"], case_sensitive=False),
	default="keep",
	show_default=True,
	help=(
		"How to handle product property default values: "
		"'keep' uses the current defaults from the depot, "
		"'ask' prompts you interactively for values, "
		"'package' uses the defaults from the package."
	),
)
@click.option("-o", "--overwrite", is_flag=True, default=False, help="Overwrite existing package if it exists.")
def fetch(
	product_ids: list[str],
	depot: str,
	destination_dir: Path,
	properties: Literal["keep", "ask", "package"],
	overwrite: bool,
) -> None:
	"""
	Fetch installed product(s) from a depot server and create .opsi package archive.
	"""
	logger.trace("Fetch package from depot")
	if properties == "ask" and not config.interactive:
		raise click.UsageError("Using --properties=ask is not possible in non-interactive mode.")

	service_client = get_service_connection()
	depot_objects = get_depot_objects(service_client, depot)
	if depot_objects:
		depot_object = depot_objects[0]
	else:
		raise click.UsageError(f"Depot '{depot}' not found.")

	filter_params = {"depotId": [depot_object.id]}
	if "all" not in product_ids:
		filter_params["productId"] = product_ids
	product_on_depot_list: list[ProductOnDepot] = service_client.jsonrpc("productOnDepot_getObjects", [[], filter_params])
	if not product_on_depot_list:
		raise click.UsageError(f"No products found on depot '{depot_object.id}'.")

	with TempDir() as temp_dir:
		for product_on_depot in product_on_depot_list:
			opsi_package: OpsiPackage = initialize_opsi_package(service_client, product_on_depot, depot_object.id, properties)
			generate_control_files(opsi_package, temp_dir)
			download_depot_files(depot_object, product_on_depot.productId, temp_dir)

			logger.notice("Creating package archive for '%s'", product_on_depot.productId)
			with get_progress() as progress:
				destination_dir.mkdir(parents=True, exist_ok=True)
				package_archive = opsi_package.create_package_archive(
					temp_dir,
					destination=destination_dir,
					overwrite=overwrite,
					progress_listener=PackageProgressListener(progress, f"Creating opsi package for '{opsi_package.product.id}' ..."),
				)

			console_print(f"Package archive created at {package_archive}\n", output_type=OutputType.MESSAGE)


class PackagePlugin(OPSICLIPlugin):
	name: str = "Package"
	description: str = __description__
	version: str = __version__
	cli = cli
	flags: list[str]

	def __init__(self, path: Path) -> None:
		super().__init__(path)
		self.flags = ["protected"]
