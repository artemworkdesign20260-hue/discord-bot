"""Infer a least-privilege Discord OAuth permission integer from generated bot code."""

import ast


PERMISSION_BITS = {
    "add_reactions": 1 << 6,
    "kick_members": 1 << 1,
    "ban_members": 1 << 2,
    "manage_channels": 1 << 4,
    "manage_guild": 1 << 5,
    "view_audit_log": 1 << 7,
    "view_channel": 1 << 10,
    "send_messages": 1 << 11,
    "manage_messages": 1 << 13,
    "embed_links": 1 << 14,
    "attach_files": 1 << 15,
    "read_message_history": 1 << 16,
    "manage_nicknames": 1 << 27,
    "manage_roles": 1 << 28,
    "manage_webhooks": 1 << 29,
    "manage_threads": 1 << 34,
    "create_public_threads": 1 << 35,
    "create_private_threads": 1 << 36,
    "send_messages_in_threads": 1 << 38,
    "moderate_members": 1 << 40,
}

BASE_PERMISSION_NAMES = (
    "view_channel",
    "send_messages",
    "read_message_history",
)

CALL_PERMISSION_MAP = {
    "purge": ("manage_messages",),
    "kick": ("kick_members",),
    "ban": ("ban_members",),
    "unban": ("ban_members",),
    "timeout": ("moderate_members",),
    "add_roles": ("manage_roles",),
    "remove_roles": ("manage_roles",),
    "create_role": ("manage_roles",),
    "delete_role": ("manage_roles",),
    "edit_role": ("manage_roles",),
    "create_text_channel": ("manage_channels",),
    "delete_channel": ("manage_channels",),
    "edit_channel": ("manage_channels",),
    "create_voice_channel": ("manage_channels",),
    "create_category": ("manage_channels",),
    "create_webhook": ("manage_webhooks",),
    "delete_webhook": ("manage_webhooks",),
    "edit_webhook": ("manage_webhooks",),
    "audit_logs": ("view_audit_log",),
    "create_public_thread": ("create_public_threads", "send_messages_in_threads"),
    "add_reaction": ("add_reactions",),
}


def _references_thread(node: ast.AST, thread_variables: set[str]) -> bool:
    """Recognize common thread receivers without granting thread rights to channels."""
    return any(
        (
            isinstance(child, ast.Name)
            and (child.id in thread_variables or "thread" in child.id.casefold())
        )
        or (
            isinstance(child, ast.Attribute)
            and child.attr.casefold() in {"thread", "threads"}
        )
        or (
            isinstance(child, ast.Call)
            and isinstance(child.func, ast.Attribute)
            and child.func.attr in {"create_thread", "fetch_thread"}
        )
        for child in ast.walk(node)
    )


def _references_message(node: ast.AST, message_variables: set[str]) -> bool:
    """Recognize common Discord message receivers for moderation operations."""
    return any(
        (
            isinstance(child, ast.Name)
            and (
                child.id in message_variables
                or "message" in child.id.casefold()
                or child.id.casefold() in {"msg", "msg_obj"}
            )
        )
        or (
            isinstance(child, ast.Attribute)
            and child.attr.casefold() in {"message", "messages"}
        )
        for child in ast.walk(node)
    )


