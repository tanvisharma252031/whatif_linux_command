import argparse
import datetime as dt
import difflib
import fnmatch
import glob
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

STATE_NAME = ".whatif"
CATEGORIES = ("RECOVERABLE", "REGENERABLE", "IRREPLACEABLE", "UNKNOWN")
UNSUPPORTED_MARKERS = ("$", "`", "|", ";", "&", ">", "<", "\n")
TEXT_SUFFIXES = {
    ".py", ".sh", ".bash", ".zsh", ".txt", ".md", ".json", ".toml",
    ".yaml", ".yml", ".ini", ".cfg", ".conf", ".js", ".jsx", ".ts",
    ".tsx", ".html", ".css", ".sql", ".xml", ".env", ".properties",
}


def now():
    return dt.datetime.now().astimezone().isoformat(timespec="seconds")


def project_root():
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=False,
        )
        if result.returncode == 0:
            return Path(result.stdout.strip()).resolve()
    except OSError:
        pass
    return Path.cwd().resolve()


def paths_for(root=None):
    root = root or project_root()
    state = root / STATE_NAME
    return {
        "root": root,
        "state": state,
        "trash": state / "trash",
        "trash_items": state / "trash" / "items",
        "bookmarks": state / "bookmarks.json",
        "history": state / "history.jsonl",
        "preview": state / "last_preview.json",
        "backups": state / "backups",
    }


def read_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Cannot read {path}: {exc}") from exc


def write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    temp.replace(path)


def log_event(paths, action, details):
    paths["state"].mkdir(parents=True, exist_ok=True)
    entry = {"time": now(), "action": action, "details": details}
    with paths["history"].open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(entry) + "\n")


def is_within(path, parent):
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def safe_target(raw, paths, allow_outside=False):
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    candidate = Path(os.path.abspath(candidate))
    if candidate == paths["root"]:
        raise ValueError("Refusing to operate on the project root itself.")
    if is_within(candidate, paths["state"]) or candidate == paths["state"]:
        raise ValueError("Refusing to operate on whatif's own data.")
    if not allow_outside and not is_within(candidate, paths["root"]):
        raise ValueError(f"Path is outside the project: {raw}")
    return candidate


def git_run(root, *args):
    try:
        return subprocess.run(
            ["git", *args], cwd=root, capture_output=True,
            text=True, check=False,
        )
    except OSError:
        return None


def classify(path, root):
    if path.is_symlink():
        return "IRREPLACEABLE", "Symlink; target recovery is not assessed"
    if not path.is_file():
        return "UNKNOWN", "Not a regular file or unreadable filesystem object"

    try:
        rel = path.resolve().relative_to(root.resolve()).as_posix()
    except (ValueError, OSError):
        return "IRREPLACEABLE", "Outside project; no Git recovery evidence"

    if "__pycache__" in Path(rel).parts or path.name.endswith(".pyc"):
        return "REGENERABLE", "Python bytecode/cache file"

    if "node_modules" in Path(rel).parts and (
        (root / "package-lock.json").exists()
        or (root / "yarn.lock").exists()
        or (root / "pnpm-lock.yaml").exists()
    ):
        return "REGENERABLE", "node_modules with a package lockfile"

    if "venv" in Path(rel).parts or ".venv" in Path(rel).parts:
        if (root / "requirements.txt").exists() or (root / "pyproject.toml").exists():
            return "REGENERABLE", "Python environment with dependency specification"

    if "build" in Path(rel).parts:
        makefile = root / "Makefile"
        try:
            if makefile.is_file() and any(
                line.startswith("clean:")
                for line in makefile.read_text(
                    encoding="utf-8", errors="replace"
                ).splitlines()
            ):
                return "REGENERABLE", "build/ and Makefile clean target detected"
        except OSError:
            pass

    tracked = git_run(root, "ls-files", "--error-unmatch", "--", rel)
    if tracked is None:
        return "IRREPLACEABLE", "Git could not be run; conservatively treated as irreplaceable"

    if tracked.returncode == 0:
        status = git_run(root, "status", "--porcelain", "--", rel)
        if status is None:
            return "UNKNOWN", "Could not inspect Git status"
        if status.stdout.strip():
            return "IRREPLACEABLE", "Tracked file has staged or unstaged changes"
        return "RECOVERABLE", "Tracked and clean; a committed version exists"

    ignored = git_run(root, "check-ignore", "-q", "--", rel)
    if ignored is not None and ignored.returncode == 0:
        return "IRREPLACEABLE", "Git-ignored with no recognised rebuild rule"
    return "IRREPLACEABLE", "Untracked with no recognised rebuild rule"


