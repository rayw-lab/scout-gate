"""Command line entry."""

import argparse
import json
import os
import sys
import time

from . import __version__, config as config_module
from .runner import REFUSED, Run, hint, say
from .state import State, StateError


def build_parser():
    parser = argparse.ArgumentParser(prog="scout-gate", description="One gate in front of a shared, logged-in browser.")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="run a command behind the gate")
    run.add_argument("--site", required=True)
    run.add_argument("--mode", choices=("exclusive", "shared", "site"), default="exclusive",
                     help="exclusive: whole browser (default); shared: may run next to other sites; site: no browser")
    run.add_argument("--max-wait", type=float, metavar="SECONDS", help="give up instead of queueing longer than this")
    run.add_argument("command", nargs=argparse.REMAINDER, metavar="-- COMMAND ...")
    sub.add_parser("status", help="stopped sites and recent calls")
    reset = sub.add_parser("reset", help="reopen a site after a human has fixed it")
    reset.add_argument("site")
    trip = sub.add_parser("trip", help="stop a site by hand")
    trip.add_argument("site")
    trip.add_argument("minutes", type=float)
    trip.add_argument("reason")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        config = config_module.load()
    except config_module.ConfigError as exc:
        say({"scout_gate": "CONFIG_INVALID", "detail": str(exc)})
        return 2
    site = config.sites.get(getattr(args, "site", None))
    if args.action != "status" and site is None:
        say({**hint(args.site, "SITE_UNKNOWN"), "known": sorted(config.sites), "config": config.path})
        return 2
    try:
        state = State(config.state_dir)
        if args.action == "status":
            stopped = {name: {"reason": e.get("reason"), "until": time.strftime("%F %T", time.localtime(e["until"]))}
                       for name, e in state.breakers().items()}
            print(json.dumps({"config": config.path, "state_dir": config.state_dir, "sites": sorted(config.sites),
                              "stopped": stopped, "recent": state.recent()}, ensure_ascii=False, indent=1))
            return 0
        if args.action == "reset":
            print(json.dumps({"ok": True, "site": site.name, "was_stopped": state.reset(site.name)}))
            return 0
        if args.action == "trip":
            if not 0 < args.minutes < 1e6:
                build_parser().error("minutes must be positive")
            state.trip(site.name, args.minutes, args.reason)
            print(json.dumps({"ok": True, "site": site.name, "stopped_minutes": args.minutes}))
            return 0
        command = args.command[1:] if args.command[:1] == ["--"] else args.command
        if not command or (args.max_wait is not None and not args.max_wait > 0):
            build_parser().error("run needs -- COMMAND, and --max-wait must be positive")
        if os.environ.get("SCOUT_GATE") == "1":
            say(hint(site.name, "NESTED_GATE"))
            return 2
        return Run(config, state, site, args.mode, command, args.max_wait).execute()
    except StateError as exc:
        say({**hint(getattr(args, "site", None) or "-", "STATE_CORRUPT"), "detail": str(exc)})
        return REFUSED


if __name__ == "__main__":
    sys.exit(main())
