"""The monthly AI spending limit, on every path that can pay a provider."""

import json
import threading
from types import SimpleNamespace

import pytest

import embedding_provider
import knowledge
import main
import model_gateway
import phase4_agent
import providers
import spending
import vision_engine
from migrations import payload_hash
from model_gateway import ModelRoutingError
from spending import Rate, SpendingLimit
from test_identity import auth, client, credentials, login, provision  # noqa: F401 (client is a fixture)
from test_agent_protocol_integration import clients, pair  # noqa: F401 (clients is a fixture)
from test_knowledge import make_base, upload_text
from test_workforce import team  # noqa: F401 (fixture)
from vision_engine import VisionEngine
from test_vision_engine import REDACTION, screenshot_bytes

PRICES = {"input_price_micros_per_million": 1_000_000, "output_price_micros_per_million": 10_000_000}
KEY = "synthetic-provider-key-0123456789"


class Service:
    """Stands in for the paid service, below everything that counts money."""

    def __init__(self):
        self.calls, self.limits, self.answers, self.tokens = [], [], [], (1000, 500)

    def __call__(self, name, model, prompt, timeout, stream, emit, stopped, token_limit, **options):
        self.calls.append(name)
        self.limits.append(token_limit)
        answer = self.answers.pop(0) if self.answers else "A finished synthetic answer."
        if isinstance(answer, BaseException):
            raise answer
        return {"result": answer, "tool_calls": [], "input_tokens": self.tokens[0],
                "output_tokens": self.tokens[1], "estimated": False}


COST = 1000 * 1 + 500 * 10  # Micro-dollars for one answer of the service.


@pytest.fixture
def paid(team, monkeypatch):
    service = Service()
    monkeypatch.setattr(providers, "_request", service)
    monkeypatch.setattr(providers, "_is_open", lambda *args: False)
    monkeypatch.setattr(providers.time, "sleep", lambda seconds: None)
    monkeypatch.setenv("NEX_AI_PROVIDER", "openai")
    monkeypatch.setenv("OPENAI_API_KEY", KEY)
    price(monkeypatch)
    main._workflow_worker.stop()
    with main.database().transaction() as conn:
        for owner in "ab":
            conn.execute("INSERT INTO knowledge_settings(owner_id,external_context_allowed) VALUES (?,1) "
                         "ON CONFLICT(owner_id) DO UPDATE SET external_context_allowed=1", (owner,))
    team.service = service
    team.limit = lambda micros, **options: team(
        "/models/spending", {"limit_micros": micros}, method="PUT", **options)
    team.spending = lambda **options: team.get("/models/spending", **options)
    team.notices = lambda **options: [
        item["kind"] for item in team.get("/billing/notifications", **options)["notifications"]]
    return team


def price(monkeypatch, *models, **changes):
    models = models or (("openai", providers.model_for("openai")),)
    monkeypatch.setenv("NEX_AI_MODEL_METADATA", json.dumps([
        {"provider": provider, "model": model, "capabilities": ["text_generation", "structured_output"],
         **PRICES, **changes} for provider, model in models]))


def spend(owner, micros, *, platform=None, month="strftime('%Y-%m','now')", settled=1, member=None):
    with main.database().transaction() as conn:
        conn.execute(f"""
            INSERT INTO ai_spending(owner_id,member_id,month,kind,cost_micros,platform_micros,settled)
            VALUES (?,?,{month},'Test',?,?,?)
        """, (owner, member or owner, micros, micros if platform is None else platform, settled))


def rows(owner="a"):
    with main.database().read() as conn:
        return [tuple(row) for row in conn.execute("""
            SELECT kind,cost_micros,platform_micros,settled FROM ai_spending WHERE owner_id=? ORDER BY id
        """, (owner,))]


def ask(owner="a", **options):
    return model_gateway.generate(
        main.database(), owner, {"name": "Writer", "provider": None}, "x" * 4000,
        external_context_allowed=True, **options)


def join(member, owner="a", role="member"):
    with main.database().transaction() as conn:
        if not conn.execute("SELECT 1 FROM organizations WHERE owner_id=?", (owner,)).fetchone():
            conn.execute("INSERT INTO organizations(id,owner_id,name) VALUES ('o',?,'Team')", (owner,))
            conn.execute("INSERT INTO organization_members(owner_id,organization_id,member_id,role) "
                         "VALUES (?,'o',?,'owner')", (owner, owner))
        conn.execute("INSERT INTO organization_members(owner_id,organization_id,member_id,role) "
                     "VALUES (?,'o',?,?)", (owner, member, role))