def parse_rm(command):
    if any(marker in command for marker in UNSUPPORTED_MARKERS):
        raise ValueError("UNKNOWN: unsupported shell syntax; refusing to guess.")
    tokens = shlex.split(command)
    if not tokens or tokens[0] != "rm":
        raise ValueError("Only supported rm and sed -i forms can be previewed.")
    recursive, targets, option_mode = False, [], True
    for token in tokens[1:]:
        if option_mode and token == "--":
            option_mode = False
        elif option_mode and token.startswith("-") and token != "-":
            if token.startswith("--"):
                if token == "--recursive":
                    recursive = True
                elif token == "--force":
                    continue
                else:
                    raise ValueError(f"UNKNOWN: unsupported rm option {token}")
            else:
                for flag in token[1:]:
                    if flag in "rR":
                        recursive = True
                    elif flag == "f":
                        continue
                    else:
                        raise ValueError(f"UNKNOWN: unsupported rm option -{flag}")
        else:
            targets.append(token)
    if not targets:
        raise ValueError("rm command has no target.")
    return recursive, targets


def parse_sed(command):
    if any(marker in command for marker in UNSUPPORTED_MARKERS):
        raise ValueError("UNKNOWN: unsupported shell syntax; refusing to guess.")
    tokens = shlex.split(command)
    if len(tokens) < 4 or tokens[0] != "sed" or tokens[1] != "-i":
        raise ValueError("Supported sed form: sed -i 's/old/new/g' file")
    # macOS sed commonly uses: sed -i '' 's/old/new/g' file
    index = 2
    if tokens[index] == "":
        index += 1
    if len(tokens) <= index + 1:
        raise ValueError("sed -i requires a substitution and at least one file.")
    expression = tokens[index]
    files = tokens[index + 1:]
    match = re.fullmatch(r"s/((?:\\.|[^/])*)/((?:\\.|[^/])*)/([g]?)", expression)
    if not match:
        raise ValueError(
            "Only simple sed literal substitutions like s/old/new/g are supported."
        )
    old, new, flags = match.groups()
    old = old.replace(r"\/", "/").replace(r"\\", "\\")
    new = new.replace(r"\/", "/").replace(r"\\", "\\")
    if not old:
        raise ValueError("Empty search text is not supported.")
    return old, new, "g" in flags, files


def expand_paths(raw_targets, paths):
    result = []
    for raw in raw_targets:
        matches = glob.glob(os.path.expanduser(raw))
        if not matches and (Path(raw).exists() or Path(raw).is_symlink()):
            matches = [raw]
        if not matches:
            print(f"NO MATCH: {raw}")
        for match in matches:
            target = safe_target(match, paths, allow_outside=True)
            if target.exists() or target.is_symlink():
                result.append(target)
    return list(dict.fromkeys(result))


def collect_files(target, recursive):
    if target.is_symlink() or target.is_file():
        return [target]
    if target.is_dir():
        if not recursive:
            raise ValueError(f"{target} is a directory; use rm -r to preview it.")
        result = []
        for current, dirs, names in os.walk(target, followlinks=False):
            base = Path(current)
            for name in dirs + names:
                item = base / name
                if item.is_symlink() or item.is_file():
                    result.append(item)
            dirs[:] = [name for name in dirs if not (base / name).is_symlink()]
        return result
    return []


