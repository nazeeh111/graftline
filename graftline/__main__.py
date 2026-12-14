"""Run or verify a frozen feature with an explicit, bounded calling contract."""

import argparse
import json
import sys
from pathlib import Path

from . import Feature, Refusal


def audit(event, args):
    if event in ("ctypes.dlopen", "ctypes.dlsym"):
        raise RuntimeError("Native loading forbidden during closed execution")
    if event == "import" and args[0] in ("ctypes", "pypcode", "capstone"):
        raise RuntimeError("Native/lifting dependencies forbidden during closed execution")
    if event == "open" and isinstance(args[0], str) and args[0].endswith((".dylib", ".so")):
        raise RuntimeError("Native target binary access forbidden during closed execution")


def _hex(text, field):
    if not isinstance(text, str):
        raise Refusal(f"{field} must contain hex bytes")
    try:
        return bytes.fromhex(text)
    except ValueError as exc:
        raise Refusal(f"{field} contains invalid hex") from exc


def _cases(raw, declaration):
    """Check the entire corpus before reporting any successful comparison."""
    from .receipt import read_json

    rows = read_json(raw)
    if not isinstance(rows, list) or not rows:
        raise Refusal("Expected a nonempty JSON array of cases")
    labels = set()
    for index, row in enumerate(rows, 1):
        prefix = f"Case {index}"
        if not isinstance(row, dict):
            raise Refusal(f"{prefix} must be an object")
        required = {"label", "parameters", "sourceHex", "nativeReturn", "expectedHex"}
        missing = required - row.keys()
        if missing:
            raise Refusal(f"{prefix} missing {min(missing)}")
        label = row["label"]
        if not isinstance(label, str) or not label.strip() or label in labels:
            raise Refusal(f"{prefix} needs a distinct nonempty label")
        labels.add(label)
        params, ret = row["parameters"], row["nativeReturn"]
        if not isinstance(params, dict):
            raise Refusal(f"{prefix} parameters must be an object")
        if type(ret) is not int:
            raise Refusal(f"{prefix} nativeReturn must be an integer")
        if "capacity" in row and (
            type(row["capacity"]) is not int or row["capacity"] != params.get("capacity")
        ):
            raise Refusal(f"{prefix} capacity differs from parameters")
        row["sourceHex"] = _hex(row["sourceHex"], f"{prefix}.sourceHex")
        if row["expectedHex"] is None:
            # A return-only record requires an error-shaped result under this
            # particular ABI. Zero bytes is a valid successful output.
            capacity = params.get(declaration.get("capacity"))
            outside = declaration["kind"] == "buffer" and type(capacity) is int and ret > capacity
            if not (declaration["signed"] and ret < 0 or outside):
                raise Refusal(
                    f'{prefix} needs expectedHex for a successful return (use "" for zero bytes)'
                )
        else:
            row["expectedHex"] = _hex(row["expectedHex"], f"{prefix}.expectedHex")
    return rows


def _difference(observed, expected):
    if observed == expected:
        return None
    # The first missing or extra byte follows the equal prefix.
    return next(
        (i for i, (a, b) in enumerate(zip(observed, expected)) if a != b),
        min(len(observed), len(expected)),
    )


def _read_bytes(path, role):
    limit = 2 * 1024 * 1024
    with path.open("rb") as source:
        data = source.read(limit + 1)
    if len(data) > limit:
        raise Refusal(f"{role} byte bound exceeded (2 MiB)")
    return data


def _call(feature, data, params):
    if "source" in params or "self" in params:
        raise Refusal("Parameters must exactly match declared scalar arguments")
    return feature.call(data, **params)


def _single(feature, args):
    from .receipt import digest

    if args.action == "run" and args.output.exists():
        raise Refusal("Output path already exists")
    parameters = {}
    for item in args.param:
        key, separator, value = item.partition("=")
        if not key or not separator:
            raise Refusal("Expected --param NAME=INTEGER")
        if key in parameters:
            raise Refusal("Duplicate scalar parameter")
        parameters[key] = int(value, 0)
    data = _read_bytes(args.input, "Input")
    expected = _read_bytes(args.reference, "Reference") if args.action == "check" else None
    result = _call(feature, data, parameters)
    output = result.pop("output")
    if result["returnValue"] != len(output):
        raise Refusal(f"Native feature returned error {result['returnValue']}")
    if expected is None:
        from ._output import publish_bytes

        publish_bytes(args.output, output, mode=0o666)
        print(json.dumps(result))
        return 0
    difference = _difference(output, expected)
    print(
        json.dumps(
            {
                "matched": difference is None,
                "inputBytes": len(data),
                "inputSha256": digest(data),
                "featureSha256": digest(feature.manifest_bytes),
                "capsuleSha256": digest(feature.capsule_bytes),
                "parameters": parameters,
                "outputBytes": len(output),
                "outputSha256": digest(output),
                "referenceBytes": len(expected),
                "referenceSha256": digest(expected),
                "firstDifferentByte": difference,
            }
        )
    )
    return int(difference is not None)