def test_a_task_is_counted_and_stopped_at_the_limit(paid):
    job = paid.job("Write a short note", assigned_to="Writer")
    done = paid.run(job)
    assert result_status(done) == "completed"
    calls = len(paid.service.calls)
    assert calls and paid.spending()["spent_micros"] == calls * COST
    assert all(settled and cost == platform == COST for _, cost, platform, settled in rows())
    paid.limit(calls * COST)
    assert paid.spending()["state"] == "reached"
    stopped = paid.run(paid.job("Write another note", assigned_to="Writer"))
    assert result_status(stopped) == "failed"
    assert "monthly" not in json.dumps(stopped) and "AI spending limit is reached" in json.dumps(stopped)
    assert len(paid.service.calls) == calls and len(rows()) == calls
    assert paid.notices() == ["ai_spending_reached"]
    # More room, and the work can go on.
    paid.limit(10_000_000)
    assert result_status(paid.run(paid.job("Write a third note", assigned_to="Writer"))) == "completed"


def result_status(response):
    return (response.get("task") or response)["status"]


def test_work_at_the_same_time_cannot_pass_the_limit_together(paid):
    paid.limit(100_000)
    db, rate, results = main.database(), Rate(0, 10_000_000), []
    ready = threading.Barrier(8)

    def work():
        ready.wait()
        try:
            with db.transaction() as conn:
                amount = spending.fit(conn, "a", [rate], 0, 2048)  # 20,480 micro-dollars each.
                results.append(spending.hold(conn, "a", "Writer", amount))
        except SpendingLimit as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=work) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(map(str, results))[-4:] == ["spending_held"] * 4
    assert sum(row[1] for row in rows()) == 4 * 20_480
    assert paid.spending()["held_micros"] == 4 * 20_480


def test_a_long_answer_is_shortened_to_the_money_that_is_left(paid):
    paid.limit(50_000)
    with main.database().transaction() as conn:
        amount = spending.fit(conn, "a", [Rate(1_000_000, 10_000_000)], 1000, 8192)
        assert 4800 < amount.output_tokens <= 4900 and amount.cost <= 50_000
        # Not to a useless stump, and never longer than asked.
        with pytest.raises(SpendingLimit):
            spending.fit(conn, "a", [Rate(1_000_000, 40_000_000)], 1000, 8192)
        assert spending.fit(conn, "a", [Rate(1, 1)], 1000, 300).output_tokens == 300
        # The dearest model that may answer counts.
        assert spending.fit(conn, "a", [Rate(1, 1), Rate(1_000_000, 10_000_000)], 1000, 8192) == amount


def test_a_zero_limit_allows_only_what_is_free(paid, monkeypatch):
    paid.limit(0)
    with pytest.raises(ModelRoutingError, match="spending_limit"):
        ask()
    monkeypatch.setenv("NEX_AI_PROVIDER", "ollama")
    ask()
    assert paid.service.calls == ["ollama"] and rows() == [("Writer", 0, 0, 1)]


def test_a_cheaper_model_still_works_near_the_limit(paid, monkeypatch):
    monkeypatch.setenv("NEX_AI_FALLBACKS", "ollama")
    monkeypatch.setenv("OLLAMA_MODEL", "local-model")
    with main.database().transaction() as conn:
        conn.execute("""INSERT INTO ai_model_evaluations(owner_id,dataset_id,case_id,provider,model,evaluation_kind,
            outcome) VALUES ('a','d','c','openai',?,'live','passed')""", (providers.model_for("openai"),))
        conn.execute("INSERT INTO ai_model_preferences(owner_id,execution_mode) VALUES ('a','best_quality')")
    ask()
    assert paid.service.calls == ["openai"]
    paid.limit(COST + 5)
    ask()
    assert paid.service.calls == ["openai", "ollama"]