def file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def preview_snapshot(paths, command, operation, entries):
    write_json(paths["preview"], {
        "command": command,
        "operation": operation,
        "created_at": now(),
        "entries": entries,
    })


def make_backup(paths, classifications):
    protected = [
        path for path, category, _ in classifications
        if category == "IRREPLACEABLE" and path.is_file() and not path.is_symlink()
    ]
    if not protected:
        print("GUARD: No regular irreplaceable files to back up.")
        return

    backup_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]
    folder = paths["backups"] / backup_id
    payloads = folder / "files"
    payloads.mkdir(parents=True, exist_ok=False)
    manifest = {"backup_id": backup_id, "created_at": now(), "files": []}

    try:
        for number, source in enumerate(protected, start=1):
            stored = payloads / f"{number:04d}_{source.name}"
            shutil.copy2(source, stored)
            manifest["files"].append({
                "original_path": str(source.absolute()),
                "backup_path": str(stored.relative_to(folder)),
            })
        write_json(folder / "manifest.json", manifest)
    except (OSError, ValueError):
        print(f"WARNING: a partial backup may remain at {folder}", file=sys.stderr)
        raise

    log_event(paths, "guard", {"backup_id": backup_id, "files": len(protected)})
    print(f"GUARD: backed up {len(protected)} irreplaceable file(s) to {folder}")


def restore_latest_backup(paths):
    if not paths["backups"].is_dir():
        raise ValueError("No guard backups exist.")
    folders = sorted(
        [p for p in paths["backups"].iterdir() if p.is_dir() and (p / "manifest.json").is_file()],
        key=lambda p: p.name,
    )
    if not folders:
        raise ValueError("No guard backup manifest found.")
    folder = folders[-1]
    manifest = read_json(folder / "manifest.json", {})
    restored = 0
    for item in manifest.get("files", []):
        destination = Path(item["original_path"])
        source = folder / item["backup_path"]
        if destination.exists() or destination.is_symlink():
            print(f"SKIPPED (destination exists): {destination}")
            continue
        if not source.is_file():
            print(f"SKIPPED (backup missing): {source}")
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        restored += 1
        print(f"RESTORED: {destination}")
    log_event(paths, "restore_backup", {"backup_id": manifest.get("backup_id"), "restored": restored})
    print(f"Restored {restored} file(s) from backup {folder.name}.")


def ripple(paths, targets):
    needles = {Path(p).name for p in targets if Path(p).name}
    if not needles:
        return []
    found = []
    root = paths["root"]
    for current, dirs, names in os.walk(root):
        base = Path(current)
        dirs[:] = [d for d in dirs if d not in {".git", STATE_NAME, ".venv", "venv", "node_modules"}]
        for name in names:
            file_path = base / name
            if file_path.suffix.lower() not in TEXT_SUFFIXES and name not in {".env", "Makefile"}:
                continue
            try:
                if file_path.stat().st_size > 1_000_000:
                    continue
                lines = file_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for number, line in enumerate(lines, start=1):
                for needle in needles:
                    if needle in line and file_path not in targets:
                        found.append({
                            "file": str(file_path.relative_to(root)),
                            "line": number,
                            "match": needle,
                            "text": line.strip()[:200],
                        })
    return found



