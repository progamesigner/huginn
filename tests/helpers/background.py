from app.features.runs.background import TurnWorker
from lib.container import Container


async def drain(container: Container) -> None:
    """Answer every scheduled turn that waits, as the worker of a process would."""
    worker = container.resolve(TurnWorker)
    while await worker.process(topic=False):
        pass
