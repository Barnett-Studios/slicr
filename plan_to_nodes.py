#!/usr/bin/env python3
"""plan_to_nodes.py — extract the execution-manifest from a plan file and emit
node JSON for run_nodes.py. Deterministic, zero-token.

Three outcomes, deliberately distinguishable (slicr#3, slicr#10):

  * no manifest       -> emit nothing, exit 0 / `ok` with 0 nodes. Graceful fallback
                         to plain single-model execution; the plan never asked for one.
  * manifest refused  -> exit 1 / `rejected`. slicr did its job and the answer is "this
                         input is not usable". A consumer must FAIL, not fall open —
                         falling open past a refusal reruns the rejected input elsewhere,
                         which is a bypass of the guard that just fired.
  * slicr failed      -> `error`. Nothing was learned about the input; fall open.

"Malformed" used to be folded into the first bucket, so one JSON typo in a plan produced
a benign message, a success exit, and zero offloaded nodes — indistinguishable from a plan
that never had a manifest."""

import json
import os
import re
import sys
from pathlib import Path, PurePosixPath

ALLOWED_FORBID = {"new_deps"}
ALLOWED_KIND = {"edit", "create"}
# The node id becomes a filename (`NN-<id>.json`), so it must be a path-safe slug.
# The charset forbids every path separator AND a leading '.', which together make
# ".." and "." unrepresentable — the traversal is impossible to express, not merely
# caught. Interior dots are harmless once no separator can appear.
#
# It is deliberately not narrower: all 94 distinct node ids observed in production
# validate under it, including uppercase-leading ones (N1-surprising-cochange). A
# lowercase-only pattern would reject real manifests — a worse outage than the
# latent traversal it prevents.
#
# fullmatch, never match: `$` matches *before* a trailing newline, so re.match
# would accept "evil\n".
ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")
ID_MAX_LEN = 100
# Bounds what prune reads from a file it may not own; a larger file is kept.
NODE_READ_LIMIT = 16 * 1024 * 1024
# Recognize EVERY fence opening — bare ``` and language-tagged (```python, ```sh, …) — as
# an opening. Recognizing only bare/```json openings desyncs fence pairing on any plan that
# has language-tagged code blocks before its manifest (the tagged opening isn't matched but
# its bare closing ``` is), so the manifest block never gets captured. `[^\n]*` stays on the
# fence line; each block is still filtered by the json.loads + execution-manifest check below.
FENCE_RE = re.compile(r"```[^\n]*\n(.*?)\n```", re.DOTALL)
# The discriminator between "a block that was MEANT to be a manifest" and "some other
# code block". It has to be a substring test on the raw text: a block that will not parse
# cannot be inspected for the key structurally, which is the whole reason the malformed
# case was indistinguishable from the absent one. Quoted, so it matches the JSON key and
# not prose mentioning the word.
MANIFEST_KEY = '"execution-manifest"'


class ManifestRefused(ValueError):
    """The plan carried something meant to be a manifest, and it is not usable.

    Distinct from "no manifest here", which is not an error at all. Subclasses ValueError
    so every existing `except ValueError` around this module still catches it — the new
    class narrows a refusal, it does not open a hole in an old handler.
    """


def extract_manifest(text):
    """Return the execution-manifest list, or [] if the plan carries no manifest.

    Raises ManifestRefused if a fenced block declares `execution-manifest` but will not
    parse, or parses to something that is not a list. A malformed block that does NOT
    declare the key is still skipped silently — an unrelated broken JSON snippet in a plan
    document is not slicr's business.
    """
    for m in FENCE_RE.finditer(text):
        block = m.group(1)
        declares_manifest = MANIFEST_KEY in block
        line = text.count("\n", 0, m.start(1)) + 1
        try:
            data = json.loads(block)
        except ValueError as e:
            if declares_manifest:
                raise ManifestRefused(
                    f"bad_manifest: fenced block at line {line} declares "
                    f"{MANIFEST_KEY} but is not valid JSON: {e}"
                ) from e
            continue
        if isinstance(data, dict) and "execution-manifest" in data:
            value = data["execution-manifest"]
            if not isinstance(value, list):
                raise ManifestRefused(
                    f"bad_manifest: fenced block at line {line} declares "
                    f"{MANIFEST_KEY} as {type(value).__name__} — must be a list"
                )
            return value
    return []