COMMAND_GUIDE = {
    "pwd": {
        "name": "Print Working Directory",
        "meaning": "Shows the full path of the directory your terminal is currently in.",
        "effect": "Displays information only; it does not change files or directories.",
        "kind": "read-only",
    },
    "ls": {
        "name": "List directory contents",
        "meaning": "Lists files and folders in a directory. With no path, it lists the current directory.",
        "effect": "Displays directory contents only; it does not change files.",
        "kind": "read-only",
    },
    "cd": {
        "name": "Change Directory",
        "meaning": "Changes the current directory of the shell to the requested location.",
        "effect": "Changes shell navigation state, not file contents. whatif does not change its own or your terminal's directory.",
        "kind": "shell-state",
    },
    "cat": {
        "name": "Concatenate / display file contents",
        "meaning": "Prints the contents of one or more files to the terminal.",
        "effect": "Read-only when used in its normal display form; it does not edit the source files.",
        "kind": "read-only",
    },
    "head": {
        "name": "Show the beginning of a file",
        "meaning": "Displays the first lines of a file (10 lines by default on common systems).",
        "effect": "Read-only; it displays text without changing the file.",
        "kind": "read-only",
    },
    "tail": {
        "name": "Show the end of a file",
        "meaning": "Displays the last lines of a file (10 lines by default on common systems).",
        "effect": "Read-only; it displays text without changing the file.",
        "kind": "read-only",
    },
    "whoami": {
        "name": "Who am I",
        "meaning": "Prints the username of the account running the command.",
        "effect": "Displays account information only.",
        "kind": "read-only",
    },
    "date": {
        "name": "Display date and time",
        "meaning": "Prints the current date and time, using the system's date command format/options.",
        "effect": "Normally displays information only. Date-setting options are not analysed by this explainer.",
        "kind": "read-only",
    },
    "uname": {
        "name": "Display system information",
        "meaning": "Prints operating-system or kernel information; options such as -a request more details.",
        "effect": "Displays system information only.",
        "kind": "read-only",
    },
    "echo": {
        "name": "Print text",
        "meaning": "Prints the supplied text to the terminal.",
        "effect": "Displays text only when used without shell redirection. Redirection and pipelines are not supported by this preview.",
        "kind": "read-only",
    },
    "mkdir": {
        "name": "Make Directory",
        "meaning": "Creates one or more directories at the specified paths.",
        "effect": "Creates directory entries. Existing data is not normally deleted, but it changes the filesystem.",
        "kind": "creates",
    },
    "touch": {
        "name": "Create file / update timestamp",
        "meaning": "Creates an empty file if it does not exist; otherwise updates its access/modification timestamps, depending on options and system behaviour.",
        "effect": "May create a file or change file metadata. It does not normally replace existing file contents.",
        "kind": "creates-or-metadata",
    },
    "cp": {
        "name": "Copy files",
        "meaning": "Copies source file(s) to a destination path.",
        "effect": "Creates destination data and, depending on options, may overwrite existing destination files. This explainer does not predict the exact copied bytes.",
        "kind": "modifies-files",
    },
    "mv": {
        "name": "Move or rename files",
        "meaning": "Moves source file(s) to a destination or renames them.",
        "effect": "Changes file paths and may replace a destination, depending on options and system behaviour. This explainer does not simulate the operation.",
        "kind": "modifies-files",
    },
}


def explain_simple_command(command, args):
    """Explain a known non-rm command without executing it."""
    if any(marker in command for marker in UNSUPPORTED_MARKERS):
        raise ValueError("UNKNOWN: shell syntax such as pipes, redirection, or command substitution is not supported.")
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        raise ValueError(f"Could not parse command safely: {exc}") from exc
    if not tokens or tokens[0] not in COMMAND_GUIDE:
        return False

    name = tokens[0]
    info = COMMAND_GUIDE[name]
    payload = {
        "command": command,
        "command_name": info["name"],
        "meaning": info["meaning"],
        "effect": info["effect"],
        "effect_type": info["kind"],
        "executed": False,
        "limitations": "This is a plain-English explanation, not a simulation of the command's output or all platform-specific options.",
    }
    if args.json:
        print(json.dumps(payload, indent=2))
    else:
        print("\nWHATIF — COMMAND EXPLAINER")
        print("=" * 31)
        print(f"Command: {command}")
        print(f"Meaning: {info['name']}")
        print(f"In simple words: {info['meaning']}")
        print(f"Effect: {info['effect']}")
        if info["kind"] == "read-only":
            print("File impact: No file changes expected in the normal form described above.")
        elif info["kind"] == "shell-state":
            print("File impact: None expected; this changes the shell's current directory when run in a shell.")
        else:
            print("File impact: This command can change the filesystem. No files were created, copied, moved, or modified by whatif.")
        print("\nThis command was NOT executed by whatif.")
        print("Note: this explains the command; it does not yet classify files for this command.")
    return True



