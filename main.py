                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            } if handler_owner is not None else {}

            def _class_method_from_value(value):
                if (
                    isinstance(value, ast.Attribute)
                    and isinstance(value.value, ast.Name)
                    and value.value.id in {"self", "cls"}
                ):
                    return class_functions.get(value.attr)
                if (
                    isinstance(value, ast.Call)
                    and isinstance(value.func, ast.Name)
                    and value.func.id == "getattr"
                    and len(value.args) >= 2
                    and isinstance(value.args[0], ast.Name)
                    and value.args[0].id in {"self", "cls"}
                    and isinstance(value.args[1], ast.Constant)
                    and isinstance(value.args[1].value, str)
                ):
                    return class_functions.get(value.args[1].value)
                return None

            def _resolve_helper_call(call, local_functions):
                if isinstance(call.func, ast.Name):
                    return (
                        local_functions.get(call.func.id)
                        or module_functions.get(call.func.id)
                    )
                return _class_method_from_value(call.func)

            def _local_functions(scope):
                # Collect function definitions and statically assigned aliases
                # in this lexical scope, without descending into nested bodies.
                local = {}
                assignments = []
                pending = list(scope.body)
                while pending:
                    candidate = pending.pop()
                    if isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        local.setdefault(candidate.name, candidate)
                        continue
                    if isinstance(candidate, (ast.ClassDef, ast.Lambda)):
                        continue
                    if isinstance(candidate, ast.Assign):
                        assignments.append((candidate.targets, candidate.value))
                    elif isinstance(candidate, ast.AnnAssign):
                        assignments.append(([candidate.target], candidate.value))
                    elif isinstance(candidate, ast.NamedExpr):
                        assignments.append(([candidate.target], candidate.value))
                    pending.extend(ast.iter_child_nodes(candidate))

                # Resolve aliases such as helper = self.perform_ban and
                # chained aliases such as second = helper. Iterate to a fixed
                # point so source ordering does not hide a statically known call.
                changed = True
                while changed:
                    changed = False
                    for targets, value in assignments:
                        target_function = None
                        if isinstance(value, ast.Name):
                            target_function = (
                                local.get(value.id)
                                or module_functions.get(value.id)
                            )
                        else:
                            target_function = _class_method_from_value(value)
                        if target_function is None:
                            continue
                        for target in targets:
                            if (
                                isinstance(target, ast.Name)
                                and target.id not in local
                            ):
                                local[target.id] = target_function
                                changed = True
                return local

            def _aliased_action_calls(scope):
                # Resolve simple local aliases such as:
                # action = member.ban; await action()
                # action = getattr(member, "ban"); await action()
                # Alias chains are followed, but nested function bodies are
                # analyzed independently when their helper is traversed.
                nodes = sorted(
                    _handler_nodes(scope),
                    key=lambda node: (
                        getattr(node, "lineno", 0),
                        getattr(node, "col_offset", 0),
                    ),
                )
                aliases = set()
                calls = []

                def _is_action_value(value):
                    return (