import getpass
import json
import urllib.error
import urllib.request

BASE_URL = "http://127.0.0.1:8000"


def post_json(path, payload, token=None):
    data = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}

    if token:
        headers["Authorization"] = f"Bearer {token}"

    request = urllib.request.Request(
        BASE_URL + path,
        data=data,
        headers=headers,
        method="POST",
    )

    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as error:
        try:
            body = json.loads(error.read())
        except Exception:
            body = {}
        return error.code, body


def main():
    email = input("NEX AI account email: ").strip()
    password = getpass.getpass("NEX AI password: ")

    status, login = post_json(
        "/auth/login",
        {"email": email, "password": password},
    )

    if status != 200 or not login.get("access_token"):
        print(f"Login failed or unexpected response: HTTP {status}")
        raise SystemExit(1)

    token = login["access_token"]
    print("Login: PASS (token kept private)")

    status, result = post_json(
        "/research/report-plan",
        {"goal": "Test the NEX AI research-to-report workflow"},
        token,
    )

    print(f"Research endpoint: HTTP {status}")

    if status != 200:
        print("Endpoint response:", json.dumps(result, indent=2))
        raise SystemExit(1)

    tasks = result.get("plan", {}).get("tasks", [])
    print("Workflow:", result.get("workflow"))
    print("Task count:", len(tasks))
    print("Agents:", [task.get("assigned_to") for task in tasks])
    print("Review required:", result.get("review_required"))
    print("AI execution started:", result.get("ai_execution_started"))

    if (
        len(tasks) == 3
        and result.get("workflow") == "research_to_report"
        and result.get("review_required") is True
        and result.get("ai_execution_started") is False
    ):
        print("LIVE RESEARCH API TEST: PASS")
    else:
        print("LIVE RESEARCH API TEST: FAIL")
        raise SystemExit(1)


if __name__ == "__main__":
    main()
