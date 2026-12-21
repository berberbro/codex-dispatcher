import argparse
import fcntl
import json
import os
from pathlib import Path
import sys

from .artifacts import receive, send
from .github import GitHub, HubError
from .service import config, private_dir, State, start


def main():
    parser = argparse.ArgumentParser(description="Private GitHub issue to local Codex bridge")
    parser.add_argument("--config", type=Path, required=True)
    opts = parser.add_subparsers(dest="action", required=True)
    for name in ("start", "stop", "status"):
        opts.add_parser(name)
    upload = opts.add_parser("artifact-send")
    upload.add_argument("file", type=Path)
    upload.add_argument("--resume")
    download = opts.add_parser("artifact-get")
    download.add_argument("reference", help="JSON reference with run, artifact and sha256")
    download.add_argument("destination", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    try:
        cfg = config(args.config)
        root = Path(cfg["state_dir"])
        private_dir(root)
        hub = GitHub(cfg["gh_bin"], cfg["queue_repo"])
        if args.action == "start":
            start(cfg, hub, root)
        elif args.action in ("stop", "status"):
            with (root/"lock").open("a+b") as lock:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    running = False
                except BlockingIOError:
                    running = True
                if args.action == "stop":
                    if running:
                        (root/"stop").touch()
                    print("Stop requested." if running else "Already stopped.")
                else:
                    jobs = State(root, cfg["queue_repo_id"]).data["jobs"]
                    print(json.dumps({"locked":running, "tasks":[
                        {k:v.get(k) for k in ("number","branch","phase","turn","commit","dirty")}
                        for v in jobs.values()]}, indent=2))
        elif args.action == "artifact-send":
            print(json.dumps(send(hub, cfg, args.file, args.resume), sort_keys=True))
        else:
            print(receive(hub, cfg, json.loads(args.reference), args.destination))
        return 0
    except (ValueError, HubError, RuntimeError, OSError, KeyError, TypeError) as exc:
        print(str(exc) if isinstance(exc, (HubError, RuntimeError)) else
              "Invalid configuration, arguments or local state; see installation guide.", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
