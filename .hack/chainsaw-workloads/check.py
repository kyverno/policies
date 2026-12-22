#!/usr/bin/env python3
"""Keep chainsaw test workloads from running pods.

Chainsaw tests in this repository check whether Kyverno admits or rejects a resource. Kyverno evaluates the pod
template of a controller whether or not the controller starts pods, so a running Deployment or a CronJob that fires
every minute adds nothing to the test. It does keep pods crash-looping on the cluster, and deleting them is what made
test cleanup time out.

This script requires every workload in a `.chainsaw-test` directory to be inert:

  - Deployment, StatefulSet, ReplicaSet, and ReplicationController set `spec.replicas: 0`.
  - CronJob and Job set `spec.suspend: true`.

DaemonSets aren't checked: they have no setting that stops their pods without changing the pod template, which
the policies under test evaluate.

The rules apply to resources in their own files and to inline `resource:` objects in chainsaw Test files. A
missing field is added only where the test creates the resource (`apply` or `create`), not where it asserts or
patches it.

These resources are exempt:

  - Every resource in a test directory whose policy reads the field (for example `object.spec.replicas` or a
    `/spec/replicas` patch path), because the test then needs the field's real value. Prose such as a description
    doesn't count.
  - A resource whose name a script or command in the test uses, such as `kubectl exec` or `kubectl rollout status`,
    because the test reads its pods.
  - A resource whose YAML document contains the comment `# chainsaw-workloads: allow`.

Usage:
  check.py [ROOT]          report violations and exit 1 if there are any
  check.py --fix [ROOT]    rewrite the files in place
"""

import argparse
import pathlib
import re
import sys

ALLOW_MARKER = "# chainsaw-workloads: allow"
DOC_SEPARATOR = re.compile(r"^---\s*$")
KIND = re.compile(r"^kind:\s*['\"]?(\w+)['\"]?\s*(#.*)?$")
TOP_LEVEL_KEY = re.compile(r"^[A-Za-z]")
FILE_REF = re.compile(r"^(\s*)(?:-\s+)?file:\s*['\"]?([^'\"#\s]+)")
OPERATION = re.compile(r"^(\s*)-?\s*(apply|create|update|patch|assert|error|delete):\s*$")

# kind -> (field, inert value, policy keyword that exempts the test directory)
RULES = {
    "Deployment": ("replicas", "0", "replicas"),
    "StatefulSet": ("replicas", "0", "replicas"),
    "ReplicaSet": ("replicas", "0", "replicas"),
    "ReplicationController": ("replicas", "0", "replicas"),
    "CronJob": ("suspend", "true", "suspend"),
    "Job": ("suspend", "true", "suspend"),
}


def split_docs(lines):
    """Split a list of lines (with line endings) into YAML documents, keeping separators with the next document."""
    docs, current = [], []
    for line in lines:
        if DOC_SEPARATOR.match(line.rstrip("\n")) and current:
            docs.append(current)
            current = []
        current.append(line)
    if current:
        docs.append(current)
    return docs


NAME = re.compile(r"^  name:\s*['\"]?([A-Za-z0-9.-]+)")


def doc_name(doc):
    in_metadata = False
    for line in doc:
        text = line.rstrip("\n")
        if text == "metadata:":
            in_metadata = True
        elif TOP_LEVEL_KEY.match(text):
            in_metadata = False
        elif in_metadata:
            match = NAME.match(text)
            if match:
                return match.group(1)
    return None


CHAINSAW_TEST = re.compile(r"^apiVersion:\s*chainsaw\.kyverno\.io/.*\n(?:.*\n)*?kind:\s*Test\b", re.M)


def test_files(test_dir):
    """Return the chainsaw Test files in a test directory, whatever their names."""
    return [path for path in sorted(test_dir.rglob("*.y*ml")) if CHAINSAW_TEST.search(path.read_text())]


SCRIPT_KEY = re.compile(r"^(\s*)(?:-\s+)?(script|command):")


