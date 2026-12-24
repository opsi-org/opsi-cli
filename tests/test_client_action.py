# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
test_client_action
"""

from __future__ import annotations

import contextlib
import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any, Literal
from unittest.mock import MagicMock, call, patch

import pytest
from click.testing import CliRunner
from opsi.exception import OpsiServiceError
from opsi.opsi.messagebus import ChannelSubscriptionEventMessage, EventMessage
from opsi.opsi.service.client import ServiceClient
from opsi.opsi.service.model.object import NetbootProduct, ProductOnClient

from plugins.client_action.python import wakeup
from plugins.client_action.python.client_action_worker import ClientActionArgs, ClientActionWorker, NoClientsSelected
from plugins.client_action.python.host_control_worker import ConcurrentWakeupMessagebusConnection, HostControlWorker
from plugins.client_action.python.set_action_request_worker import SetActionRequestWorker

from .utils import run_cli, tmp_client, tmp_host_group, tmp_product, tmp_product_group

CLIENT1 = "pytest-client1.test.tld"
CLIENT2 = "pytest-client2.test.tld"
CLIENT3 = "pytest-client3.test.tld"
PRODUCT1 = "pytest-product1"
PRODUCT2 = "pytest-product2"
PRODUCT3 = "pytest-product3"
PRODUCT4 = "pytest-product4"
H_GROUP1 = "pytest-test-host-group"
H_GROUP2 = "pytest-nested-host-group"
P_GROUP = "pytest-test-product-group"


def test_ClientActionArgs() -> None:
	args = ClientActionArgs()
	assert args.clients == set()
	assert args.client_groups == set()
	assert args.clients_from_depots == set()
	assert args.ip_addresses == set()
	assert args.exclude_clients == set()
	assert args.exclude_client_groups == set()
	assert args.exclude_ip_addresses == set()
	assert args.where_action_request == set()
	assert args.only_online is False

	args = ClientActionArgs(
		clients=" all, client2.opsi.test, client2.opsi.test",
		client_groups=" group1 , group2 ",
		clients_from_depots="depot1.opsi.test ,depot2.opsi.test ,depot2.opsi.test",
		ip_addresses="10.10.10.1,::1",
		exclude_clients="client1.opsi.test",
		exclude_client_groups="group4,group3, group4",
		exclude_ip_addresses="192.168.1.1, ::1",
		where_action_request="setup, uninstall",
		only_online=True,
	)
	assert args.clients == {"all", "client2.opsi.test"}
	assert args.client_groups == {"group1", "group2"}
	assert args.clients_from_depots == {"depot1.opsi.test", "depot2.opsi.test"}
	assert args.ip_addresses == {"10.10.10.1/32", "::1/128"}  # network containing only one address
	assert args.exclude_clients == {"client1.opsi.test"}
	assert args.exclude_client_groups == {"group3", "group4"}
	assert args.exclude_ip_addresses == {"192.168.1.1/32", "::1/128"}
	assert args.where_action_request == {"setup", "uninstall"}
	assert args.only_online is True

	with pytest.raises(ValueError):
		ClientActionArgs(clients="invalid_client")
	with pytest.raises(ValueError):
		ClientActionArgs(client_groups="invalid ; group")
	with pytest.raises(ValueError):
		ClientActionArgs(clients_from_depots="invalid ; depot")
	with pytest.raises(ValueError):
		ClientActionArgs(ip_addresses="invalid_ip")
	with pytest.raises(ValueError):
		ClientActionArgs(exclude_clients="invalid_client")
	with pytest.raises(ValueError):
		ClientActionArgs(exclude_client_groups="invalid ; group")
	with pytest.raises(ValueError):
		ClientActionArgs(exclude_ip_addresses="invalid_ip")
	with pytest.raises(ValueError):
		ClientActionArgs(where_action_request="invalid_request")


def test_where_action_request_does_not_expand_empty_client_selection() -> None:
	service_client = MagicMock()
	empty_group = MagicMock(id="empty-group", parentGroupId=None)
	service_client.jsonrpc.side_effect = [[], [empty_group], []]

	with (
		patch("plugins.client_action.python.client_action_worker.get_service_connection", return_value=service_client),
		pytest.raises(NoClientsSelected, match="No clients selected"),
	):
		ClientActionWorker(ClientActionArgs(client_groups="empty-group", where_action_request="setup"), default_all=False)

	assert (
		call("productOnClient_getIdents", ["tuple", {"clientId": [], "actionRequest": ["setup"]}])
		not in service_client.jsonrpc.call_args_list
	)


def test_empty_product_group_does_not_select_all_products() -> None:
	worker = SetActionRequestWorker.__new__(SetActionRequestWorker)
	worker.service = MagicMock()
	worker.service.jsonrpc.side_effect = [[MagicMock(id="empty-group")], []]

	with pytest.raises(ValueError, match="does not contain any products"):
		worker.determine_products(product_groups_string="empty-group")

	assert call("product_getObjects", [[], {"type": "LocalbootProduct", "id": None}]) not in worker.service.jsonrpc.call_args_list


@pytest.mark.opsi_service
def test_set_action_request_single(admin_service_client: ServiceClient) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_client(admin_service_client, CLIENT2),
		tmp_product(admin_service_client, PRODUCT1),
		tmp_product(admin_service_client, PRODUCT2),
	):
		cmd = [
			"client-action",
			"--clients",
			f"{CLIENT1},{CLIENT2}",
			"set-action-request",
			"--products",
			f"{PRODUCT1},{PRODUCT2}",
		]

		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1, PRODUCT2]}]
		)
		assert len(pocs) == 4
		for poc in pocs:
			assert poc.actionRequest == "setup"

		cmd += ["--set-action-request", "none"]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1, PRODUCT2]}]
		)
		assert len(pocs) == 4
		for poc in pocs:
			assert poc.actionRequest in ("none", None)


@pytest.mark.opsi_service
def test_set_action_request_netboot(admin_service_client: ServiceClient) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_product(admin_service_client, PRODUCT1),
		tmp_product(admin_service_client, PRODUCT2, product_type=NetbootProduct),
	):
		cmd = [
			"client-action",
			"--clients",
			f"{CLIENT1}",
			"set-action-request",
			"--products",
			f"{PRODUCT1},{PRODUCT2}",
		]

		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1], "productId": [PRODUCT1, PRODUCT2]}]
		)
		assert len(pocs) == 1
		assert pocs[0].productId == PRODUCT1
		assert pocs[0].actionRequest == "setup"

		cmd += ["--include-netboot"]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1], "productId": [PRODUCT1, PRODUCT2]}]
		)
		assert len(pocs) == 2
		for poc in pocs:
			assert poc.actionRequest == "setup"


@pytest.mark.opsi_service
def test_set_action_request_group(admin_service_client: ServiceClient) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_client(admin_service_client, CLIENT2),
		tmp_product(admin_service_client, PRODUCT1),
		tmp_product(admin_service_client, PRODUCT2),
		tmp_host_group(admin_service_client, H_GROUP1, {CLIENT1, CLIENT2}),
		tmp_product_group(admin_service_client, P_GROUP, [PRODUCT1, PRODUCT2]),
		tmp_product_group(admin_service_client, H_GROUP1, [PRODUCT1, PRODUCT2]),  # second product group with same name as host group
	):
		cmd = ["client-action", "--client-groups", H_GROUP1, "set-action-request", "--product-groups", P_GROUP]

		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1, PRODUCT2]}]
		)
		assert len(pocs) == 4
		for poc in pocs:
			assert poc.actionRequest == "setup"

		cmd += ["--set-action-request", "none"]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1, PRODUCT2]}]
		)
		assert len(pocs) == 4
		for poc in pocs:
			assert poc.actionRequest in ("none", None)


@pytest.mark.opsi_service
@pytest.mark.parametrize(
	"selection, process, dry_run",
	(
		("failed", False, False),
		("outdated", False, False),
		("installed", False, False),
		("not-installed", False, False),
		("failed", True, False),
		("outdated", True, False),
		("installed", True, True),
		("not-installed", True, False),
	),
)
@pytest.mark.parametrize(
	"set_action_request, set_action_progress, set_action_result, set_installation_status",
	(
		(None, None, None, None),
		("setup", "installing", "successful", "not_installed"),
		("setup", "", "", "installed"),
	),
)
def test_set_action_request_where(
	admin_service_client: ServiceClient,
	selection: Literal["failed", "outdated", "installed", "not-installed"],
	process: bool,
	dry_run: bool,
	set_action_request: str | None,
	set_action_progress: str | None,
	set_action_result: str | None,
	set_installation_status: str | None,
) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_client(admin_service_client, CLIENT2),
		tmp_product(admin_service_client, PRODUCT1) as product1,
		tmp_product(admin_service_client, PRODUCT2) as product2,
		tmp_product(admin_service_client, PRODUCT3) as product3,
		tmp_product(admin_service_client, PRODUCT4) as product4,
	):
		# Create product on clients
		pocs: list[ProductOnClient] = [
			# product1 failed on client1
			ProductOnClient(
				clientId=CLIENT1,
				productId=product1.id,
				productType=product1.getType(),
				installationStatus="unknown",
				actionRequest="none",
				actionResult="failed",
			),
			# product2 outdated on client1
			ProductOnClient(
				clientId=CLIENT1,
				productId=product2.id,
				productType=product2.getType(),
				productVersion="0",
				packageVersion="0",
				installationStatus="installed",
				actionRequest="none",
				actionResult="",
			),
			# product3 installed on client1
			ProductOnClient(
				clientId=CLIENT1,
				productId=product3.id,
				productType=product3.getType(),
				installationStatus="installed",
				actionRequest="none",
				actionResult="",
			),
			# product4 installed and up-to-date, setup set on client1
			ProductOnClient(
				clientId=CLIENT1,
				productId=product4.id,
				productType=product4.getType(),
				productVersion=product4.productVersion,
				packageVersion=product4.packageVersion,
				installationStatus="installed",
				actionRequest="setup",
				actionResult="",
			),
			# product1 installed on client2
			ProductOnClient(
				clientId=CLIENT2,
				productId=product1.id,
				productType=product1.getType(),
				installationStatus="installed",
				actionRequest="none",
				actionResult="",
			),
			# product2 up-to-date on client2
			ProductOnClient(
				clientId=CLIENT2,
				productId=product2.id,
				productType=product2.getType(),
				productVersion=product2.productVersion,
				packageVersion=product2.packageVersion,
				installationStatus="installed",
				actionRequest="none",
				actionResult="",
			),
			# product3 not_installed on client2
			ProductOnClient(
				clientId=CLIENT2,
				productId=product3.id,
				productType=product3.getType(),
				installationStatus="not_installed",
				actionRequest="none",
				actionResult="",
			),
		]

		admin_service_client.jsonrpc("productOnClient_createObjects", params=[pocs])

		jsonrpc_orig = ServiceClient.jsonrpc
		rpcs: list[list[Any]] = []

		def mock_jsonrpc(
			self: ServiceClient,
			method: str,
			params: tuple[Any, ...] | list[Any] | dict[str, Any] | None = None,
			*,
			connect_timeout: float | None = None,
			read_timeout: float | None = None,
			return_result_only: bool = True,
			create_objects: bool | None = None,
			assert_connected: bool = True,
		) -> Any:
			nonlocal rpcs
			rpcs.append([method, params, connect_timeout, read_timeout, return_result_only, create_objects])
			if method == "hostControl_processActionRequests":
				return {}
			return jsonrpc_orig(
				self,
				method,
				params,
				connect_timeout=connect_timeout,
				read_timeout=read_timeout,
				return_result_only=return_result_only,
				create_objects=create_objects,
				assert_connected=assert_connected,
			)

		cmd = [
			"--output-format",
			"json",
			"client-action",
			"--clients",
			f"{CLIENT1},{CLIENT2}",
			"set-action-request",
			f"--where-{selection}",
			"--setup-on-action",
			PRODUCT3,
		]
		if set_action_request is not None:
			cmd += ["--set-action-request", set_action_request]
		if set_action_progress is not None:
			cmd += ["--set-action-progress", set_action_progress]
		if set_action_result is not None:
			cmd += ["--set-action-result", set_action_result]
		if set_installation_status is not None:
			cmd += ["--set-installation-status", set_installation_status]
		if process:
			cmd.append("--process")
		if dry_run:
			cmd.insert(0, "--dry-run")

		rpcs.clear()
		with patch("opsi.opsi.service.client.ServiceClient.jsonrpc", mock_jsonrpc):
			exit_code, stdout, stderr = run_cli(cmd)

		assert exit_code == 0

		pocs = sorted(
			admin_service_client.jsonrpc(
				"productOnClient_getObjects",
				params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1, PRODUCT2, PRODUCT3, PRODUCT4]}],
			),
			key=lambda poc: (poc.clientId, poc.productId),
		)

		assert len(pocs) == 7
		assert pocs[0].clientId == CLIENT1
		assert pocs[0].productId == PRODUCT1
		assert pocs[1].clientId == CLIENT1
		assert pocs[1].productId == PRODUCT2
		assert pocs[2].clientId == CLIENT1
		assert pocs[2].productId == PRODUCT3
		assert pocs[3].clientId == CLIENT1
		assert pocs[3].productId == PRODUCT4
		assert pocs[4].clientId == CLIENT2
		assert pocs[4].productId == PRODUCT1
		assert pocs[5].clientId == CLIENT2
		assert pocs[5].productId == PRODUCT2
		assert pocs[6].clientId == CLIENT2
		assert pocs[6].productId == PRODUCT3

		expected_actions = {client_id: {PRODUCT1: "none", PRODUCT2: "none", PRODUCT3: "none"} for client_id in (CLIENT1, CLIENT2)}
		expected_actions[CLIENT1][PRODUCT4] = "none"

		if selection == "failed":
			expected_actions[CLIENT1][PRODUCT1] = "setup"  # failed => setup
			expected_actions[CLIENT1][PRODUCT3] = "setup"  # setup-on-action
		elif selection == "outdated":
			expected_actions[CLIENT1][PRODUCT2] = "setup"  # outdated => setup
			expected_actions[CLIENT1][PRODUCT3] = "setup"  # outdated => setup (no version info) and setup-on-action
			expected_actions[CLIENT2][PRODUCT1] = "setup"  # outdated => setup (no version info)
			expected_actions[CLIENT2][PRODUCT3] = "setup"  # setup-on-action
		elif selection == "installed":
			expected_actions[CLIENT1][PRODUCT2] = "setup"  # installed => setup
			expected_actions[CLIENT1][PRODUCT3] = "setup"  # setup-on-action
			expected_actions[CLIENT1][PRODUCT4] = "setup"  # installed => setup
			expected_actions[CLIENT2][PRODUCT1] = "setup"  # installed => setup
			expected_actions[CLIENT2][PRODUCT2] = "setup"  # installed => setup
			expected_actions[CLIENT2][PRODUCT3] = "setup"  # setup-on-action
		elif selection == "not-installed":
			expected_actions[CLIENT1][PRODUCT1] = "setup"  # unknown => setup
			expected_actions[CLIENT1][PRODUCT2] = "none"  # installed => none
			expected_actions[CLIENT1][PRODUCT3] = "setup"  # setup-on-action
			expected_actions[CLIENT2][PRODUCT3] = "setup"  # not_installed => setup

		assert pocs[0].actionRequest == ("none" if dry_run else expected_actions[CLIENT1][PRODUCT1])
		assert pocs[1].actionRequest == ("none" if dry_run else expected_actions[CLIENT1][PRODUCT2])
		assert pocs[2].actionRequest == ("none" if dry_run else expected_actions[CLIENT1][PRODUCT3])
		assert pocs[3].actionRequest == "setup"  # actionRequest was "setup" before
		assert pocs[4].actionRequest == ("none" if dry_run else expected_actions[CLIENT2][PRODUCT1])
		assert pocs[5].actionRequest == ("none" if dry_run else expected_actions[CLIENT2][PRODUCT2])
		assert pocs[6].actionRequest == ("none" if dry_run else expected_actions[CLIENT2][PRODUCT3])

		if not dry_run:
			for poc in pocs:
				if expected_actions[poc.clientId][poc.productId] not in ("none", None):
					if set_action_progress is not None:
						assert poc.actionProgress == set_action_progress
					if set_action_result is not None:
						assert True
					if set_installation_status is not None:
						assert poc.installationStatus == set_installation_status

		if process:
			unprocessed_actions = expected_actions.copy()
			for rpc in rpcs:
				if rpc[0] == "hostControl_processActionRequests":
					if dry_run:
						raise RuntimeError("Unexpected call to hostControl_processActionRequests on dry-run")

					client_id = rpc[1][0][0]
					product_ids = rpc[1][1]
					# print(f"process: {client_id}: {product_ids}")
					assert sorted(product_ids) == sorted(
						pid for pid, act in unprocessed_actions.pop(client_id, {}).items() if act == "setup"
					)
			if not dry_run:
				for client_id, actions in unprocessed_actions.items():
					assert all(act == "none" for act in actions.values())

		stderr = " ".join(stderr.split())
		if dry_run:
			warning_msg = "WARNING: Operating in dry-run mode - no actions will be performed."
			if process:
				assert stderr.startswith(
					warning_msg + " Action requests would have been set and processing would have been started. Here are the updated"
				)
			else:
				assert stderr.startswith(warning_msg + " Action requests would have been set. Here are the updated")
		else:
			if process:
				assert stderr.startswith("Action requests have been set and processing was started. Here are the updated")
			else:
				assert stderr.startswith("Action requests have been set. Here are the updated")

		expected_data = []
		for client_id, actions in expected_actions.items():
			for product_id, action in actions.items():
				if action == "setup":
					expected_data.append(
						{
							"clientId": client_id,
							"productId": product_id,
							"actionRequest": action,
						}
					)
		data = json.loads(stdout)
		assert len(expected_data) == len(data)


@pytest.mark.opsi_service
@pytest.mark.parametrize(
	"where_action_request,  expected_client_ids",
	(
		("setup", {CLIENT1, CLIENT2}),
		("uninstall", {CLIENT2}),
		("always", {CLIENT1}),
		("setup, uninstall", {CLIENT1, CLIENT2}),
		("always, once, always", {CLIENT1}),
	),
)
def test_where_action_request(admin_service_client: ServiceClient, where_action_request: str, expected_client_ids: set[str]) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_client(admin_service_client, CLIENT2),
		tmp_product(admin_service_client, PRODUCT1) as product1,
		tmp_product(admin_service_client, PRODUCT2) as product2,
		tmp_product(admin_service_client, PRODUCT3) as product3,
		tmp_product(admin_service_client, PRODUCT4) as product4,
	):
		# Create product on clients
		pocs: list[ProductOnClient] = [
			# product1 once on client1
			ProductOnClient(
				clientId=CLIENT1,
				productId=product1.id,
				productType=product1.getType(),
				actionRequest="once",
			),
			# product2 setup on client1
			ProductOnClient(
				clientId=CLIENT1,
				productId=product2.id,
				productType=product2.getType(),
				actionRequest="setup",
			),
			# product3 always on client1
			ProductOnClient(
				clientId=CLIENT1,
				productId=product3.id,
				productType=product3.getType(),
				actionRequest="always",
			),
			# product1 setup on client2
			ProductOnClient(
				clientId=CLIENT2,
				productId=product1.id,
				productType=product1.getType(),
				actionRequest="setup",
			),
			# product4 uninstall on client2
			ProductOnClient(
				clientId=CLIENT2,
				productId=product4.id,
				productType=product4.getType(),
				actionRequest="uninstall",
			),
		]

		admin_service_client.jsonrpc("productOnClient_createObjects", params=[pocs])

		cmd = [
			"--output-format",
			"json",
			"client-action",
			"--clients",
			"all",
			"--where-action-request",
			where_action_request,
			"set-action-request",
			"--products",
			PRODUCT1,
			"--set-action-request",
			"setup",
		]
		exit_code, stdout, _stderr = run_cli(cmd)
		assert exit_code == 0

		data = json.loads(stdout)
		print(data)
		client_ids = {item["clientId"] for item in data}
		assert client_ids == expected_client_ids


@pytest.mark.opsi_service
def test_set_action_request_where_outdated_keeps_matching_action_request(admin_service_client: ServiceClient) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_product(admin_service_client, PRODUCT1) as product1,
	):
		# outdated product on client with already set actionRequest=setup
		poc = ProductOnClient(
			clientId=CLIENT1,
			productId=product1.id,
			productType=product1.getType(),
			productVersion="0",
			packageVersion="0",
			installationStatus="installed",
			actionRequest="setup",
			actionResult="",
		)
		admin_service_client.jsonrpc("productOnClient_createObjects", params=[[poc]])

		poc_before = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1], "productId": [PRODUCT1]}]
		)[0]
		modification_time_before = poc_before.modificationTime

		# where-outdated keeps already matching actionRequest untouched but includes it in summary output
		cmd = [
			"--output-format",
			"json",
			"client-action",
			"--clients",
			CLIENT1,
			"set-action-request",
			"--where-outdated",
			"--products",
			PRODUCT1,
		]
		exit_code, stdout, stderr = run_cli(cmd)
		assert exit_code == 0
		data = json.loads(stdout)
		assert len(data) == 1
		assert data[0]["clientId"] == CLIENT1
		assert data[0]["productId"] == PRODUCT1
		assert data[0]["actionRequest"] == "setup"
		assert "No action requests were changed. Here are the matching ProductOnClient objects:" in " ".join(stderr.split())

		poc_after = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1], "productId": [PRODUCT1]}]
		)[0]
		assert poc_after.actionRequest == "setup"
		assert poc_after.modificationTime == modification_time_before


@pytest.mark.opsi_service
def test_set_action_request_excludes(admin_service_client: ServiceClient) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_client(admin_service_client, CLIENT2),
		tmp_product(admin_service_client, PRODUCT1),
		tmp_product(admin_service_client, PRODUCT2),
		tmp_host_group(admin_service_client, H_GROUP1, {CLIENT2}),
		tmp_product_group(admin_service_client, P_GROUP, [PRODUCT2]),
	):
		cmd = [
			"client-action",
			f"--clients={CLIENT1},{CLIENT2}",
			"--exclude-clients=nonexistent.test.tld",
			f"--exclude-client-groups={H_GROUP1}",
			"--exclude-ip-addresses=1.2.3.0/24,1.2.4.1",  # should handle both networks and single addresses
			"set-action-request",
			f"--products={PRODUCT1},{PRODUCT2}",
			"--exclude-products=nonexistent",
			f"--exclude-product-groups={P_GROUP}",
		]

		exit_code, stdout, _stderr = run_cli(cmd)
		print(stdout)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1, PRODUCT2]}]
		)
		for poc in pocs:
			if poc.clientId == CLIENT1 and poc.productId == PRODUCT1:
				assert poc.actionRequest == "setup"
			else:
				assert poc.actionRequest in (None, "none")

		cmd += ["--set-action-request", "none"]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1, PRODUCT2]}]
		)
		for poc in pocs:
			assert poc.actionRequest in ("none", None)


@pytest.mark.opsi_service
def test_set_action_request_unknown_type(admin_service_client: ServiceClient) -> None:
	with tmp_client(admin_service_client, CLIENT1), tmp_product(admin_service_client, PRODUCT1):
		cmd = ["client-action", "--clients", CLIENT1, "set-action-request", "--products", PRODUCT1, "--set-action-request", "nonexistent"]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 1
		assert "Invalid value 'nonexistent' for action request" in _stderr


@pytest.mark.opsi_service
def test_set_action_request_only_online(admin_service_client: ServiceClient) -> None:
	with tmp_client(admin_service_client, CLIENT1), tmp_product(admin_service_client, PRODUCT1):
		cmd = ["client-action", "--clients", CLIENT1, "--only-online", "set-action-request", "--products", PRODUCT1]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 1
		pocs = admin_service_client.jsonrpc("productOnClient_getObjects", params=[[], {"clientId": CLIENT1, "productId": PRODUCT1}])
		assert len(pocs) == 0


@pytest.mark.opsi_service
def test_set_action_request_clients_from_depot(admin_service_client: ServiceClient) -> None:
	configserver = admin_service_client.jsonrpc("host_getObjects", params=[[], {"type": "OpsiConfigserver"}])[0].id
	with tmp_client(admin_service_client, CLIENT1), tmp_product(admin_service_client, PRODUCT1):
		cmd = ["client-action", "--clients-from-depots", configserver, "set-action-request", "--products", PRODUCT1]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		pocs = admin_service_client.jsonrpc("productOnClient_getObjects", params=[[], {"clientId": CLIENT1, "productId": PRODUCT1}])
		assert len(pocs) == 1
		assert pocs[0].actionRequest == "setup"
		assert pocs[0].productId == PRODUCT1
		assert pocs[0].clientId == CLIENT1


@pytest.mark.opsi_service
def test_nested_groups_client_selection(admin_service_client: ServiceClient) -> None:
	with (
		tmp_client(admin_service_client, CLIENT1),
		tmp_client(admin_service_client, CLIENT2),
		tmp_product(admin_service_client, PRODUCT1),
		tmp_host_group(admin_service_client, H_GROUP1, {CLIENT1}),
		tmp_host_group(admin_service_client, H_GROUP2, {CLIENT2}, parent=H_GROUP1),
	):
		cmd = ["client-action", "--client-groups", H_GROUP1, "set-action-request", "--products", PRODUCT1]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 0
		print(admin_service_client.jsonrpc("group_getObjects", params=[[], {"id": [H_GROUP2]}]))
		print(admin_service_client.jsonrpc("objectToGroup_getObjects", params=[[], {"objectId": [CLIENT1, CLIENT2]}]))
		pocs = admin_service_client.jsonrpc(
			"productOnClient_getObjects", params=[[], {"clientId": [CLIENT1, CLIENT2], "productId": [PRODUCT1]}]
		)
		print(pocs)
		assert len(pocs) == 2


@pytest.mark.opsi_service
def test_trigger_event(admin_service_client: ServiceClient) -> None:
	with tmp_client(admin_service_client, CLIENT1):
		cmd = ["client-action", "--clients", CLIENT1, "trigger-event", "--wakeup", "--wakeup-timeout", "0.5"]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == 1  # No way to actually trigger an event or wake up a client


@pytest.mark.parametrize(
	"outcome",
	[
		"successful",
		"failed",
		"incomplete",
		"not_started",
		"trigger_failed",
		"subscription_failed",
		"trigger_failed_successful",
		"trigger_failed_installation_failed",
	],
)
@pytest.mark.parametrize("ignore_trigger_errors", [False, True])
@pytest.mark.parametrize("installation_status", ["installed", "not_installed"])
def test_trigger_event_waits_for_all_installations_after_subscribing(
	outcome: str, installation_status: str, ignore_trigger_errors: bool
) -> None:
	from plugins.client_action.python import cli
	from plugins.messagebus.python import EventMessagebusConnection

	with patch("opsicli.messagebus.get_service_connection", return_value=MagicMock(spec=ServiceClient)):
		connection = EventMessagebusConnection()
	triggered = False

	def subscribe(message: Any) -> None:
		assert not triggered
		assert message.channels == ["event:productOnClient_updated"]
		if outcome == "subscription_failed":
			raise ConnectionError("Subscription failed")
		connection._on_channel_subscription_event(
			ChannelSubscriptionEventMessage(sender="service:messagebus", channel="session:test", subscribed_channels=message.channels)
		)

	def trigger(*args: Any, **kwargs: Any) -> None:
		nonlocal triggered
		assert connection.subscribed_channels == ["event:productOnClient_updated"]
		triggered = True
		if outcome == "trigger_failed":
			raise RuntimeError("Trigger failed")
		if outcome == "not_started":
			return
		for client, product in [
			(CLIENT3, PRODUCT1),
			(CLIENT1, PRODUCT3),
			(CLIENT1, PRODUCT1),
			(CLIENT1, PRODUCT1),
			(CLIENT2, PRODUCT1),
			(CLIENT1, PRODUCT2),
			(CLIENT2, PRODUCT2),
		]:
			if outcome == "incomplete" and (client, product) == (CLIENT2, PRODUCT2):
				continue
			failed = outcome in ("failed", "trigger_failed_installation_failed") and (client, product) == (CLIENT1, PRODUCT1)
			connection._on_event(
				EventMessage(
					sender="service:messagebus",
					channel="event:productOnClient_updated",
					event="productOnClient_updated",
					data={
						"clientId": client,
						"productId": product,
						"installationStatus": "unknown" if failed else installation_status,
						"actionResult": "failed" if failed else "successful",
					},
				)
			)
		if outcome.startswith("trigger_failed_"):
			raise RuntimeError("Trigger failed")

	with (
		patch("plugins.client_action.python.HostControlWorker") as worker,
		patch("plugins.client_action.python.EventMessagebusConnection", return_value=connection, create=True),
		patch.object(connection, "connection", return_value=contextlib.nullcontext()),
		patch.object(connection, "send_message", side_effect=subscribe),
		patch("plugins.client_action.python.logger.warning") as warning,
	):
		worker.return_value.clients = {CLIENT1, CLIENT2}
		worker.return_value.trigger_event.side_effect = trigger
		result = CliRunner().invoke(
			cli,
			[
				"--clients",
				f"{CLIENT1},{CLIENT2}",
				"trigger-event",
				"--event",
				"test_event",
				"--wait-for-installation",
				PRODUCT1,
				PRODUCT2,
				PRODUCT1,
				"--installation-status",
				installation_status,
				"--start-timeout",
				"0",
				"--timeout",
				"0",
				*(["--ignore-trigger-errors"] if ignore_trigger_errors else []),
			],
		)

	successful = outcome == "successful" or (ignore_trigger_errors and outcome == "trigger_failed_successful")
	assert result.exit_code == (0 if successful else 1), result.output
	assert triggered == (outcome != "subscription_failed")
	if triggered:
		worker.return_value.trigger_event.assert_called_once_with("test_event", False, wakeup_timeout=60.0)
	if ignore_trigger_errors and outcome.startswith("trigger_failed"):
		warning.assert_called_once()
		assert "Trigger failed" in str(warning.call_args)
	else:
		warning.assert_not_called()
	if successful:
		assert result.stdout.count("Installation completed successfully") == 4
	elif outcome == "failed" or (ignore_trigger_errors and outcome == "trigger_failed_installation_failed"):
		assert "Installation failed" in str(result.exception)
	elif outcome in ("not_started", "incomplete") or (ignore_trigger_errors and outcome == "trigger_failed"):
		assert "Timed out" in str(result.exception)
	else:
		assert str(result.exception) == ("Trigger failed" if outcome.startswith("trigger_failed") else "Subscription failed")
	assert not connection.event_started_event.is_set()
	assert not connection.event_found_event.is_set()


@pytest.mark.parametrize("dry_run", [False, True])
def test_trigger_event_without_wait_or_with_dry_run_does_not_listen(dry_run: bool) -> None:
	from opsicli.config import config
	from plugins.client_action.python import cli

	config.dry_run = dry_run
	args = ["--clients", CLIENT1, "trigger-event", "--wakeup", "--wakeup-timeout", "30"]
	if dry_run:
		args.extend(["--wait-for-installation", PRODUCT1])
	with (
		patch("plugins.client_action.python.HostControlWorker") as worker,
		patch("plugins.client_action.python.EventMessagebusConnection") as connection,
	):
		result = CliRunner().invoke(cli, args)
	assert result.exit_code == 0, result.output
	worker.return_value.trigger_event.assert_called_once_with("on_demand", True, wakeup_timeout=30.0)
	connection.assert_not_called()


@pytest.mark.parametrize("ignore_trigger_errors", [False, True])
@pytest.mark.parametrize("trigger_error", [ConnectionError("Connection lost"), OpsiServiceError("RPC failed")])
def test_trigger_event_request_errors_continue_waiting_only_when_enabled(trigger_error: Exception, ignore_trigger_errors: bool) -> None:
	from plugins.client_action.python import cli

	wait_continued = False

	def wait(*args: Any, **kwargs: Any) -> None:
		"""Confirm waiting continues after the subscribed trigger callback returns."""
		nonlocal wait_continued
		kwargs["on_subscribed"]()
		wait_continued = True

	with (
		patch("plugins.client_action.python.HostControlWorker") as worker,
		patch("plugins.client_action.python.EventMessagebusConnection"),
		patch("plugins.client_action.python.wait_for_product_installations", side_effect=wait),
		patch("plugins.client_action.python.logger.warning") as warning,
	):
		worker.return_value.trigger_event.side_effect = trigger_error
		result = CliRunner().invoke(
			cli,
			[
				"--clients",
				CLIENT1,
				"trigger-event",
				"--wait-for-installation",
				PRODUCT1,
				*(["--ignore-trigger-errors"] if ignore_trigger_errors else []),
			],
		)

	assert result.exit_code == (0 if ignore_trigger_errors else 1), result.output
	assert wait_continued == ignore_trigger_errors
	assert warning.call_count == int(ignore_trigger_errors)
	if not ignore_trigger_errors:
		assert result.exception is trigger_error


@pytest.mark.parametrize(
	"args",
	[
		["--wait-for-installation"],
		[PRODUCT1],
		["--timeout", "10"],
		["--ignore-trigger-errors"],
		["--wait-for-installation", PRODUCT1, "--start-timeout", "-1"],
		["--wait-for-installation", PRODUCT1, "--start-timeout", "nan"],
		["--wait-for-installation", PRODUCT1, "--timeout", "inf"],
	],
)
def test_trigger_event_rejects_invalid_wait_options_before_triggering(args: list[str]) -> None:
	from plugins.client_action.python import cli

	with patch("plugins.client_action.python.HostControlWorker") as worker:
		result = CliRunner().invoke(cli, ["--clients", CLIENT1, "trigger-event", *args])
	assert result.exit_code == 2, result.output
	worker.assert_not_called()


def test_wait_for_woken_hosts_does_not_disconnect_installation_listener() -> None:
	from plugins.client_action.python.host_control_worker import WaitForHostsMessagebusConnection

	service = MagicMock(spec=ServiceClient)
	service.messagebus_connected = True
	service.jsonrpc.return_value = [CLIENT1]
	with patch("opsicli.messagebus.get_service_connection", return_value=service):
		connection = WaitForHostsMessagebusConnection()

	def subscribe(message: Any) -> None:
		connection._on_channel_subscription_event(
			ChannelSubscriptionEventMessage(sender="service:messagebus", channel="session:test", subscribed_channels=message.channels)
		)

	with (
		patch.object(connection, "send_message", side_effect=subscribe),
		patch.object(connection, "_disconnect") as disconnect,
	):
		assert connection.wait_for_hosts({CLIENT1}, timeout=0) == ({CLIENT1: None}, {})
	disconnect.assert_not_called()


@pytest.mark.parametrize("timeout_args", [[], ["--wakeup-timeout", "0"], ["--wakeup-timeout", "-1"], ["--wakeup-timeout", "nan"]])
def test_wakeup_concurrency_requires_positive_finite_timeout(timeout_args: list[str]) -> None:
	result = CliRunner().invoke(wakeup, ["--max-concurrent", "2", *timeout_args])
	assert result.exit_code == 2
	assert "requires a positive, finite --wakeup-timeout" in result.output


def test_wakeup_passes_concurrency_options_to_worker() -> None:
	with patch("plugins.client_action.python.HostControlWorker") as worker:
		result = CliRunner().invoke(wakeup, ["--max-concurrent", "2", "--wakeup-timeout", "30"])
	assert result.exit_code == 0
	worker.return_value.wakeup_clients.assert_called_once_with(30.0, 2)


def test_wakeup_rejects_negative_concurrency() -> None:
	result = CliRunner().invoke(wakeup, ["--max-concurrent", "-1"])
	assert result.exit_code == 2
	assert "not in the range" in result.output


def test_concurrent_wakeup_starts_next_client_when_one_connects() -> None:
	service = MagicMock()
	first_batch = Event()
	second_batch = Event()
	batches: list[set[str]] = []
	with patch("opsicli.messagebus.get_service_connection", return_value=service):
		connection = ConcurrentWakeupMessagebusConnection()

	def jsonrpc(method: str, params: list | None = None) -> Any:
		if method == "host_getMessagebusConnectedIds":
			return []
		assert method == "hostControl_start" and params
		batch = params[0]
		batches.append(batch)
		if len(batches) == 1:
			first_batch.set()
		else:
			second_batch.set()
		return {host: {"result": "sent", "error": None} for host in batch}

	service.jsonrpc.side_effect = jsonrpc
	with (
		patch.object(connection, "connection", return_value=contextlib.nullcontext(connection)),
		patch.object(connection, "subscribe_to_channel"),
		ThreadPoolExecutor(max_workers=1) as executor,
	):
		future = executor.submit(connection.wakeup_hosts, {CLIENT1, CLIENT2, CLIENT3}, 2, 2.0)
		assert first_batch.wait(1)
		assert batches == [{CLIENT1, CLIENT2}]
		connection._on_event(MagicMock(event="host_connected", data={"host": {"id": CLIENT1}}))
		assert second_batch.wait(1)
		assert batches == [{CLIENT1, CLIENT2}, {CLIENT3}]
		connection._on_event(MagicMock(event="host_connected", data={"host": {"id": CLIENT2}}))
		connection._on_event(MagicMock(event="host_connected", data={"host": {"id": CLIENT3}}))
		succeeded, failed = future.result(timeout=1)

	assert set(succeeded) == {CLIENT1, CLIENT2, CLIENT3}
	assert failed == {}


def test_concurrent_wakeup_releases_failed_and_timed_out_slots() -> None:
	service = MagicMock()
	client4 = "pytest-client4.test.tld"
	with patch("opsicli.messagebus.get_service_connection", return_value=service):
		connection = ConcurrentWakeupMessagebusConnection()

	def jsonrpc(method: str, params: list | None = None) -> Any:
		if method == "host_getMessagebusConnectedIds":
			return [CLIENT3]
		assert method == "hostControl_start" and params
		host = next(iter(params[0]))
		if host == CLIENT1:
			return {host: {"error": "Wakeup failed"}}
		if host == client4:
			connection._on_event(MagicMock(event="host_connected", data={"host": {"id": host}}))
		return {host: {"result": "sent", "error": None}}

	service.jsonrpc.side_effect = jsonrpc
	with (
		patch.object(connection, "connection", return_value=contextlib.nullcontext(connection)),
		patch.object(connection, "subscribe_to_channel"),
	):
		succeeded, failed = connection.wakeup_hosts({CLIENT1, CLIENT2, CLIENT3, client4}, 1, 0.02)

	assert succeeded == {CLIENT3: None, client4: None}
	assert failed == {CLIENT1: "Wakeup failed", CLIENT2: "Host did not connect in time"}
	assert service.jsonrpc.call_args_list == [
		call("host_getMessagebusConnectedIds"),
		call("hostControl_start", [{CLIENT1}]),
		call("hostControl_start", [{CLIENT2}]),
		call("hostControl_start", [{client4}]),
	]


def test_concurrent_wakeup_reports_missing_rpc_results() -> None:
	service = MagicMock()
	service.jsonrpc.side_effect = [[], {}]
	with patch("opsicli.messagebus.get_service_connection", return_value=service):
		connection = ConcurrentWakeupMessagebusConnection()
	with (
		patch.object(connection, "connection", return_value=contextlib.nullcontext(connection)),
		patch.object(connection, "subscribe_to_channel"),
	):
		succeeded, failed = connection.wakeup_hosts({CLIENT1}, 1, 1)

	assert succeeded == {}
	assert failed == {CLIENT1: "No wakeup result returned"}


def test_concurrent_wakeup_reports_connection_after_timeout() -> None:
	service = MagicMock()
	now = 0.0
	with patch("opsicli.messagebus.get_service_connection", return_value=service):
		connection = ConcurrentWakeupMessagebusConnection()

	def jsonrpc(method: str, params: list | None = None) -> Any:
		nonlocal now
		if method == "host_getMessagebusConnectedIds":
			return []
		now = 2.0
		connection._on_event(MagicMock(event="host_connected", data={"host": {"id": CLIENT1}}))
		return {CLIENT1: {"result": "sent", "error": None}}

	service.jsonrpc.side_effect = jsonrpc
	with (
		patch("plugins.client_action.python.host_control_worker.monotonic", side_effect=lambda: now),
		patch.object(connection, "connection", return_value=contextlib.nullcontext(connection)),
		patch.object(connection, "subscribe_to_channel"),
	):
		succeeded, failed = connection.wakeup_hosts({CLIENT1}, 1, 1)

	assert succeeded == {}
	assert failed == {CLIENT1: "Host did not connect in time"}


def test_wakeup_without_concurrency_preserves_existing_behavior() -> None:
	worker = HostControlWorker.__new__(HostControlWorker)
	worker.clients = {CLIENT1}
	with patch.object(worker, "_wakeup_clients", return_value=({CLIENT1: None}, {})) as wakeup_clients:
		worker.wakeup_clients()
	wakeup_clients.assert_called_once_with({CLIENT1}, wakeup_timeout=0)


@pytest.mark.parametrize(
	"opsiscript_content", ('[Actions]\\nMessage \\"Hello, World!\\"\\nMessage \\"This is a multi-line opsi script.\\"', "setup.opsiscript")
)
@pytest.mark.opsi_service
def test_execute_opsiscript(admin_service_client: ServiceClient, tmp_path: Path, opsiscript_content: str) -> None:
	test_exception = Exception("Test exception")
	test_error = RuntimeError("Test error")
	highest_exit_code = 2
	(tmp_path / "setup.opsiscript").write_text(
		'[Actions]\\nMessage \\"Hello, World!\\"\\nMessage \\"This is a multi-line opsi script.\\"', encoding="utf-8"
	)
	mock_results = {
		f"host:{CLIENT1}": test_exception,
		f"host:{CLIENT2}": {
			"exit_code": highest_exit_code,
			"stdout": "",
			"stderr": test_error,
			"log_content": "[1] Essential log message\n[2] Critical log message\n[3] Error log message\n[4] Warning log message\n[5] Notice log message\n[6] Info log message\n[7] Debug log message\n[8] Trace log message\n[9] Secret log message",
		},
		f"host:{CLIENT3}": {
			"exit_code": 0,
			"stdout": "Hello, World!\nThis is a multi-line opsi script.",
			"stderr": "",
			"log_content": "[1] Essential log message\n[2] Critical log message\n[3] Error log message\n[4] Warning log message\n[5] Notice log message\n[6] Info log message\n[7] Debug log message\n[8] Trace log message\n[9] Secret log message",
		},
	}

	with (
		patch("opsicli.messagebus.JSONRPCMessagebusConnection.jsonrpc", return_value=mock_results),
		tmp_client(admin_service_client, CLIENT1),
		tmp_client(admin_service_client, CLIENT2),
		tmp_client(admin_service_client, CLIENT3),
		contextlib.chdir(tmp_path),
	):
		cmd = [
			"--no-color",
			"client-action",
			"--clients",
			f"{CLIENT1},{CLIENT2},{CLIENT3}",
			"execute",
			"--opsi-script",
			opsiscript_content,
			"--opsi-script-log-level",
			str(6),
		]
		exit_code, _stdout, _stderr = run_cli(cmd)
		assert exit_code == highest_exit_code

		expected_output_pattern = (
			rf"\n─+ {CLIENT1} ─+\n"
			rf"{CLIENT1} \| {re.escape(str(test_exception))}\n\n"
			rf"─+ {CLIENT2} ─+\n"
			rf"{CLIENT2} \| EXIT CODE: {highest_exit_code}\n\n"
			rf"{CLIENT2} \| LOG:\n"
			rf"{CLIENT2} \| \[1\] Essential log message\n"
			rf"{CLIENT2} \| \[2\] Critical log message\n"
			rf"{CLIENT2} \| \[3\] Error log message\n"
			rf"{CLIENT2} \| \[4\] Warning log message\n"
			rf"{CLIENT2} \| \[5\] Notice log message\n"
			rf"{CLIENT2} \| \[6\] Info log message\n\n"
			rf"{CLIENT2} \| STDERR:\n"
			rf"{CLIENT2} \| {re.escape(str(test_error))}\n\n"
			rf"─+ {CLIENT3} ─+\n"
			rf"{CLIENT3} \| EXIT CODE: 0\n\n"
			rf"{CLIENT3} \| STDOUT:\n"
			rf"{CLIENT3} \| Hello, World!\n"
			rf"{CLIENT3} \| This is a multi-line opsi script.\n\n"
			rf"{CLIENT3} \| LOG:\n"
			rf"{CLIENT3} \| \[1\] Essential log message\n"
			rf"{CLIENT3} \| \[2\] Critical log message\n"
			rf"{CLIENT3} \| \[3\] Error log message\n"
			rf"{CLIENT3} \| \[4\] Warning log message\n"
			rf"{CLIENT3} \| \[5\] Notice log message\n"
			rf"{CLIENT3} \| \[6\] Info log message\n"
		)
		assert re.fullmatch(expected_output_pattern, _stdout)
		assert _stderr == ""


@pytest.mark.opsi_service
def test_process_actions(admin_service_client: ServiceClient) -> None:
	client1 = CLIENT1
	client2 = CLIENT2
	product1 = PRODUCT1
	product2 = PRODUCT2

	with (
		tmp_client(admin_service_client, client1),
		tmp_client(admin_service_client, client2),
		tmp_product(admin_service_client, product1),
		tmp_product(admin_service_client, product2),
	):
		mock_result = {
			client1: {"result": "Processed successfully", "error": None},
			client2: {
				"result": None,
				"error": f"No product action requests set for client '{client2}' and products ['{product1}', '{product2}']",
			},
		}

		original_jsonrpc = ServiceClient.jsonrpc

		def mock_jsonrpc(
			self: ServiceClient, method: str, params: tuple[Any, ...] | list[Any] | dict[str, Any] | None = None, **kwargs: Any
		) -> Any:
			if method == "hostControl_processActionRequests":
				return mock_result
			return original_jsonrpc(self, method, params, **kwargs)

		cmd = [
			"client-action",
			"--clients",
			f"{client1},{client2}",
			"process-actions",
			"--products",
			f"{product1},{product2}",
			"--process-visibility",
			"hidden",
		]

		with patch("opsi.opsi.service.client.ServiceClient.jsonrpc", mock_jsonrpc):
			exit_code, stdout, _ = run_cli(cmd)

		assert exit_code == 0
		assert f"{client1}" in stdout
		assert "Processed successfully" in stdout
		assert f"{client2}" in stdout
		assert "No product action requests set for client" in stdout
