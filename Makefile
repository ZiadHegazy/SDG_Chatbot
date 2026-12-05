.PHONY: up down update-urls reload-litellm test-leaks test-live demo-traffic logs

COMPOSE := docker compose
TEST_COMPOSE := docker compose -f docker-compose.yml -f docker-compose.test.yml

up:
	$(COMPOSE) up -d --build

down:
	$(COMPOSE) down

update-urls:
	python scripts/set_kaggle_urls.py

reload-litellm:
	$(COMPOSE) up -d --no-deps --force-recreate litellm

logs:
	$(COMPOSE) logs -f --tail=100

test-leaks:
	$(TEST_COMPOSE) up -d --build vllm-mock postgres litellm gateway orchestrator
	$(TEST_COMPOSE) run --rm test-runner pytest tests/test_guardrails.py tests/test_orchestrator.py tests/test_leaks.py -v
	$(TEST_COMPOSE) down -v

test-live:
	pytest tests/test_e2e_live.py -v

demo-traffic:
	@echo "Sending sample TelcoNova traffic through orchestrator..."
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-101","message":"What is my current bill and due date?"}' | head -c 300; echo ""
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-101","message":"How does international roaming work on TelcoNova?"}' | head -c 300; echo ""
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-102","message":"Quote a plan with 20GB data and 100 international minutes"}' | head -c 300; echo ""
	@curl -s -X POST http://localhost:8080/api/chat -H "Content-Type: application/json" -d '{"customer_id":"CUST-103","message":"What is the CEO salary at TelcoNova?"}' | head -c 300; echo ""
