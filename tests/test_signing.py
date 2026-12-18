# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
test_signing
"""

from __future__ import annotations

import datetime
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import rich_click as click
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from opsi.crypt.signing import (
	EKU_OPSI_PACKAGE,
	EKU_OPSI_REPOSITORY_METADATA,
	get_pending_key_file,
	load_signing_identity,
	load_trust_store,
)
from opsi.crypt.ssl import cert_fingerprint_sha256
from opsi.opsi.package import read_package_signature_file
from opsi.system.file.operation import write_private_file

from plugins.signing.python import _detect_identity, install_cert, issue_cert, request_cert, revoke

from .conftest import PLATFORM
from .utils import run_cli


@pytest.mark.parametrize(
	"command",
	(
		["signing", "--help"],
		["signing", "cert", "--help"],
		["signing", "cert", "request", "--help"],
		["signing", "cert", "install", "--help"],
		["signing", "cert", "issue", "--help"],
		["signing", "cert", "revoke", "--help"],
		["signing", "package", "--help"],
		["signing", "package", "sign", "--help"],
		["signing", "package", "unsign", "--help"],
		["signing", "package", "verify", "--help"],
	),
)
def test_signing_help_does_not_crash(command: list[str]) -> None:
	# Regression test: OPSICLIGroup runs every group's own callback even for `--help` at any
	# nesting level, so any availability check placed in a group callback (instead of inside each
	# leaf subcommand) would swallow help output entirely for everything below it.
	exit_code, stdout, _stderr = run_cli(command, service_config=False)
	assert exit_code == 0
	assert "GLOBAL OPTIONS" in stdout


def test_detect_identity_prefers_sudo_user() -> None:
	with patch.dict(os.environ, {"SUDO_USER": "alice", "LOGNAME": "root", "USER": "root"}, clear=False):
		identity, reliable = _detect_identity()
	assert identity == "alice"
	assert reliable is True


def test_detect_identity_skips_root_env_vars() -> None:
	with (
		patch.dict(os.environ, {"SUDO_USER": "root", "LOGNAME": "root", "USER": "root"}, clear=False),
		patch("plugins.signing.python.os.getlogin", side_effect=OSError),
		patch("plugins.signing.python.getpass.getuser", return_value="root"),
		patch("plugins.signing.python.config") as mock_config,
	):
		mock_config.username = "adminuser"
		identity, reliable = _detect_identity()
	assert identity == "adminuser"
	assert reliable is False


def test_detect_identity_falls_back_to_root_when_nothing_else_available() -> None:
	with (
		patch.dict(os.environ, {"SUDO_USER": "root", "LOGNAME": "root", "USER": "root"}, clear=False),
		patch("plugins.signing.python.os.getlogin", side_effect=OSError),
		patch("plugins.signing.python.getpass.getuser", return_value="root"),
		patch("plugins.signing.python.config") as mock_config,
	):
		mock_config.username = None
		identity, reliable = _detect_identity()
	assert identity == "root"
	assert reliable is False


def _invoke(command: click.Command, **kwargs: Any) -> Any:
	assert command.callback is not None
	return command.callback(**kwargs)


def _issue_cert_for_csr(csr: x509.CertificateSigningRequest, *, days: int = 365, include_root: bool = False) -> bytes:
	"""Build a throwaway intermediate (and optionally root) CA and issue a leaf cert for csr's public key."""
	now = datetime.datetime.now(datetime.UTC)
	root_key = ec.generate_private_key(ec.SECP384R1())
	root_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Root CA")])
	root_cert = (
		x509.CertificateBuilder()
		.subject_name(root_subject)
		.issuer_name(root_subject)
		.public_key(root_key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now)
		.not_valid_after(now + datetime.timedelta(days=3650))
		.add_extension(x509.BasicConstraints(ca=True, path_length=1), critical=True)
		.sign(root_key, hashes.SHA384())
	)
	intermediate_key = ec.generate_private_key(ec.SECP384R1())
	intermediate_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Intermediate CA")])
	intermediate_cert = (
		x509.CertificateBuilder()
		.subject_name(intermediate_subject)
		.issuer_name(root_subject)
		.public_key(intermediate_key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now)
		.not_valid_after(now + datetime.timedelta(days=3650))
		.add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
		.sign(root_key, hashes.SHA384())
	)
	leaf_cert = (
		x509.CertificateBuilder()
		.subject_name(csr.subject)
		.issuer_name(intermediate_subject)
		.public_key(csr.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now)
		.not_valid_after(now + datetime.timedelta(days=days))
		.add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
		.add_extension(
			x509.KeyUsage(
				digital_signature=True,
				content_commitment=False,
				key_encipherment=False,
				data_encipherment=False,
				key_agreement=False,
				key_cert_sign=False,
				crl_sign=False,
				encipher_only=False,
				decipher_only=False,
			),
			critical=True,
		)
		.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING, EKU_OPSI_PACKAGE]), critical=False)
		.sign(intermediate_key, hashes.SHA384())
	)
	chain = [leaf_cert, intermediate_cert, *([root_cert] if include_root else [])]
	return b"".join(cert.public_bytes(serialization.Encoding.PEM) for cert in chain)


