"""Compute a cross-lane contract pin without publishing it."""

import json

from fractalpus.bus import BusCommandSpec
from fractalpus.contracts.schema_contracts import freeze_contract


def cmd_contract(args):
    try:
        schema = json.loads(args.schema)
        print(freeze_contract(args.name, args.producer, "json", schema))
    except ValueError as exc:
        args.contract_parser.error(str(exc))
    return 0


def register_contract(subparsers):
    parser = subparsers.add_parser(
        "contract", allow_abbrev=False, help="Compute a JSON schema contract pin"
    )
    parser.add_argument("name")
    parser.add_argument("--producer", required=True)
    parser.add_argument("--schema", required=True, help="Inline JSON schema object")
    parser.set_defaults(func=cmd_contract, contract_parser=parser)


BUS_COMMAND_SPEC = BusCommandSpec(names=("contract",), register=register_contract)