def script_text(test_dir):
    """Return the script and command blocks of the test, where a workload name means the test reads its pods."""
    blocks = []
    for test_file in test_files(test_dir):
        lines = test_file.read_text().splitlines()
        i = 0
        while i < len(lines):
            match = SCRIPT_KEY.match(lines[i])
            if not match:
                i += 1
                continue
            key_indent = len(lines[i]) - len(lines[i].lstrip(" "))
            end = i + 1
            while end < len(lines) and (not lines[end].strip() or len(lines[end]) - len(lines[end].lstrip(" ")) > key_indent):
                end += 1
            blocks.extend(lines[i:end])
            i = end
    return "\n".join(blocks)


def used_by_scripts(name, scripts):
    return bool(name) and re.search(rf"(?<![A-Za-z0-9.-]){re.escape(name)}(?![A-Za-z0-9.-])", scripts) is not None


def doc_kind(doc):
    for line in doc:
        match = KIND.match(line.rstrip("\n"))
        if match:
            return match.group(1)
    return None


def spec_block(doc):
    """Return (spec line index, end index, child indent) of the top-level spec mapping, or None."""
    start = next((i for i, line in enumerate(doc) if line.rstrip("\n") == "spec:" or line.startswith("spec: ")), None)
    if start is None or doc[start].rstrip("\n") != "spec:":
        return None
    end = len(doc)
    indent = None
    for i in range(start + 1, len(doc)):
        text = doc[i].rstrip("\n")
        if not text.strip() or text.lstrip().startswith("#"):
            continue
        if TOP_LEVEL_KEY.match(text) or DOC_SEPARATOR.match(text):
            end = i
            break
        if indent is None:
            indent = len(text) - len(text.lstrip(" "))
    return start, end, indent


def assert_only_files(test_dir):
    """Return the files that chainsaw only compares against (assert or error), never creates."""
    created, compared = set(), set()
    for test_file in test_files(test_dir):
        operation = None
        for line in test_file.read_text().splitlines():
            op = OPERATION.match(line)
            if op:
                operation = op.group(2)
                continue
            ref = FILE_REF.match(line)
            if ref and operation:
                target = (test_file.parent / ref.group(2)).resolve()
                (compared if operation in ("assert", "error") else created).add(target)
    # A CLI test compares its patchedResources to the whole resource, so those files need the field added too.
    patched = set()
    for cli_test in test_dir.parent.glob(".kyverno-test*/kyverno-test.y*ml"):
        for match in re.finditer(r"^\s*(?:-\s+)?patchedResources?:\s*['\"]?([^'\"#\s]+)", cli_test.read_text(), re.M):
            patched.add((cli_test.parent / match.group(1)).resolve())
    return compared - created - patched


def check_doc(doc, exempt_fields, fix, insert=True, scripts=""):
    """Return (new doc, list of problems). The doc is rewritten only when fix is True.

    When insert is False (a file chainsaw only asserts against), a missing field is left alone.
    """
    kind = doc_kind(doc)
    if kind not in RULES or any(ALLOW_MARKER in line for line in doc):
        return doc, []
    if used_by_scripts(doc_name(doc), scripts):
        return doc, []
    field, value, keyword = RULES[kind]
    if keyword in exempt_fields:
        return doc, []
    block = spec_block(doc)
    if block is None or block[2] is None:
        return doc, []
    start, end, indent = block
    pattern = re.compile(rf"^ {{{indent}}}{field}:\s*(\S+)")
    for i in range(start + 1, end):
        match = pattern.match(doc[i])
        if match:
            current = match.group(1).strip("'\"")
            if current == value:
                return doc, []
            problem = f"{kind} sets spec.{field}: {current}, expected {value}"
            if fix:
                doc = doc[:i] + [f"{' ' * indent}{field}: {value}\n"] + doc[i + 1:]
            return doc, [problem]
    if not insert:
        return doc, []
    problem = f"{kind} doesn't set spec.{field}, expected {value}"
    if fix:
        doc = doc[: start + 1] + [f"{' ' * indent}{field}: {value}\n"] + doc[start + 1:]
    return doc, [problem]