def id_problem(node_id):
    """Why the non-empty string `node_id` cannot be a node id, or None if it can."""
    if len(node_id) > ID_MAX_LEN:
        return f"exceeds {ID_MAX_LEN} characters ({len(node_id)})"
    if not ID_RE.fullmatch(node_id):
        return (
            f"{node_id!r} is not a path-safe slug "
            f"(must match {ID_RE.pattern} — no path separators, no leading dot)"
        )
    return None


def node_filename(n, node_id):
    """The filename of the n-th local node, counting from 1."""
    return f"{n:02d}-{node_id}.json"


def node_id_of(name):
    """The id if node_filename returns exactly `name` for a valid n and id, else None."""
    digits, _, rest = name.partition("-")
    node_id = rest.removesuffix(".json")
    writable = (
        digits.isdecimal()
        and int(digits) >= 1
        and id_problem(node_id) is None
        and name == node_filename(int(digits), node_id)
    )
    return node_id if writable else None


def _holds_node(path, node_id):
    """True only if `path` is a regular file, not a link, holding the node `node_id`."""
    if path.is_symlink():
        return False
    try:
        with path.open("rb") as f:
            raw = f.read(NODE_READ_LIMIT + 1)
        if len(raw) > NODE_READ_LIMIT:
            return False
        node = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return False
    return (
        isinstance(node, dict)
        and node.get("id") == node_id
        and {"files", "change", "accept"} <= node.keys()
    )


def validate_entry(e, idx):
    for key in ("id", "files", "change", "accept"):
        if key not in e:
            raise ValueError(f"entry {idx}: missing required key '{key}'")
    # Type checks — kept in lockstep with execution-manifest.schema.json so the
    # reference validator and the formal schema agree (the only intentional
    # divergence is unknown-key leniency; the schema is strict there, this is not).
    if not isinstance(e["id"], str) or not e["id"]:
        raise ValueError(f"entry {idx}: 'id' must be a non-empty string")
    # Refused here, as a bad manifest, rather than surfacing as an OSError at the write.
    problem = id_problem(e["id"])
    if problem:
        raise ValueError(f"entry {idx}: 'id' {problem}")
    if not isinstance(e["change"], str):
        raise ValueError(f"entry {idx} ({e['id']}): 'change' must be a string")
    if not isinstance(e["accept"], str) or not e["accept"]:
        raise ValueError(f"entry {idx} ({e['id']}): 'accept' must be a non-empty string")
    if not isinstance(e["files"], list) or not e["files"]:
        raise ValueError(f"entry {idx} ({e['id']}): 'files' must be a non-empty list")
    # slicr#18: the schema's `files.items.minLength: 1` had no validator check — an
    # all-strings test accepted `['']`, and `to_node` copies `files` through unchanged,
    # so the node's editable path became the empty string (`os.path.join(repo, "")` is
    # the repo directory itself).
    if not all(isinstance(f, str) and f for f in e["files"]):
        raise ValueError(f"entry {idx} ({e['id']}): 'files' entries must all be non-empty strings")
    for f in e["files"]:
        # `files` are the editable paths an executor will write. Absolute or
        # escaping entries are out of contract regardless of which executor
        # consumes them — reject at the producer so the failure surfaces at plan
        # time with a clear message, not mid-batch.
        p = PurePosixPath(f)
        # A leading `~` is the third way out. PurePosixPath sees a clean relative path,
        # but any consumer that calls expanduser() — or hands the string to a shell,
        # where tilde expansion also fires only at word start — resolves it to an
        # absolute path outside the repo. `startswith` matches that expansion rule
        # exactly, so `backup~` and `./~/x`, which do not expand, stay legal.
        if p.is_absolute() or ".." in p.parts or f.startswith("~"):
            raise ValueError(
                f"entry {idx} ({e['id']}): 'files' entry {f!r} must be a relative "
                "path inside the repo (no leading '/', no '..' component, no "
                "leading '~')"
            )
    if "local" in e and not isinstance(e["local"], bool):
        raise ValueError(f"entry {idx} ({e['id']}): 'local' must be a boolean")
    if "base_state" in e:
        validate_base_state(e["base_state"], idx, e["id"])
    kind = e.get("kind", "edit")
    if kind not in ALLOWED_KIND:
        raise ValueError(f"entry {idx} ({e['id']}): kind '{kind}' not in {sorted(ALLOWED_KIND)}")
    if kind == "create" and len(e["files"]) != 1:
        raise ValueError(f"entry {idx} ({e['id']}): create node must list exactly one file")
    # slicr#18: `set(e.get("forbid", []))` accepts any iterable, so the shape was never
    # examined before this ran — a dict contributed its keys (and `to_node` copies the
    # dict through unchanged: the node's `forbid` ends up a `dict` where the contract
    # says "subset of {new_deps}"), and a duplicated list just collapsed in the set.
    fb = e.get("forbid", [])
    if not isinstance(fb, list):
        raise ValueError(f"entry {idx} ({e['id']}): 'forbid' must be a list")
    # Checked before the set-based duplicate/membership tests below, which would
    # otherwise raise an unhandled TypeError on an unhashable entry (e.g. `[["x"]]`)
    # instead of the same clean ValueError every other shape mismatch here gets.
    if not all(isinstance(t, str) for t in fb):
        raise ValueError(f"entry {idx} ({e['id']}): 'forbid' entries must all be strings")
    if len(fb) != len(set(fb)):
        raise ValueError(f"entry {idx} ({e['id']}): 'forbid' has duplicate tokens")
    bad = set(fb) - ALLOWED_FORBID
    if bad:
        raise ValueError(f"entry {idx} ({e['id']}): unknown forbid tokens {sorted(bad)}")


