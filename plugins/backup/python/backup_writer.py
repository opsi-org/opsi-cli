# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
Create opsiconfd backup files from objects read from a legacy file backend.

The file format is compatible with `opsiconfd backup` / `opsiconfd restore`:
msgpack or json encoded data, optionally compressed with lz4 or gzip and optionally encrypted with AES-256-GCM.
"""

from __future__ import annotations

import json
import os
import socket
from datetime import UTC, date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import msgpack
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from opsi.compression import compress

from opsicli import __version__

if TYPE_CHECKING:
	from .legacy_reader import LegacyFileBackendData

ENCRYPTION_HEADER = b"{aes-256-gcm-sha256}"
KEY_SALT_SIZE = 32
NONCE_SIZE = 16
MAC_TAG_SIZE = 16
PBKDF2_ITERATIONS = 200_000

# Attribute of LegacyFileBackendData => object class name in the backup
OBJECT_CLASS_ATTRIBUTES = {
	"hosts": "Host",
	"configs": "Config",
	"config_states": "ConfigState",
	"products": "Product",
	"product_properties": "ProductProperty",
	"product_dependencies": "ProductDependency",
	"product_on_depots": "ProductOnDepot",
	"product_on_clients": "ProductOnClient",
	"product_property_states": "ProductPropertyState",
	"groups": "Group",
	"objects_to_groups": "ObjectToGroup",
}

# Object classes of an opsiconfd backup, the legacy file backend contains no objects for most of them.
OBJECT_CLASSES = (
	"User",
	"Host",
	"Config",
	"ConfigState",
	"Product",
	"ProductProperty",
	"ProductDependency",
	"ProductIcon",
	"ProductOnDepot",
	"ProductOnClient",
	"ProductPropertyState",
	"Group",
	"ObjectToGroup",
	"AuditLog",
	"AuditSoftware",
	"AuditSoftwareOnClient",
	"AuditHardware",
	"AuditHardwareOnHost",
	"LicenseContract",
	"SoftwareLicense",
	"LicensePool",
	"AuditSoftwareToLicensePool",
	"SoftwareLicenseToLicensePool",
	"LicenseOnClient",
)


def build_backup_data(data: LegacyFileBackendData, server_id: str) -> dict[str, dict[str, Any]]:
	"""Build the backup structure expected by `opsiconfd restore`."""
	now = datetime.now(tz=UTC)
	objects: dict[str, list[dict[str, Any]]] = {obj_class: [] for obj_class in OBJECT_CLASSES}
	for attribute, obj_class in OBJECT_CLASS_ATTRIBUTES.items():
		objects[obj_class] = [obj.to_hash() for obj in getattr(data, attribute)]
	return {
		"meta": {
			"type": "opsiconfd_backup",
			"version": "1",
			"opsiconfd_version": f"opsi-cli {__version__} (legacy file backend)",
			"timestamp": now.timestamp(),
			"datetime": now.strftime("%Y-%m-%d %H:%M:%S"),
			"node_name": socket.gethostname(),
			"fqdn": socket.getfqdn(),
			"host_id": server_id,
			"server_id": server_id,
		},
		"objects": objects,
		"config_files": {},
	}


def _default(value: Any) -> str:
	if isinstance(value, (datetime, date)):
		return value.isoformat()
	raise TypeError(f"Object of type {type(value).__name__} is not serializable")


def encode_data(data: dict[str, Any], encoding: Literal["msgpack", "json"]) -> bytes:
	if encoding == "json":
		return json.dumps(data, separators=(",", ":"), ensure_ascii=False, default=_default).encode("utf-8")
	return msgpack.packb(data, use_bin_type=True, default=_default)


def encrypt_data(data: bytes, password: str) -> bytes:
	"""Encrypt data in the layout used by opsiconfd: header, key salt, mac tag, nonce, ciphertext."""
	if not password:
		raise ValueError("Empty password")
	key_salt = os.urandom(KEY_SALT_SIZE)
	nonce = os.urandom(NONCE_SIZE)
	kdf = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=key_salt, iterations=PBKDF2_ITERATIONS)
	key = kdf.derive(password.encode("utf-8"))
	encrypted = AESGCM(key).encrypt(nonce, data, None)
	# AESGCM appends the mac tag to the ciphertext
	ciphertext, mac_tag = encrypted[:-MAC_TAG_SIZE], encrypted[-MAC_TAG_SIZE:]
	return b"".join((ENCRYPTION_HEADER, key_salt, mac_tag, nonce, ciphertext))


def write_backup_file(
	backup_file: Path,
	data: dict[str, Any],
	*,
	encoding: Literal["msgpack", "json"] = "msgpack",
	compression: Literal["lz4", "gz"] | None = "lz4",
	password: str | None = None,
	overwrite: bool = False,
) -> None:
	"""Encode, compress and encrypt the backup data and write it atomically to `backup_file`."""
	if backup_file.exists() and not overwrite:
		raise FileExistsError(f"Backup file '{backup_file}' already exists, use --overwrite to replace.")

	content = encode_data(data, encoding)
	if compression:
		content = compress(content, compression=compression)
	if password:
		content = encrypt_data(content, password)

	tmp_file = backup_file.with_name(f"{backup_file.name}.tmp")
	# The backup contains host keys, restrict access to the owner
	fd = os.open(tmp_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
	try:
		with os.fdopen(fd, "wb") as file:
			file.write(content)
		tmp_file.replace(backup_file)
	except BaseException:
		tmp_file.unlink(missing_ok=True)
		raise
