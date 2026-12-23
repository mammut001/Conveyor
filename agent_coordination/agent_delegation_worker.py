"""Opt-in durable delegation polling worker with database-wide concurrency cap."""
from __future__ import annotations

import asyncio
import logging
import time

from conveyor.agents import agent_context as ac
from agent_coordination import agent_delegation
from agent_coordination import agent_delegation_queue as queue
from conveyor.agents import agent_mailbox as mailbox

log = logging.getLogger("agent_delegation_worker")
_running: dict[tuple[str, str], asyncio.Task] = {}


def enabled(settings):
    return agent_delegation.enabled(settings)


def cancel_operator(settings, operator_id):
    """Authenticated emergency stop makes all queued/running tasks terminal."""
    # Stop remains available even while the kill switch disables enqueues.
    from conveyor.agents import agent_security
    if not agent_security.delegation_configured(settings):
        return 0
    count = queue.cancel_operator(settings, operator_id)
    for (operator, _identifier), task in tuple(_running.items()):
        if operator == operator_id and not task.done():
            try:
                task.get_loop().call_soon_threadsafe(task.cancel)
            except RuntimeError:
                pass  # Lease already fenced by cancel_operator's DB update.
    return count


def cancel_all(settings):
    """Stop every delegated child after an inbound channel auth check.

    Delegations currently share the canonical Web Console operator, even
    when the authenticated stop arrives from Telegram or Feishu.
    """
    from conveyor.agents import agents
    return cancel_operator(settings, agents.WEB_OPERATOR)


async def _finish(settings, record, worker_id):
    from conveyor.agents import agents
    from agent_coordination.agent_delegation_turn import execute
    try:
        target = ac.resolve(settings, "web",
                            agents.chat_id_for(record["to_agent"]),
                            record["operator"])
    except ac.AgentContextDenied:
        queue.reject_revoked(settings, record, worker_id)
        _running.pop((record["operator"], record["id"]), None)
        return
    try:
        summary = await execute(settings, record)
        if not enabled(settings):
            raise asyncio.CancelledError()
        if not isinstance(summary, str) or not summary.strip() or summary.strip() in ("(no answer)", "(no result)"):
            raise RuntimeError("delegation produced empty or invalid response")
        # Enqueue the result and ACK inside ONE lease-checked transaction.
        # A stop/lease expiry can no longer race a separate result write.
        with ac.bind(target):
            committed = queue.complete(settings, target, record, worker_id, summary)
            if not committed:
                log.warning("Delegation lease expired or stopped: %s", record["id"])
            else:
                # Only a committed result is reported to its original owner.
                from conveyor.agents.main_router_results import deliver
                try:
                    deliver(settings, record, summary)
                except Exception:
                    log.exception("Unable to publish routed result: %s", record["id"])
    except asyncio.CancelledError:
        # Emergency stop already marks tasks dead; do not requeue it.
        with ac.bind(target):
            try:
                mailbox.fail(settings, recipient=target,
                             message_id=record["id"], worker_id=worker_id)
            except Exception:
                log.debug("Cannot fail cancelled delegation", exc_info=True)
        raise
    except Exception:
        log.exception("Delegation failed: %s", record["id"])
        with ac.bind(target):
            try:
                mailbox.fail(settings, recipient=target,
                             message_id=record["id"], worker_id=worker_id)
            except Exception:
                log.exception("Unable to mark delegated task failed")
    finally:
        _running.pop((record["operator"], record["id"]), None)


def _claim_for(settings, target):
    with ac.bind(target):
        return queue.claim(settings, target)


def _release_claim(settings, target, row, worker_id):
    with ac.bind(target):
        try:
            mailbox.fail(settings, recipient=target,
                         message_id=row["id"], worker_id=worker_id)
        except Exception:
            log.debug("Cannot release claimed delegation", exc_info=True)


async def _wait_done(task):
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            continue


async def poll_once(settings):
    """One bounded scan; ideal for tests and safe startup polling."""
    if not enabled(settings):
        return 0
    from conveyor.agents import agents
    claimable = await asyncio.to_thread(
        queue.claimable_agents, settings, agents.WEB_OPERATOR)
    if not claimable:
        return 0
    started = 0
    for info in agents.AgentStore(settings).list():
        if not enabled(settings):
            return started
        if info.get("archived") or info["id"] not in claimable:
            continue
        try:
            target = ac.resolve(settings, "web",
                                agents.chat_id_for(info["id"]),
                                agents.WEB_OPERATOR)
            claim_task = asyncio.create_task(
                asyncio.to_thread(_claim_for, settings, target))
            try:
                result = await asyncio.shield(claim_task)
            except asyncio.CancelledError:
                await _wait_done(claim_task)
                if not claim_task.cancelled() and claim_task.exception() is None:
                    claimed = claim_task.result()
                    if claimed is not None:
                        release_task = asyncio.create_task(
                            asyncio.to_thread(
                                _release_claim, settings, target, *claimed))
                        await _wait_done(release_task)
                raise
        except (ValueError, OSError):
            continue
        if result is None:
            continue
        row, worker_id = result
        # A stop can commit while the claim is still in its thread. This check
        # and the _running entry have no await between them.
        if not queue.still_leased(settings, row, worker_id):
            continue
        job = asyncio.create_task(_finish(settings, row, worker_id),
                                  name="conveyor-delegation-" + row["id"][:10])
        _running[(row["operator"], row["id"])] = job
        started += 1
    return started


class Worker:
    def __init__(self, settings):
        self.settings = settings
        self.task = None

    async def run(self):
        from conveyor.agents import agent_security
        killed_seen = False
        while True:
            if agent_security.killed(self.settings):
                if not killed_seen:
                    # Fence all leases once on kill; keep the poller alive so
                    # an owner can clear the switch without restarting.
                    cancel_all(self.settings)
                killed_seen = True
                await asyncio.sleep(0.5)
                continue
            killed_seen = False
            if not enabled(self.settings):
                return
            try:
                await poll_once(self.settings)
            except Exception:
                log.exception("Delegation poll failed")
            await asyncio.sleep(0.5)

    def stop(self):
        if self.task:
            self.task.cancel()
        for task in list(_running.values()):
            task.cancel()


def start(loop, settings):
    """Start when configured even if killed; unkill must not need a restart."""
    from conveyor.agents import agent_security
    if not agent_security.delegation_configured(settings):
        return None
    worker = Worker(settings)
    worker.task = loop.create_task(worker.run(), name="conveyor-delegation-poller")
    return worker