def validate_base_state(bs, idx, node_id):
    """The optional binding to the repository state the entry was planned against (slicr#8).

    A node says what to change and how correctness is demonstrated, never which tree it was
    written for — so one planned against tree A can be applied to tree B, the accept still
    passes, and nothing notices. Rare while plan→execute is one fast round trip; likely the
    moment execution is queued, retried, or fanned out across providers.

    Validated, not interpreted. What an executor does on a mismatch is policy and belongs to
    the consumer; slicr's job is that the field cannot arrive meaningless.

    An empty object is refused for the reason a whole class of guards in this family fails: a
    consumer asking "does base_state match?" answers yes to a binding that binds nothing, and
    reports a check as passed that never ran.

    Neither value is pattern-checked. "A 40-hex sha" is false for an abbreviated rev and for a
    sha256 repository, and rejecting a producer's legitimate value is a worse failure than
    accepting a malformed one an executor will simply fail to match.
    """
    if not isinstance(bs, dict):
        raise ValueError(f"entry {idx} ({node_id}): 'base_state' must be an object")
    unknown = sorted(set(bs) - {"git_commit", "tree_hash"})
    if unknown:
        raise ValueError(
            f"entry {idx} ({node_id}): 'base_state' has unknown key(s) {unknown} "
            "(git_commit, tree_hash)"
        )
    if not bs:
        raise ValueError(
            f"entry {idx} ({node_id}): 'base_state' is empty — a binding to no state is "
            "not a binding, and a consumer checking it would pass vacuously"
        )
    for key, val in bs.items():
        if not isinstance(val, str) or not val:
            raise ValueError(
                f"entry {idx} ({node_id}): 'base_state.{key}' must be a non-empty string"
            )


def to_node(e):
    node = {"id": e["id"], "files": e["files"], "change": e["change"], "accept": e["accept"]}
    if e.get("forbid"):
        node["forbid"] = e["forbid"]
    if e.get("kind", "edit") != "edit":
        node["kind"] = e["kind"]
    if e.get("base_state"):
        # Reaches the NODE, not just the manifest: the node file is what an executor opens,
        # and a binding that stayed behind in the manifest is one no consumer can act on.
        node["base_state"] = e["base_state"]
    return node


def compute_nodes(manifest):
    """Validate all entries, then return the ordered [(filename, node)] list for local:true
    entries in manifest order. The single source of truth for node identity + numbering,
    shared by file emission and the run-json envelope so both produce identical results."""
    for idx, e in enumerate(manifest):
        validate_entry(e, idx)
    nodes = []
    n = 0
    for e in manifest:
        if not e.get("local", False):
            continue
        n += 1
        nodes.append((node_filename(n, e["id"]), to_node(e)))
    return nodes