def destructive_command_summary(command, operation):
    """Return a plain-English explanation for supported recovery-preview commands."""
    try:
        tokens = shlex.split(command)
    except ValueError:
        tokens = []
    if operation == "delete":
        recursive = any(token in {"-r", "-R", "-rf", "-fr", "--recursive"} or
                        (token.startswith("-") and not token.startswith("--") and "r" in token[1:])
                        for token in tokens[1:])
        meaning = "Removes the specified file or files."
        if recursive:
            meaning = "Removes the specified directory and its contents recursively, including nested files and folders."
        if any(token == "-f" or (token.startswith("-") and not token.startswith("--") and "f" in token[1:]) or token == "--force" for token in tokens[1:]):
            meaning += " The force option suppresses some prompts and errors."
        effect = "The target files may be permanently removed by the real rm command. whatif only previews the likely impact; it does not run rm."
    else:
        meaning = "Uses sed to replace matching text in the specified file(s), with -i requesting an in-place edit."
        effect = "The real command may change file contents. whatif calculates a predicted change and classifies the affected files; it does not run sed."
    return meaning, effect


def run_preview(command, args):
    # Explain common commands without executing them; rm/sed retain recovery analysis.
    if explain_simple_command(command, args):
        return 0
    paths = paths_for()
    if command.startswith("rm " ) or command == "rm":
        recursive, raw_targets = parse_rm(command)
        targets = expand_paths(raw_targets, paths)
        affected = []
        for target in targets:
            affected.extend(collect_files(target, recursive))
        affected = list(dict.fromkeys(affected))
        operation = "delete"
        entries = []
        classifications = []
        risk = "LOW"
        reasons = []

        for path in affected:
            category, reason = classify(path, paths["root"])
            classifications.append((path, category, reason))
            entries.append({
                "path": str(path.absolute()),
                "category": category,
                "reason": reason,
                "existed_before": True,
                "hash_before": file_hash(path) if path.is_file() and not path.is_symlink() else None,
            })
            if category == "IRREPLACEABLE":
                risk = "HIGH"
                reasons.append("contains irreplaceable data")
            elif category == "UNKNOWN" and risk != "HIGH":
                risk = "UNKNOWN"
                reasons.append("classification is unknown")

        if recursive or any(p == paths["root"] or p == Path.home() for p in targets):
            risk = "HIGH"
            reasons.append("recursive or broad target")
        if any(not is_within(p.resolve(), paths["root"]) for p in targets if not p.is_symlink()):
            risk = "HIGH"
            reasons.append("target outside project")

    elif command.startswith("sed "):
        old, new, global_replace, raw_targets = parse_sed(command)
        targets = expand_paths(raw_targets, paths)
        affected = []
        entries = []
        classifications = []
        risk = "LOW"
        reasons = []
        for target in targets:
            if not target.is_file() or target.is_symlink():
                raise ValueError(f"sed preview only supports regular files: {target}")
            try:
                before = target.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                raise ValueError(f"Cannot safely preview non-text file: {target}")
            after = before.replace(old, new) if global_replace else before.replace(old, new, 1)
            if before != after:
                affected.append(target)
            category, reason = classify(target, paths["root"])
            classifications.append((target, category, reason))
            entries.append({
                "path": str(target.absolute()),
                "category": category,
                "reason": reason,
                "existed_before": True,
                "hash_before": file_hash(target),
                "hash_predicted": hashlib.sha256(after.encode("utf-8")).hexdigest(),
                "changed_predicted": before != after,
            })
            if category == "IRREPLACEABLE":
                risk = "HIGH"
                reasons.append("edited file may contain irreplaceable data")
            elif category == "UNKNOWN" and risk != "HIGH":
                risk = "UNKNOWN"
                reasons.append("classification is unknown")
            if before != after and args.diff:
                print(f"\nDIFF: {target}")
                print("".join(difflib.unified_diff(
                    before.splitlines(keepends=True),
                    after.splitlines(keepends=True),
                    fromfile=str(target) + " (before)",
                    tofile=str(target) + " (predicted)",
                )), end="")
        operation = "edit"
    else:
        raise ValueError("Supported commands are rm and a simple sed -i substitution.")

    preview_snapshot(paths, command, operation, entries)
    log_event(paths, "preview", {"command": command, "risk": risk, "paths": len(entries)})

    simple_meaning, simple_effect = destructive_command_summary(command, operation)
    report = {
        "executed": False,
        "command": command,
        "operation": operation,
        "meaning": simple_meaning,
        "effect": simple_effect,
        "risk": risk,
        "risk_reasons": sorted(set(reasons)),
        "files": [
            {
                "path": str(path),
                "category": category,
                "reason": reason,
            }
            for path, category, reason in classifications
        ],
        "ripple": ripple(paths, targets) if args.ripple else [],
    }

    if args.guard:
        make_backup(paths, classifications)

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print("\nWHATIF — RECOVERY PREVIEW")
        print("=" * 34)
        print(f"Command: {command}")
        print(f"In simple words: {simple_meaning}")
        print(f"Effect: {simple_effect}")
        print(f"Operation: {operation}")
        print(f"RISK: {risk}")
        if report["risk_reasons"]:
            print("Risk evidence: " + "; ".join(report["risk_reasons"]))
        counts = {category: 0 for category in CATEGORIES}
        for path, category, reason in classifications:
            counts[category] += 1
            print(f"\n{category}: {path}")
            if args.why or args.oops:
                print(f"  Evidence: {reason}")
        print("\nSUMMARY")
        for category, count in counts.items():
            print(f"{category}: {count}")
        if args.ripple:
            print("\nRIPPLE — POSSIBLE REFERENCES")
            if not report["ripple"]:
                print("No explicit references found.")
            for item in report["ripple"]:
                print(f"{item['file']}:{item['line']}: {item['text']} [match: {item['match']}]")
        print("\nNothing was executed.")

    if args.fail_on == "high" and risk == "HIGH":
        return 1
    return 0


