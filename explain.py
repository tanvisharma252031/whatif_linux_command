
import shlex


COMMANDS = {
    "ls": {
        "purpose": "List files and directories.",
        "options": {
            "-l": "Display detailed information.",
            "-a": "Include hidden entries.",
            "-h": "Show file sizes in a human-readable format.",
        },
        "effect": "Displays directory contents; does not normally modify files.",
    },
    "pwd": {
        "purpose": "Print the current working directory.",
        "options": {},
        "effect": "Displays the current directory path.",
    },
    "cat": {
        "purpose": "Display or combine file contents.",
        "options": {},
        "effect": "Reads and displays file contents; does not normally modify them.",
    },
    "mkdir": {
        "purpose": "Create directories.",
        "options": {
            "-p": "Create parent directories as needed.",
        },
        "effect": "May create new directories on the filesystem.",
    },
    "touch": {
        "purpose": "Create an empty file if it does not exist, or update timestamps.",
        "options": {},
        "effect": "May create a file or change file timestamps.",
    },
    "cp": {
        "purpose": "Copy files or directories.",
        "options": {
            "-r": "Copy directories recursively.",
            "-i": "Prompt before overwriting files.",
            "-n": "Avoid overwriting existing files where supported.",
        },
        "effect": "May create files or overwrite existing destinations.",
    },
    "mv": {
        "purpose": "Move or rename files and directories.",
        "options": {
            "-i": "Prompt before overwriting destinations.",
            "-n": "Avoid overwriting existing destinations where supported.",
        },
        "effect": "May move, rename, or overwrite filesystem entries.",
    },
    "grep": {
        "purpose": "Search input for lines matching a pattern.",
        "options": {
            "-i": "Ignore case when matching.",
            "-n": "Show line numbers.",
            "-r": "Search directories recursively.",
        },
        "effect": "Normally reads and displays matching text.",
    },
    "find": {
        "purpose": "Search a directory tree for matching filesystem entries.",
        "options": {},
        "effect": "Normally searches and displays matching paths; some actions can modify files.",
    },
    "chmod": {
        "purpose": "Change file or directory permissions.",
        "options": {
            "-R": "Apply changes recursively.",
        },
        "effect": "Changes filesystem permissions and can restrict or expose access.",
    },
    "truncate": {
        "purpose": "Set a file to a specified size.",
        "options": {
            "-s": "Specify the resulting file size.",
        },
        "effect": "Can remove file contents or extend a file.",
    },
    "head": {
        "purpose": "Display the beginning of a file or input.",
        "options": {},
        "effect": "Normally reads and displays content.",
    },
    "tail": {
        "purpose": "Display the end of a file or input.",
        "options": {},
        "effect": "Normally reads and displays content.",
    },
}


def explain_command(command):
    try:
        tokens = shlex.split(command)
    except ValueError as exc:
        print(f"Cannot parse command safely: {exc}")
        return

    if not tokens:
        print("Please provide a command.")
        return

    name = tokens[0].rsplit("/", 1)[-1]
    info = COMMANDS.get(name)

    if info is None:
        print(f"Built-in explanation unavailable for: {name}")
        print("An optional AI explanation may be used for this command.")
        print("No command was executed.")
        return

    print("\nWHATIF — COMMAND EXPLANATION")
    print("=" * 34)
    print(f"Command: {command}")
    print(f"Purpose: {info['purpose']}")
    print("\nOPTIONS")

    found_option = False

    for token in tokens[1:]:
        if token.startswith("-") and token != "-":
            found_option = True
            description = info["options"].get(token)

            if description:
                print(f"{token}: {description}")
            elif token.startswith("--"):
                print(f"{token}: Meaning not documented by this explainer.")
            else:
                # Combined short flags may represent multiple options.
                for flag in token[1:]:
                    key = f"-{flag}"
                    print(
                        f"{key}: {info['options'].get(key, 'Meaning not documented.')}"
                    )

    if not found_option:
        print("No options detected.")

    print(f"\nExpected effect: {info['effect']}")
    print("Execution status: Not executed.")