def test_a_model_without_a_price_needs_a_price_or_no_limit(paid, monkeypatch):
    monkeypatch.delenv("NEX_AI_MODEL_METADATA")
    ask()
    assert rows() == [("Writer", None, None, 1)]
    state = paid.spending()
    assert state["unknown_cost_calls"] == 1 and state["spent_micros"] == 0 and not state["limited"]
    assert state["unpriced"] == ["OpenAI: " + providers.model_for("openai")]
    paid.limit(1_000_000)
    with pytest.raises(ModelRoutingError, match="unpriced_model"):
        ask()
    stopped = paid.run(paid.job("Write a note", assigned_to="Writer"))
    assert "without a known price" in json.dumps(stopped)
    assert len(paid.service.calls) == 1 and paid.notices() == []


@pytest.mark.parametrize("error, charged", [
    (providers.ProviderError("rate_limited"), 0),
    (providers.ProviderError("quota_exhausted"), 0),
    (providers.ProviderError("authentication"), 0),
    (providers.ProviderError("temporary"), 0),
    (TimeoutError(), 2),
    (ConnectionResetError(), 2),
    (providers.ProviderError("incomplete"), 1),
])
def test_a_failed_call_counts_only_if_it_may_have_been_charged(paid, error, charged):
    paid.limit(10_000_000)
    paid.service.answers = [error, error]
    with pytest.raises(ModelRoutingError):
        ask(token_limit=100)
    # The default model thinks first, and that may have been charged as well.
    cost = charged * (1000 + (100 + providers.THINKING_TOKENS) * 10)
    assert rows() == [("Writer", cost, cost, 1)]


def test_an_unreachable_service_is_not_counted(paid):
    paid.limit(10_000_000)
    error = ConnectionRefusedError()
    error.unsent = True
    paid.service.answers = [error, "Good"]
    ask()
    assert rows() == [("Writer", COST, COST, 1)]


def test_the_cost_stays_held_when_the_server_stops_in_the_middle(paid):
    paid.limit(10_000_000)
    with main.database().transaction() as conn:
        spending.hold(conn, "a", "Writer", spending.fit(conn, "a", [Rate(0, 10_000_000)], 0, 1000))
    state = paid.spending()
    assert state["spent_micros"] == state["held_micros"] == 10_000


def test_a_new_month_starts_at_zero(paid):
    spend("a", 900, month="'2020-01'")
    paid.limit(50_000)
    assert paid.spending()["spent_micros"] == 0
    ask()
    assert paid.spending()["spent_micros"] == COST


def test_warnings_come_once_and_again_after_a_change(paid):
    paid.limit(100_000)
    spend("a", 75_000)
    ask()
    assert paid.notices() == ["ai_spending_near"]
    spend("a", 1)
    with main.database().transaction() as conn:
        number = conn.execute("""INSERT INTO ai_spending(owner_id,member_id,month,kind,cost_micros)
            VALUES ('a','a',strftime('%Y-%m','now'),'Test',1) RETURNING id""").fetchall()[0][0]
        spending.settle(conn, number, [{"spent_micros": 1}])
    assert paid.notices() == ["ai_spending_near"]
    for _ in range(2):
        with pytest.raises(ModelRoutingError, match="spending_limit"):
            ask()
    assert sorted(paid.notices()) == ["ai_spending_near", "ai_spending_reached"]
    assert paid.notices(owner="b") == []
    paid.limit(102_000)
    with pytest.raises(ModelRoutingError, match="spending_limit"):
        ask()
    assert paid.notices().count("ai_spending_reached") == 2


def test_customers_are_separate_and_a_team_shares_the_limit_of_its_owner(paid):
    paid.limit(1_000_000)
    assert paid.spending(owner="b")["limit_micros"] is None
    ask("b")
    assert rows() == [] and paid.spending()["spent_micros"] == 0
    join("b")
    spend("a", 990_000)
    with pytest.raises(ModelRoutingError, match="spending_limit"):
        ask("b")
    assert paid.notices() == ["ai_spending_reached"] and paid.notices(owner="b") == []
    # A member sees that the limit is reached, not the amounts of the team, and cannot move it.
    seen = paid.spending(owner="b")
    assert seen["team"] and seen["limited"] and not seen["can_change"] and seen["state"] == "near"
    assert seen["spent_micros"] == seen["own_micros"] == 0
    assert all(seen[name] is None for name in (
        "limit_micros", "platform_limit_micros", "platform_spent_micros", "held_micros"))
    paid.limit(None, owner="b", status=403)
    assert paid.spending()["limit_micros"] == 1_000_000
    with main.database().transaction() as conn:
        conn.execute("UPDATE organization_members SET role='billing_admin' WHERE member_id='b'")
    paid.limit(5_000_000, owner="b")
    ask("b")
    assert paid.spending()["spent_micros"] == 990_000 + COST
    assert paid.spending(owner="b")["own_micros"] == COST


