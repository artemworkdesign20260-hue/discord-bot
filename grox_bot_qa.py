"""Deterministic, non-executing QA for Grox-generated Python bot projects.

This module deliberately parses and inspects source without importing or running it.
It is not a security sandbox and must never be described as one.
"""
import ast
import re
import sys


_SECRET_ASSIGNMENT_RE = re.compile(
    r"""(?i)\b(?:bot_)?(?:discord_)?(?:token|api_key|secret|password)\s*=\s*(['"])(?!\s*(?:$|your_|replace_|changeme|example|none|null))[^'"]{12,}\1"""
)
_SECRET_VALUE_RE = re.compile(
    r"""(?i)(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|sk-[A-Za-z0-9_-]{20,}|mfa\.[A-Za-z0-9_-]{20,}|[A-Za-z0-9_-]{24,}\.[A-Za-z0-9_-]{6,}\.[A-Za-z0-9_-]{20,})"""
)
_DANGEROUS_CALLS = {"eval", "exec", "compile", "__import__"}
_DANGEROUS_IMPORTS = {"subprocess", "pickle", "ctypes"}
_PACKAGE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*")


def _requirement_names(text):
    names = set()
    errors = []
    for number, raw in enumerate((text or "").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line.startswith(("-e ", "--", "-r ")):
            if line.startswith("-r "):
                errors.append(
                    "requirements.txt рядок %d: вкладені файли requirements не підтримуються QA." % number
                )
            continue
        match = _PACKAGE_NAME_RE.match(line)
        if not match:
            errors.append(
                "requirements.txt рядок %d має некоректний формат." % number
            )
            continue
        names.add(re.sub(r"[-_.]+", "-", match.group(0)).lower())
    return names, errors


def _module_to_distribution(module):
    aliases = {
        "PIL": "pillow",
        "bs4": "beautifulsoup4",
        "cv2": "opencv-python",
        "dotenv": "python-dotenv",
        "yaml": "pyyaml",
        "discord": "discord.py",
        "playwright": "playwright",
        "google": "google-genai",
        "Crypto": "pycryptodome",
        "OpenAI": "openai",
        "telegram": "python-telegram-bot",
    }
    distribution = aliases.get(module, module)
    return re.sub(r"[-_.]+", "-", distribution).lower()


def validate_project_static(files, require_discord=False):
    """Return deterministic QA errors; never imports or executes generated code."""
    errors = []
    python_files = {
        path: content
        for path, content in (files or {}).items()
        if isinstance(path, str) and path.lower().endswith(".py")
        and isinstance(content, str)
    }
    if "main.py" not in python_files or not python_files.get("main.py", "").strip():
        errors.append("Статична QA: відсутній або порожній main.py.")
    if not python_files:
        return errors + ["Статична QA: у проєкті немає Python-файлів."]

    requirement_names, requirement_errors = _requirement_names(
        (files or {}).get("requirements.txt", "")
    )
    errors.extend(requirement_errors)

    local_modules = {
        path.rsplit("/", 1)[-1][:-3]
        for path in python_files
        if path.endswith(".py") and not path.endswith("/__init__.py")
    }
    local_modules.update(
        path.split("/", 1)[0]
        for path in python_files
        if "/" in path
    )
    stdlib = getattr(sys, "stdlib_module_names", set())
    imported_modules = set()
    parsed = {}

    for path, source in python_files.items():
        try:
            tree = ast.parse(source, filename=path)
            parsed[path] = tree
        except SyntaxError as error:
            errors.append(
                "%s: синтаксична помилка в рядку %s: %s."
                % (path, error.lineno, error.msg)
            )
            continue

        if _SECRET_ASSIGNMENT_RE.search(source) or _SECRET_VALUE_RE.search(source):
            errors.append("%s: можливий захардкоджений секрет або токен." % path)

        if re.search(r"(?im)^\s*(?:#\s*)?(?:TODO|FIXME|XXX)\b", source):
            errors.append("%s: залишено TODO/FIXME/XXX." % path)


        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".", 1)[0])
                    if alias.name.split(".", 1)[0] in _DANGEROUS_IMPORTS:
                        errors.append(
                            "%s: заборонений імпорт %s." % (path, alias.name.split(".", 1)[0])
                        )
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".", 1)[0]
                if root:
                    imported_modules.add(root)
                if root in _DANGEROUS_IMPORTS:
                    errors.append("%s: заборонений імпорт %s." % (path, root))
            elif isinstance(node, ast.Call):
                function = node.func
                if isinstance(function, ast.Name) and function.id in _DANGEROUS_CALLS:
                    errors.append(
                        "%s: заборонений динамічний виклик %s()." % (path, function.id)
                    )
                if (
                    isinstance(function, ast.Attribute)
                    and isinstance(function.value, ast.Name)
                    and function.value.id == "os"
                    and function.attr == "system"
                ):
                    errors.append("%s: заборонений виклик os.system()." % path)
                if (
                    isinstance(function, ast.Attribute)
                    and isinstance(function.value, ast.Name)
                    and function.value.id == "subprocess"
                ):
                    errors.append("%s: заборонені виклики subprocess." % path)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                body = node.body
                if len(body) == 1 and isinstance(body[0], ast.Pass):
                    errors.append(
                        "%s: функція %s має лише pass замість реалізації."
                        % (path, node.name)
                    )
                if any(
                    isinstance(child, ast.Raise)
                    and isinstance(child.exc, ast.Call)
                    and isinstance(child.exc.func, ast.Name)
                    and child.exc.func.id == "NotImplementedError"
                    for child in ast.walk(node)
                ):
                    errors.append(
                        "%s: функція %s містить NotImplementedError."
                        % (path, node.name)
                    )

    for module in sorted(imported_modules):
        if module in stdlib or module in local_modules:
            continue
        distribution = _module_to_distribution(module)
        if distribution not in requirement_names:
            errors.append(
                "Імпорт '%s' не має очевидної залежності в requirements.txt."
                % module
            )

    if require_discord:
        main_tree = parsed.get("main.py")
        if main_tree is None:
            return errors
        has_discord_import = any(
            isinstance(node, ast.Import) and any(
                alias.name == "discord" or alias.name.startswith("discord.")
                for alias in node.names
            )
            or isinstance(node, ast.ImportFrom)
            and (node.module or "").startswith("discord")
            for node in ast.walk(main_tree)
        )
        if not has_discord_import:
            errors.append("Discord QA: main.py не імпортує бібліотеку discord.py.")

        has_token_env = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id == "os"
            and node.func.attr in {"getenv", "environ"}
            and any(
                isinstance(arg, ast.Constant)
                and arg.value == "DISCORD_TOKEN"
                for arg in node.args
            )
            for node in ast.walk(main_tree)
        ) or any(
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Attribute)
            and isinstance(node.value.value, ast.Name)
            and node.value.value.id == "os"
            and node.value.attr == "environ"
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == "DISCORD_TOKEN"
            for node in ast.walk(main_tree)
        )
        if not has_token_env:
            errors.append(
                "Discord QA: токен має читатися з environment variable DISCORD_TOKEN."
            )

        has_client = any(
            isinstance(node, ast.Call)
            and (
                isinstance(node.func, ast.Attribute)
                and node.func.attr in {"Bot", "Client", "AutoShardedBot"}
                or isinstance(node.func, ast.Name)
                and node.func.id in {"Bot", "Client", "AutoShardedBot"}
            )
            for node in ast.walk(main_tree)
        )
        if not has_client:
            errors.append("Discord QA: не знайдено створення Discord Bot/Client.")

        has_gateway_start = any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {"run", "start"}
            for node in ast.walk(main_tree)
        )
        if not has_gateway_start:
            errors.append("Discord QA: не знайдено запуск Discord Gateway через run()/start().")

        has_ready_handler = any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "on_ready"
            for node in ast.walk(main_tree)
        )
        if not has_ready_handler:
            errors.append("Discord QA: не знайдено on_ready handler для підтвердження підключення.")

        requirements = (files or {}).get("requirements.txt", "")
        if not re.search(
            r"(?im)^\s*(?:discord\.py|py-cord)(?:\s*(?:[<>=!~;\[]|$))",
            requirements,
        ):
            errors.append("Discord QA: у requirements.txt відсутня discord.py або py-cord.")

    readme = (files or {}).get("README.md", "")
    if not readme.strip():
        errors.append("Статична QA: README.md відсутній або порожній.")
    elif require_discord and (
        "discord" not in readme.casefold()
        or not re.search(r"(?i)environment|змінн|DISCORD_TOKEN", readme)
    ):
        errors.append(
            "Discord QA: README.md має пояснювати налаштування Discord та DISCORD_TOKEN."
        )

    # Deduplicate identical diagnostics while preserving deterministic order.
    return list(dict.fromkeys(errors))


