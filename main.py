        "self-test command": r"--self-test",
    }
    for label, pattern in required_bot2_readme.items():
        if not re.search(pattern, readme, re.IGNORECASE):
            errors.append(
                f"README.md Bot 2 має описувати {label}."
            )

    return errors


async def generate_software_project(client_task: str, *, repair_context=None):
    bot2 = is_bot2_project(client_task)
    if is_website_project(client_task):
        raise RuntimeError("Grox створює лише Discord-ботів; запит на сайт або вебзастосунок відхилено.")
    platform = "Discord" if bot2 else detect_bot_platform(client_task)
    if platform != "Discord":
        raise RuntimeError("Grox зараз підтримує автоматичне створення лише Discord-ботів.")
    special_requirements = bot2_project_spec() if bot2 else ""

    async def gemini_code_request(prompt, max_output_tokens, return_metadata=False):
        return await generate_gemini_text(
            GEMINI_CLIENT,
            GEMINI_MODEL,
            prompt,
            max_output_tokens,
            retries=GEMINI_RETRIES,
            timeout_seconds=GEMINI_API_TIMEOUT_SECONDS,
            return_metadata=return_metadata,
        )

    async def groq_code_review(**review_args):
        return await review_generated_project(
            **review_args,
            groq_request=groq_request,
        )

    return await generate_discord_project(
        client_task=client_task,
        groq_request=groq_request,
        code_request=gemini_code_request,
        review_request=groq_code_review,
        validate_project=validate_generated_project,
        bot2=bot2,
        special_requirements=special_requirements,
        max_task_length=MAX_TASK_LENGTH,
        repair_context=repair_context,
    )

async def wait_for_generated_service_ready(
    service_url: str,
    thread: discord.Thread,