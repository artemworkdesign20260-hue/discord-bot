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
_SECRET_NAME_RE = re.compile(
    r"(?i)(?:^|_)(?:token|api[_-]?key|secret|password)$"
)
_SECRET_PLACEHOLDER_PREFIXES = (
    "your_", "replace_", "changeme", "example", "none", "null",
    "dummy", "placeholder",
)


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


def _discord_token_is_read_from_environment(tree):
    """Recognize common safe DISCORD_TOKEN environment lookup idioms."""
    os_modules = {"os"}
    getenv_names = {"getenv"}
    environ_names = {"environ"}
    string_constants = {}

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "os":
                    os_modules.add(alias.asname or "os")
        elif isinstance(node, ast.ImportFrom) and node.module == "os":
            for alias in node.names:
                if alias.name == "getenv":
                    getenv_names.add(alias.asname or alias.name)
                elif alias.name == "environ":
                    environ_names.add(alias.asname or alias.name)
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str):
                for target in node.targets:
                    if isinstance(target, ast.Name):
                        string_constants[target.id] = node.value.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.value, ast.Constant):
            if isinstance(node.value.value, str) and isinstance(node.target, ast.Name):
                string_constants[node.target.id] = node.value.value

    def is_token_key(node):
        if isinstance(node, ast.Constant):
            return node.value == "DISCORD_TOKEN"
        if isinstance(node, ast.Name):
            return string_constants.get(node.id) == "DISCORD_TOKEN"
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            function = node.func
            if not node.args or not is_token_key(node.args[0]):
                continue
            if isinstance(function, ast.Name) and function.id in getenv_names:
                return True
            if isinstance(function, ast.Attribute):
                receiver = function.value
                if function.attr == "getenv" and isinstance(receiver, ast.Name):
                    if receiver.id in os_modules:
                        return True
                if function.attr == "get" and (
                    isinstance(receiver, ast.Name) and receiver.id in environ_names
                    or isinstance(receiver, ast.Attribute)
                    and receiver.attr == "environ"
                    and isinstance(receiver.value, ast.Name)
                    and receiver.value.id in os_modules
                ):
                    return True
        elif isinstance(node, ast.Subscript) and is_token_key(node.slice):
            receiver = node.value
            if (
                isinstance(receiver, ast.Name) and receiver.id in environ_names
                or isinstance(receiver, ast.Attribute)
                and receiver.attr == "environ"
                and isinstance(receiver.value, ast.Name)
                and receiver.value.id in os_modules
            ):
                return True
    return False