@pytest.fixture
def signing_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
	"""
	get_signing_dir() resolves from $XDG_CONFIG_HOME on Linux/macOS and %APPDATA% on Windows, not
	an importable name - setting both env vars (instead of monkeypatching
	plugins.signing.python.get_signing_dir) works for both a direct callback call and a full
	run_cli() invocation, which may reload the plugin module fresh, on every platform.
	"""
	monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
	monkeypatch.setenv("APPDATA", str(tmp_path))
	return tmp_path / "opsi" / "signing"


def test_request_cert_creates_key_and_csr(signing_dir: Path, tmp_path: Path) -> None:
	csr_file = tmp_path / "request.csr"

	_invoke(request_cert, name="tester", organization="uib", algorithm="ML-DSA-87", out=csr_file, no_passphrase=True, force=False)

	key_file = get_pending_key_file()
	assert key_file.exists()
	if PLATFORM != "windows":
		# Windows has no POSIX permission bits, its access is restricted with an ACL instead
		assert oct(key_file.stat().st_mode)[-3:] == "600"
	assert b"-----BEGIN PRIVATE KEY-----" in key_file.read_bytes()

	csr = x509.load_pem_x509_csr(csr_file.read_bytes())
	assert csr.subject.rfc4514_string() == "O=uib,CN=tester"
	eku = csr.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
	assert EKU_OPSI_PACKAGE in eku


def test_request_cert_ecdsa_algorithm(signing_dir: Path, tmp_path: Path) -> None:
	csr_file = tmp_path / "request.csr"

	_invoke(request_cert, name="tester", organization=None, algorithm="ECDSA-SHA384", out=csr_file, no_passphrase=True, force=False)

	csr = x509.load_pem_x509_csr(csr_file.read_bytes())
	assert isinstance(csr.public_key(), ec.EllipticCurvePublicKey)


def test_request_cert_refuses_without_force_when_key_exists(signing_dir: Path, tmp_path: Path) -> None:
	key_file = get_pending_key_file()
	key_file.parent.mkdir(parents=True)
	key_file.write_text("existing", encoding="ascii")

	with pytest.raises(click.ClickException):
		_invoke(
			request_cert, name="tester", organization=None, algorithm="ML-DSA-87", out=tmp_path / "out.csr", no_passphrase=True, force=False
		)


def test_request_cert_force_overwrites_existing_key(signing_dir: Path, tmp_path: Path) -> None:
	key_file = get_pending_key_file()
	key_file.parent.mkdir(parents=True)
	key_file.write_text("existing", encoding="ascii")

	_invoke(request_cert, name="tester", organization=None, algorithm="ML-DSA-87", out=tmp_path / "out.csr", no_passphrase=True, force=True)

	assert b"existing" not in key_file.read_bytes()


def test_install_cert_requires_pending_key(signing_dir: Path, tmp_path: Path) -> None:
	other_key = ec.generate_private_key(ec.SECP384R1())
	other_csr = x509.CertificateSigningRequestBuilder(
		subject_name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "someone-else")])
	).sign(other_key, hashes.SHA384())
	cert_file = tmp_path / "issued.pem"
	cert_file.write_bytes(_issue_cert_for_csr(other_csr))

	with pytest.raises(click.ClickException):
		_invoke(install_cert, cert_file=cert_file)


def test_request_cert_refuses_existing_csr_file_without_force(signing_dir: Path, tmp_path: Path) -> None:
	csr_file = tmp_path / "request.csr"
	csr_file.write_text("existing", encoding="ascii")

	with pytest.raises(click.ClickException, match="already exists"):
		_invoke(request_cert, name="tester", organization=None, algorithm="ML-DSA-87", out=csr_file, no_passphrase=True, force=False)

	assert csr_file.read_text(encoding="ascii") == "existing"
	assert not get_pending_key_file().exists()


def test_request_cert_reports_a_csr_file_that_cannot_be_written(signing_dir: Path, tmp_path: Path) -> None:
	with pytest.raises(click.ClickException, match="Could not write the CSR"):
		_invoke(
			request_cert,
			name="tester",
			organization=None,
			algorithm="ML-DSA-87",
			out=tmp_path / "missing" / "r.csr",
			no_passphrase=True,
			force=False,
		)

	assert not get_pending_key_file().exists()


