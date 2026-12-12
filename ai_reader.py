"""Optional: read a meter photo with Claude's vision capability.

Off by default. It runs only when Settings > "AI meter reading" is enabled and an
Anthropic API key is set (in Settings or the ANTHROPIC_API_KEY environment variable).
Each photo read is a paid API call. The result is always shown to a person to confirm.
"""
import base64
import os
import re

PROMPT = (
    "This is a photo of a utility meter ({utility}) in a residential building. "
    "Read the main cumulative register (the odometer-style or digital counter). "
    "Ignore serial numbers, model numbers, barcodes and labels. "
    "Ignore red or separately marked decimal drums unless they are part of the reading. "
    "{hint}"
    "Reply with only the number, digits and at most one decimal point. "
    "If the register cannot be read, reply UNREADABLE."
)


def read_meter(image_bytes, media_type, utility, previous=None, api_key=None, model="claude-opus-5-5"):
    try:
        import anthropic
    except ImportError:
        return {"ok": False, "error": "The 'anthropic' package is not installed. Run: pip install anthropic"}

    key = api_key or os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return {"ok": False, "error": "No Anthropic API key set."}

    hint = f"The previous month's reading was {previous}, so the value should be equal or a bit higher. " if previous else ""
    client = anthropic.Anthropic(api_key=key)
    try:
        resp = client.beta.messages.create(
            model=model,
            max_tokens=2000,
            betas=["server-side-fallback-2026-07-01"],
            output_config={"effort": "low"},
            extra_body={"fallbacks": "default"},
            messages=[{
                "role": "user",
                "content": [
                    {"type": "image", "source": {"type": "base64", "media_type": media_type,
                                                  "data": base64.standard_b64encode(image_bytes).decode()}},
                    {"type": "text", "text": PROMPT.format(utility=utility, hint=hint)},
                ],
            }],
        )
    except anthropic.AuthenticationError:
        return {"ok": False, "error": "The API key was rejected."}
    except anthropic.RateLimitError:
        return {"ok": False, "error": "Rate limited by the API. Try again shortly."}
    except anthropic.APIStatusError as e:
        return {"ok": False, "error": f"API error {e.status_code}"}
    except anthropic.APIConnectionError:
        return {"ok": False, "error": "Could not reach the API (no internet?)."}

    if resp.stop_reason == "refusal":
        return {"ok": False, "error": "The model declined to read this image."}
    text = "".join(getattr(b, "text", "") for b in resp.content if getattr(b, "type", "") == "text").strip()
    m = re.search(r"\d+(?:\.\d+)?", text.replace(",", ""))
    if not m:
        return {"ok": False, "error": "Unreadable", "raw": text}
    return {"ok": True, "value": m.group(0), "raw": text}