def select_repair_targets(files, validation_errors, truncated_target=None):
    """Select every existing or required file implicated by QA diagnostics."""
    available = set((files or {}).keys())
    targets = []

    def add(name):
        if name and name not in targets:
            targets.append(name)

    # Required project files must be repairable even when absent.
    required = ("main.py", "requirements.txt", "README.md")
    for name in required:
        if not (files or {}).get(name, "").strip():
            add(name)

    for error in validation_errors or []:
        message = str(error)

        # File-scoped diagnostics from the AST/static scanner, including helpers
        # and nested Python modules, must repair the actual file that failed.
        match = re.match(r"^\s*([^:\n]+\.py):", message)
        if match:
            path = match.group(1).strip()
            if path in available:
                add(path)

        # Import/dependency diagnostics are project-level, but the repair
        # belongs in requirements.txt rather than main.py. Otherwise Groq
        # repeatedly edits valid source code and cannot resolve the failure.
        if "не має очевидної залежності в requirements.txt" in message:
            add("requirements.txt")

        # Also recognize required-file diagnostics, even if they are absent.
        for name in required:
            if name in message:
                add(name)

    if truncated_target in required:
        add(truncated_target)

    # Some project-level checks do not name a source file. In that case,
    # request main.py as the conservative default rather than an empty repair.
    if not targets:
        add("main.py")

    return targets


