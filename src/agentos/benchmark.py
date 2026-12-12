"""Frozen train/dev tool catalogs for the opt-in local AppWorld evaluation."""

from functools import cache
from importlib.resources import files
from ipaddress import ip_address
import json
from urllib.parse import urlsplit


@cache
def benchmark_catalog():
    return json.loads(files("agentos").joinpath("benchmark_catalog.json").read_text(encoding="utf-8"))


@cache
def evaluation_catalog():
    return json.loads(files("agentos").joinpath("evaluation_catalog.json").read_text(encoding="utf-8"))


def benchmark_apis(task_id, split, world_url, *, full_suite=False):
    url = urlsplit(world_url)
    try:
        local = ip_address(url.hostname or "").is_loopback
    except ValueError:
        local = url.hostname == "localhost"
    if not (local and url.scheme in {"http", "https"} and url.username is None and url.password is None
            and not url.query and not url.fragment):
        raise ValueError("扩展评测只支持本机 AppWorld 服务")
    if full_suite:
        if split not in {"dev", "test_normal"}:
            raise ValueError("统一工具目录仅用于 dev 和 test_normal")
        return evaluation_catalog()
    try:
        return benchmark_catalog()[split][task_id]
    except KeyError:
        raise ValueError(f"扩展评测清单没有 {split}/{task_id}") from None
