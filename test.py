
import os
from pathlib import Path

import requests
from dotenv import load_dotenv

# Load project environment
project_root = Path(__file__).resolve().parent
load_dotenv(project_root / ".env")

token = os.getenv("NOMAD_PAT")

if not token:
    raise RuntimeError("NOMAD_PAT not found in .env")

# Local NOMAD Oasis API
base_url = "http://localhost:80/nomad-oasis/api/v1"

headers = {
    "Authorization": f"Bearer {token}",
    "Accept": "application/json",
}

try:
    response = requests.get(
        f"{base_url}/users/me",
        headers=headers,
        timeout=20,
    )

    print("HTTP status:", response.status_code)

    if response.status_code == 200:
        print("SUCCESS: PAT is valid and authenticated.")

        user = response.json()
        print("User information:")
        print(user)

    elif response.status_code == 401:
        print("FAILED: PAT is invalid, expired, or revoked.")

    elif response.status_code == 403:
        print("AUTHENTICATION/ACCESS ISSUE: Check user permissions.")

    else:
        print("Request failed:")
        print(response.text[:1000])

except requests.exceptions.ConnectionError:
    print("Could not connect to NOMAD. Check the server URL and port.")

except requests.exceptions.Timeout:
    print("NOMAD request timed out.")