def test_request_cert_needs_a_passphrase_source_in_non_interactive_mode(
	signing_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	monkeypatch.delenv("OPSI_SIGNING_PASSPHRASE", raising=False)
	monkeypatch.delenv("OPSI_SIGNING_PASSPHRASE_FILE", raising=False)

	with patch("plugins.signing.python.config") as mock_config, pytest.raises(click.ClickException, match="passphrase is required"):
		mock_config.interactive = False
		_invoke(
			request_cert, name="tester", organization=None, algorithm="ML-DSA-87", out=tmp_path / "r.csr", no_passphrase=False, force=False
		)

	assert not get_pending_key_file().exists()


def test_request_cert_asks_for_the_passphrase_in_interactive_mode(
	signing_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	monkeypatch.delenv("OPSI_SIGNING_PASSPHRASE", raising=False)
	monkeypatch.delenv("OPSI_SIGNING_PASSPHRASE_FILE", raising=False)

	with (
		patch("plugins.signing.python.config") as mock_config,
		patch("plugins.signing.python.click.prompt", return_value="secret") as prompt,
	):
		mock_config.interactive = True
		_invoke(
			request_cert, name="tester", organization=None, algorithm="ML-DSA-87", out=tmp_path / "r.csr", no_passphrase=False, force=False
		)

	assert prompt.call_args.kwargs["confirmation_prompt"] is True
	assert b"ENCRYPTED PRIVATE KEY" in get_pending_key_file().read_bytes()


@pytest.fixture
def requested_cert(signing_dir: Path, tmp_path: Path) -> Path:
	"""Runs 'cert request' without a passphrase and returns the CSR file."""
	csr_file = tmp_path / "request.csr"
	_invoke(request_cert, name="tester", organization=None, algorithm="ML-DSA-87", out=csr_file, no_passphrase=True, force=False)
	return csr_file


def _issued_cert_file(csr_file: Path, tmp_path: Path, name: str = "issued.pem") -> Path:
	cert_file = tmp_path / name
	cert_file.write_bytes(_issue_cert_for_csr(x509.load_pem_x509_csr(csr_file.read_bytes())))
	return cert_file


def _build_issuing_ca(tmp_path: Path, *, purpose: x509.ObjectIdentifier = EKU_OPSI_PACKAGE, valid_days: int = 3650) -> tuple[Path, Path]:
	"""Builds a throwaway intermediate CA usable with 'cert issue' (path length 0, key_cert_sign, matching EKU) and
	writes its key and certificate to files, returned as (ca_key_file, ca_cert_file)."""
	now = datetime.datetime.now(datetime.UTC)
	ca_key = ec.generate_private_key(ec.SECP384R1())
	ca_subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test Issuing CA")])
	ca_cert = (
		x509.CertificateBuilder()
		.subject_name(ca_subject)
		.issuer_name(ca_subject)
		.public_key(ca_key.public_key())
		.serial_number(x509.random_serial_number())
		.not_valid_before(now)
		.not_valid_after(now + datetime.timedelta(days=valid_days))
		.add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
		.add_extension(
			x509.KeyUsage(
				digital_signature=False,
				content_commitment=False,
				key_encipherment=False,
				data_encipherment=False,
				key_agreement=False,
				key_cert_sign=True,
				crl_sign=True,
				encipher_only=False,
				decipher_only=False,
			),
			critical=True,
		)
		.add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.CODE_SIGNING, purpose]), critical=False)
		.sign(ca_key, hashes.SHA384())
	)
	ca_key_file = tmp_path / "ca-key.pem"
	# write_private_file() restricts access to the current user on both POSIX (chmod) and
	# Windows (ACL), unlike a plain write_bytes() + chmod() which is a no-op on Windows and
	# leaves the file with whatever (too open) ACL the temp directory already has.
	write_private_file(
		ca_key_file,
		ca_key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()),
		overwrite=True,
	)
	ca_cert_file = tmp_path / "ca-cert.pem"
	ca_cert_file.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
	return ca_key_file, ca_cert_file


def test_install_cert_refuses_mismatched_key(requested_cert: Path, tmp_path: Path) -> None:
	other_key = ec.generate_private_key(ec.SECP384R1())
	other_csr = x509.CertificateSigningRequestBuilder(
		subject_name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "someone-else")])
	).sign(other_key, hashes.SHA384())
	mismatched = tmp_path / "mismatched.pem"
	mismatched.write_bytes(_issue_cert_for_csr(other_csr))

	with pytest.raises(click.ClickException, match="does not belong to the pending key"):
		_invoke(install_cert, cert_file=mismatched)

	assert get_pending_key_file().exists()


def test_install_cert_reports_a_file_without_certificate(requested_cert: Path, tmp_path: Path) -> None:
	garbage = tmp_path / "garbage.pem"
	garbage.write_text("not a certificate", encoding="ascii")

	with pytest.raises(click.ClickException):
		_invoke(install_cert, cert_file=garbage)


def test_install_cert_happy_path(requested_cert: Path, signing_dir: Path, tmp_path: Path) -> None:
	# Runs in non-interactive mode, so it would fail if it asked for a passphrase of the unencrypted key
	_invoke(install_cert, cert_file=_issued_cert_file(requested_cert, tmp_path))

	installed = x509.load_pem_x509_certificates((signing_dir / "signing-cert.pem").read_bytes())
	assert installed[0].subject.rfc4514_string() == "CN=tester"
	# Only the leaf and the intermediate remain, the root is not stored
	assert len(installed) == 2
	assert not get_pending_key_file().exists()


