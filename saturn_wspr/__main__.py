"""saturn-wspr service: python3 -m saturn_wspr [--home DIR] [--listen HOST:PORT]"""

import argparse
import logging
import logging.handlers
import os
import signal
import sys
import threading
from pathlib import Path

from . import SOFTWARE
from .service import Receiver, find_tool
from .web import serve

LOG_BYTES = 5_000_000
LOG_FILES = 4


def main():
    p = argparse.ArgumentParser(prog="saturn-wspr", description="Multi-band WSPR receiver")
    p.add_argument("--home", default=os.environ.get("SATURN_WSPR_HOME", "/var/lib/saturn-wspr"),
                   help="data directory: config.json, spots.db, work files (default %(default)s)")
    p.add_argument("--listen", default=os.environ.get("SATURN_WSPR_LISTEN", "0.0.0.0:8073"),
                   help="web front end address (default %(default)s)")
    p.add_argument("--capture", help="path of wspr-capture")
    p.add_argument("--wsprd", help="path of wsprd")
    p.add_argument("--log", help="log file, rotated at 5 MB with 4 old files kept (default: standard error)")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    handlers = None
    if args.log:
        handlers = [logging.handlers.RotatingFileHandler(args.log, maxBytes=LOG_BYTES, backupCount=LOG_FILES)]
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, handlers=handlers,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # uncaught exceptions go to the log too (with --log, standard error is not looked at)
    sys.excepthook = lambda t, v, tb: logging.critical("uncaught exception", exc_info=(t, v, tb))
    threading.excepthook = lambda a: logging.critical("uncaught exception in thread %s", a.thread and a.thread.name,
                                                      exc_info=(a.exc_type, a.exc_value, a.exc_traceback))
    home = Path(args.home)
    home.mkdir(parents=True, exist_ok=True)
    # Keep CPU 0 for wspr-capture's sample reader (it pins itself there): this process and everything it starts
    # (wsprd, the capture's other threads) inherit the remaining CPUs. Done before any thread is created.
    cpus = os.sched_getaffinity(0) - {0}
    if cpus:
        os.sched_setaffinity(0, cpus)
    receiver = Receiver(home, find_tool("wspr-capture", args.capture), find_tool("wsprd", args.wsprd))
    host, _, port = args.listen.rpartition(":")
    server = serve(receiver, host or "0.0.0.0", int(port))
    logging.info("%s: data in %s, web on http://%s:%s/", SOFTWARE, home, host or "0.0.0.0", port)

    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    receiver.start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    stop.wait()
    logging.info("stopping")
    server.shutdown()
    receiver.stop()


if __name__ == "__main__":
    main()
