"""Build and verify the temporary BuildForge signed Pages rotation."""
from argparse import ArgumentParser
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from subprocess import check_output
from time import sleep
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import os

ORIGIN = "https://lokkiodinson.github.io/buildforge-closed-mp/"
START = datetime(2026, 12, 23, 15, 37, tzinfo=timezone.utc)
END = START + timedelta(days=33)
ORDER = ("WToBridge", "BridgeTo026", "C3To026")
NAMES = ("app-release.json", "app-release.signature.json",
         "source-inventory.txt", "target-inventory.txt")
COMMITS = {
    "WToBridge": "1fe59d91ae2098735daa495a3b95043165676b3d",
    "BridgeTo026": "899501ab4b3b49f9cd36ca463628c2e0b166a0c2",
    "C3To026": "309bb5759a19f9569af37cded396611b73ec72d9",
}
# SHA-256 and byte counts of the three already approved signed sets.
PINS = {
    "WToBridge": (
        (2074, "b32fdf206468afb7792a66b72c50b3c8ebc0f5b2a7ae0851321a6424369e70fc"),
        (249, "d0866a9c62e279b3fba566f4be0221bf7192806c448dcafe00f5dc366a51d49d"),
        (40272, "a6dea8f0120d0bd151decd6daa0176daa6ba38d75fe85ab88131e8e84795f8e4"),
        (40272, "2835d5d998cab920d1682d7a81522f130fb639847b6e0cc1ea369cc5b4e24843"),
    ),
    "BridgeTo026": (
        (2317, "31cc79037bd09cac323cd1eec4122b6efa6b7d9896484432a6b08bae4167117b"),
        (259, "d54b762cdbaeda4c5a8ea6a6ebba385662b3e85551908c6541e81a5615bf6d76"),
        (40272, "2835d5d998cab920d1682d7a81522f130fb639847b6e0cc1ea369cc5b4e24843"),
        (40272, "633512d70f41639daea63e6150a20a82202aa7a2bcdeb3e59ee14eb009dbd22a"),
    ),
    "C3To026": (
        (2327, "414b1f34c7abf3f45ddca8f306b86cd90b04cb63751202d6d10478667ae3ab79"),
        (244, "0bc0f09a1deaf953e21233ae395e67879c399229a7ed9ef3357361d8e5f1bf79"),
        (40272, "8191a6fd1e2f35ee9ce0ee39d47a8e40a5460c319cab9ddaf2e922262b1d90d5"),
        (40272, "633512d70f41639daea63e6150a20a82202aa7a2bcdeb3e59ee14eb009dbd22a"),
    ),
}


def select_phase(now, previous):
    if now >= END:
        return "C3To026", True
    if previous not in ORDER:
        raise ValueError("No uniquely verified public phase")
    return ORDER[(ORDER.index(previous) + 1) % len(ORDER)], False


class NoPublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


public_open = build_opener(NoPublicRedirect()).open


def read_public_pins():
    observed = []
    for index, name in enumerate(NAMES):
        maximum = max(pins[index][0] for pins in PINS.values())
        url = ORIGIN + name
        request = Request(url, headers={"Cache-Control": "no-cache",
                                        "User-Agent": "BuildForge release verifier"})
        try:
            with public_open(request, timeout=15) as response:
                if response.status != 200 or response.url != url:
                    raise ValueError(f"Unexpected public response: {name}")
                data = response.read(maximum + 1)
        except HTTPError as error:
            error.close()
            raise
        observed.append((len(data), sha256(data).hexdigest()))
    return tuple(observed)


def identify_public_phase():
    observed = read_public_pins()
    matches = [phase for phase in ORDER if observed == PINS[phase]]
    if len(matches) != 1:
        raise ValueError("Unknown or mixed public signed set")
    return matches[0]


def guard(previous, phase, clock):
    now = clock()
    # The expiry fallback already overrides the current public state.
    if previous == "expiry":
        if now < END or phase != "C3To026":
            raise ValueError("Invalid expiry fallback")
        return
    if now >= END:
        raise ValueError("Rotation expired before deployment; rerun for C3")
    expected, _ = select_phase(now, previous)
    if phase != expected or identify_public_phase() != previous:
        raise ValueError("Public signed set changed before deployment")
    if clock() >= END:
        raise ValueError("Rotation expired before deployment; rerun for C3")


def check(data, pin, name):
    if (len(data), sha256(data).hexdigest()) != pin:
        raise ValueError(f"Exact signed bytes mismatch: {name}")


def git_file(commit, name):
    return check_output(["git", "show", f"{commit}:{name}"])


def build(destination, now):
    previous = "expiry" if now >= END else identify_public_phase()
    phase, finished = select_phase(now, previous)
    signed = {}
    for name, pin in zip(NAMES, PINS[phase], strict=True):
        data = git_file(COMMITS[phase], name)
        check(data, pin, name)
        signed[name] = data
    destination.mkdir(exist_ok=False, parents=True)
    for name in ("index.html", "README.md"):
        (destination / name).write_bytes(git_file("HEAD", name))
    for name, data in signed.items():
        (destination / name).write_bytes(data)
    print(f"Phase {phase}, expires at {END.isoformat()}, finished={finished}")
    if "GITHUB_OUTPUT" in os.environ:
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            output.write(f"phase={phase}\nprevious={previous}\nfinished={str(finished).lower()}\n")


def verify(phase):
    for attempt in range(15):
        try:
            observed = read_public_pins()
            for name, actual, expected in zip(NAMES, observed, PINS[phase], strict=True):
                if actual != expected:
                    raise ValueError(f"Exact signed bytes mismatch: {name}")
            print(f"PUBLIC_EXACT_GET_4_OF_4 {phase}")
            return
        except (OSError, ValueError) as error:
            print(f"Readback attempt {attempt + 1}: {error}", flush=True)
            if attempt == 14:
                raise
            sleep(10)


if __name__ == "__main__":
    parser = ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("build")
    make.add_argument("destination", type=Path)
    make.add_argument("--at", type=datetime.fromisoformat)
    preflight = sub.add_parser("guard")
    preflight.add_argument("previous", choices=(*ORDER, "expiry"))
    preflight.add_argument("phase", choices=ORDER)
    read = sub.add_parser("verify")
    read.add_argument("phase", choices=ORDER)
    args = parser.parse_args()
    if args.command == "build":
        build(args.destination, args.at or datetime.now(timezone.utc))
    elif args.command == "guard":
        guard(args.previous, args.phase, lambda: datetime.now(timezone.utc))
    else:
        verify(args.phase)
