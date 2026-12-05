#!/usr/bin/env python3
"""Report which saved ComfyUI workflows use which custom nodes.

Scans workflow .json files (UI or API format) and groups the node types each
one uses by the custom node package that provides them. Built-in nodes
(nodes.py, comfy_extras, comfy_api_nodes) are reported as "built-in".

Usage: python custom_nodes/ComfyUI-bby-nodes/scripts/workflow_nodes.py [dir ...] [--show-core]
"""

import argparse
import asyncio
import io
import json
import os
import sys

# ComfyUI root is three levels up from this file; make nodes/folder_paths importable
# no matter where the script is launched from.
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "..")))

import folder_paths
import nodes


def collect_node_types(data):
    types = []

    def walk(obj):
        if isinstance(obj, dict):
            class_type = obj.get("class_type")
            if isinstance(class_type, str):
                types.append(class_type)
            node_type = obj.get("type")
            if isinstance(node_type, str) and "inputs" in obj and "widgets_values" in obj:
                types.append(node_type)
            for value in obj.values():
                walk(value)
        elif isinstance(obj, list):
            for value in obj:
                walk(value)

    walk(data)
    seen = set()
    return [t for t in types if not (t in seen or seen.add(t))]


def workflow_files(dirs):
    files = []
    for d in dirs:
        for root, _, names in os.walk(d):
            files.extend(os.path.join(root, n) for n in names if n.endswith(".json"))
    return sorted(files)


async def custom_node_owners():
    import server

    # Stand-in for PromptServer.instance: custom nodes touch all sorts of
    # server attributes at import time; none of it matters for node mapping.
    class AnyAttr:
        def __getattr__(self, name):
            return _any

        def __call__(self, *args, **kwargs):
            return _any

        def __await__(self):
            return iter([])

        def __iter__(self):
            return iter(())

    _any = AnyAttr()

    class InstanceStub:
        def __getattr__(self, name):
            return _any

    server.PromptServer.instance = InstanceStub()

    await nodes.init_extra_nodes(init_custom_nodes=True, init_api_nodes=False)

    owners = {}
    for name, cls in nodes.NODE_CLASS_MAPPINGS.items():
        module = getattr(cls, "RELATIVE_PYTHON_MODULE", "")
        if module.startswith("custom_nodes"):
            owners[name] = module.split(".")[1]
    return owners


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("dirs", nargs="*", help="directories with workflow .json files "
                        "(default: every user's workflows folder)")
    parser.add_argument("--show-core", action="store_true", help="also list built-in node types")
    args = parser.parse_args()

    dirs = [os.path.abspath(d) for d in args.dirs]
    if not dirs:
        user_dir = folder_paths.get_user_directory()
        dirs = sorted(os.path.join(root, "workflows")
                      for root, names, _ in os.walk(user_dir)
                      if "workflows" in names and "__pycache__" not in root)
        if not dirs:
            print(f"No workflows folders found under {user_dir}")
            return 1

    # Custom nodes chatter a lot on stdout at import, and some keep printing
    # from background threads long after. Send stdout to a trash buffer while
    # loading; the report itself is collected in `report` and written at the
    # very end (stderr still shows import failures, which are worth seeing).
    sys.stdout = io.StringIO()
    owners = asyncio.run(custom_node_owners())
    sys.stdout = open(os.devnull, "w", encoding="utf-8")

    report = []

    def out(msg=""):
        report.append(msg + "\n")

    per_workflow = []
    package_usage = {}
    for path in workflow_files(dirs):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            print(f"skip {path}: {e}", file=sys.stderr)
            continue
        types = collect_node_types(data)
        if not types:
            continue
        custom = {}
        core = []
        for t in types:
            pkg = owners.get(t)
            if pkg:
                custom.setdefault(pkg, []).append(t)
                package_usage.setdefault(pkg, set()).add(path)
            else:
                core.append(t)
        per_workflow.append((path, custom, core))

    for path, custom, core in per_workflow:
        out(f"\n{path}")
        if not custom:
            out("  built-in nodes only")
        for pkg in sorted(custom):
            out(f"  {pkg}: {', '.join(sorted(custom[pkg]))}")
        if args.show_core and core:
            out(f"  built-in: {', '.join(sorted(core))}")

    out(f"\n{len(per_workflow)} workflow(s) scanned "
        f"({sum(1 for _, c, _ in per_workflow if not c)} need no custom nodes).")

    out("\nCustom packages by workflows used (least used first):")
    width = max((len(pkg) for pkg in set(owners.values()) | set(package_usage)), default=0)
    all_pkgs = set(owners.values()) | set(package_usage)
    for pkg in sorted(all_pkgs, key=lambda p: (len(package_usage.get(p, ())), p)):
        paths = sorted(package_usage.get(pkg, ()))
        names = ", ".join(os.path.basename(p) for p in paths) if paths else "-"
        out(f"  {len(paths):>2}x  {pkg:<{width}}  {names}")

    real_stdout = sys.__stdout__
    if hasattr(real_stdout, "reconfigure"):
        real_stdout.reconfigure(encoding="utf-8", errors="replace")
    real_stdout.write("".join(report))
    real_stdout.flush()


if __name__ == "__main__":
    main()