def verify_last(paths):
    data = read_json(paths["preview"], None)
    if not data:
        raise ValueError("No saved preview exists. Preview a command first.")
    print(f"VERIFY: {data.get('command', '?')}")
    correct = over = under = 0
    for entry in data.get("entries", []):
        path = Path(entry["path"])
        exists = path.exists() or path.is_symlink()
        if data.get("operation") == "delete":
            predicted_missing = True
            actual_missing = not exists
            if actual_missing:
                correct += 1
                status = "MATCH: missing as predicted"
            else:
                under += 1
                status = "MISMATCH: still exists"
        else:
            current_hash = file_hash(path) if path.is_file() and not path.is_symlink() else None
            predicted_hash = entry.get("hash_predicted")
            if predicted_hash and current_hash == predicted_hash:
                correct += 1
                status = "MATCH: predicted content found"
            elif current_hash == entry.get("hash_before"):
                under += 1
                status = "MISMATCH: content unchanged"
            else:
                over += 1
                status = "DIFFERENT: content differs from prediction"
        print(f"{status}: {path}")
    print(f"\nMatches: {correct} | Mismatches: {under} | Other differences: {over}")
    print("Verification is approximate; another process may have changed these paths.")
    log_event(paths, "verify", {"matches": correct, "mismatches": under, "other": over})