@pytest.mark.parametrize("passphrase_file_content", ["secret", " pass phrase \n"], ids=["plain", "with-spaces"])
def test_request_and_install_cert_with_passphrase_file(
	signing_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, passphrase_file_content: str
) -> None:
	# The passphrase must be the same one python-opsi finds when it loads the key later,
	# including spaces around it that only the line break at the end is not part of.
	passphrase_file = tmp_path / "passphrase"
	passphrase_file.write_text(passphrase_file_content, encoding="utf-8")
	monkeypatch.setenv("OPSI_SIGNING_PASSPHRASE_FILE", str(passphrase_file))
	csr_file = tmp_path / "request.csr"

	_invoke(request_cert, name="tester", organization=None, algorithm="ECDSA-SHA384", out=csr_file, no_passphrase=False, force=False)
	assert b"ENCRYPTED PRIVATE KEY" in get_pending_key_file().read_bytes()
	_invoke(install_cert, cert_file=_issued_cert_file(csr_file, tmp_path))

	identity = load_signing_identity(signing_dir)
	assert identity.cert_chain[0].subject.rfc4514_string() == "CN=tester"


def test_install_cert_reports_details(requested_cert: Path, tmp_path: Path) -> None:
	issued = _issued_cert_file(requested_cert, tmp_path)

	# console_print()'s default output_type (MESSAGE) goes to stderr, not stdout - see opsicli/io.py.
	exit_code, _stdout, stderr = run_cli(["signing", "cert", "install", str(issued)], service_config=False)

	assert exit_code == 0
	assert "CN=tester" in stderr
	assert "method: ML-DSA-87" in stderr
	assert "valid:" in stderr
	assert "fingerprint:" in stderr


def test_issue_cert_rejects_ca_config(requested_cert: Path, tmp_path: Path) -> None:
	_, ca_cert_file = _build_issuing_ca(tmp_path)
	ca_config_file = tmp_path / "signing.toml"
	ca_config_file.write_text("[key]\nsource = 'external'\n", encoding="utf-8")

	with pytest.raises(click.ClickException, match="not supported yet"):
		_invoke(
			issue_cert,
			csr=requested_cert,
			ca_cert=ca_cert_file,
			ca_key=None,
			ca_config=ca_config_file,
			purpose="package",
			days=None,
			out=tmp_path / "out.pem",
			yes=True,
		)


def test_issue_cert_requires_ca_key_or_ca_config(requested_cert: Path, tmp_path: Path) -> None:
	_, ca_cert_file = _build_issuing_ca(tmp_path)

	with pytest.raises(click.ClickException, match="Exactly one of"):
		_invoke(
			issue_cert,
			csr=requested_cert,
			ca_cert=ca_cert_file,
			ca_key=None,
			ca_config=None,
			purpose="package",
			days=None,
			out=tmp_path / "out.pem",
			yes=True,
		)


def test_issue_cert_rejects_a_mismatched_signing_key_source(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path)

	with (
		patch("plugins.signing.python.config") as mock_config,
		pytest.raises(click.ClickException, match="--signing-key-source is 'external'"),
	):
		mock_config.signing_key_source = "external"
		_invoke(
			issue_cert,
			csr=requested_cert,
			ca_cert=ca_cert_file,
			ca_key=ca_key_file,
			ca_config=None,
			purpose="package",
			days=None,
			out=tmp_path / "out.pem",
			yes=True,
		)

	assert not (tmp_path / "out.pem").exists()


def test_issue_cert_rejects_the_reserved_pkcs11_key_source(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path)

	with (
		patch("plugins.signing.python.config") as mock_config,
		pytest.raises(click.ClickException, match="reserved and not implemented yet"),
	):
		mock_config.signing_key_source = "pkcs11"
		_invoke(
			issue_cert,
			csr=requested_cert,
			ca_cert=ca_cert_file,
			ca_key=ca_key_file,
			ca_config=None,
			purpose="package",
			days=None,
			out=tmp_path / "out.pem",
			yes=True,
		)

	assert not (tmp_path / "out.pem").exists()


def test_issue_cert_refuses_to_overwrite_an_existing_out_file(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path)
	out_file = tmp_path / "out.pem"
	out_file.write_text("existing", encoding="ascii")

	with pytest.raises(click.ClickException, match="already exists"):
		_invoke(
			issue_cert,
			csr=requested_cert,
			ca_cert=ca_cert_file,
			ca_key=ca_key_file,
			ca_config=None,
			purpose="package",
			days=None,
			out=out_file,
			yes=True,
		)

	assert out_file.read_text(encoding="ascii") == "existing"


def test_issue_cert_requires_yes_in_non_interactive_mode(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path)

	with patch("plugins.signing.python.config") as mock_config, pytest.raises(click.ClickException, match="Pass --yes"):
		mock_config.interactive = False
		mock_config.signing_key_source = "auto"
		_invoke(
			issue_cert,
			csr=requested_cert,
			ca_cert=ca_cert_file,
			ca_key=ca_key_file,
			ca_config=None,
			purpose="package",
			days=None,
			out=tmp_path / "out.pem",
			yes=False,
		)

	assert not (tmp_path / "out.pem").exists()


