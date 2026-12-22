import asyncio
from app.services import create_offer_for_order, expire_stale_offers_and_redispatch

dispatch_queue: asyncio.Queue[str] = asyncio.Queue()
queued_ids: set[str] = set()
_worker_task: asyncio.Task | None = None
_sweeper_task: asyncio.Task | None = None


async def enqueue_order_for_dispatch(order_id: str):
    if order_id not in queued_ids:
        queued_ids.add(order_id)
        await dispatch_queue.put(order_id)


async def dispatch_worker_loop():
    while True:
        order_id = await dispatch_queue.get()
        try:
            await asyncio.to_thread(create_offer_for_order, order_id)
        except Exception as e:
            print(f"[dispatch_worker] error for {order_id}: {e}")
        finally:
            queued_ids.discard(order_id)
            dispatch_queue.task_done()


async def offer_timeout_sweeper_loop():
    while True:
        try:
            order_ids = await asyncio.to_thread(expire_stale_offers_and_redispatch)
            for oid in order_ids:
                await enqueue_order_for_dispatch(oid)
        except Exception as e:
            print(f"[offer_sweeper] error: {e}")
        await asyncio.sleep(2.0)


def start_background_workers():
    global _worker_task, _sweeper_task
    loop = asyncio.get_running_loop()
    if _worker_task is None or _worker_task.done():
        _worker_task = loop.create_task(dispatch_worker_loop())
    if _sweeper_task is None or _sweeper_task.done():
        _sweeper_task = loop.create_task(offer_timeout_sweeper_loop())


def stop_background_workers():
    global _worker_task, _sweeper_task
    if _worker_task and not _worker_task.done():
        _worker_task.cancel()
    if _sweeper_task and not _sweeper_task.done():
        _sweeper_task.cancel()