INLINE_RESOURCE = re.compile(r"^(\s*)(?:-\s+)?resource:\s*$")


def check_inline(lines, exempt_fields, fix, scripts):
    """Check the inline `resource:` objects of a chainsaw Test file. Return (new lines, problems)."""
    problems, out, i, operation = [], [], 0, None
    while i < len(lines):
        line = lines[i]
        op = OPERATION.match(line.rstrip("\n"))
        if op:
            operation = op.group(2)
        match = INLINE_RESOURCE.match(line.rstrip("\n"))
        if not match:
            out.append(line)
            i += 1
            continue
        out.append(line)
        key_indent = len(line) - len(line.lstrip(" "))
        end = i + 1
        while end < len(lines):
            text = lines[end].rstrip("\n")
            if text.strip() and len(text) - len(text.lstrip(" ")) <= key_indent:
                break
            end += 1
        block = lines[i + 1:end]
        content = [b for b in block if b.strip()]
        if content:
            base = min(len(b) - len(b.lstrip(" ")) for b in content)
            doc = [b[base:] if b.strip() else b for b in block]
            new_doc, found = check_doc(
                doc, exempt_fields, fix, insert=operation in ("apply", "create"), scripts=scripts
            )
            problems.extend(f"inline {p}" for p in found)
            block = [(" " * base + b) if b.strip() else b for b in new_doc]
        out.extend(block)
        i = end
    return out, problems


def policy_keywords(test_dir):
    """Return the RULES keywords that the policy YAML next to a .chainsaw-test directory mentions."""
    text = ""
    for path in test_dir.parent.glob("*.y*ml"):
        if path.name != "artifacthub-pkg.yml" and not path.name.startswith("."):
            text += path.read_text()
    # A CEL field access (`.replicas`, `.?replicas`) or a JSON patch path (`/replicas`), not a word in prose.
    return {keyword for _, _, keyword in RULES.values() if re.search(rf"[./?]{keyword}\b", text)}


def process(root, fix):
    problems = []
    for test_dir in sorted(root.rglob(".chainsaw-test")):
        if not test_dir.is_dir() or ".git" in test_dir.parts:
            continue
        exempt = policy_keywords(test_dir)
        compare_only = assert_only_files(test_dir)
        scripts = script_text(test_dir)
        tests = {path.resolve() for path in test_files(test_dir)}
        for path in sorted(test_dir.rglob("*.y*ml")):
            lines = path.read_text().splitlines(keepends=True)
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            new_docs, changed = [], False
            for doc in split_docs(lines):
                new_doc, found = check_doc(
                    doc, exempt, fix, insert=path.resolve() not in compare_only, scripts=scripts
                )
                problems.extend(f"{path.relative_to(root)}: {p}" for p in found)
                changed = changed or new_doc is not doc
                new_docs.append(new_doc)
            new_lines = [line for doc in new_docs for line in doc]
            if path.resolve() in tests:
                inline_lines, found = check_inline(new_lines, exempt, fix, scripts)
                problems.extend(f"{path.relative_to(root)}: {p}" for p in found)
                changed = changed or inline_lines != new_lines
                new_lines = inline_lines
            if fix and changed:
                path.write_text("".join(new_lines))
    return problems


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("root", nargs="?", default=".", type=pathlib.Path)
    parser.add_argument("--fix", action="store_true", help="rewrite the files in place")
    args = parser.parse_args()

    problems = process(args.root.resolve(), args.fix)
    if args.fix:
        print(f"Fixed {len(problems)} workload(s).")
        return 0
    for problem in problems:
        print(f"::error::{problem}")
    if problems:
        print(
            f"\n{len(problems)} chainsaw workload(s) would run pods. Run `python3 .hack/chainsaw-workloads/check.py "
            f"--fix`, or add `{ALLOW_MARKER}` to a resource that must run.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