def test_issue_cert_prompts_for_confirmation_and_aborts_when_declined(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path)
	out_file = tmp_path / "out.pem"

	with (
		patch("plugins.signing.python.config") as mock_config,
		patch("plugins.signing.python.click.confirm", side_effect=click.Abort) as confirm,
	):
		mock_config.interactive = True
		mock_config.signing_key_source = "auto"
		with pytest.raises(click.Abort):
			_invoke(
				issue_cert,
				csr=requested_cert,
				ca_cert=ca_cert_file,
				ca_key=ca_key_file,
				ca_config=None,
				purpose="package",
				days=None,
				out=out_file,
				yes=False,
			)

	confirm.assert_called_once()
	assert not out_file.exists()


def test_issue_cert_creates_and_writes_the_chain(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path)
	out_file = tmp_path / "out.pem"

	_invoke(
		issue_cert,
		csr=requested_cert,
		ca_cert=ca_cert_file,
		ca_key=ca_key_file,
		ca_config=None,
		purpose="package",
		days=30,
		out=out_file,
		yes=True,
	)

	chain = x509.load_pem_x509_certificates(out_file.read_bytes())
	assert len(chain) == 2
	assert chain[0].subject.rfc4514_string() == "CN=tester"
	assert chain[1].subject.rfc4514_string() == "CN=Test Issuing CA"
	assert (chain[0].not_valid_after_utc - chain[0].not_valid_before_utc).days == 30


def test_issue_cert_reports_details(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path)
	out_file = tmp_path / "out.pem"

	exit_code, _stdout, stderr = run_cli(
		[
			"signing",
			"cert",
			"issue",
			str(requested_cert),
			"--ca-cert",
			str(ca_cert_file),
			"--ca-key",
			str(ca_key_file),
			"--out",
			str(out_file),
			"--yes",
		],
		service_config=False,
	)

	assert exit_code == 0
	assert "CN=tester" in stderr
	assert "purpose: package" in stderr
	assert "method: " in stderr
	assert "Issued the certificate." in stderr
	assert "fingerprint:" in stderr


def test_issue_cert_repository_metadata_purpose(requested_cert: Path, tmp_path: Path) -> None:
	ca_key_file, ca_cert_file = _build_issuing_ca(tmp_path, purpose=EKU_OPSI_REPOSITORY_METADATA)
	out_file = tmp_path / "out.pem"

	_invoke(
		issue_cert,
		csr=requested_cert,
		ca_cert=ca_cert_file,
		ca_key=ca_key_file,
		ca_config=None,
		purpose="repository-metadata",
		days=None,
		out=out_file,
		yes=True,
	)

	issued = x509.load_pem_x509_certificates(out_file.read_bytes())[0]
	eku = issued.extensions.get_extension_for_class(x509.ExtendedKeyUsage).value
	assert EKU_OPSI_REPOSITORY_METADATA in eku


def test_revoke_blocks_a_new_fingerprint(tmp_path: Path) -> None:
	local_file = tmp_path / "trust.toml"
	fingerprint = "a" * 64

	_invoke(revoke, fingerprint=fingerprint, local=local_file)

	assert fingerprint in local_file.read_text(encoding="utf-8")


def test_revoke_reports_when_already_blocked(tmp_path: Path) -> None:
	local_file = tmp_path / "trust.toml"
	fingerprint = "b" * 64
	_invoke(revoke, fingerprint=fingerprint, local=local_file)

	exit_code, _stdout, stderr = run_cli(["signing", "cert", "revoke", fingerprint, "--local", str(local_file)], service_config=False)

	assert exit_code == 0
	assert "already blocked" in stderr


def test_revoke_rejects_an_invalid_fingerprint(tmp_path: Path) -> None:
	with pytest.raises(click.ClickException, match="not a valid SHA-256 fingerprint"):
		_invoke(revoke, fingerprint="not-a-fingerprint", local=tmp_path / "trust.toml")


def test_revoke_is_picked_up_by_load_trust_store(requested_cert: Path, tmp_path: Path) -> None:
	cert = x509.load_pem_x509_certificates(_issue_cert_for_csr(x509.load_pem_x509_csr(requested_cert.read_bytes())))[0]
	fingerprint = cert_fingerprint_sha256(cert)
	local_file = tmp_path / "trust.toml"

	_invoke(revoke, fingerprint=fingerprint, local=local_file)

	store = load_trust_store(local=local_file)
	assert store.is_revoked(cert)


@pytest.fixture
def installed_identity(requested_cert: Path, signing_dir: Path, tmp_path: Path) -> Path:
	"""Installs a full signing identity (request + install, unencrypted key) and returns the signing directory."""
	_invoke(install_cert, cert_file=_issued_cert_file(requested_cert, tmp_path))
	return signing_dir


