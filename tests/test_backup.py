# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
test_backup
"""

import json
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

import msgpack
import pytest
from click.testing import CliRunner
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from opsi.compression import decompress

from plugins.backup.python import cli, resolve_config_server_id
from plugins.backup.python.backup_writer import ENCRYPTION_HEADER
from plugins.backup.python.legacy_reader import LegacyFileBackendReader

CONTROL_FILE = """\
[Package]
version: 1
depends:

[Product]
type: localboot
id: testprod
name: Test product
description: A test
advice:
version: 1.0
priority: 0
licenseRequired: False
productClasses:
setupScript: setup.opsiscript
uninstallScript:
updateScript:
alwaysScript:
onceScript:
customScript:
userLoginScript:

[ProductProperty]
type: unicode
name: prop1
multivalue: False
editable: True
description: Property
values: ["a", "b"]
default: ["a"]

[Changelog]
testprod (1.0-1) testing; urgency=low

  * Initial

 -- Test <test@example.test>  Mon, 01 Jan 2024 10:00:00 +0000
"""


@pytest.fixture(autouse=True)
def no_dns_lookup() -> Generator[None]:
	with patch("socket.getfqdn", return_value="localhost.test.tld"):
		yield


def flatten_output(output: str) -> str:
	"""Remove the box drawing and line wrapping of rich error messages."""
	return " ".join(output.replace("│", " ").split())


def write_file(path: Path, content: str) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	path.write_text(content, encoding="utf-8")


@pytest.fixture
def legacy_backend(tmp_path: Path) -> tuple[Path, Path]:
	base_dir = tmp_path / "config"
	write_file(
		base_dir / "depots" / "depot.test.tld.ini",
		"[depotserver]\ndescription = The depot\nismasterdepot = true\n\n[depotshare]\nremoteurl = smb://depot.test.tld/opsi_depot\n"
		"\n[testprod-state]\nproducttype = LocalbootProduct\nproductversion = 1.0\npackageversion = 1\nlocked = false\n",
	)
	write_file(
		base_dir / "clients" / "client1.test.tld.ini",
		"[info]\ndescription = Client 1\nhardwareaddress = 00:11:22:33:44:55\n\n"
		'[generalconfig]\nclientconfig.depot.id = ["depot.test.tld"]\n\n'
		'[testprod-install]\nprop1 = ["b"]\n\n'
		"[testprod-state]\nproducttype = LocalbootProduct\nproductversion = 1.0\npackageversion = 1\nactionresult = successful\n\n"
		"[LocalbootProduct_product_states]\ntestprod = installed:none\n",
	)
	write_file(
		base_dir / "config.ini",
		'[clientconfig.depot.id]\ntype = UnicodeConfig\nmultivalue = false\neditable = true\npossiblevalues = ["depot.test.tld"]\n'
		'defaultvalues = ["depot.test.tld"]\n',
	)
	write_file(base_dir / "clientgroups.ini", "[group1]\ndescription = Group 1\nclient1.test.tld = 1\n")
	write_file(base_dir / "productgroups.ini", "")
	write_file(base_dir / "products" / "testprod_1.0-1.localboot", CONTROL_FILE)
	host_key_file = tmp_path / "pckeys"
	write_file(host_key_file, "depot.test.tld:" + "a" * 32 + "\nclient1.test.tld:" + "b" * 32 + "\n")
	return base_dir, host_key_file


def read_backup(backup_file: Path, password: str | None = None) -> dict:
	data = backup_file.read_bytes()
	if data.startswith(ENCRYPTION_HEADER):
		assert password
		pos = len(ENCRYPTION_HEADER)
		key_salt, mac_tag, nonce, ciphertext = data[pos : pos + 32], data[pos + 32 : pos + 48], data[pos + 48 : pos + 64], data[pos + 64 :]
		key = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32, salt=key_salt, iterations=200_000).derive(password.encode())
		data = AESGCM(key).decrypt(nonce, ciphertext + mac_tag, None)
	if data[:4].hex() == "04224d18":
		data = decompress(data, compression="lz4")
	elif data[:2].hex() == "1f8b":
		data = decompress(data, compression="gz")
	if data.startswith(b"{"):
		return json.loads(data)
	return msgpack.unpackb(data, raw=False)


def test_legacy_reader(legacy_backend: tuple[Path, Path]) -> None:
	base_dir, host_key_file = legacy_backend
	reader = LegacyFileBackendReader(base_dir=base_dir, host_key_file=host_key_file, config_server_id="depot.test.tld")
	assert reader.depot_ids() == ["depot.test.tld"]
	data = reader.read()
	assert data.counts() == {
		"hosts": 2,
		"products": 1,
		"configs": 1,
		"groups": 1,
		"product_dependencies": 0,
		"product_properties": 1,
		"product_on_depots": 1,
		"product_on_clients": 1,
		"product_property_states": 1,
		"config_states": 1,
		"objects_to_groups": 1,
	}
	assert {host.id: host.getType() for host in data.hosts} == {"depot.test.tld": "OpsiConfigserver", "client1.test.tld": "OpsiClient"}
	assert next(host for host in data.hosts if host.id == "client1.test.tld").to_hash()["opsiHostKey"] == "b" * 32


@pytest.mark.parametrize(
	"filename, password",
	[
		("backup.msgpack.lz4", None),
		("backup.json.gz", None),
		("backup.msgpack", None),
		("backup.msgpack.lz4.aes", "secret"),
		("backup.json.gz.aes", "secret"),
	],
)
def test_from_file_backend_backup_file(legacy_backend: tuple[Path, Path], tmp_path: Path, filename: str, password: str | None) -> None:
	base_dir, host_key_file = legacy_backend
	backup_file = tmp_path / filename
	args = ["from-file-backend", str(backup_file), "--base-dir", str(base_dir), "--host-key-file", str(host_key_file)]
	if password:
		args.extend(["--password", password])
	with patch("plugins.backup.python.get_opsi_conf_host_id", return_value=None):
		result = CliRunner().invoke(cli, args)
	assert result.exit_code == 0, result.output
	assert not backup_file.with_name(f"{filename}.tmp").exists()

	data = read_backup(backup_file, password)
	assert data["meta"]["type"] == "opsiconfd_backup"
	assert data["meta"]["version"] == "1"
	assert data["meta"]["server_id"] == "depot.test.tld"
	assert data["config_files"] == {}
	objects = data["objects"]
	assert [host["id"] for host in objects["Host"]] == ["depot.test.tld", "client1.test.tld"]
	assert objects["Host"][0]["type"] == "OpsiConfigserver"
	assert objects["Product"][0]["id"] == "testprod"
	assert objects["ProductOnClient"][0]["installationStatus"] == "installed"
	assert objects["ObjectToGroup"][0]["objectId"] == "client1.test.tld"
	assert objects["User"] == []
	assert objects["AuditSoftware"] == []


@pytest.mark.not_windows
def test_from_file_backend_file_permissions(legacy_backend: tuple[Path, Path], tmp_path: Path) -> None:
	base_dir, host_key_file = legacy_backend
	backup_file = tmp_path / "backup.msgpack.lz4"
	result = CliRunner().invoke(
		cli, ["from-file-backend", str(backup_file), "--base-dir", str(base_dir), "--host-key-file", str(host_key_file)]
	)
	assert result.exit_code == 0, result.output
	assert backup_file.stat().st_mode & 0o777 == 0o600


def test_from_file_backend_dry_run_writes_nothing(legacy_backend: tuple[Path, Path], tmp_path: Path) -> None:
	base_dir, host_key_file = legacy_backend
	backup_file = tmp_path / "backup.msgpack.lz4"
	with patch("plugins.backup.python.config") as config:
		config.dry_run = True
		result = CliRunner().invoke(
			cli, ["from-file-backend", str(backup_file), "--base-dir", str(base_dir), "--host-key-file", str(host_key_file)]
		)
	assert result.exit_code == 0, result.output
	assert not backup_file.exists()


def test_from_file_backend_existing_file(legacy_backend: tuple[Path, Path], tmp_path: Path) -> None:
	base_dir, host_key_file = legacy_backend
	backup_file = tmp_path / "backup.msgpack.lz4"
	backup_file.write_text("existing")
	args = ["from-file-backend", str(backup_file), "--base-dir", str(base_dir), "--host-key-file", str(host_key_file)]
	result = CliRunner().invoke(cli, args)
	assert result.exit_code != 0
	assert "already exists" in flatten_output(result.output)
	assert backup_file.read_text() == "existing"

	result = CliRunner().invoke(cli, [*args, "--overwrite"])
	assert result.exit_code == 0, result.output
	assert read_backup(backup_file)["meta"]["server_id"] == "depot.test.tld"


@pytest.mark.parametrize("filename", ["backup.txt", "backup.msgpack.zip", "backup.msgpack.lz4.aes"])
def test_from_file_backend_invalid_filename(legacy_backend: tuple[Path, Path], tmp_path: Path, filename: str) -> None:
	base_dir, host_key_file = legacy_backend
	result = CliRunner().invoke(
		cli, ["from-file-backend", str(tmp_path / filename), "--base-dir", str(base_dir), "--host-key-file", str(host_key_file)]
	)
	assert result.exit_code != 0
	assert not (tmp_path / filename).exists()


def test_from_file_backend_missing_base_dir(tmp_path: Path) -> None:
	result = CliRunner().invoke(cli, ["from-file-backend", str(tmp_path / "b.msgpack"), "--base-dir", str(tmp_path / "missing")])
	assert result.exit_code != 0
	assert "directory not found" in flatten_output(result.output)


def test_resolve_config_server_id() -> None:
	with patch("plugins.backup.python.get_opsi_conf_host_id", return_value="Depot2.test.tld"):
		assert resolve_config_server_id(["depot1.test.tld", "depot2.test.tld"]) == "depot2.test.tld"
	with patch("plugins.backup.python.get_opsi_conf_host_id", return_value=None), patch("socket.getfqdn", return_value="other.test.tld"):
		assert resolve_config_server_id(["depot1.test.tld"]) == "depot1.test.tld"
		assert resolve_config_server_id(["depot1.test.tld", "depot2.test.tld"], "DEPOT2.test.tld") == "depot2.test.tld"
		with pytest.raises(Exception, match="--config-server-id"):
			resolve_config_server_id(["depot1.test.tld", "depot2.test.tld"])
		with pytest.raises(Exception, match="not found"):
			resolve_config_server_id(["depot1.test.tld"], "unknown.test.tld")