def test_the_operators_limit_covers_only_the_operators_keys(paid, monkeypatch):
    monkeypatch.setenv("NEX_AI_MONTHLY_LIMIT_USD", "0.05")
    assert paid.spending()["platform_limit_micros"] == 50_000
    spend("a", 49_000)
    with pytest.raises(ModelRoutingError, match="spending_limit"):
        ask()
    assert ask("b")
    # The customer's own key is the customer's own money.
    monkeypatch.setenv("NEX_AI_CUSTOMER_PROVIDERS_ENABLED", "true")
    paid("/models/credentials", {"provider": "openai", "api_key": KEY}, method="PUT")
    ask()
    assert rows()[-1] == ("Writer", COST, 0, 1)
    paid.limit(40_000)
    with pytest.raises(ModelRoutingError, match="spending_limit"):
        ask()


def test_an_invalid_operator_limit_never_means_no_limit(paid, monkeypatch):
    for value in ("ten", "-1", "nan", "1000001"):
        monkeypatch.setenv("NEX_AI_MONTHLY_LIMIT_USD", value)
        with pytest.raises(ValueError, match="NEX_AI_MONTHLY_LIMIT_USD"):
            ask()
    assert paid.service.calls == []


def test_every_other_paid_path_counts(paid, monkeypatch):
    paid.limit(10_000_000)
    monkeypatch.setenv("NEX_AI_PLAN_WITH_PROVIDER", "true")
    paid("/workflows/analyze", {"objective": "Write a market report"}, status=201)
    assert rows()[-1] == ("Planner", COST, COST, 1)
    paid("/plan", {"goal": "Write a market report"})
    assert rows()[-1] == ("Planner", COST, COST, 1)
    paid("/models/evaluations", {"provider": "openai", "model": providers.model_for("openai"),
                                 "confirm_live": True})
    assert rows()[-1] == ("Model evaluation", COST, COST, 1)
    assert len(rows()) == len(paid.service.calls) == 3
    paid.limit(1)
    planned = paid("/workflows/analyze", {"objective": "Write a market report"}, status=201)["workflow"]
    assert planned["analysis"]["planning_method"] == "bounded_rules_fallback"
    assert "limit is reached" in paid("/plan", {"goal": "Write a market report"})["error"]
    paid("/models/evaluations", {"provider": "openai", "model": providers.model_for("openai"),
                                 "confirm_live": True}, status=409)
    assert len(rows()) == len(paid.service.calls) == 3


class Embeddings(embedding_provider.EmbeddingProvider):
    name = "openai"
    used_tokens = 7

    def request(self, texts):
        self.seen = texts
        return [[1.0, 0.0] for _ in texts]


def test_paid_embeddings_count(paid, monkeypatch):
    service = Embeddings("embed-1")
    monkeypatch.setattr(embedding_provider, "configured_provider", lambda: service)
    options = {"db": main.database(), "owner": "a", "external_authorized": True}
    embedding_provider.clear_cache()
    assert knowledge.query_embedding("first", **options)
    assert rows() == [("Knowledge search", None, None, 1)]
    paid.limit(1_000_000)
    assert "Search by meaning in Knowledge" in paid.spending()["unpriced"]
    assert knowledge.query_embedding("second", **options) is None and service.seen == ["first"]
    price(monkeypatch, ("openai", "embed-1"))
    assert knowledge.query_embedding("second", **options)
    assert rows()[-1] == ("Knowledge search", 7, 7, 1)
    assert "Search by meaning in Knowledge" not in paid.spending()["unpriced"]


@pytest.mark.parametrize("used, refused, cost", [((1000, 500), False, COST), (None, True, 0),
                                                  (None, False, 50_000 + 3000 * 10)])