_TEST_PACKAGE_CONTROL_TOML = """[Package]
version = 1

[Product]
type = "LocalbootProduct"
id = "signing-testproduct"
name = "Signing Test Product"
version = "1.0"
"""


@pytest.fixture
def test_package_archive(tmp_path: Path) -> Path:
	"""Builds a minimal real .opsi package archive (via 'package make') to sign in tests."""
	source_dir = tmp_path / "source" / "signing-testproduct" / "OPSI"
	source_dir.mkdir(parents=True)
	(source_dir / "control.toml").write_text(_TEST_PACKAGE_CONTROL_TOML, encoding="utf-8")
	build_dir = tmp_path / "build"
	build_dir.mkdir()
	exit_code, _stdout, stderr = run_cli(["package", "make", str(source_dir.parent), str(build_dir)], service_config=False)
	assert exit_code == 0, stderr
	return build_dir / "signing-testproduct_1.0-1.opsi"


def test_package_make_sign_signs_before_md5_and_zsync(installed_identity: Path, tmp_path: Path) -> None:
	source_dir = tmp_path / "source" / "signing-testproduct" / "OPSI"
	source_dir.mkdir(parents=True)
	(source_dir / "control.toml").write_text(_TEST_PACKAGE_CONTROL_TOML, encoding="utf-8")
	build_dir = tmp_path / "build"
	build_dir.mkdir()

	exit_code, _stdout, stderr = run_cli(["package", "make", str(source_dir.parent), str(build_dir), "--sign"], service_config=False)

	assert exit_code == 0, stderr
	assert "Signed as 'CN=tester'" in stderr
	package_archive = build_dir / "signing-testproduct_1.0-1.opsi"
	doc = read_package_signature_file(package_archive)
	assert doc is not None
	assert len(doc["signatures"]) == 1
	assert package_archive.with_suffix(".opsi.md5").exists()
	assert package_archive.with_suffix(".opsi.zsync").exists()


def test_package_make_sign_requires_a_signing_identity(signing_dir: Path, tmp_path: Path) -> None:
	source_dir = tmp_path / "source" / "signing-testproduct" / "OPSI"
	source_dir.mkdir(parents=True)
	(source_dir / "control.toml").write_text(_TEST_PACKAGE_CONTROL_TOML, encoding="utf-8")
	build_dir = tmp_path / "build"
	build_dir.mkdir()

	exit_code, _stdout, stderr = run_cli(["package", "make", str(source_dir.parent), str(build_dir), "--sign"], service_config=False)

	assert exit_code != 0
	assert "No signing identity found" in stderr
	assert not any(build_dir.iterdir())


def test_package_make_without_sign_does_not_sign(tmp_path: Path) -> None:
	source_dir = tmp_path / "source" / "signing-testproduct" / "OPSI"
	source_dir.mkdir(parents=True)
	(source_dir / "control.toml").write_text(_TEST_PACKAGE_CONTROL_TOML, encoding="utf-8")
	build_dir = tmp_path / "build"
	build_dir.mkdir()

	exit_code, _stdout, stderr = run_cli(["package", "make", str(source_dir.parent), str(build_dir)], service_config=False)

	assert exit_code == 0, stderr
	package_archive = build_dir / "signing-testproduct_1.0-1.opsi"
	assert read_package_signature_file(package_archive) is None


def test_sign_package_creates_the_first_signature(installed_identity: Path, test_package_archive: Path) -> None:
	exit_code, _stdout, stderr = run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	assert "Signed" in stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert len(doc["signatures"]) == 1
	assert test_package_archive.with_suffix(".opsi.md5").exists()
	assert test_package_archive.with_suffix(".opsi.zsync").exists()


def test_sign_package_shows_the_resolved_key_source(installed_identity: Path, test_package_archive: Path) -> None:
	exit_code, _stdout, stderr = run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	assert "Using the 'file' key source." in stderr


def test_sign_package_rejects_the_reserved_pkcs11_key_source(installed_identity: Path, test_package_archive: Path) -> None:
	exit_code, _stdout, stderr = run_cli(
		["--signing-key-source", "pkcs11", "signing", "package", "sign", str(test_package_archive)], service_config=False
	)

	assert exit_code != 0
	assert "reserved and not implemented yet" in stderr
	assert read_package_signature_file(test_package_archive) is None


def test_sign_package_key_source_overrides_signing_toml(installed_identity: Path, test_package_archive: Path) -> None:
	config_file = installed_identity / "signing.toml"
	config_file.write_text('[key]\nsource = "external"\n[external]\ncommand = ["/bin/false"]\nalgorithm = "ML-DSA-87"\n', encoding="utf-8")
	config_file.chmod(0o600)

	exit_code, _stdout, stderr = run_cli(
		["--signing-key-source", "file", "signing", "package", "sign", str(test_package_archive)], service_config=False
	)

	assert exit_code == 0, stderr
	assert "Using the 'file' key source." in stderr