def trash_items(paths):
    result = []
    folder = paths["trash_items"]
    if not folder.is_dir():
        return result
    for item_folder in folder.iterdir():
        meta = item_folder / "item.json"
        if item_folder.is_dir() and meta.is_file():
            data = read_json(meta, {})
            data["folder"] = item_folder
            result.append(data)
    return sorted(result, key=lambda x: x.get("id", 0))


def trash_command(args, paths):
    if args.list:
        items = trash_items(paths)
        if not items:
            print("Trash is empty.")
        for item in items:
            print(f"[{item['id']}] {item['name']} | {item['trashed_at']} | {item['original_path']}")
        return
    if args.restore is not None:
        item = next((x for x in trash_items(paths) if x.get("id") == args.restore), None)
        if not item:
            raise ValueError(f"Trash item {args.restore} not found.")
        destination = Path(item["original_path"])
        payload = item["folder"] / "payload"
        if destination.exists() or destination.is_symlink():
            raise ValueError(f"Restore refused because destination exists: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(payload), str(destination))
        shutil.rmtree(item["folder"])
        log_event(paths, "trash_restore", {"id": args.restore, "path": str(destination)})
        print(f"RESTORED: {destination}")
        return
    if args.empty:
        if not args.yes:
            raise ValueError("Permanent emptying requires --empty --yes.")
        items = trash_items(paths)
        for item in items:
            shutil.rmtree(item["folder"])
        log_event(paths, "trash_empty", {"count": len(items)})
        print(f"Permanently removed {len(items)} trash item(s).")
        return
    if not args.paths:
        raise ValueError("Provide paths, --list, --restore ID, or --empty --yes.")
    paths["trash_items"].mkdir(parents=True, exist_ok=True)
    bookmarks = read_json(paths["bookmarks"], [])
    bookmarked = {x.get("path") for x in bookmarks if isinstance(x, dict)}
    for raw in args.paths:
        source = safe_target(raw, paths)
        if not source.exists() and not source.is_symlink():
            print(f"NOT FOUND: {source}")
            continue
        if str(source) in bookmarked:
            print(f"BOOKMARK WARNING: {source} is bookmarked.")
        item_id = max((x.get("id", 0) for x in trash_items(paths)), default=0) + 1
        folder = paths["trash_items"] / f"{item_id:06d}"
        folder.mkdir(parents=True, exist_ok=False)
        try:
            shutil.move(str(source), str(folder / "payload"))
            write_json(folder / "item.json", {
                "id": item_id, "name": source.name,
                "original_path": str(source), "trashed_at": now(),
            })
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        print(f"TRASHED [{item_id}]: {source}")
        log_event(paths, "trash", {"id": item_id, "path": str(source)})


def bookmark_command(args, paths):
    data = read_json(paths["bookmarks"], [])
    if args.action == "list":
        if not data:
            print("No bookmarks.")
        for item in data:
            print(f"{item['path']} | added {item.get('added_at', '?')}")
        return
    if not args.path:
        raise ValueError("Provide a path.")
    target = safe_target(args.path, paths)
    key = str(target)
    if args.action == "add":
        if not target.exists() and not target.is_symlink():
            raise ValueError(f"Cannot bookmark missing path: {target}")
        if any(item.get("path") == key for item in data):
            print(f"Already bookmarked: {target}")
            return
        data.append({"path": key, "added_at": now()})
        write_json(paths["bookmarks"], data)
        log_event(paths, "bookmark_add", {"path": key})
        print(f"BOOKMARKED: {target}")
    else:
        updated = [item for item in data if item.get("path") != key]
        write_json(paths["bookmarks"], updated)
        log_event(paths, "bookmark_remove", {"path": key})
        print(f"BOOKMARK REMOVED: {target}")


def show_history(paths, limit):
    history = paths["history"]
    if not history.exists():
        print("No history recorded.")
        return
    entries = []
    for line in history.read_text(encoding="utf-8").splitlines():
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    for item in entries[-limit:]:
        print(f"{item.get('time', '?')} | {item.get('action', '?')} | {json.dumps(item.get('details', {}))}")


def build_parser():
    parser = argparse.ArgumentParser(
        prog="whatif",
        description="Explain common shell commands and preview supported destructive commands; never execute the supplied command.",
    )
    parser.add_argument("command", nargs="?", help="Quoted command to analyse")
    parser.add_argument("--oops", action="store_true", help="Show recovery-gap report (default for rm)")
    parser.add_argument("--why", action="store_true", help="Explain classification evidence for supported destructive commands")
    parser.add_argument("--explain", action="store_true", help="Explain a common command in simple English (also automatic for known commands)")
    parser.add_argument("--ripple", action="store_true", help="Find explicit one-hop references")
    parser.add_argument("--guard", action="store_true", help="Back up irreplaceable regular files")
    parser.add_argument("--restore", action="store_true", help="Restore files from the latest guard backup")
    parser.add_argument("--verify", action="store_true", help="Verify the last saved preview")
    parser.add_argument("--diff", action="store_true", help="Show predicted diff for supported sed substitutions")
    parser.add_argument("--json", action="store_true", help="Print structured JSON output")
    parser.add_argument("--fail-on", choices=("high",), help="Exit non-zero when risk is HIGH")
    parser.add_argument("--verbose", "-v", action="store_true", help="Show extra output")
    return parser


def build_management_parser(command):
    parser = argparse.ArgumentParser(prog=f"whatif {command}")
    if command == "trash":
        parser.add_argument("paths", nargs="*")
        parser.add_argument("--list", action="store_true")
        parser.add_argument("--restore", type=int, metavar="ID")
        parser.add_argument("--empty", action="store_true")
        parser.add_argument("--yes", action="store_true")
    elif command == "bookmark":
        parser.add_argument("action", choices=("add", "list", "remove"))
        parser.add_argument("path", nargs="?")
    elif command == "history":
        parser.add_argument("--last", type=int, default=10)
    elif command == "recover":
        parser.add_argument("--list", action="store_true")
        parser.add_argument("--from-trash", type=int, metavar="ID")
    return parser


def main():
    paths = paths_for()
    try:
        management = {"trash", "bookmark", "history", "recover"}
        if len(sys.argv) > 1 and sys.argv[1] in management:
            command = sys.argv[1]
            args = build_management_parser(command).parse_args(sys.argv[2:])
            if command == "trash":
                trash_command(args, paths)
            elif command == "bookmark":
                bookmark_command(args, paths)
            elif command == "history":
                if args.last < 1:
                    raise ValueError("--last must be at least 1.")
                show_history(paths, args.last)
            elif command == "recover":
                if args.list:
                    args2 = argparse.Namespace(list=True, restore=None, empty=False, yes=False, paths=[])
                    trash_command(args2, paths)
                elif args.from_trash is not None:
                    args2 = argparse.Namespace(list=False, restore=args.from_trash, empty=False, yes=False, paths=[])
                    trash_command(args2, paths)
                else:
                    raise ValueError("Use recover --list or recover --from-trash ID.")
            return

        parser = build_parser()
        args = parser.parse_args()

        if args.restore:
            if args.command or args.verify:
                raise ValueError("--restore must be used without a command or --verify.")
            restore_latest_backup(paths)
            return

        if args.verify:
            verify_last(paths)
            return

        if not args.command:
            parser.print_help()
            return

        status = run_preview(args.command, args)
        sys.exit(status)

    except (ValueError, OSError, shutil.Error) as exc:
        print(f"whatif: error: {exc}", file=sys.stderr)
        sys.exit(3)


if __name__ == "__main__":
    main()
