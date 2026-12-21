"""An in-memory FAKE Redis server for machines without Redis. Not evidence of real Redis."""

import argparse

from fakeredis import TcpFakeServer


class FakeRedisServer(TcpFakeServer):  # type: ignore[misc]
    """The usual queue of 5 refuses connections in a burst, which looks like a Redis outage."""

    request_queue_size = 128
    daemon_threads = True


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    server = FakeRedisServer(("127.0.0.1", parser.parse_args().port), server_type="redis")
    server.serve_forever()


if __name__ == "__main__":
    main()