def _verify(args):
    from .receipt import check, digest, identity, make, publish

    save = args.receipt
    if save and save.parent.resolve() == args.feature.resolve() and save.name.startswith("LICENSE"):
        raise Refusal("Receipt path would alter the specimen license identity")
    observed = identity(args.feature) if save or args.check_receipt else None
    feature = Feature(args.feature)
    raw = args.cases.read_bytes()
    rows = _cases(raw, feature.manifest["abi"]["return"])
    results = []
    byte_cases = verified_bytes = returns_only = 0
    for row in rows:
        expected = row["expectedHex"]
        try:
            result = _call(feature, row["sourceHex"], row["parameters"])
            output = result.pop("output")
            status = result["returnValue"]
            output_hash = digest(output)
            if expected is None:
                matched = status == row["nativeReturn"] and status != len(output)
                returns_only += int(matched)
            else:
                matched = status == row["nativeReturn"] == len(output) and output == expected
                if matched:
                    byte_cases += 1
                    verified_bytes += len(output)
            result.update(label=row["label"], matched=matched)
        except Refusal as exc:
            result = {"label": row["label"], "matched": False, "refused": True, "error": str(exc)}
            output_hash = None
        results.append({**result, "outputSha256": output_hash})
        if args.details and output_hash is not None:
            result["expectedReturn"] = row["nativeReturn"]
            result["comparison"] = "return only" if expected is None else "return and bytes"
            if expected is not None:
                result["firstDifferentByte"] = _difference(output, expected)
        print(json.dumps(result), flush=True)
    summary = {
        "completed": len(results),
        "matched": byte_cases + returns_only,
        "refused": sum(r.get("refused", False) for r in results),
    }
    details = {
        "byteMatches": byte_cases,
        "verifiedBytes": verified_bytes,
        "returnOnlyMatches": returns_only,
    }
    print(json.dumps({**summary, **details} if args.details else summary))
    if observed is not None:
        if (
            identity(args.feature) != observed
            or (args.feature / "feature.json").read_bytes() != feature.manifest_bytes
            or (args.feature / "capsule.json").read_bytes() != feature.capsule_bytes
            or args.cases.read_bytes() != raw
        ):
            raise Refusal("Inputs or engine sources changed during verification")
        receipt = make(feature, raw, results, summary, observed)
        if args.check_receipt:
            check(args.check_receipt, receipt)
            print(
                "Receipt matches the current rerun. Hashes do not authenticate its source.",
                file=sys.stderr,
            )
        if save:
            publish(save, receipt)
            print("Receipt written: " + str(save), file=sys.stderr)
    return int(summary["matched"] != summary["completed"])


def main():
    sys.addaudithook(audit)
    parser = argparse.ArgumentParser(
        description="Run a preserved feature or compare its bytes with retained evidence."
    )
    commands = parser.add_subparsers(dest="action", required=True)
    for name, help_text in [
        ("run", "Write the result to a new file"),
        ("check", "Compare with an existing reference without creating output"),
        ("verify", "Replay every case in a saved JSON array"),
    ]:
        cmd = commands.add_parser(name, help=help_text, description=help_text)
        cmd.add_argument(
            "feature", type=Path, help="Directory containing feature.json and capsule.json"
        )
        if name == "verify":
            cmd.add_argument(
                "cases",
                type=Path,
                help="Nonempty JSON corpus with explicit expected bytes or error returns",
            )
            cmd.add_argument(
                "--details",
                action="store_true",
                help="Separate byte and return-only matches. Report the first unequal byte, counting from zero.",
            )
            cmd.add_argument("--receipt", type=Path, help="Write a new current-validation receipt")
            cmd.add_argument(
                "--check-receipt", type=Path, help="Compare the rerun and all recorded identities"
            )
        else:
            cmd.add_argument("input", type=Path, help="Input byte file")
            if name == "run":
                cmd.add_argument("output", type=Path, help="New file. Existing paths are refused.")
            else:
                cmd.add_argument(
                    "reference", type=Path, help="Known output bytes, up to 2 MiB. Differences exit 1."
                )
            cmd.add_argument("--param", action="append", default=[], metavar="NAME=INTEGER")
    args = parser.parse_args()
    try:
        if args.action == "verify":
            return _verify(args)
        return _single(Feature(args.feature), args)
    except (Refusal, ValueError, OSError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