def test_screen_analysis_counts(paid, monkeypatch, used, refused, cost):
    monkeypatch.setenv("NEX_VISION_PROVIDER", "openai")
    price(monkeypatch, ("openai", "gpt-4o-mini"))
    provider = SimpleNamespace(model="gpt-4o-mini", max_tokens=3000, used=used, refused=refused, calls=0)

    def analyze(*args):
        provider.calls += 1
        if not used:
            raise RuntimeError("failed")
        return []

    provider.analyze = analyze

    def run():
        return VisionEngine(provider, meter=phase4_agent._screen_analysis_meter("a")).analyze_screenshot(
            screenshot_bytes(), "device", redaction_boxes=REDACTION)

    paid.limit(10_000_000)
    if used:
        run()
    else:
        with pytest.raises(RuntimeError):
            run()
    assert rows() == [("Screen analysis", cost, cost, 1)]
    paid.limit(1)
    with pytest.raises(SpendingLimit):
        run()
    assert provider.calls == 1


def test_only_a_platform_administrator_sets_the_operators_limit(client, monkeypatch):  # noqa: F811
    monkeypatch.setenv("NEX_AI_MONTHLY_LIMIT_USD", "20")
    admin, user = credentials("admin"), credentials("member")
    provision(admin), provision(user)
    with main.database().transaction() as conn:
        conn.execute("UPDATE customers SET role='platform_admin' WHERE id='admin'")
    root, member = auth(login(client, admin)), auth(login(client, user))
    route, body = "/admin/customers/member/ai-limit", {"limit_micros": 5_000_000, "current_password": admin["password"]}
    assert client.post(route, headers=member, json=body).status_code == 403
    assert client.post(route, headers=root, json={**body, "current_password": "wrong"}).status_code == 403
    assert client.post(route, headers=root, json={**body, "limit_micros": -1}).status_code == 422
    assert client.post(route, headers=root, json={"current_password": admin["password"]}).status_code == 422
    assert client.post(route, headers=root, json=body).status_code == 200
    spend("member", 1_500_000, platform=1_000_000)
    listed = client.get("/admin/customers", headers=root).json()
    row = next(item for item in listed["customers"] if item["id"] == "member")
    assert (row["ai_limit_micros"], row["ai_spent_micros"]) == (5_000_000, 1_000_000)
    assert listed["default_ai_limit_micros"] == 20_000_000
    seen = client.get("/models/spending", headers=member).json()
    assert (seen["platform_limit_micros"], seen["limit_micros"]) == (5_000_000, None)
    # The customer's own limit does not lift the operator's.
    assert client.put("/models/spending", headers=member, json={"limit_micros": None}).json()[
        "platform_limit_micros"] == 5_000_000
    assert client.post(route, headers=root, json={**body, "limit_micros": None}).status_code == 200
    assert client.get("/models/spending", headers=member).json()["platform_limit_micros"] == 20_000_000
    with main.database().read() as conn:
        assert conn.execute("SELECT count(*) FROM audit_events WHERE event='admin.ai_limit_changed'").fetchone()[0] == 2


def test_deleting_an_account_keeps_the_teams_total_without_the_person(paid):
    from account_data import delete

    join("b")
    spend("a", 700, member="b")
    delete(main.database(), "b", "b@test.invalid", lambda conn, account: None)
    with main.database().transaction() as conn:
        assert [tuple(row) for row in conn.execute("SELECT owner_id,member_id,cost_micros FROM ai_spending")] == [
            ("a", "a", 700)]
        # A call that ends after the deletion is not written anywhere.
        number = spending.hold(conn, "b", "Writer", spending.Hold(1, 5, 5))
        assert number is None
        spending.settle(conn, number, [])
    assert paid.spending()["spent_micros"] == 700


def test_a_refused_planner_tells_the_customer(paid):
    paid.limit(1)
    paid("/plan", {"goal": "Write a market report"})
    assert paid.notices() == ["ai_spending_reached"]


def test_a_review_works_with_a_limit_and_a_model_without_json_mode(paid, monkeypatch):
    price(monkeypatch, capabilities=["text_generation"])
    paid.limit(10_000_000)
    paid.service.answers = ["A finished draft.", '{"verdict":"accept","feedback":"Good"}']
    done = paid.run(paid.job("Write a short note", assigned_to="Writer", review=True))
    assert result_status(done) == "completed" and len(paid.service.calls) == 2


