import asyncio
from app.services import create_offer_for_order, expire_stale_offers_and_redispatch

dispatch_queue: asyncio.Queue[str] | None = None
queued_ids: set[str] = set()
_worker_tasks: list[asyncio.Task] = []
_sweeper_task: asyncio.Task | None = None


def _get_queue() -> asyncio.Queue[str]:
    global dispatch_queue
    if dispatch_queue is None:
        dispatch_queue = asyncio.Queue()
    return dispatch_queue


async def enqueue_order_for_dispatch(order_id: str):
    q = _get_queue()
    if order_id not in queued_ids:
        queued_ids.add(order_id)
        await q.put(order_id)


async def dispatch_worker_loop(q: asyncio.Queue[str]):
    while True:
        order_id = await q.get()
        try:
            await asyncio.to_thread(create_offer_for_order, order_id)
        except Exception as e:
            print(f"[dispatch_worker] error for {order_id}: {e}")
        finally:
            queued_ids.discard(order_id)
            q.task_done()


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
    global dispatch_queue, _worker_tasks, _sweeper_task
    loop = asyncio.get_running_loop()
    dispatch_queue = asyncio.Queue()
    queued_ids.clear()
    _worker_tasks = [
        loop.create_task(dispatch_worker_loop(dispatch_queue))
        for _ in range(1)
    ]
    _sweeper_task = loop.create_task(offer_timeout_sweeper_loop())


def stop_background_workers():
    global dispatch_queue, _worker_tasks, _sweeper_task
    for task in _worker_tasks:
        if task and not task.done():
            task.cancel()
    if _sweeper_task and not _sweeper_task.done():
        _sweeper_task.cancel()
    _worker_tasks = []
    _sweeper_task = None
    dispatch_queue = None
    queued_ids.clear()
