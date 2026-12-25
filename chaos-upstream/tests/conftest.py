import os
import socket
import threading
import time
from uuid import uuid4

import httpx
import pytest
import uvicorn

from main import create_app


def pytest_addoption(parser):
    parser.addoption("--compose", action="store_true", help="Run against the local Compose stack")


@pytest.fixture(scope="session")
def server(request):
    if request.config.getoption("--compose"):
        port = int(os.getenv("CHAOS_PORT", "18000"))
        yield f"http://127.0.0.1:{port}", os.getenv("CHAOS_TOKEN", "local-chaos-only")
        return

    # A real socket is necessary to distinguish a broken response from an HTTP error.
    token = uuid4().hex
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        instance = uvicorn.Server(uvicorn.Config(create_app(token), log_level="warning"))
        thread = threading.Thread(target=instance.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not instance.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    pytest.fail("Uvicorn failed to start")
                time.sleep(0.01)
            yield f"http://127.0.0.1:{port}", token
        finally:
            instance.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.fixture
def client(server):
    url, token = server
    with httpx.Client(
        base_url=url, headers={"X-Chaos-Token": token}, trust_env=False, timeout=5
    ) as client:
        yield client


@pytest.fixture
def configure(client):
    created = []

    def make(**plan):
        environment = str(uuid4())
        path = f"/_control/environments/{environment}"
        client.put(path, json=plan).raise_for_status()
        created.append(path)
        return path, {"X-Chaos-Environment": environment}

    yield make
    for path in created:
        client.delete(path).raise_for_status()