def _safe_target(out, fname):
    """Resolve `fname` under `out` and refuse anything that escapes it.

    Defence in depth behind the id slug rule: this is the guard that still holds if
    the filename format changes or the slug check regresses, and the only one that
    covers a symlink pre-planted inside `out` (resolve() follows symlinks;
    os.path.normpath would not, and would compute a contained-looking path whose
    write still lands outside).

    Containment is tested with Path.parents membership, not str.startswith, which
    would wrongly accept '/out2/x' as inside '/out'.
    """
    out = Path(out)
    if PurePosixPath(fname).is_absolute() or ".." in PurePosixPath(fname).parts:
        raise ValueError(f"unsafe node filename {fname!r} (absolute or contains '..') — refused")
    out_resolved = out.resolve()
    candidate = out_resolved / fname
    target = candidate.resolve()
    if out_resolved not in target.parents:
        raise ValueError(
            f"node filename {fname!r} resolves to {target}, outside {out_resolved} — refused"
        )
    # Containment is not enough (slicr#20). A symlink AT the node path resolving to something
    # else INSIDE `out` passes the test above, and `write_text` then follows it — so slicr
    # overwrote a file it did not write (`results.json`, the executor state) while reporting
    # that it wrote the node. Nothing in the containment check distinguishes "the node file
    # from last run" from "a symlink someone planted".
    #
    # Refused rather than unlinked-and-replaced: slicr only ever writes regular files here, so
    # a symlink at a node path is never something this tool produced, and silently repairing it
    # would destroy the one piece of evidence that it was there.
    #
    # `is_symlink()` does not follow the final component, which is the whole point — `exists()`
    # and `resolve()` both do.
    if candidate.is_symlink():
        raise ValueError(
            f"node path {fname!r} is a symlink to {os.readlink(candidate)} — refused; "
            f"slicr writes its own node files and will not follow one planted at the node path"
        )
    if candidate.exists() and not candidate.is_file():
        raise ValueError(f"node path {fname!r} exists and is not a regular file — refused")
    return target


def prune_stale_nodes(out, keep):
    """Delete node files in `out` that this run did not produce. Returns their names.

    Emitting into a directory that already holds a previous plan's nodes leaves the ones
    the new manifest dropped or renamed — and an executor globs the directory, so it runs
    them (slicr#5). A shorter re-plan silently executed the tail of the old one.

    Deliberately narrow, because this deletes files:
      * direct children only, never a walk;
      * only names this script could itself have written, holding that node; any other
        file or symlink under such a name is kept and named on stderr;
      * `keep` spares the files just written, so a node whose identity is unchanged is
        never briefly absent.
    """
    pruned = []
    for p in sorted(out.iterdir()):
        node_id = node_id_of(p.name)
        if p.name in keep or node_id is None or not (p.is_symlink() or p.is_file()):
            continue
        if _holds_node(p, node_id):
            p.unlink()
            pruned.append(p.name)
        else:
            print(f"kept {p.name}: not a node slicr wrote", file=sys.stderr)
    return pruned


def emit(manifest, out_dir):
    """Validate all entries, then write NN-slug.json for local:true entries in manifest
    order. Returns `(written, pruned)` — the filenames written, and the stale node files
    from a previous run that were removed.

    compute_nodes runs first, before the directory is touched at all: a manifest that will
    not validate must leave the previous run's output exactly as it was, rather than
    deleting it on the way to raising."""
    nodes = compute_nodes(manifest)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written = [fname for fname, _ in nodes]
    # EVERY target resolved and checked before anything is deleted or written. `_safe_target`
    # used to run inside the write loop, after `prune_stale_nodes` had already unlinked — so a
    # refusal deleted the previous run's nodes, wrote nothing, and exited 1, which is precisely
    # the "losing it on the way to raising" the docstring above promises against (slicr#20).
    # `compute_nodes` is not the only thing that raises.
    targets = [(fname, _safe_target(out, fname), node) for fname, node in nodes]
    pruned = prune_stale_nodes(out, set(written))
    for _fname, target, node in targets:
        target.write_text(json.dumps(node, indent=1))
    return written, pruned