async def repair_project_until_valid(
    files,
    validation_errors,
    *,
    request_repair,
    extract_files,
    validate_files,
    max_rounds=3,
    initial_result="",
    initial_truncated=False,
):
    """Run a bounded repair/validation cycle; return only a fully valid project."""
    working_files = dict(files or {})
    errors = list(validation_errors or [])
    if initial_truncated:
        errors.append(
            "Groq обрізав первинну відповідь за лімітом токенів; "
            "потрібне повне виправлення."
        )

    repair_round = 0
    retry_targets = []
    while errors and repair_round < max_rounds:
        repair_round += 1
        truncated_target = None
        if repair_round == 1 and initial_truncated:
            marker = re.compile(
                r"(?im)^\s*===\s*FILE\s*:\s*"
                r"(main\.py|requirements\.txt|README\.md)\s*===\s*$"
            )
            found = list(marker.finditer(initial_result or ""))
            truncated_target = found[-1].group(1) if found else "main.py"

        targets = list(dict.fromkeys(
            retry_targets + select_repair_targets(
                working_files, errors, truncated_target=truncated_target
            )
        ))
        try:
            response = await request_repair(
                targets, dict(working_files), list(errors), repair_round, max_rounds
            )
        except Exception as exc:
            retry_targets = list(targets)
            errors.append(
                f"Раунд виправлення {repair_round}: запит до Groq не виконано "
                f"({type(exc).__name__})."
            )
            continue

        content = response.get("content", "") if isinstance(response, dict) else ""
        truncated = (
            response.get("finish_reason") == "length"
            if isinstance(response, dict) else True
        )
        repaired_files = extract_files(content)
        missing = [
            name for name in targets
            if not repaired_files.get(name, "").strip()
        ]
        if truncated or missing:
            problems = []
            if truncated:
                problems.append("Groq обрізав відповідь за лімітом токенів")
            if missing:
                problems.append(
                    "Groq не повернув повні цільові файли: " + ", ".join(missing)
                )
            retry_targets = list(targets)
            errors.extend(
                f"Раунд виправлення {repair_round}: {problem}."
                for problem in problems
            )
            continue

        working_files.update({name: repaired_files[name] for name in targets})
        retry_targets = []
        errors = list(validate_files(working_files) or [])

    if errors:
        raise RuntimeError(
            f"Вичерпано {max_rounds} раунди виправлення; "
            "проєкт не пройшов фінальну перевірку; файли НЕ опубліковано:\n- "
            + "\n- ".join(errors)
        )
    return working_files