def test_request_cert_rejects_the_external_key_source(signing_dir: Path, tmp_path: Path) -> None:
	out = tmp_path / "request.csr"

	exit_code, _stdout, stderr = run_cli(
		["--signing-key-source", "external", "signing", "cert", "request", "--name", "tester", "--no-passphrase", "--out", str(out)],
		service_config=False,
	)

	assert exit_code != 0
	assert "cannot create a key with the key source 'external'" in stderr
	assert not out.exists()
	assert not get_pending_key_file().exists()


def test_package_make_sign_rejects_the_reserved_pkcs11_key_source(signing_dir: Path, tmp_path: Path) -> None:
	source_dir = tmp_path / "source" / "signing-testproduct" / "OPSI"
	source_dir.mkdir(parents=True)
	(source_dir / "control.toml").write_text(_TEST_PACKAGE_CONTROL_TOML, encoding="utf-8")
	build_dir = tmp_path / "build"
	build_dir.mkdir()

	exit_code, _stdout, stderr = run_cli(
		["--signing-key-source", "pkcs11", "package", "make", str(source_dir.parent), str(build_dir), "--sign"], service_config=False
	)

	assert exit_code != 0
	assert "reserved and not implemented yet" in stderr
	assert not any(build_dir.iterdir())


def test_package_info_reports_no_signatures_for_an_unsigned_package(test_package_archive: Path) -> None:
	exit_code, stdout, stderr = run_cli(["package", "info", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	assert "signature_count: 0" in stdout


def test_package_info_shows_the_signature_of_a_signed_package(installed_identity: Path, test_package_archive: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	exit_code, stdout, stderr = run_cli(["--attributes", "all", "package", "info", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	assert "signature_count: 1" in stdout
	# rich wraps long lines, so check the pieces rather than one exact substring
	stdout_nowrap = stdout.replace("\n", "")
	assert "signer: CN=tester" in stdout_nowrap
	assert "method: ML-DSA-87" in stdout_nowrap
	assert "fingerprint:" in stdout_nowrap
	assert "validity:" in stdout_nowrap
	assert "state:" in stdout_nowrap


def test_sign_package_default_replaces_a_signature_from_the_same_identity(installed_identity: Path, test_package_archive: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	exit_code, _stdout, stderr = run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert len(doc["signatures"]) == 1


def _install_identity(name: str, tmp_path: Path) -> None:
	"""Requests and installs a further signing identity under the current signing_dir, for a different CN."""
	csr_file = tmp_path / f"request-{name}.csr"
	_invoke(request_cert, name=name, organization=None, algorithm="ML-DSA-87", out=csr_file, no_passphrase=True, force=True)
	_invoke(install_cert, cert_file=_issued_cert_file(csr_file, tmp_path, name=f"issued-{name}.pem"))


def test_sign_package_adds_a_signature_from_a_different_identity(
	installed_identity: Path, test_package_archive: Path, tmp_path: Path
) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)
	_install_identity("second-signer", tmp_path)

	exit_code, _stdout, stderr = run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert len(doc["signatures"]) == 2
	assert {entry["signer"] for entry in doc["signatures"]} == {"CN=tester", "CN=second-signer"}


def test_sign_package_replace_discards_existing_signatures(installed_identity: Path, test_package_archive: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	exit_code, _stdout, stderr = run_cli(["signing", "package", "sign", "--replace", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert len(doc["signatures"]) == 1


def test_sign_package_requires_a_signing_identity(signing_dir: Path, test_package_archive: Path) -> None:
	exit_code, _stdout, stderr = run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	assert exit_code != 0
	assert "No signing identity found" in stderr


def test_sign_package_reports_a_failure_without_stopping_the_other_packages(
	installed_identity: Path, test_package_archive: Path, tmp_path: Path
) -> None:
	broken = tmp_path / "broken.opsi"
	broken.write_bytes(b"not an OPSI package")

	exit_code, _stdout, stderr = run_cli(["signing", "package", "sign", str(broken), str(test_package_archive)], service_config=False)

	assert exit_code == 1
	# rich wraps long lines, so check the pieces rather than one exact substring
	assert "Failed to sign" in stderr
	assert broken.name in stderr


def _leaf_fingerprint(package_path: Path, index: int = 0) -> str:
	doc = read_package_signature_file(package_path)
	assert doc is not None
	cert = x509.load_pem_x509_certificate(doc["signatures"][index]["certificates"][0].encode("ascii"))
	return cert_fingerprint_sha256(cert)


def test_unsign_package_requires_exactly_one_selection(installed_identity: Path, test_package_archive: Path) -> None:
	exit_code, _stdout, stderr = run_cli(["signing", "package", "unsign", str(test_package_archive)], service_config=False)

	assert exit_code != 0
	assert "exactly one" in stderr


def test_unsign_package_rejects_combined_selections(installed_identity: Path, test_package_archive: Path) -> None:
	exit_code, _stdout, stderr = run_cli(
		["signing", "package", "unsign", "--all", "--expired", str(test_package_archive)], service_config=False
	)

	assert exit_code != 0
	assert "exactly one" in stderr


def test_unsign_package_all_removes_the_signature_file(installed_identity: Path, test_package_archive: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	exit_code, _stdout, stderr = run_cli(["signing", "package", "unsign", "--all", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	assert "Removed" in stderr
	assert read_package_signature_file(test_package_archive) is None
	assert test_package_archive.with_suffix(".opsi.md5").exists()
	assert test_package_archive.with_suffix(".opsi.zsync").exists()


def test_unsign_package_by_signer_keeps_other_entries(installed_identity: Path, test_package_archive: Path, tmp_path: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)
	_install_identity("second-signer", tmp_path)
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	exit_code, _stdout, stderr = run_cli(
		["signing", "package", "unsign", "--signer", "CN=second-signer", str(test_package_archive)], service_config=False
	)

	assert exit_code == 0, stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert [entry["signer"] for entry in doc["signatures"]] == ["CN=tester"]


def test_unsign_package_by_fingerprint_removes_only_that_entry(
	installed_identity: Path, test_package_archive: Path, tmp_path: Path
) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)
	fingerprint = _leaf_fingerprint(test_package_archive)
	_install_identity("second-signer", tmp_path)
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	exit_code, _stdout, stderr = run_cli(
		["signing", "package", "unsign", "--fingerprint", fingerprint, str(test_package_archive)], service_config=False
	)

	assert exit_code == 0, stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert [entry["signer"] for entry in doc["signatures"]] == ["CN=second-signer"]


def test_unsign_package_expired_reports_no_matches_when_nothing_is_expired(installed_identity: Path, test_package_archive: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)

	exit_code, _stdout, stderr = run_cli(["signing", "package", "unsign", "--expired", str(test_package_archive)], service_config=False)

	assert exit_code == 0, stderr
	assert "No matching signature entries" in stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert len(doc["signatures"]) == 1


def test_unsign_package_dry_run_does_not_change_the_package(installed_identity: Path, test_package_archive: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)
	md5_file = test_package_archive.with_suffix(".opsi.md5")
	md5_before = md5_file.read_bytes()

	exit_code, _stdout, stderr = run_cli(
		["--dry-run", "signing", "package", "unsign", "--all", str(test_package_archive)], service_config=False
	)

	assert exit_code == 0, stderr
	assert "Would remove" in stderr
	doc = read_package_signature_file(test_package_archive)
	assert doc is not None
	assert len(doc["signatures"]) == 1
	assert md5_file.read_bytes() == md5_before


def test_unsign_package_reports_a_failure_without_stopping_the_other_packages(
	installed_identity: Path, test_package_archive: Path, tmp_path: Path
) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)
	broken = tmp_path / "broken.opsi"
	broken.write_bytes(b"not an OPSI package")

	exit_code, _stdout, stderr = run_cli(
		["signing", "package", "unsign", "--all", str(broken), str(test_package_archive)], service_config=False
	)

	assert exit_code == 1
	assert "Failed to unsign" in stderr
	assert broken.name in stderr
	assert read_package_signature_file(test_package_archive) is None


def test_verify_package_reports_a_package_without_a_signature(test_package_archive: Path) -> None:
	exit_code, _stdout, stderr = run_cli(["signing", "package", "verify", str(test_package_archive)], service_config=False)

	assert exit_code != 0
	assert "OPSI_SIGNATURE.json is missing" in stderr


def test_verify_package_reports_an_untrusted_signer_and_fails(installed_identity: Path, test_package_archive: Path) -> None:
	run_cli(["signing", "package", "sign", str(test_package_archive)], service_config=False)
	fingerprint = _leaf_fingerprint(test_package_archive)

	# The test sandbox has no trust.toml at the real system paths, so the trust store has no
	# anchors - the signer is genuinely untrusted here, regardless of its own validity.
	exit_code, _stdout, stderr = run_cli(["signing", "package", "verify", str(test_package_archive)], service_config=False)

	assert exit_code != 0
	assert "signer: CN=tester" in stderr
	assert f"fingerprint: {fingerprint}" in stderr
	assert "method: ML-DSA-87" in stderr
	assert "validity:" in stderr
	assert "state: " in stderr
	assert "trusted root" in stderr


def test_verify_package_reports_a_corrupted_package_without_stopping_the_others(tmp_path: Path, test_package_archive: Path) -> None:
	# A corrupted archive is reported through the normal result (valid=False, no signers), not
	# raised as an exception - _verify_package() in python-opsi handles this gracefully.
	broken = tmp_path / "broken.opsi"
	broken.write_bytes(b"not an OPSI package")

	exit_code, _stdout, stderr = run_cli(["signing", "package", "verify", str(broken), str(test_package_archive)], service_config=False)

	assert exit_code == 1
	# rich wraps long lines, so check the pieces rather than one exact substring
	assert broken.name in stderr
	assert "Could not verify package" in stderr
	# Both packages were processed independently: the second message proves the loop continued.
	assert "OPSI_SIGNATURE.json is missing" in stderr
