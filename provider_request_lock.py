"""Provider-specific request coordination."""

async def run_provider_request(provider, groq_lock, request, *args, **kwargs):
    """Serialize Groq requests for its shared TPM budget; leave Z.ai concurrent."""
    if provider == "groq":
        async with groq_lock:
            return await request(*args, **kwargs)
    return await request(*args, **kwargs)
