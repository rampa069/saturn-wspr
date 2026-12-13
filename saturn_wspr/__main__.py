"""saturn-wspr service: python3 -m saturn_wspr [--home DIR] [--listen HOST:PORT]"""

import argparse
import logging
import os
import signal
import threading
from pathlib import Path

from . import SOFTWARE
from .service import Receiver, find_tool
from .web import serve


def main():
    p = argparse.ArgumentParser(prog="saturn-wspr", description="Multi-band WSPR receiver")
    p.add_argument("--home", default=os.environ.get("SATURN_WSPR_HOME", "/var/lib/saturn-wspr"),
                   help="data directory: config.json, spots.db, work files (default %(default)s)")
    p.add_argument("--listen", default=os.environ.get("SATURN_WSPR_LISTEN", "0.0.0.0:8073"),
                   help="web front end address (default %(default)s)")
    p.add_argument("--capture", help="path of wspr-capture")
    p.add_argument("--wsprd", help="path of wsprd")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    home = Path(args.home)
    home.mkdir(parents=True, exist_ok=True)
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
