"""Reads template.yaml, so the laptop and AWS share one list of routes and one table."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent


class _Loader(yaml.SafeLoader):
    """Plain YAML, but tolerant of CloudFormation tags such as !Ref."""


_Loader.add_multi_constructor("!", lambda loader, tag, node: f"!{tag}")


def _resources():
    return yaml.load((ROOT / "template.yaml").read_text(encoding="utf-8"), _Loader)["Resources"]


def routes():
    """[(method, compiled path, handler name)] for every function in the template."""
    found = []
    for resource in _resources().values():
        if resource["Type"] != "AWS::Serverless::Function":
            continue
        handler = resource["Properties"]["Handler"].split(".")[1]
        for event in resource["Properties"]["Events"].values():
            path = re.sub(r"{(\w+)}", r"(?P<\1>[^/]+)", event["Properties"]["Path"])
            found.append((event["Properties"]["Method"], re.compile(f"^{path}$"), handler))
    return found


def create_table(client, name):
    table = _resources()["Table"]["Properties"]
    client.create_table(
        TableName=name,
        **{k: table[k] for k in ("BillingMode", "AttributeDefinitions", "KeySchema")},
    )
    client.get_waiter("table_exists").wait(TableName=name, WaiterConfig={"Delay": 1, "MaxAttempts": 20})