def index(paid, base, **document):
    queued = upload_text(paid, base, **document)["id"]
    job = knowledge.claim_knowledge_job(main.database)
    assert knowledge.process_knowledge_job(main.database, job)
    found = next(item for item in paid.get(f"/knowledge/bases/{base}/documents")["documents"] if item["id"] == queued)
    return found["status"], found["embedding_state"]


def test_indexing_with_paid_embeddings_counts(paid, monkeypatch):
    service = Embeddings("embed-1")
    price(monkeypatch, ("openai", "embed-1"))
    embedding_provider.clear_cache()
    monkeypatch.setattr(embedding_provider, "configured_provider", lambda: service)
    base = make_base(paid, external=True)["id"]
    assert index(paid, base) == ("indexed", "ready")
    assert rows() == [("Knowledge search", 7, 7, 1)]
    paid.limit(0)
    # The document can still be found by its words.
    assert index(paid, base, name="more.md", text="Other synthetic evidence.") == ("indexed", "failed")
    assert len(rows()) == 1


def test_memory_with_paid_embeddings_counts(paid, monkeypatch):
    service = Embeddings("embed-1")
    price(monkeypatch, ("openai", "embed-1"))
    embedding_provider.clear_cache()
    db = main.database()
    with db.transaction() as conn:
        conn.execute("""INSERT INTO memory_records(id,owner_id,content,content_hash,memory_type,provenance,scope_key,
            retention_policy) VALUES ('m','a','I like short notes.',?,'note','test','note:*:*:private','permanent')""",
                     ("0" * 64,))
        conn.execute("DELETE FROM memory_index_jobs")
        conn.execute("""INSERT INTO memory_index_jobs(id,owner_id,memory_id,state,lease_token,lease_until)
            VALUES ('j','a','m','running','t',unixepoch()+60)""")
    monkeypatch.setattr(embedding_provider, "configured_provider", lambda: service)
    assert knowledge.process_memory_job(lambda: db, {"id": "j", "owner_id": "a", "memory_id": "m", "lease_token": "t"})
    assert rows() == [("Knowledge search", 7, 7, 1)]


def test_a_screenshot_upload_stops_at_the_limit(clients, monkeypatch):  # noqa: F811
    http, bearer, trusted = clients
    device, credential = pair(http, trusted)
    monkeypatch.setattr(phase4_agent, "DESKTOP_EXECUTION_ENABLED", True)
    monkeypatch.setenv("NEX_VISION_PROVIDER", "openai")
    price(monkeypatch, ("openai", "gpt-4o-mini"))
    provider = SimpleNamespace(model="gpt-4o-mini", max_tokens=3000, used=(1000, 500), refused=False,
                               analyze=lambda *args: [])
    monkeypatch.setattr(vision_engine, "create_vision_provider", lambda name: provider)
    payload = {"vision_provider": "openai", "redaction_boxes": REDACTION}
    with main.database().transaction() as conn:
        conn.execute("UPDATE agent_devices SET status='connected' WHERE id=?", (device,))
        for command in ("first", "second"):
            conn.execute("""INSERT INTO agent_commands(id,owner_id,device_id,client_request_id,action,payload,status,
                created_at,updated_at,deadline_at)
                VALUES (?,'a',?,?,'capture_screen',?,'executing','2025','2025','2099')""",
                         (command, device, command, json.dumps(payload)))
            conn.execute("""INSERT INTO agent_approvals(id,owner_id,command_id,token_hash,payload_hash,status,
                expires_at,created_at) VALUES (?,'a',?,?,?,'approved','2099','2025')""",
                         (command, command, command, payload_hash("capture_screen", payload, device)))

    def upload(command):
        return http.post(f"/computer/agent/devices/{device}/commands/{command}/observation",
                         content=screenshot_bytes(), headers={
                             "Content-Type": "application/octet-stream", "X-Device-Credential": credential})

    assert upload("first").status_code == 201
    assert rows() == [("Screen analysis", COST, COST, 1)]
    assert http.put("/models/spending", headers=bearer, json={"limit_micros": COST}).status_code == 200
    refused = upload("second")
    assert refused.status_code == 422 and "limit is reached" in refused.text and len(rows()) == 1