def run_json(request_text):
    """ADR-0052 response-envelope mode: a JSON request `{plan_text}` in, a
    `{schema_version, status, body}` envelope string out. body.nodes is the ordered
    [{filename, node}] list a consumer writes verbatim — byte-identical to emit().

    Every failure here is slicr judging its input and declining, so every one is
    `rejected`. That includes an unparseable *request*: the caller is a program, and a
    consumer that falls open past its own malformed request never learns it emits one.
    `error` is reserved for slicr failing at its job, which by construction cannot be
    raised from inside this function — see main()."""
    try:
        req = json.loads(request_text)
    except ValueError as e:
        return _rejected_envelope(f"invalid run request JSON: {e}")
    # slicr#19: a request with no `plan_text` key is a caller bug, the same class as
    # unparseable JSON above — not a plan that genuinely carries no manifest. Collapsing
    # the two via `.get("plan_text", "")` answered "ok, zero nodes", which is this
    # module's own documented fail-open signal (README.md/CONTRACT.md): the executor
    # falls back to plain single-model execution with nothing saying a plan was dropped.
    # An explicitly-supplied empty string is a different, real statement about a real
    # input ("here is the plan, it is empty") and keeps today's behaviour.
    if "plan_text" not in req:
        return _rejected_envelope("request is missing required field 'plan_text'")
    plan_text = req["plan_text"]
    try:
        # extract_manifest inside the try: a manifest that will not parse is a refusal,
        # the same class of answer as one that parses into an invalid entry.
        nodes = compute_nodes(extract_manifest(plan_text))
    except ManifestRefused as e:
        return _rejected_envelope(str(e))
    except ValueError as e:
        # The `bad_manifest:` prefix is load-bearing: consumers predating `rejected`
        # pattern-match it to tell a refusal from a failure (dotclaude#37). It stays until
        # they are all on the status.
        return _rejected_envelope(f"bad_manifest: {e}")
    body = {"nodes": [{"filename": fname, "node": node} for fname, node in nodes]}
    return json.dumps({"schema_version": "1", "status": "ok", "body": body})


def _envelope(status, body):
    return json.dumps({"schema_version": "1", "status": status, "body": body})


def _rejected_envelope(message):
    """slicr evaluated the input and declined it. The consumer must fail, not fall open."""
    return _envelope("rejected", {"message": message})


def _error_envelope(message):
    """slicr failed at its own job. Nothing was learned about the input — fall open."""
    return _envelope("error", {"message": message})


def main():
    # `run-json`: the ADR-0052 envelope surface (request on stdin, envelope on stdout,
    # exit 0 — the decision, including a bad manifest, is in the envelope) consumed by
    # the framework's execute-plan wrapper via `docker run`.
    if len(sys.argv) == 2 and sys.argv[1] == "run-json":
        try:
            out = run_json(sys.stdin.read())
        except Exception as e:  # noqa: BLE001 — the envelope IS this surface's error channel
            # The only producer of `error`. Without it an unexpected exception escapes as a
            # traceback and NO envelope, which ADR-0052 cannot classify at all: the consumer
            # sees empty stdout and a non-zero exit, and the status it is told to branch on
            # was never emitted.
            out = _error_envelope(f"internal failure: {type(e).__name__}: {e}")
        print(out)
        sys.exit(0)

    if len(sys.argv) != 3:
        print("usage: plan_to_nodes.py <plan.md> <out-dir>   |   plan_to_nodes.py run-json")
        sys.exit(2)
    text = Path(sys.argv[1]).read_text()
    try:
        manifest = extract_manifest(text)
    except ManifestRefused as e:
        # Same FAILURE(bad_manifest) shape the emit path below already uses — a refused
        # manifest is one outcome, not two, whichever stage of the read noticed it. The
        # prefix lives in the exception message for the envelope's sake; strip it here so
        # it appears exactly once.
        detail = str(e).removeprefix("bad_manifest: ")
        print(f"FAILURE(bad_manifest): {sys.argv[1]}: {detail}")
        sys.exit(1)
    if not manifest:
        print("no execution-manifest found — falling back to plain execution (0 nodes)")
        sys.exit(0)
    try:
        written, pruned = emit(manifest, sys.argv[2])
    except ValueError as e:
        print(f"FAILURE(bad_manifest): {e}")
        sys.exit(1)
    print(f"wrote {len(written)} node(s): {', '.join(written) or '(none local)'}")
    if pruned:
        # Named, not counted. Deleting files on someone's behalf is worth showing, and the
        # names are what tells an operator whether the plan really dropped those nodes.
        print(f"removed {len(pruned)} stale node(s) from a previous run: {', '.join(pruned)}")
    sys.exit(0)


if __name__ == "__main__":
    main()
