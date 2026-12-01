"""Operations shared by the standalone CLI and embedding applications."""

import asyncio

from shipgate.config import load_deploy
from shipgate.core import auditor, deployer, memory, scanner


def scan(directory, staged=False):
    details = scanner.scan(directory, staged)
    return ("FAIL" if details["findings"] else "PASS"), details


def audit(url, viewports="desktop,mobile", max_asset_kb=500, *, pool=None, timeout=None):
    names = list(dict.fromkeys(name.strip() for name in viewports.split(",")))
    if pool is None:
        return asyncio.run(auditor.audit(url, names, max_asset_kb))

    async def inspect(context):
        return await asyncio.wait_for(
            auditor.audit(url, names, max_asset_kb, context=context), timeout,
        )

    return pool.run(inspect)


def deploy(dist_dir, config, dry_run=False, *, env_dir=None, defaults=None):
    deployer.require_deployment_allowed()
    return deployer.deploy(dist_dir, load_deploy(config, env_dir=env_dir, defaults=defaults), dry_run)


def recall(query, top_k, db):
    return "PASS", memory.recall(query, top_k, db)


def add_memory(path, db):
    return "PASS", memory.add(path, db)