def infer_invite_permissions(files: dict[str, str]) -> int:
    """Return baseline messaging rights plus only permissions evidenced by code."""
    source = files.get("main.py", "")
    try:
        tree = ast.parse(source, filename="generated_main.py")
    except (SyntaxError, TypeError):
        return sum(PERMISSION_BITS[name] for name in BASE_PERMISSION_NAMES)

    # Track thread objects by how they are created/typed, not only by variable
    # names. A generated bot may call its support thread "destination" or "room".
    thread_variables: set[str] = set()
    for assignment in ast.walk(tree):
        if not isinstance(assignment, (ast.Assign, ast.AnnAssign)):
            continue
        value = assignment.value
        if isinstance(value, ast.Await):
            value = value.value
        is_thread_factory = (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr in {"create_thread", "fetch_thread"}
        )
        annotation = getattr(assignment, "annotation", None)
        is_thread_annotation = annotation is not None and any(
            isinstance(child, ast.Attribute) and child.attr == "Thread"
            or isinstance(child, ast.Name) and child.id == "Thread"
            for child in ast.walk(annotation)
        )
        if is_thread_factory or is_thread_annotation:
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            thread_variables.update(
                target.id for target in targets if isinstance(target, ast.Name)
            )

    for function_node in ast.walk(tree):
        if isinstance(function_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = (
                list(function_node.args.posonlyargs)
                + list(function_node.args.args)
                + list(function_node.args.kwonlyargs)
            )
            if function_node.args.vararg is not None:
                arguments.append(function_node.args.vararg)
            if function_node.args.kwarg is not None:
                arguments.append(function_node.args.kwarg)
            for argument in arguments:
                annotation = argument.annotation
                if annotation is not None and any(
                    isinstance(child, ast.Attribute) and child.attr == "Thread"
                    or isinstance(child, ast.Name) and child.id == "Thread"
                    for child in ast.walk(annotation)
                ):
                    thread_variables.add(argument.arg)

    message_variables: set[str] = set()
    for assignment in ast.walk(tree):
        if not isinstance(assignment, (ast.Assign, ast.AnnAssign)):
            continue
        value = assignment.value
        if isinstance(value, ast.Await):
            value = value.value
        is_message_factory = (
            isinstance(value, ast.Call)
            and isinstance(value.func, ast.Attribute)
            and value.func.attr in {"fetch_message", "get_partial_message", "fetch_partial_message"}
        )
        annotation = getattr(assignment, "annotation", None)
        is_message_annotation = annotation is not None and any(
            isinstance(child, ast.Attribute) and child.attr == "Message"
            or isinstance(child, ast.Name) and child.id == "Message"
            for child in ast.walk(annotation)
        )
        if is_message_factory or is_message_annotation:
            targets = assignment.targets if isinstance(assignment, ast.Assign) else [assignment.target]
            message_variables.update(
                target.id for target in targets if isinstance(target, ast.Name)
            )

    for function_node in ast.walk(tree):
        if isinstance(function_node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            arguments = (
                list(function_node.args.posonlyargs)
                + list(function_node.args.args)
                + list(function_node.args.kwonlyargs)
            )
            if function_node.args.vararg is not None:
                arguments.append(function_node.args.vararg)
            if function_node.args.kwarg is not None:
                arguments.append(function_node.args.kwarg)
            for argument in arguments:
                annotation = argument.annotation
                if annotation is not None and any(
                    isinstance(child, ast.Attribute) and child.attr == "Message"
                    or isinstance(child, ast.Name) and child.id == "Message"
                    for child in ast.walk(annotation)
                ):
                    message_variables.add(argument.arg)

    permission_names = set(BASE_PERMISSION_NAMES)

    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            function = node.func
            function_name = (
                function.attr if isinstance(function, ast.Attribute)
                else function.id if isinstance(function, ast.Name)
                else ""
            )

            permission_names.update(CALL_PERMISSION_MAP.get(function_name, ()))

            if (
                isinstance(function, ast.Attribute)
                and function_name in {"delete", "pin", "unpin", "clear_reactions"}
                and _references_message(function.value, message_variables)
            ):
                permission_names.add("manage_messages")

            if function_name == "create_thread":
                private_thread = any(
                    keyword.arg == "type"
                    and any(
                        isinstance(child, ast.Attribute)
                        and child.attr == "private_thread"
                        for child in ast.walk(keyword.value)
                    )
                    for keyword in node.keywords
                )
                permission_names.add(
                    "create_private_threads" if private_thread else "create_public_threads"
                )
                permission_names.add("send_messages_in_threads")

            if isinstance(function, ast.Attribute) and _references_thread(function.value, thread_variables):
                if function_name == "send":
                    permission_names.add("send_messages_in_threads")
                elif function_name in {"edit", "delete", "add_user", "remove_user"}:
                    permission_names.add("manage_threads")

            if isinstance(function, ast.Attribute) and function_name in {"edit", "delete"}:
                receiver_names = {
                    child.id.casefold()
                    for child in ast.walk(function.value)
                    if isinstance(child, ast.Name)
                }
                receiver_attributes = {
                    child.attr.casefold()
                    for child in ast.walk(function.value)
                    if isinstance(child, ast.Attribute)
                }
                receiver_labels = receiver_names | receiver_attributes
                if "channel" in receiver_labels or "channels" in receiver_labels:
                    permission_names.add("manage_channels")
                if "role" in receiver_labels or "roles" in receiver_labels:
                    permission_names.add("manage_roles")
                if "guild" in receiver_labels:
                    permission_names.add("manage_guild")
                if "webhook" in receiver_labels:
                    permission_names.add("manage_webhooks")
                keyword_names = {keyword.arg for keyword in node.keywords}
                if function_name == "edit":
                    if keyword_names & {"nick", "nickname"}:
                        permission_names.add("manage_nicknames")
                    if "roles" in keyword_names:
                        permission_names.add("manage_roles")

            if function_name in {"has_permissions", "has_guild_permissions", "default_permissions"}:
                for keyword in node.keywords:
                    if keyword.arg in PERMISSION_BITS and not (
                        isinstance(keyword.value, ast.Constant)
                        and keyword.value.value is False
                    ):
                        permission_names.add(keyword.arg)

            if function_name == "send" and any(keyword.arg == "file" for keyword in node.keywords):
                permission_names.add("attach_files")

        if isinstance(node, ast.Attribute) and node.attr == "Embed":
            permission_names.add("embed_links")
        if isinstance(node, ast.Attribute) and node.attr == "File":
            permission_names.add("attach_files")
        if (
            isinstance(node, ast.Attribute)
            and node.attr in PERMISSION_BITS
            and isinstance(node.value, ast.Attribute)
            and node.value.attr in {"guild_permissions", "permissions"}
        ):
            permission_names.add(node.attr)

    # Never infer or grant Administrator automatically.
    return sum(PERMISSION_BITS[name] for name in permission_names)
