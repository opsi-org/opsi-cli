# opsi-cli is part of the device management solution OPSI http://www.opsi.org
# Copyright (c) 2021-2026 uib GmbH <info@uib.de>
# All rights reserved.
# License: AGPL-3.0-only

"""
opsi-cli basic command line interface for opsi

This module contains the metadata for the backup plugin. The metadata includes information about the subcommands and their attributes.
"""

from opsicli.io import Attribute, Metadata

COMMAND_METADATA = {
	"backup_from-file-backend": Metadata(
		attributes=[
			Attribute(id="object_class", description="Object class", identifier=True, data_type="str"),
			Attribute(id="count", description="Number of objects read from the legacy file backend", data_type="int"),
		],
	)
}