def _discord_client_facts(tree):
    """Return whether a Discord client is constructed and its gateway is started."""
    discord_modules = {"discord"}
    commands_modules = {"commands"}
    discord_constructor_exports = {
        "Bot", "Client", "AutoShardedBot", "AutoShardedClient"
    }
    # Only trust unqualified constructor names when they are explicitly
    # imported from a Discord module. A random third-party Bot class must
    # never satisfy the Discord-client check.

    imported_discord_constructors = set()

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "discord":
                    discord_modules.add(alias.asname or "discord")
                elif alias.name == "discord.ext.commands":
                    commands_modules.add(alias.asname or "commands")
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if module == "discord.ext":
                for alias in node.names:
                    if alias.name == "commands":
                        commands_modules.add(alias.asname or "commands")
            if module.startswith("discord"):
                for alias in node.names:
                    if alias.name in discord_constructor_exports:
                        discord_modules.add(alias.asname or alias.name)
                        # Imported class aliases are recognized as constructors,
                        # but kept separate from module aliases.
                        imported_discord_constructors.add(alias.asname or alias.name)

    def is_constructor(call):
        if not isinstance(call, ast.Call):
            return False
        function = call.func
        if isinstance(function, ast.Name):
            return function.id in imported_discord_constructors
        if isinstance(function, ast.Attribute) and function.attr in discord_constructor_exports:
            receiver = function.value
            if isinstance(receiver, ast.Name):
                return receiver.id in discord_modules | commands_modules
            if isinstance(receiver, ast.Attribute):
                try:
                    receiver_name = ast.unparse(receiver)
                except Exception:
                    return False
                allowed_module_paths = set(discord_modules) | set(commands_modules)
                allowed_module_paths.update(
                    name + ".ext.commands" for name in discord_modules
                )
                return receiver_name in allowed_module_paths
            return False
        return False

    client_variables = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and is_constructor(node.value):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    client_variables.add(target.id)
        elif isinstance(node, ast.AnnAssign) and is_constructor(node.value):
            if isinstance(node.target, ast.Name):
                client_variables.add(node.target.id)

    has_client = bool(client_variables) or any(
        is_constructor(node) for node in ast.walk(tree)
    )
    # A gateway call inside an unused helper must not satisfy the startup
    # check. Accept module-level calls, or calls inside a function that is
    # itself invoked from module scope (for example asyncio.run(main())).
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }

    def called_from_module_scope(function_name):
        for candidate in ast.walk(tree):
            if not (
                isinstance(candidate, ast.Call)
                and isinstance(candidate.func, ast.Name)
                and candidate.func.id == function_name
            ):
                continue
            ancestor = parents.get(candidate)
            while ancestor is not None and not isinstance(
                ancestor, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
            ):
                ancestor = parents.get(ancestor)
            if ancestor is None:
                return True
        return False

    def gateway_call_is_reachable(call):
        ancestor = parents.get(call)
        while ancestor is not None:
            if isinstance(ancestor, ast.ClassDef):
                return False
            if isinstance(ancestor, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return called_from_module_scope(ancestor.name)
            ancestor = parents.get(ancestor)
        return True

    has_gateway_start = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in {"run", "start"}:
            continue
        receiver = node.func.value
        is_client_start = (
            isinstance(receiver, ast.Name) and receiver.id in client_variables
        ) or is_constructor(receiver)
        # discord.py run()/start() require a token. A bare call is not
        # evidence that the generated bot can authenticate to the Gateway.
        has_token_argument = bool(node.args) or any(
            keyword.arg == "token" for keyword in node.keywords
        )
        if (
            is_client_start
            and has_token_argument
            and gateway_call_is_reachable(node)
        ):
            has_gateway_start = True
            break
    return has_client, has_gateway_start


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


        os_module_names = {"os"}
        os_system_names = {"system"}
        builtins_module_names = {"builtins"}
        dynamic_call_names = set(_DANGEROUS_CALLS)
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".", 1)[0])
                    if alias.name.split(".", 1)[0] in _DANGEROUS_IMPORTS:
                        errors.append(
                            "%s: заборонений імпорт %s." % (path, alias.name.split(".", 1)[0])
                        )
                    if alias.name == "os":
                        os_module_names.add(alias.asname or "os")
                    elif alias.name == "builtins":
                        builtins_module_names.add(alias.asname or "builtins")
            elif isinstance(node, ast.ImportFrom):
                root = (node.module or "").split(".", 1)[0]
                if root:
                    imported_modules.add(root)
                if root in _DANGEROUS_IMPORTS:
                    errors.append("%s: заборонений імпорт %s." % (path, root))
                if root == "os":
                    for alias in node.names:
                        if alias.name == "system":
                            os_system_names.add(alias.asname or alias.name)
                elif root == "builtins":
                    for alias in node.names:
                        if alias.name in _DANGEROUS_CALLS:
                            dynamic_call_names.add(alias.asname or alias.name)
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                value = node.value
                targets = node.targets if isinstance(node, ast.Assign) else [node.target]
                if isinstance(value, ast.Constant) and isinstance(value.value, str):
                    literal = value.value.strip()
                    if (
                        len(literal) >= 12
                        and not literal.casefold().startswith(_SECRET_PLACEHOLDER_PREFIXES)
                        and any(
                            isinstance(target, ast.Name)
                            and _SECRET_NAME_RE.search(target.id)
                            for target in targets
                        )
                    ):
                        errors.append(
                            "%s: можливий захардкоджений секрет або токен." % path
                        )
            elif isinstance(node, ast.Call):
                function = node.func
                if isinstance(function, ast.Name) and function.id in dynamic_call_names:
                    errors.append(
                        "%s: заборонений динамічний виклик %s()." % (path, function.id)
                    )
                if isinstance(function, ast.Name) and function.id in os_system_names:
                    errors.append("%s: заборонений виклик os.system()." % path)
                if isinstance(function, ast.Attribute):
                    receiver = function.value
                    if (
                        isinstance(receiver, ast.Name)
                        and receiver.id in os_module_names
                        and function.attr == "system"
                    ):
                        errors.append("%s: заборонений виклик os.system()." % path)
                    if (
                        isinstance(receiver, ast.Name)
                        and receiver.id in builtins_module_names
                        and function.attr in _DANGEROUS_CALLS
                    ):
                        errors.append(
                            "%s: заборонений динамічний виклик %s()."
                            % (path, function.attr)
                        )
                    if (
                        isinstance(receiver, ast.Name)
                        and receiver.id == "subprocess"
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
        if distribution not in requirement_names and not (
            module == "discord" and "py-cord" in requirement_names
        ):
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

        has_token_env = _discord_token_is_read_from_environment(main_tree)
        if not has_token_env:
            errors.append(
                "Discord QA: токен має читатися з environment variable DISCORD_TOKEN."
            )

        has_client, has_gateway_start = _discord_client_facts(main_tree)
        if not has_client:
            errors.append("Discord QA: не знайдено створення Discord Bot/Client.")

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
    # Re-run the validator at the boundary instead of trusting a caller's
    # possibly stale or accidentally empty diagnostics. This guarantees that
    # the function never returns an invalid initial project as "validated".
    errors = list(dict.fromkeys(
        list(validation_errors or []) + list(validate_files(working_files) or [])
    ))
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
        try:
            repaired_files = extract_files(content)
            if not isinstance(repaired_files, dict):
                raise TypeError("file extractor returned a non-dictionary result")
        except Exception as exc:
            # A malformed or unexpectedly formatted model response must not
            # terminate the repair loop or allow partial output to proceed.
            # Retry the exact same targets with the untouched working files.
            retry_targets = list(targets)
            errors.append(
                f"Раунд виправлення {repair_round}: не вдалося розібрати "
                f"повернуті файли ({type(exc).__name__})."
            )
            continue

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

