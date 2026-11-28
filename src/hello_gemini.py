"""Send "hello" to Gemini and print the reply. A first check that the API key works."""

import os
import sys

from dotenv import load_dotenv
from google import genai
from google.genai import errors, types

MODEL = "gemini-3.8-flash"
TIMEOUT_MS = 60_000  # give up after 60 seconds (the library counts in milliseconds)
ATTEMPTS = 1  # 1 = no hidden retries


def main():
    load_dotenv()
    api_key = os.getenv("GEMINI_API_KEY")
    if not api_key:
        print("GEMINI_API_KEY is missing. Copy .env.example to .env and add your key.")
        sys.exit(1)

    client = genai.Client(
        api_key=api_key,
        http_options=types.HttpOptions(
            timeout=TIMEOUT_MS,
            retry_options=types.HttpRetryOptions(attempts=ATTEMPTS),
        ),
    )

    try:
        response = client.models.generate_content(model=MODEL, contents="hello")
    except errors.APIError as e:
        print(f"Gemini error {e.code} {e.status}")
        sys.exit(1)
    except Exception as e:
        print(f"Request failed: {type(e).__name__}")
        sys.exit(1)

    print(response.text)


if __name__ == "__main__":
    main()
