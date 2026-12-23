from app.features.runs.background import BackgroundWorker
from lib.container import Container


async def drain(container: Container) -> None:
    """Answer every scheduled turn that waits, as the worker of a process would."""
    worker = container.resolve(BackgroundWorker)
    while await worker.process():
        pass
